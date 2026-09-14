"""文件系统辅助：目录扫描、目标路径唯一化命名。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List, Tuple

from .errors import ArchiveError


def unique_sibling(path: Path) -> Path:
    """若 path 已存在，返回同目录下不冲突的 "name 2.ext" 风格路径。

    保留完整后缀序列（如 .zip.001）。
    """
    if not path.exists():
        return path
    name = path.name
    base, dot, _ = name.partition('.')
    ext = name[len(base):] if dot else ''
    for i in range(2, 10000):
        cand = path.with_name('{} {}{}'.format(base, i, ext))
        if not cand.exists():
            return cand
    raise ArchiveError('目标目录下同名文件过多，无法生成不重复的文件名')


def scan_folder(folder: Path) -> Tuple[List[Tuple[Path, str]], List[Tuple[Path, str]], int]:
    """遍历文件夹，返回 (文件列表, 目录列表, 总字节数)。

    文件/目录列表元素为 (真实路径, 归档内相对名)；归档内相对名以文件夹
    自身名字为根，保证解压后还原出同名文件夹。

    - 目录按名称排序，保证归档条目顺序稳定；
    - 不跟随符号链接目录；符号链接指向普通文件时按目标文件内容收录，
      悬空/指向目录的符号链接跳过。
    """
    folder = Path(folder)
    root = folder.name
    files: List[Tuple[Path, str]] = []
    dirs: List[Tuple[Path, str]] = []
    total = 0
    for cur, dnames, fnames in os.walk(folder, followlinks=False):
        dnames.sort()
        fnames.sort()
        rel = os.path.relpath(cur, folder)
        arc_dir = root if rel == '.' else root + '/' + rel.replace(os.sep, '/')
        dirs.append((Path(cur), arc_dir))
        for fn in fnames:
            fp = Path(cur) / fn
            try:
                st = os.stat(fp)
            except OSError:
                if fp.is_symlink():
                    continue  # 悬空符号链接，跳过
                raise ArchiveError('无法读取文件：{}'.format(fp))
            if not os.path.isfile(fp):
                continue  # 套接字、FIFO 等特殊文件
            files.append((fp, arc_dir + '/' + fn))
            total += st.st_size
    return files, dirs, total


def human_size(num: float) -> str:
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if num < 1024 or unit == 'TB':
            return ('{:.0f} {}'.format(num, unit) if unit == 'B'
                    else '{:.1f} {}'.format(num, unit))
        num /= 1024.0
    return '{} B'.format(num)
