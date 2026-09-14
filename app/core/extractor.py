"""解压引擎：识别 zip / 7z 及其分卷（.zip.001…、.7z.001…），支持 AES 密码。

规则：
- 可选择单个 ``name.zip`` / ``name.7z``，或分卷中的任意一卷（推荐第一卷 .001）；
- 格式按文件头魔数嗅探，不以扩展名为准；
- 解压结果放到压缩包所在目录，若顶层条目与已有文件/文件夹重名，
  自动改名为 ``name 2`` 风格，绝不覆盖已有数据；
- 拒绝压缩包内的非法路径（绝对路径、.. 穿越、盘符）；
- RAR 为专有格式，无法创建/解压，会给出明确提示。
"""
from __future__ import annotations

import io
import os
import re
import shutil
import threading  # noqa: F401  (类型引用)
import time
import uuid
from bisect import bisect_right
from pathlib import Path
from typing import List, Optional, Tuple

import pyzipper

from .archiver import CHUNK
from .errors import ArchiveError, Cancelled, ProgressFn
from .fsutil import human_size

VOLUME_RE = re.compile(r'^(?P<base>.+)\.(?P<ext>zip|7z)\.(?P<idx>\d{3,})$', re.IGNORECASE)
FOREIGN_SPLIT_RE = re.compile(r'\.z\d{1,2}$', re.IGNORECASE)
RAR_RE = re.compile(r'\.rar$|\.part\d+\.rar$', re.IGNORECASE)

SEVENZ_MAGIC = b"7z\xbc\xaf'\x1c"

# 防解压炸弹的朴素上限：解压总量超过此值直接拒绝
MAX_UNCOMPRESSED = 512 * 1024 * 1024 * 1024


def resolve_volumes(path) -> List[Path]:
    """把用户选择的文件解析为有序的分卷列表（单卷时长度为 1）。"""
    path = Path(path).expanduser()
    if not path.is_file():
        raise ArchiveError('文件不存在：{}'.format(path))
    if RAR_RE.search(path.name):
        raise ArchiveError(
            'RAR 是 WinRAR 公司的专有格式，其他软件无法合法创建或解压 RAR。'
            '请使用 WinRAR 处理，或把它转存为 zip / 7z。')
    if FOREIGN_SPLIT_RE.search(path.name):
        raise ArchiveError(
            '暂不支持其他工具生成的 .z01 标准分卷。'
            '请先用 7-Zip 等工具将其合并为单个 zip，或选择本工具生成的 .zip.001 分卷。')
    m = VOLUME_RE.match(path.name)
    if not m:
        return [path]  # 单卷 zip / 7z

    parent, base, ext = path.parent, m.group('base'), m.group('ext')
    found = []
    pattern = re.compile(re.escape(base) + r'\.' + re.escape(ext) + r'\.(\d{3,})$', re.IGNORECASE)
    for p in parent.iterdir():
        mm = pattern.match(p.name)
        if mm:
            found.append((int(mm.group(1)), p))
    found.sort()
    idxs = [i for i, _ in found]
    if not idxs:
        raise ArchiveError('找不到第一卷：{}.{}.001'.format(base, ext))
    if idxs != list(range(1, len(idxs) + 1)):
        raise ArchiveError('分卷不连续（缺少某个 .00N 卷），无法解压。')
    return [p for _, p in found]


