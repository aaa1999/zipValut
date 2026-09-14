"""压缩引擎：zip 格式 + 可选 AES-256 加密 + 超过 40MB 自动分卷。

分卷格式说明：
- 文件夹总大小 <= 40MB 时输出单个 ``name.zip``；
- 超过 40MB 时输出 ``name.zip.001``、``name.zip.002``… 每卷不超过 40MB。
  各卷按字节顺序拼接即为一个完整的标准 zip（cat name.zip.* > full.zip），
  因此 7-Zip / WinRAR 等第三方工具可直接打开；
- 若分卷模式下压缩后总体积未超过 40MB，则仍收敛为单个 ``name.zip``。
"""
from __future__ import annotations

import io
import os
import threading  # noqa: F401  (类型引用)
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

import pyzipper

from .errors import ArchiveError, Cancelled, ProgressFn
from .fsutil import human_size, scan_folder, unique_sibling

# 分卷阈值与单卷大小：40MB
VOLUME_SIZE = 40 * 1024 * 1024

CHUNK = 256 * 1024

_DOS_MIN_YEAR = 1980
_DOS_MAX_YEAR = 2107


@dataclass
class CompressionResult:
    volumes: List[Path]        # 生成的所有卷（单个 zip 时仅 1 个元素）
    original_bytes: int
    compressed_bytes: int
    elapsed: float


def _dos_datetime(ts: float):
    """把 unix 时间戳转为 zip 需要的 (年,月,日,时,分,秒)，并夹到合法范围。"""
    t = time.localtime(ts)
    year = min(max(t.tm_year, _DOS_MIN_YEAR), _DOS_MAX_YEAR)
    return (year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)


