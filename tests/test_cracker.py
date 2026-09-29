"""暴力破解引擎测试：zip AES / ZipCrypto / 7z / 参数校验 / 取消。"""
from __future__ import annotations

import threading

import pytest

from app.core.archiver import compress_files
from app.core.cracker import (
    DIGITS, LOWERCASE, SPACE, SYMBOLS, UPPERCASE, _CRC_TABLE, _zipcrypto_check,
    crack_archive, normalize_charset, total_candidates,
)
from app.core.errors import ArchiveError, Cancelled


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path


# ---------------------------------------------------------------- 工具函数
def test_total_candidates():
    assert total_candidates(10, 1, 2) == 110        # 10 + 100
    assert total_candidates(2, 3, 3) == 8
    assert total_candidates(5, 2, 2) == 25
    assert total_candidates(3, 1, 1) == 3


def test_normalize_charset():
    assert normalize_charset('aba', 'bc') == 'abc'  # 去重且保持首现顺序
    assert normalize_charset('', '') == ''
    assert normalize_charset('你好你') == '你好'
    assert normalize_charset('019', DIGITS) == '0192345678'  # 按首现顺序去重


def test_charset_groups_cover_printable_ascii():
    # 五个预设分组合起来 = 全部 95 个可打印 ASCII 字符，一个不漏
    import string
    full = normalize_charset(DIGITS, LOWERCASE, UPPERCASE, SYMBOLS, SPACE)
    assert full == (string.digits + string.ascii_lowercase +
                    string.ascii_uppercase + string.punctuation + ' ')
    assert len(full) == 95


# ---------------------------------------------------------------- zip AES
@pytest.mark.parametrize('bits', [128, 192, 256])
def test_crack_zip_aes(workdir, bits):
    f = workdir / 'secret.bin'
    f.write_bytes(b'payload-data')
    compress_files([f], password='35', aes_bits=bits)
    f.unlink()
    res = crack_archive(workdir / 'secret.zip', DIGITS, 1, 3)
    assert res.password == '35'
    assert 1 <= res.tried <= res.total == total_candidates(10, 1, 3)


def test_crack_zip_found_within_tried_range(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='42')
    f.unlink()
    res = crack_archive(workdir / 'a.zip', DIGITS, 1, 2)
    # '42' 在 1-2 位数字枚举中的序号：2 位段第 43 个，前面还有 10 个 1 位候选
    assert res.password == '42'
    assert res.tried == 10 + 43


def test_crack_zip_not_found(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='zz')
    f.unlink()
    res = crack_archive(workdir / 'a.zip', DIGITS, 1, 2)
    assert res.password is None
    assert res.tried == res.total == 110


def test_crack_zip_charset_order_and_dedupe(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='10')
    f.unlink()
    # 重复字符不影响：'010' 等价于 '01'
    res = crack_archive(workdir / 'a.zip', '010', 2, 2)
    assert res.password == '10'
    assert res.tried <= 4


def test_crack_zip_utf8_password(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='好')
    f.unlink()
    res = crack_archive(workdir / 'a.zip', '你好啊', 1, 1)
    assert res.password == '好'


def test_crack_case_sensitive(workdir):
    """大小写敏感：'aB' 与 'ab' 是不同候选；缺哪个分组就枚举不到哪个。"""
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='aB')
    f.unlink()
    z = workdir / 'a.zip'
    res = crack_archive(z, LOWERCASE + UPPERCASE, 2, 2)
    assert res.password == 'aB'
    # 只勾小写分组：搜索空间里没有大写 B，必然找不到
    res2 = crack_archive(z, LOWERCASE, 2, 2)
    assert res2.password is None and res2.tried == 26 * 26


def test_crack_mixed_groups_password(workdir):
    """多分组混合枚举：数字+小写+大写+符号混排的密码能被命中。"""
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='a!')
    f.unlink()
    full = normalize_charset(DIGITS, LOWERCASE, UPPERCASE, SYMBOLS, SPACE)
    res = crack_archive(workdir / 'a.zip', full, 2, 2)
    assert res.password == 'a!'