class VolumeSetReader(io.BufferedIOBase):
    """把多个卷文件按字节顺序拼接到一个只读文件对象里供 zipfile/py7zr 使用。"""

    def __init__(self, paths: List[Path]):
        super().__init__()
        self._paths = [Path(p) for p in paths]
        self._sizes = [p.stat().st_size for p in self._paths]
        self._offsets = []
        acc = 0
        for s in self._sizes:
            self._offsets.append(acc)
            acc += s
        self._total = acc
        self._pos = 0
        self._fh = None
        self._fh_idx = -1

    def _locate(self, pos: int) -> Tuple[int, int]:
        idx = bisect_right(self._offsets, pos) - 1
        if idx < 0:
            idx = 0
        return idx, pos - self._offsets[idx]

    def _switch(self, idx: int) -> None:
        if self._fh_idx == idx:
            return
        if self._fh is not None:
            self._fh.close()
        self._fh = open(self._paths[idx], 'rb')
        self._fh_idx = idx

    def read(self, n: int = -1) -> bytes:
        remaining = self._total - self._pos if n < 0 else min(n, self._total - self._pos)
        parts = []
        while remaining > 0:
            idx, off = self._locate(self._pos)
            self._switch(idx)
            self._fh.seek(off)
            data = self._fh.read(min(remaining, self._sizes[idx] - off))
            if not data:
                raise ArchiveError('分卷读取失败：{}'.format(self._paths[idx].name))
            parts.append(data)
            self._pos += len(data)
            remaining -= len(data)
        return b''.join(parts)

    def seek(self, off: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            new = off
        elif whence == os.SEEK_CUR:
            new = self._pos + off
        elif whence == os.SEEK_END:
            new = self._total + off
        else:
            raise ValueError('bad whence')
        if new < 0:
            raise ValueError('negative seek')
        self._pos = new
        return new

    def tell(self) -> int:
        return self._pos

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
            self._fh_idx = -1


def _detect_format(reader: VolumeSetReader) -> str:
    """按文件头魔数识别格式：zip / 7z / RAR（报错）/ 其他（报错）。"""
    pos = reader.tell()
    head = reader.read(6)
    reader.seek(pos)
    if head.startswith(b'PK'):
        return 'zip'
    if head == SEVENZ_MAGIC:
        return '7z'
    if head.startswith(b'Rar!'):
        raise ArchiveError(
            'RAR 是 WinRAR 公司的专有格式，本工具无法解压。请使用 WinRAR，或转换成 zip / 7z。')
    raise ArchiveError('无法识别的压缩包格式（本工具支持 zip / 7z 及其分卷）。')


# ------------------------------------------------------------------ 概要信息
def inspect_archive(path) -> dict:
    """快速读取压缩包概要信息（不解压）：格式、卷数、是否加密、条目数、原始总大小。"""
    vols = resolve_volumes(path)
    reader = VolumeSetReader(vols)
    try:
        fmt = _detect_format(reader)
        if fmt == 'zip':
            info = _inspect_zip(reader)
        else:
            info = _inspect_7z(reader)
    except ArchiveError:
        raise
    except Exception as e:
        raise ArchiveError('无法读取压缩包：{}'.format(e))
    finally:
        reader.close()
    info['fmt'] = fmt
    info['volumes'] = vols
    return info


def _inspect_zip(reader) -> dict:
    try:
        with pyzipper.AESZipFile(reader) as zf:
            infos = zf.infolist()
    except Exception as e:
        msg = str(e)
        if 'multi-disk' in msg or 'disk' in msg.lower():
            raise ArchiveError('该压缩包是其他工具生成的多卷 zip，本工具暂不支持。')
        raise ArchiveError('无法读取压缩包：{}'.format(msg))
    entries = [i for i in infos if not i.is_dir()]
    return {
        'encrypted': any(i.flag_bits & 0x1 for i in infos),
        'file_count': len(entries),
        'uncompressed': sum(i.file_size for i in entries),
    }


def _inspect_7z(reader) -> dict:
    import py7zr
    try:
        with py7zr.SevenZipFile(reader) as zf:
            infos = zf.list()
            files = [f for f in infos if not f.is_directory]
            return {
                'encrypted': zf.needs_password(),
                'file_count': len(files),
                'uncompressed': sum(int(f.uncompressed) for f in files),
            }
    except py7zr.exceptions.PasswordRequired:
        # 文件名也被加密的 7z 包：无密码连条目列表都读不到
        return {'encrypted': True, 'file_count': 0, 'uncompressed': 0}


# ------------------------------------------------------------------ 工具函数
def _safe_parts(name: str) -> List[str]:
    """校验条目名并把统一分隔符后的各段返回；非法路径直接报错。"""
    name = name.replace('\\', '/')
    if name.startswith('/') or ':' in name.split('/', 1)[0]:
        raise ArchiveError('压缩包内含非法路径（绝对路径/盘符）：{}'.format(name))
    parts = [p for p in name.split('/') if p not in ('', '.')]
    if any(p == '..' for p in parts):
        raise ArchiveError('压缩包内含非法路径（.. 穿越）：{}'.format(name))
    return parts


def _unique_top_name(name: str, used: set) -> str:
    if name not in used:
        used.add(name)
        return name
    p = Path(name)
    # 文件插入序号到扩展名之前：video.mp4 -> video 2.mp4；无后缀（目录等）追加在末尾
    for i in range(2, 10000):
        cand = ('{} {}{}'.format(p.stem, i, p.suffix)
                if p.suffix else '{} {}'.format(name, i))
        if cand not in used:
            used.add(cand)
            return cand
    raise ArchiveError('无法为 {} 生成不重复的解压路径'.format(name))


def _entry_timestamp(date_time) -> float:
    # zip 的 DOS 时间语义是本地时间，与压缩端 time.localtime 对应
    try:
        return time.mktime(date_time + (0, 0, 0))
    except (TypeError, ValueError, OverflowError):
        return time.time()


def _mark_top(path: Path, tops: List[Path]) -> None:
    if path not in tops:
        tops.append(path)


# ------------------------------------------------------------------ 解压入口
def extract_archive(path, password: Optional[str] = None,
                    progress: Optional[ProgressFn] = None,
                    cancel: Optional['threading.Event'] = None) -> List[Path]:
    """解压到压缩包同级目录，返回本次实际创建的顶层条目路径列表。

    - password 在压缩包加密时必填；
    - 顶层条目与已有文件重名时自动改名（name 2），不覆盖任何已有数据；
    - 取消或出错时清理本次已创建的内容。
    """
    vols = resolve_volumes(path)
    dest_dir = vols[0].parent
    reader = VolumeSetReader(vols)
    try:
        fmt = _detect_format(reader)
        if fmt == 'zip':
            return _extract_zip(reader, dest_dir, password, progress, cancel)
        return _extract_7z(reader, dest_dir, password, progress, cancel)
    finally:
        reader.close()


def _extract_zip(reader, dest_dir, password, progress, cancel) -> List[Path]:
    created: List[Path] = []        # 本次创建的所有路径（文件+目录），供回滚
    created_tops: List[Path] = []   # 顶层条目，作为返回值

    def _cleanup() -> None:
        for p in reversed(created):
            try:
                if p.is_dir() and not p.is_symlink():
                    p.rmdir()  # 子项已在列表中先行删除，正常应为空目录
                elif p.exists() or p.is_symlink():
                    p.unlink()
            except OSError:
                pass

    try:
        with pyzipper.AESZipFile(reader) as zf:
            if password:
                zf.setpassword(password.encode('utf-8'))
            infos = zf.infolist()
            if any(i.flag_bits & 0x1 for i in infos) and not password:
                raise ArchiveError('该压缩包已加密，请输入密码后再解压')

            total = sum(i.file_size for i in infos if not i.is_dir())
            if total > MAX_UNCOMPRESSED:
                raise ArchiveError('解压后总大小超过安全上限（{}），已拒绝。'
                                   .format(human_size(MAX_UNCOMPRESSED)))

            # 规划顶层重命名：与磁盘上已有内容冲突的顶层名改为 "name 2"
            used = {p.name for p in dest_dir.iterdir()}
            renames = {}
            for info in infos:
                parts = _safe_parts(info.filename)
                top = parts[0]
                if top not in renames:
                    renames[top] = _unique_top_name(top, used)

            done = 0
            dir_infos = []  # (path, date_time)，最后统一恢复目录时间戳
            for info in infos:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                parts = _safe_parts(info.filename)
                if renames.get(parts[0]) != parts[0]:
                    parts[0] = renames[parts[0]]
                target = dest_dir.joinpath(*parts)
                is_top = len(parts) == 1

                if info.is_dir():
                    if not target.exists():
                        target.mkdir(parents=True)
                        created.append(target)
                    else:
                        # 已存在则沿用（父级目录通常在本包前部刚创建过）
                        if not target.is_dir():
                            raise ArchiveError('解压目标不是文件夹：{}'.format(target))
                    dir_infos.append((target, info.date_time))
                    if is_top:
                        _mark_top(target, created_tops)
                    continue

                if not target.parent.exists():
                    missing = []
                    cur = target.parent
                    while not cur.exists():
                        missing.append(cur)
                        cur = cur.parent
                    for d in reversed(missing):
                        d.mkdir()
                        created.append(d)
                        if d.parent == dest_dir:
                            _mark_top(d, created_tops)
                try:
                    fdst = open(target, 'xb')
                except FileExistsError as e:
                    raise ArchiveError('解压目标已存在：{}'.format(target)) from e
                # 先登记再写入：中途失败/取消时也要清理半成品
                created.append(target)
                with fdst, zf.open(info) as fsrc:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        chunk = fsrc.read(CHUNK)
                        if not chunk:
                            break
                        fdst.write(chunk)
                        done += len(chunk)
                        if progress is not None:
                            progress(info.filename.rsplit('/', 1)[-1], done, total)
                os.utime(target, (time.time(), _entry_timestamp(info.date_time)))
                if is_top:
                    _mark_top(target, created_tops)

            # 恢复目录时间戳（由深到浅，避免子项写入更新父目录时间）
            for dpath, dt in sorted(dir_infos, key=lambda x: -len(x[0].parts)):
                try:
                    os.utime(dpath, (time.time(), _entry_timestamp(dt)))
                except OSError:
                    pass
        return created_tops
    except Cancelled:
        _cleanup()
        raise
    except ArchiveError:
        _cleanup()
        raise
    except RuntimeError as e:
        _cleanup()
        if 'password' in str(e).lower():
            raise ArchiveError('密码错误，请检查后重试。') from e
        raise ArchiveError('解压失败：{}'.format(e)) from e
    except Exception as e:
        _cleanup()
        msg = str(e)
        if 'password' in msg.lower():
            raise ArchiveError('密码错误，请检查后重试。') from e
        raise ArchiveError('解压失败：{}'.format(msg)) from e


def _extract_7z(reader, dest_dir, password, progress, cancel) -> List[Path]:
    """7z 解压：先释放到目标目录旁的临时目录，再按改名规则搬入，保证不覆盖。"""
    import py7zr
    from py7zr.callbacks import ExtractCallback

    tmp = dest_dir / ('.zipvault-{}'.format(uuid.uuid4().hex[:10]))
    tmp.mkdir()
    state = {'done': 0, 'label': ''}

    def _fail(message: str) -> ArchiveError:
        shutil.rmtree(tmp, ignore_errors=True)
        return ArchiveError(message)

    try:
        try:
            zf = py7zr.SevenZipFile(reader, password=password or None)
        except py7zr.exceptions.PasswordRequired:
            raise _fail('该压缩包已加密（文件名也加密），请输入密码后再解压。')
        with zf:
            if zf.needs_password() and not password:
                raise _fail('该压缩包已加密，请输入密码后再解压。')
            infos = zf.list()
            names = [f.filename for f in infos]
            for n in names:
                _safe_parts(n)  # 穿越校验（防御纵深）
            files = [f for f in infos if not f.is_directory]
            total = sum(int(f.uncompressed) for f in files)
            if total > MAX_UNCOMPRESSED:
                raise _fail('解压后总大小超过安全上限（{}），已拒绝。'
                            .format(human_size(MAX_UNCOMPRESSED)))

            class _Progress(ExtractCallback):
                def report_start_preparation(self):
                    pass

                def report_start(self, processing_file_path, processing_bytes):
                    state['label'] = str(processing_file_path).rsplit('/', 1)[-1]

                def report_update(self, decompressed_bytes):
                    state['done'] += int(decompressed_bytes)
                    if progress is not None:
                        progress(state['label'], state['done'], total)

                def report_end(self, processing_file_path, wrote_bytes):
                    pass

                def report_warning(self, message):
                    pass

                def report_postprocess(self):
                    pass

            if cancel is not None and cancel.is_set():
                raise Cancelled()
            zf.extract(path=str(tmp), callback=_Progress())
            if cancel is not None and cancel.is_set():
                raise Cancelled()

        # 顶层条目按序搬入目标目录（同卷 rename，瞬时完成），重名自动改名
        tops: List[str] = []
        for n in names:
            top = _safe_parts(n)[0]
            if top not in tops:
                tops.append(top)
        used = {p.name for p in dest_dir.iterdir()} | {tmp.name}
        result: List[Path] = []
        for t in tops:
            new = _unique_top_name(t, used)
            src = tmp / t
            if not src.exists():
                continue  # 空目录条目可能未落盘，跳过
            os.rename(src, dest_dir / new)
            result.append(dest_dir / new)
        shutil.rmtree(tmp, ignore_errors=True)
        return result
    except Cancelled:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except ArchiveError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        if 'password' in str(e).lower() or type(e).__name__ in ('LZMAError', 'CrcError'):
            raise ArchiveError('密码错误或压缩包已损坏，请检查后重试。') from e
        raise ArchiveError('解压失败：{}'.format(e)) from e