class VolumeWriter(io.BufferedIOBase):
    """把连续字节流切分为多个卷文件的随机可写文件对象。

    - limit 为 None 时写入单个文件，永不切分；
    - 否则每累计 limit 字节滚动到下一卷，卷内偏移与全局偏移互相映射；
    - 支持 seek/回写（zipfile 写入条目后会回写本地文件头的 CRC 与长度，
      回写位置可能位于之前的卷），因此以 'r+b' 重开旧卷并原地覆盖；
    - 继承 io.BufferedIOBase 以通过 py7zr 对文件参数的类型检查。
    """

    def __init__(self, single_path: Path,
                 split_path_fn: Optional[Callable[[int], Path]],
                 limit: Optional[int]):
        super().__init__()
        self._single = Path(single_path)
        self._split_fn = split_path_fn
        self._limit = limit
        self._pos = 0
        self._size = 0  # 已写入的最大全局偏移
        self._fh = None
        self._fh_idx = -1
        self._max_idx = -1

    # -- 内部 -----------------------------------------------------------
    def _vol_index(self, pos: int) -> int:
        return 0 if self._limit is None else pos // self._limit

    def _vol_path(self, idx: int) -> Path:
        if idx == 0:
            return self._single
        if self._split_fn is None:
            raise ArchiveError('内部错误：未配置分卷却发生了切分')
        return self._split_fn(idx)

    def _switch(self, idx: int) -> None:
        if self._fh_idx == idx:
            return
        self._flush_handle()
        path = self._vol_path(idx)
        if idx > self._max_idx:
            # 独占创建：若目标名意外被占用则报错，绝不覆盖已有文件
            try:
                self._fh = open(path, 'x+b')
            except FileExistsError as e:
                raise ArchiveError('目标文件已存在：{}'.format(path)) from e
            self._max_idx = idx
        else:
            self._fh = open(path, 'r+b')
        self._fh_idx = idx

    def _flush_handle(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None
            self._fh_idx = -1

    # -- 文件对象协议 ---------------------------------------------------
    def write(self, data) -> int:
        view = memoryview(data)
        while len(view):
            idx = self._vol_index(self._pos)
            self._switch(idx)
            off = self._pos if self._limit is None else self._pos - idx * self._limit
            room = len(view) if self._limit is None else self._limit - off
            self._fh.seek(off)
            n = self._fh.write(view[:room])
            if n <= 0:
                raise OSError('卷写入失败：{}'.format(self._vol_path(idx)))
            view = view[n:]
            self._pos += n
            self._size = max(self._size, self._pos)
        return len(data)

    def tell(self) -> int:
        return self._pos

    def seek(self, off: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            new = off
        elif whence == os.SEEK_CUR:
            new = self._pos + off
        elif whence == os.SEEK_END:
            new = self._size + off
        else:
            raise ValueError('bad whence: {!r}'.format(whence))
        if new < 0:
            raise ValueError('negative seek')
        self._pos = new
        return self._pos

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def close(self) -> None:
        self._flush_handle()

    # -- 查询 -----------------------------------------------------------
    @property
    def volumes(self) -> List[Path]:
        return [self._vol_path(i) for i in range(self._max_idx + 1)]


def _cleanup_files(paths: List[Path]) -> None:
    for p in paths:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _run_compress(dest_dir: Path, base_name: str,
                  files: list, dirs: list, total: int,
                  password: Optional[str], volume_size: Optional[int],
                  split_mode: str, fmt: str, aes_bits: int,
                  progress: Optional[ProgressFn],
                  cancel: Optional['threading.Event']) -> CompressionResult:
    """压缩内核：把给定的 (路径, 归档名) 条目写入 dest_dir 下的（分卷）压缩包。

    - fmt：'zip'（默认）或 '7z'；
    - aes_bits：加密密钥强度 128/192/256（zip 生效；7z 规范固定 AES-256）；
    - split_mode='auto'：total > volume_size 时分卷；
    - split_mode='never'：始终输出单个文件（volume_size 被忽略）。
    """
    if password is not None and len(password) == 0:
        raise ArchiveError('密码不能为空')
    if aes_bits not in (128, 192, 256):
        raise ArchiveError('无效的加密强度：{}（可选 AES-128 / 192 / 256）'.format(aes_bits))
    if split_mode not in ('auto', 'never'):
        raise ArchiveError('无效的分卷模式：{}'.format(split_mode))
    if fmt not in ('zip', '7z'):
        raise ArchiveError('不支持的压缩格式：{}（可选 zip / 7z；RAR 为专有格式无法支持）'.format(fmt))
    ext = '.zip' if fmt == 'zip' else '.7z'

    split = split_mode == 'auto' and volume_size is not None and total > volume_size

    if split:
        first = unique_sibling(dest_dir / (base_name + ext + '.001'))
        stem = first.name[:-len('.001')]
        split_path_fn = (lambda i: dest_dir / ('{}.{:03d}'.format(stem, i + 1)))
        writer = VolumeWriter(first, split_path_fn, volume_size)
    else:
        single = unique_sibling(dest_dir / (base_name + ext))
        writer = VolumeWriter(single, None, None)

    started = time.time()
    try:
        if fmt == 'zip':
            _write_zip_entries(writer, files, dirs, password, aes_bits, progress, cancel)
        else:
            # 7z 规范仅定义 AES-256，aes_bits 不适用
            _write_7z_entries(writer, files, dirs, password, progress, cancel)

        writer.close()
        vols = writer.volumes

        # 分卷模式下若压缩后总体积没超过单卷上限，收敛为单个文件
        if split and len(vols) == 1:
            single = unique_sibling(dest_dir / (base_name + ext))
            vols[0].rename(single)
            vols = [single]

        compressed = sum(v.stat().st_size for v in vols)
        return CompressionResult(vols, total, compressed, time.time() - started)
    except Cancelled:
        writer.close()
        _cleanup_files(writer.volumes)
        raise
    except ArchiveError:
        writer.close()
        _cleanup_files(writer.volumes)
        raise
    except Exception as e:
        writer.close()
        _cleanup_files(writer.volumes)
        raise ArchiveError('压缩失败：{}'.format(e)) from e


def _write_zip_entries(writer, files, dirs, password, aes_bits, progress, cancel) -> None:
    done = 0
    total = _total_size(files)
    kwargs = dict(compression=pyzipper.ZIP_DEFLATED, allowZip64=True)
    if password:
        kwargs['encryption'] = pyzipper.WZ_AES
        kwargs['encryption_kwargs'] = {'nbits': aes_bits}
    with pyzipper.AESZipFile(writer, mode='w', **kwargs) as zf:
        if password:
            zf.setpassword(password.encode('utf-8'))

        # 目录条目：保留空目录与层级结构（不加密，纯结构信息）
        for _, d_arc in dirs:
            zi = zf.zipinfo_cls(d_arc + '/')
            zi.external_attr = (0o755 << 16) | 0x10
            zi.compress_type = pyzipper.ZIP_STORED
            _write_dir_entry(zf, zi)

        for fp, arc in files:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            st = fp.stat()
            zi = zf.zipinfo_cls(arc)
            zi.date_time = _dos_datetime(st.st_mtime)
            zi.external_attr = 0o644 << 16
            zi.compress_type = pyzipper.ZIP_DEFLATED
            zi.file_size = st.st_size
            with open(fp, 'rb') as fsrc, zf.open(zi, mode='w', force_zip64=True) as fdst:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = fsrc.read(CHUNK)
                    if not chunk:
                        break
                    fdst.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(fp.name, done, total)
        writer.flush()


def _total_size(files) -> int:
    return sum(p.stat().st_size for p, _ in files)


class _CountingReader(io.BufferedIOBase):
    """包着真实文件句柄的读取器：py7zr 每读一块就上报进度/检查取消。

    继承 io.BufferedIOBase 以满足 py7zr writef() 对参数类型的检查。
    """

    def __init__(self, fh, on_chunk):
        self._fh = fh
        self._on_chunk = on_chunk

    def read(self, size=-1):
        data = self._fh.read(size)
        if data:
            self._on_chunk(len(data))
        return data

    def seek(self, *args, **kwargs):
        return self._fh.seek(*args, **kwargs)

    def tell(self):
        return self._fh.tell()

    def readable(self):
        return True


def _write_7z_entries(writer, files, dirs, password, progress, cancel) -> None:
    import py7zr
    total = _total_size(files)
    done = 0

    def _advance(n, label):
        nonlocal done
        done += n
        if progress is not None:
            progress(label, done, total)

    with py7zr.SevenZipFile(writer, 'w', password=password or None) as zf:
        # 目录条目（真实路径，保留目录属性与空目录）
        for dp, d_arc in dirs:
            zf.write(str(dp), arcname=d_arc)

        for fp, arc in files:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            st = fp.stat()

            def _on_chunk(n, _label=fp.name):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                _advance(n, _label)

            with open(fp, 'rb') as fh:
                zf.writef(_CountingReader(fh, _on_chunk), arc)
                _patch_7z_mtime(zf, st.st_mtime)
        writer.flush()


def _patch_7z_mtime(zf, mtime: float) -> None:
    """writef 生成的时间戳是当前时间，此处改回源文件的真实修改时间（尽力而为）。

    注意 py7zr 的 ArchiveTimestamp.from_datetime 名不副实，参数是 unix 时间戳数值。
    """
    try:
        from py7zr.py7zr import ArchiveTimestamp

        # ArchiveFileList 不支持负索引，取其内部原始列表的最后一条
        try:
            info = zf.files.files_list[-1]
        except AttributeError:
            info = zf.header.files_info.files[-1]
        ts = ArchiveTimestamp.from_datetime(mtime)
        info['lastwritetime'] = ts
        info['creationtime'] = ts
        info['lastaccesstime'] = ts
    except Exception:
        pass


def compress_folder(src, password: Optional[str] = None,
                    volume_size: int = VOLUME_SIZE,
                    split_mode: str = 'auto',
                    fmt: str = 'zip',
                    aes_bits: int = 256,
                    progress: Optional[ProgressFn] = None,
                    cancel: Optional['threading.Event'] = None) -> CompressionResult:
    """把文件夹 src 压缩到它的同级目录下（归档内以文件夹名为根）。

    - password 非空时使用 AES-256 加密（zip 用 WinZip AES，7z 用 7z AES）；
    - split_mode：'auto'（默认，超过 volume_size 分卷）/ 'never'（不分卷）；
    - fmt：'zip'（默认）或 '7z'；
    - progress(条目名, 已处理字节, 总字节) 用于进度展示；
    - cancel 置位后尽快停止并清理已生成的卷，抛出 Cancelled。
    """
    src = Path(src).expanduser()
    if not src.is_dir():
        raise ArchiveError('不是有效的文件夹：{}'.format(src))
    files, dirs, total = scan_folder(src)
    return _run_compress(src.parent, src.name, files, dirs, total,
                         password, volume_size, split_mode, fmt, aes_bits,
                         progress, cancel)


def compress_files(paths, password: Optional[str] = None,
                   volume_size: int = VOLUME_SIZE,
                   split_mode: str = 'auto',
                   fmt: str = 'zip',
                   aes_bits: int = 256,
                   progress: Optional[ProgressFn] = None,
                   cancel: Optional['threading.Event'] = None) -> CompressionResult:
    """把一个或多个文件压缩到它们的同级目录下（归档内为文件本身，无根目录）。

    - 单个文件 a.mp4 -> a.zip / a.7z；多个文件 -> 归档.zip / 归档.7z；
    - 分卷/加密/进度/取消行为与 compress_folder 一致。
    """
    items = [Path(p).expanduser() for p in paths]
    if not items:
        raise ArchiveError('未选择任何文件')
    for p in items:
        if not p.is_file():
            raise ArchiveError('不是有效的文件：{}'.format(p))
    total = sum(p.stat().st_size for p in items)
    if len(items) == 1:
        f = items[0]
        return _run_compress(f.parent, f.stem, [(f, f.name)], [], total,
                             password, volume_size, split_mode, fmt, aes_bits,
                             progress, cancel)
    names = [p.name for p in items]
    if len(set(names)) != len(names):
        raise ArchiveError('所选文件中存在同名文件，无法一并压缩')
    parents = {p.parent for p in items}
    if len(parents) == 1:
        dest_dir = parents.pop()
    else:
        try:
            dest_dir = Path(os.path.commonpath([str(p.parent) for p in items]))
        except ValueError:
            dest_dir = items[0].parent
    return _run_compress(dest_dir, '归档', [(p, p.name) for p in items], [], total,
                         password, volume_size, split_mode, fmt, aes_bits,
                         progress, cancel)


def _write_dir_entry(zf: 'pyzipper.AESZipFile', zi) -> None:
    """以不加密方式写入目录条目（临时关闭加密，避免对空目录做无意义加密，
    同时保证未输入密码的第三方工具也能看到目录结构）。"""
    saved_enc = getattr(zf, 'encryption', None)
    saved_pwd = getattr(zf, 'pwd', None)
    try:
        zf.encryption = None
        zf.pwd = None
        zf.writestr(zi, b'')
    finally:
        zf.encryption = saved_enc
        zf.pwd = saved_pwd