def test_crack_zip_multi_volume(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'\x00' * 300)
    compress_files([f], password='9', volume_size=64)  # 强制分卷
    f.unlink()
    vol1 = workdir / 'a.zip.001'
    assert vol1.exists()
    res = crack_archive(vol1, DIGITS, 1, 1)
    assert res.password == '9'


# ---------------------------------------------------------------- 7z
def test_crack_7z(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'seven-zee-data')
    compress_files([f], fmt='7z', password='7')
    f.unlink()
    res = crack_archive(workdir / 'a.7z', DIGITS, 1, 1)
    assert res.password == '7'
    assert res.tried == 8  # 0..7


def test_crack_7z_not_found(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], fmt='7z', password='x')
    f.unlink()
    res = crack_archive(workdir / 'a.7z', '01', 1, 1)
    assert res.password is None and res.tried == 2


# ---------------------------------------------------------------- 异常路径
def test_crack_rejects_unencrypted(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f])
    f.unlink()
    with pytest.raises(ArchiveError, match='未加密'):
        crack_archive(workdir / 'a.zip', DIGITS, 1, 2)


@pytest.mark.parametrize('kwargs, match', [
    ({'charset': '', 'min_len': 1, 'max_len': 2}, '字符集'),
    ({'charset': 'ab', 'min_len': 0, 'max_len': 2}, '最短位数'),
    ({'charset': 'ab', 'min_len': 3, 'max_len': 2}, '最长位数'),
])
def test_crack_invalid_params(workdir, kwargs, match):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='p')
    f.unlink()
    with pytest.raises(ArchiveError, match=match):
        crack_archive(workdir / 'a.zip', **kwargs)


def test_crack_cancel(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='zz')
    f.unlink()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        crack_archive(workdir / 'a.zip', 'abcdefghijklmnopqrstuvwxyz', 1, 4,
                      cancel=cancel)


def test_crack_progress_callback(workdir):
    f = workdir / 'a.bin'
    f.write_bytes(b'x' * 10)
    compress_files([f], password='5')
    f.unlink()
    seen = []
    crack_archive(workdir / 'a.zip', DIGITS, 1, 1,
                  progress=lambda label, done, total: seen.append((label, done, total)))
    assert seen  # 每个候选回调一次
    assert seen[0] == ('0', 1, 10)
    assert seen[-1][1] == 6  # '5' 是第 6 个候选


# ---------------------------------------------------------------- ZipCrypto 内部校验
def _zipcrypto_keys(pwd: bytes):
    k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890
    for b in pwd:
        k0 = (k0 >> 8) ^ _CRC_TABLE[(k0 ^ b) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) & 0xFFFFFFFF)
        k1 = (k1 * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _CRC_TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    return k0, k1, k2


def _zipcrypto_encrypt_header(pwd: bytes, check_byte: int) -> bytes:
    """按 PKWARE 规范加密 12 字节密码头（前 11 字节任意，末字节为校验值）。"""
    k0, k1, k2 = _zipcrypto_keys(pwd)
    out = bytearray()
    plain = b'\x8f\x2c\xd1\x04\x77\xaa\x19\x63\xbe\x50\x31' + bytes([check_byte])
    for p in plain:
        temp = (k2 | 2) & 0xFFFF
        out.append(p ^ (((temp * (temp ^ 1)) >> 8) & 0xFF))
        k0 = (k0 >> 8) ^ _CRC_TABLE[(k0 ^ p) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) & 0xFFFFFFFF)
        k1 = (k1 * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _CRC_TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    return bytes(out)


def test_zipcrypto_check_right_password():
    hdr = _zipcrypto_encrypt_header(b'secret!', 0x5A)
    assert _zipcrypto_check(b'secret!', hdr, 0x5A, 0x99)


def test_zipcrypto_check_wrong_password():
    hdr = _zipcrypto_encrypt_header(b'secret!', 0x5A)
    assert not _zipcrypto_check(b'secret?', hdr, 0x5A, 0x99)
    assert not _zipcrypto_check(b'', hdr, 0x5A, 0x99)
