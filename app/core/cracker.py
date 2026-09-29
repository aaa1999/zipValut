"""暴力破解压缩包密码：按指定位数区间与字符集枚举候选并逐个校验。

仅用于找回**自己遗忘密码**的压缩包（本工具生成或其他工具生成的 zip / 7z），
请勿用于破解他人加密的内容。

校验方式按格式各有快慢：
- zip（WinZip AES，本工具生成的加密包）：只需一次 PBKDF2-HMAC-SHA1（1000 轮）
  派生密钥，取末 2 字节与条目头的校验值比对，不做解压，单线程每秒可尝试数万次；
- zip（传统 ZipCrypto，老工具生成）：解密 12 字节密码头比对校验字节，单次成本极低，
  但有约 1/256 误报率，命中后一律再走真实解压流程复核，保证结果零误报；
- 7z：规范默认密钥派生需 2^19 轮 SHA-256，单次尝试本就要数百毫秒，
  属格式固有特性，速度只能到每秒个位数。

无论哪种格式，命中候选后都会用真实解压流程复核一次，确认无误才返回。
"""
from __future__ import annotations

import hashlib
import io
import itertools
import struct
import threading  # noqa: F401  (类型引用)
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

import pyzipper

from .errors import ArchiveError, Cancelled, ProgressFn
from .extractor import VolumeSetReader, _detect_format, resolve_volumes

# 常用字符集预设（UI 勾选后按此顺序拼接，顺序即尝试顺序）
DIGITS = '0123456789'
LOWERCASE = 'abcdefghijklmnopqrstuvwxyz'
UPPERCASE = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
SYMBOLS = '!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~'
SPACE = ' '

# WinZip AES 强度字节 -> 密钥长度 / 盐长度
_AES_KEY_LEN = {1: 16, 2: 24, 3: 32}
_AES_SALT_LEN = {1: 8, 2: 12, 3: 16}

AES_EXTRA_ID = 0x9901


@dataclass
class CrackResult:
    password: Optional[str]   # 找到的密码；未找到为 None
    tried: int                # 已尝试的候选个数
    total: int                # 搜索空间总组合数
    elapsed: float            # 用时（秒）


def normalize_charset(*parts: str) -> str:
    """拼接若干字符集并按出现顺序去重（后面的重复字符忽略）。"""
    return ''.join(dict.fromkeys(''.join(parts)))


def total_candidates(n_chars: int, min_len: int, max_len: int) -> int:
    """长度 min_len..max_len、字符数 n_chars 的组合总数。"""
    return sum(n_chars ** n for n in range(min_len, max_len + 1))


def crack_archive(path, charset: str, min_len: int, max_len: int,
                  progress: Optional[ProgressFn] = None,
                  cancel: Optional['threading.Event'] = None) -> CrackResult:
    """暴力破解压缩包密码，返回 CrackResult。

    - charset：候选字符组成的字符串（顺序即优先尝试顺序），重复字符自动去重；
    - min_len / max_len：密码位数闭区间，逐位从短到长枚举；
    - progress(当前候选, 已尝试个数, 总组合数) 用于进度展示；
    - cancel 置位后抛出 Cancelled；未加密 / 参数非法抛 ArchiveError。
    """
    charset = normalize_charset(charset or '')
    if min_len < 1:
        raise ArchiveError('密码最短位数不能小于 1')
    if max_len < min_len:
        raise ArchiveError('密码最长位数不能小于最短位数')
    if not charset:
        raise ArchiveError('字符集为空：请至少提供一种可能的字符')

    vols = resolve_volumes(path)
    reader = VolumeSetReader(vols)
    try:
        fmt = _detect_format(reader)
        tester = (_build_zip_tester(reader) if fmt == 'zip'
                  else _build_7z_tester(reader))

        chars = list(charset)
        total = total_candidates(len(chars), min_len, max_len)
        started = time.time()
        tried = 0
        for length in range(min_len, max_len + 1):
            for combo in itertools.product(chars, repeat=length):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                pwd = ''.join(combo)
                tried += 1
                if progress is not None:
                    progress(pwd, tried, total)
                if tester(pwd):
                    return CrackResult(pwd, tried, total, time.time() - started)
        return CrackResult(None, tried, total, time.time() - started)
    finally:
        reader.close()


# ------------------------------------------------------------------ zip
def _parse_local_header(reader: VolumeSetReader, info):
    """读取条目本地文件头，返回 (AES 强度字节或 None, 加密数据起始偏移)。"""
    pos = reader.tell()
    try:
        reader.seek(info.header_offset)
        fixed = reader.read(30)
        if len(fixed) < 30 or fixed[:4] != b'PK\x03\x04':
            raise ArchiveError('压缩包结构异常，无法读取条目头。')
        fn_len, extra_len = struct.unpack('<HH', fixed[26:30])
        reader.seek(info.header_offset + 30 + fn_len)  # 跳过文件名，读 extra
        extra = reader.read(extra_len)
        strength = None
        off = 0
        while off + 4 <= len(extra):
            eid, sz = struct.unpack('<HH', extra[off:off + 4])
            body = extra[off + 4:off + 4 + sz]
            if eid == AES_EXTRA_ID and len(body) >= 7:
                strength = body[4]  # 1/2/3 = AES-128/192/256
                break
            off += 4 + sz
        return strength, info.header_offset + 30 + fn_len + extra_len
    finally:
        reader.seek(pos)


def _build_zip_tester(reader: VolumeSetReader) -> Callable[[str], bool]:
    """构造 zip 密码校验函数：先用派生密钥校验值粗筛，命中后真实解压复核。"""
    with pyzipper.AESZipFile(reader) as zf:
        infos = zf.infolist()
        enc = [i for i in infos if not i.is_dir() and i.flag_bits & 0x1]
        if not enc:
            raise ArchiveError('该压缩包未加密，无需破解。')
        # 用最小的条目做复核，避免误报时解压大文件
        target = min(enc, key=lambda i: i.file_size)

    strength, data_off = _parse_local_header(reader, target)
    reader.seek(data_off)
    if strength in _AES_KEY_LEN:
        key_len = _AES_KEY_LEN[strength]
        salt_len = _AES_SALT_LEN[strength]
        blob = reader.read(salt_len + 2)
        if len(blob) < salt_len + 2:
            raise ArchiveError('压缩包结构异常，无法读取加密头。')
        salt, verify = blob[:salt_len], blob[salt_len:]

        def quick(pwd: str) -> bool:
            dk = hashlib.pbkdf2_hmac('sha1', pwd.encode('utf-8'),
                                     salt, 1000, dklen=key_len * 2 + 2)
            return dk[-2:] == verify
    else:
        # 传统 ZipCrypto：12 字节密码头，末字节校验（CRC 高字节或 DOS 时间高字节）
        hdr12 = reader.read(12)
        if len(hdr12) < 12:
            raise ArchiveError('压缩包结构异常，无法读取加密头。')
        crc_byte = (target.CRC >> 24) & 0xFF
        dt = target.date_time
        dos_time = (dt[3] << 11) | (dt[4] << 5) | (dt[5] // 2)
        time_byte = (dos_time >> 8) & 0xFF

        def quick(pwd: str) -> bool:
            return _zipcrypto_check(pwd.encode('utf-8'), hdr12,
                                    crc_byte, time_byte)

    def tester(pwd: str) -> bool:
        return quick(pwd) and _confirm_zip(reader, target, pwd)

    return tester


def _confirm_zip(reader: VolumeSetReader, info, pwd: str) -> bool:
    """真实解压整个目标条目复核密码（错密码会在校验值/CRC 处立即失败）。"""
    try:
        with pyzipper.AESZipFile(reader) as zf:
            with zf.open(info, pwd=pwd.encode('utf-8')) as f:
                while f.read(256 * 1024):
                    pass
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ ZipCrypto
def _make_crc_table() -> List[int]:
    tab = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0xEDB88320 if c & 1 else c >> 1
        tab.append(c)
    return tab


_CRC_TABLE = _make_crc_table()


def _zipcrypto_check(pwd: bytes, hdr12: bytes, crc_byte: int, time_byte: int) -> bool:
    """传统 ZipCrypto 密码校验：解密 12 字节密码头，比对末位校验字节。

    校验字节为 CRC32 高字节；条目使用数据描述符（flag bit 3）时为 DOS 时间
    高字节。两者都比对，误报率约 1/256，由调用方的复核步骤兜底。
    """
    k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890
    for b in pwd:
        k0 = (k0 >> 8) ^ _CRC_TABLE[(k0 ^ b) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) & 0xFFFFFFFF)
        k1 = (k1 * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _CRC_TABLE[(k2 ^ (k1 >> 24)) & 0xFF]

    last = 0
    for c in hdr12:
        temp = (k2 | 2) & 0xFFFF
        last = c ^ (((temp * (temp ^ 1)) >> 8) & 0xFF)
        k0 = (k0 >> 8) ^ _CRC_TABLE[(k0 ^ last) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) & 0xFFFFFFFF)
        k1 = (k1 * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _CRC_TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    return last == crc_byte or last == time_byte


# ------------------------------------------------------------------ 7z
class _MemSink(io.BytesIO):
    """补一个 py7zr Py7zIO 鸭子类型需要的 size()。"""

    def size(self) -> int:
        return len(self.getvalue())


class _SinkFactory:
    """py7zr WriterFactory：把解压结果收进内存（BytesIO），不落盘。"""

    def __init__(self):
        self.sinks = {}

    def create(self, filename: str):
        buf = _MemSink()
        self.sinks[filename] = buf
        return buf


def _smallest_entry(files):
    return min(files, key=lambda f: int(f.uncompressed)).filename


def _build_7z_tester(reader: VolumeSetReader) -> Callable[[str], bool]:
    """构造 7z 密码校验函数：以候选密码重开压缩包，解压最小条目做 CRC 校验。

    - 文件头也加密的包：错误密码在解开头时即失败；头解开后再解最小条目复核；
    - 仅数据加密的包：直接解最小条目，py7zr 内部 CRC 校验失败即为错误密码。
    """
    import py7zr

    header_encrypted = False
    target_name = None
    reader.seek(0)
    try:
        with py7zr.SevenZipFile(reader) as zf:
            if not zf.needs_password():
                raise ArchiveError('该压缩包未加密，无需破解。')
            files = [f for f in zf.list()
                     if not f.is_directory and int(f.uncompressed) > 0]
            if not files:
                raise ArchiveError('压缩包内没有可校验的加密数据，无法破解。')
    except py7zr.exceptions.PasswordRequired:
        header_encrypted = True  # 头也加密：无密码连条目列表都读不到

    if not header_encrypted:
        # 用一个必错的密码探测：若某条目用错密码也能解出，说明它并未加密，
        # 对破解毫无区分度——按大小顺序找到第一个真正加密的条目作为目标
        probe_pwd = 'ZipVault-wrong-{}'.format(uuid.uuid4().hex)
        for cand in sorted(files, key=lambda f: int(f.uncompressed))[:8]:
            reader.seek(0)
            try:
                with py7zr.SevenZipFile(reader, password=probe_pwd) as zf:
                    zf.extract(targets=[cand.filename], factory=_SinkFactory())
                continue  # 错密码也能解出：该条目未加密，跳过
            except Exception:
                target_name = cand.filename
                break
        if target_name is None:
            raise ArchiveError('压缩包内找不到用密码加密的数据条目，无法破解。')

    def tester(pwd: str) -> bool:
        try:
            reader.seek(0)  # py7zr 从当前位置读魔数，重开前必须回到开头
            with py7zr.SevenZipFile(reader, password=pwd) as zf:
                if header_encrypted:
                    files = [f for f in zf.list()
                             if not f.is_directory and int(f.uncompressed) > 0]
                    if not files:
                        return True  # 头已解开且包内无数据条目可复核
                    target = _smallest_entry(files)
                else:
                    target = target_name
                zf.extract(targets=[target], factory=_SinkFactory())
            return True
        except Exception:
            return False

    return tester
