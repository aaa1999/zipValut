"""核心引擎测试：压缩/分卷/加密/解压/取消/异常路径。"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import zipfile
from pathlib import Path

import pytest

from app.core.archiver import VOLUME_SIZE, Cancelled, compress_files, compress_folder
from app.core.errors import ArchiveError
from app.core.extractor import extract_archive, inspect_archive, resolve_volumes

MB = 1024 * 1024


# ---------------------------------------------------------------- helpers
def make_tree(root: Path, spec: dict, prefix='data') -> Path:
    """按 {相对路径: 内容(bytes)} 建目录树，返回其中的文件夹路径。"""
    folder = root / prefix
    for rel, content in spec.items():
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    return folder


def tree_digest(root: Path) -> dict:
    out = {}
    for cur, dirs, files in os.walk(root):
        dirs.sort()
        for f in sorted(files):
            fp = Path(cur) / f
            out[str(fp.relative_to(root))] = fp.read_bytes()
    return out


@pytest.fixture()
def workdir(tmp_path):
    return tmp_path


# ---------------------------------------------------------------- 压缩基础
def test_small_folder_single_zip(workdir):
    src = make_tree(workdir, {'a.txt': b'hello', 'sub/b.txt': b'world' * 100})
    res = compress_folder(src)
    assert len(res.volumes) == 1
    out = res.volumes[0]
    assert out.parent == src.parent            # 同级目录
    assert out.name == 'data.zip'
    assert out.stat().st_size == res.compressed_bytes


def test_empty_dir_preserved(workdir):
    src = make_tree(workdir, {'a.txt': b'x'})
    (src / 'empty1').mkdir()
    (src / 'deep' / 'empty2').mkdir(parents=True)
    compress_folder(src)
    tops = extract_archive(src.parent / 'data.zip')
    extracted = tops[0]
    assert (extracted / 'empty1').is_dir()
    assert (extracted / 'deep' / 'empty2').is_dir()


def test_unique_output_name(workdir):
    src = make_tree(workdir, {'a.txt': b'hello'})
    compress_folder(src)
    res2 = compress_folder(src)
    assert res2.volumes[0].name == 'data 2.zip'


def test_mtime_preserved(workdir):
    src = make_tree(workdir, {'a.txt': b'hello'})
    os.utime(src / 'a.txt', (1600000000, 1600000000))
    compress_folder(src)
    tops = extract_archive(src.parent / 'data.zip')
    st = (tops[0] / 'a.txt').stat()
    assert abs(st.st_mtime - 1600000000) < 4


# ---------------------------------------------------------------- 加密强度
@pytest.mark.parametrize('bits', [128, 192, 256])
def test_zip_aes_strength_roundtrip(workdir, bits):
    blob = os.urandom(3000)
    src = make_tree(workdir, {'a.bin': blob})
    compress_folder(src, password='p', aes_bits=bits)
    z = workdir / 'data.zip'
    with pytest.raises(ArchiveError, match='密码'):
        extract_archive(z)
    shutil.rmtree(src)
    tops = extract_archive(z, password='p')
    assert (tops[0] / 'a.bin').read_bytes() == blob


def test_invalid_aes_bits(workdir):
    src = make_tree(workdir, {'a.txt': b'x'})
    with pytest.raises(ArchiveError, match='加密强度'):
        compress_folder(src, password='p', aes_bits=512)


def test_7z_ignores_aes_bits(workdir):
    src = make_tree(workdir, {'a.txt': b'x' * 100})
    res = compress_folder(src, fmt='7z', password='p', aes_bits=128)  # 7z 固定 256
    shutil.rmtree(src)
    tops = extract_archive(res.volumes[0], password='p')
    assert (tops[0] / 'a.txt').read_bytes() == b'x' * 100


# ---------------------------------------------------------------- 7z 格式
def test_7z_folder_roundtrip(workdir):
    src = make_tree(workdir, {'a.txt': '你好 7z'.encode('utf-8'), 'sub/b.bin': os.urandom(3000)})
    (src / 'empty').mkdir()
    os.utime(src / 'a.txt', (1600000000, 1600000000))
    res = compress_folder(src, fmt='7z')
    assert res.volumes == [workdir / 'data.7z']
    info = inspect_archive(res.volumes[0])
    assert info['fmt'] == '7z' and info['encrypted'] is False
    tops = extract_archive(res.volumes[0])
    out = tops[0]
    assert (out / 'a.txt').read_text(encoding='utf-8') == '你好 7z'
    assert (out / 'sub' / 'b.bin').stat().st_size == 3000
    assert (out / 'empty').is_dir()
    assert abs((out / 'a.txt').stat().st_mtime - 1600000000) < 4


def test_7z_encrypted_roundtrip(workdir):
    blob = os.urandom(10 * 1024)
    src = make_tree(workdir, {'a.bin': blob})
    compress_folder(src, fmt='7z', password='7z密码')
    z = workdir / 'data.7z'
    with pytest.raises(ArchiveError, match='密码'):
        extract_archive(z)
    with pytest.raises(ArchiveError, match='密码错误|密码'):
        extract_archive(z, password='wrong')
    # 删源再解压，还原原名
    shutil.rmtree(src)
    tops = extract_archive(z, password='7z密码')
    assert (tops[0] / 'a.bin').read_bytes() == blob


def test_7z_split_volumes(workdir):
    blob = os.urandom(45 * MB)
    src = make_tree(workdir, {'b.bin': blob})
    res = compress_folder(src, fmt='7z')
    assert [v.name for v in res.volumes] == ['data.7z.001', 'data.7z.002']
    assert all(v.stat().st_size <= VOLUME_SIZE for v in res.volumes)
    shutil.rmtree(src)
    tops = extract_archive(res.volumes[-1])   # 选任一卷
    assert (tops[0] / 'b.bin').read_bytes() == blob


def test_7z_single_and_multi_files(workdir):
    a = workdir / 'doc.pdf'
    a.write_bytes(b'%PDF-x')
    res = compress_files([a], fmt='7z')
    assert res.volumes == [workdir / 'doc.7z']
    a.unlink()
    tops = extract_archive(res.volumes[0])
    assert tops == [a] and a.read_bytes() == b'%PDF-x'

    b = workdir / 'b.txt'
    a.write_bytes(b'%PDF-x'); b.write_bytes(b'BB')
    res2 = compress_files([a, b], fmt='7z')
    assert res2.volumes == [workdir / '归档.7z']


def test_7z_no_split_mode(workdir):
    src = make_tree(workdir, {'b.bin': os.urandom(45 * MB)})
    res = compress_folder(src, fmt='7z', split_mode='never')
    assert len(res.volumes) == 1 and res.volumes[0].stat().st_size > VOLUME_SIZE


def test_7z_extract_no_overwrite(workdir):
    src = make_tree(workdir, {'a.txt': b'NEW'})
    compress_folder(src, fmt='7z')
    tops = extract_archive(workdir / 'data.7z')
    assert tops[0].name == 'data 2'          # 源文件夹 data 还在，自动改名
    assert (tops[0] / 'a.txt').read_bytes() == b'NEW'
    assert (src / 'a.txt').read_bytes() == b'NEW'


def test_rar_rejected(workdir):
    f = workdir / 'old.rar'
    f.write_bytes(b'Rar!\x1a\x07\x00abcd')
    with pytest.raises(ArchiveError, match='RAR'):
        extract_archive(f)
    g = workdir / 'x.part1.rar'
    g.write_bytes(b'Rar!')
    with pytest.raises(ArchiveError, match='RAR'):
        extract_archive(g)


def test_7z_cancel_cleans_up(workdir):
    src = make_tree(workdir, {'big.bin': os.urandom(45 * MB)})
    cancel = threading.Event()

    def prog(label, done, total):
        if done > 5 * MB:
            cancel.set()

    with pytest.raises((Cancelled, ArchiveError)):
        compress_folder(src, fmt='7z', progress=prog, cancel=cancel)
    assert list(workdir.glob('data.7z*')) == []


# ---------------------------------------------------------------- 分卷开关
def test_no_split_folder_mode(workdir):
    blob = os.urandom(45 * MB)
    src = make_tree(workdir, {'b.bin': blob})
    res = compress_folder(src, split_mode='never')
    assert len(res.volumes) == 1
    assert res.volumes[0].name == 'data.zip'
    assert res.volumes[0].stat().st_size > VOLUME_SIZE   # 不分卷：单个大 zip
    tops = extract_archive(res.volumes[0])
    assert (tops[0] / 'b.bin').read_bytes() == blob


def test_no_split_single_file_mode(workdir):
    blob = os.urandom(45 * MB)
    src = workdir / 'big.bin'
    src.write_bytes(blob)
    res = compress_files([src], split_mode='never')
    assert res.volumes == [workdir / 'big.zip']
    src.unlink()
    tops = extract_archive(res.volumes[0])
    assert tops[0].read_bytes() == blob


def test_invalid_split_mode(workdir):
    src = make_tree(workdir, {'a.txt': b'x'})
    with pytest.raises(ArchiveError, match='分卷模式'):
        compress_folder(src, split_mode='always')


# ---------------------------------------------------------------- 文件压缩
def test_compress_single_file(workdir):
    src = workdir / 'video.mp4'
    payload = os.urandom(1024)
    src.write_bytes(payload)
    os.utime(src, (1600000000, 1600000000))
    res = compress_files([src])
    assert res.volumes == [workdir / 'video.zip']     # 去扩展名，同级输出
    # 源文件还在，解压应自动改名为 video 2.mp4 且不覆盖
    tops = extract_archive(res.volumes[0])
    assert tops == [workdir / 'video 2.mp4']
    assert src.read_bytes() == payload
    assert (workdir / 'video 2.mp4').read_bytes() == payload
    assert abs((workdir / 'video 2.mp4').stat().st_mtime - 1600000000) < 4


def test_compress_single_file_split(workdir):
    blob = os.urandom(45 * MB)
    src = workdir / 'big.bin'
    src.write_bytes(blob)
    res = compress_files([src])
    assert [v.name for v in res.volumes] == ['big.zip.001', 'big.zip.002']
    assert all(v.stat().st_size <= VOLUME_SIZE for v in res.volumes)
    src.unlink()  # 移走源文件，解压应还原出原名
    tops = extract_archive(res.volumes[0])
    assert tops == [src]
    assert src.read_bytes() == blob


def test_compress_single_file_encrypted(workdir):
    src = workdir / 'doc.pdf'
    src.write_bytes(b'%PDF-fake')
    res = compress_files([src], password='secret')
    with pytest.raises(ArchiveError, match='密码'):
        extract_archive(res.volumes[0])
    src.unlink()
    tops = extract_archive(res.volumes[0], password='secret')
    assert tops[0].read_bytes() == b'%PDF-fake'


def test_compress_multiple_files(workdir):
    a, b = workdir / 'a.txt', workdir / 'b.log'
    a.write_bytes(b'AAA')
    b.write_bytes(b'BBB')
    res = compress_files([a, b])
    assert res.volumes == [workdir / '归档.zip']
    a.unlink(); b.unlink()
    tops = extract_archive(res.volumes[0])
    assert sorted(p.name for p in tops) == ['a.txt', 'b.log']
    assert (workdir / 'a.txt').read_bytes() == b'AAA'
    assert (workdir / 'b.log').read_bytes() == b'BBB'
    # 再次压缩同名归档，自动避让
    a.write_bytes(b'AAA'); b.write_bytes(b'BBB')
    res2 = compress_files([a, b])
    assert res2.volumes == [workdir / '归档 2.zip']


def test_compress_files_rejects_dir_and_dup(workdir):
    d = workdir / 'd'
    d.mkdir()
    with pytest.raises(ArchiveError, match='不是有效的文件'):
        compress_files([d])
    (workdir / 'x').mkdir(); (workdir / 'y').mkdir()
    (workdir / 'x' / 'a.txt').write_bytes(b'1')
    (workdir / 'y' / 'a.txt').write_bytes(b'2')
    with pytest.raises(ArchiveError, match='同名'):
        compress_files([workdir / 'x' / 'a.txt', workdir / 'y' / 'a.txt'])


# ---------------------------------------------------------------- 加密
def test_encrypted_roundtrip(workdir):
    blob = os.urandom(5000)
    src = make_tree(workdir, {'a.txt': b'secret', 'sub/b.bin': blob})
    compress_folder(src, password='pw-测试123')
    # 无密码解压应报错，且提示需要密码
    with pytest.raises(ArchiveError, match='密码'):
        extract_archive(src.parent / 'data.zip')
    tops = extract_archive(src.parent / 'data.zip', password='pw-测试123')
    assert (tops[0] / 'a.txt').read_bytes() == b'secret'
    assert (tops[0] / 'sub' / 'b.bin').read_bytes() == blob


def test_wrong_password(workdir):
    src = make_tree(workdir, {'a.txt': b'secret' * 1000})
    compress_folder(src, password='right')
    with pytest.raises(ArchiveError, match='密码错误'):
        extract_archive(src.parent / 'data.zip', password='wrong')


def test_encrypted_flag_in_inspect(workdir):
    src = make_tree(workdir, {'a.txt': b'x' * 100})
    compress_folder(src, password='p')
    info = inspect_archive(src.parent / 'data.zip')
    assert info['encrypted'] is True
    assert info['file_count'] == 1


# ---------------------------------------------------------------- 分卷
def test_split_over_40mb(workdir):
    blob1 = os.urandom(21 * MB)
    blob2 = os.urandom(21 * MB)
    src = make_tree(workdir, {'blob1.bin': blob1, 'blob2.bin': blob2})
    res = compress_folder(src)
    assert len(res.volumes) >= 2
    names = [v.name for v in res.volumes]
    assert names[0] == 'data.zip.001'
    assert names[1] == 'data.zip.002'
    assert all(v.stat().st_size <= VOLUME_SIZE for v in res.volumes)
    # 各卷按序拼接应为合法 zip，且能被标准库读取（第三方兼容）
    concat = workdir / 'concat.zip'
    with open(concat, 'wb') as out:
        for v in res.volumes:
            out.write(v.read_bytes())
    with zipfile.ZipFile(concat) as zf:
        assert len(zf.namelist()) == 3  # 根目录条目 + 2 个文件
        assert zf.read('data/blob1.bin') == blob1
    # 从第一卷解压
    tops = extract_archive(res.volumes[0])
    assert tree_digest(tops[0]) == tree_digest(src)
    # 从最后一卷也能解压（自动定位第一卷）
    tops2 = extract_archive(res.volumes[-1])
    assert (tops2[0] / 'blob2.bin').read_bytes() == blob2


def test_compressible_over_40mb_collapses_to_single(workdir):
    src = make_tree(workdir, {'zeros.bin': b'\x00' * (45 * MB)})
    res = compress_folder(src)
    assert len(res.volumes) == 1
    assert res.volumes[0].name == 'data.zip'
    assert res.volumes[0].stat().st_size < VOLUME_SIZE
    tops = extract_archive(res.volumes[0])
    assert (tops[0] / 'zeros.bin').stat().st_size == 45 * MB


def test_boundary_40mb_not_split(workdir):
    src = make_tree(workdir, {'b.bin': os.urandom(40 * MB)})  # 恰好 40MB，不超过
    res = compress_folder(src)
    assert len(res.volumes) == 1
    assert res.volumes[0].name == 'data.zip'


def test_split_naming_avoids_conflict(workdir):
    src = make_tree(workdir, {'b.bin': os.urandom(45 * MB)})
    res1 = compress_folder(src)
    assert res1.volumes[0].name == 'data.zip.001'
    res2 = compress_folder(src)
    assert res2.volumes[0].name == 'data 2.zip.001'


def test_split_with_encryption(workdir):
    blob = os.urandom(45 * MB)
    src = make_tree(workdir, {'b.bin': blob})
    res = compress_folder(src, password='topsecret')
    assert len(res.volumes) >= 2
    with pytest.raises(ArchiveError, match='密码'):
        extract_archive(res.volumes[0])
    tops = extract_archive(res.volumes[0], password='topsecret')
    assert (tops[0] / 'b.bin').read_bytes() == blob


# ---------------------------------------------------------------- 解压行为
def test_extract_does_not_overwrite(workdir):
    src = make_tree(workdir, {'a.txt': b'NEW'})
    compress_folder(src)
    zip_path = src.parent / 'data.zip'
    # 压缩后源文件夹仍留在同级（真实场景），再补一个不在压缩包里的文件
    (src / 'old.txt').write_bytes(b'OLD')
    tops = extract_archive(zip_path)
    assert tops[0].name == 'data 2'          # 自动改名，不覆盖已有 data
    assert (src / 'old.txt').read_bytes() == b'OLD'
    assert (src / 'a.txt').read_bytes() == b'NEW'
    assert (tops[0] / 'a.txt').read_bytes() == b'NEW'


def test_extract_foreign_zip_without_root(workdir):
    z = workdir / 'plain.zip'
    with zipfile.ZipFile(z, 'w') as zf:
        zf.writestr('loose1.txt', b'1')
        zf.writestr('inner/loose2.txt', b'2')
    tops = extract_archive(z)
    assert sorted(p.name for p in tops) == ['inner', 'loose1.txt']
    assert (workdir / 'loose1.txt').read_bytes() == b'1'


def test_reject_path_traversal(workdir):
    z = workdir / 'evil.zip'
    with zipfile.ZipFile(z, 'w') as zf:
        zf.writestr('../evil.txt', b'x')
    with pytest.raises(ArchiveError, match='非法路径'):
        extract_archive(z)


def test_foreign_z01_rejected(workdir):
    f = workdir / 'arch.z01'
    f.write_bytes(b'PK')
    with pytest.raises(ArchiveError, match='.z01'):
        extract_archive(f)


def test_resolve_volumes_gap_detected(workdir):
    for n in ('a.zip.001', 'a.zip.003'):
        (workdir / n).write_bytes(b'x')
    with pytest.raises(ArchiveError, match='不连续'):
        resolve_volumes(workdir / 'a.zip.003')


# ---------------------------------------------------------------- 取消与清理
def test_cancel_compress_cleans_up(workdir):
    src = make_tree(workdir, {'big.bin': os.urandom(45 * MB)})
    cancel = threading.Event()

    def prog(label, done, total):
        if done > 5 * MB:
            cancel.set()

    with pytest.raises(Cancelled):
        compress_folder(src, progress=prog, cancel=cancel)
    assert list(src.parent.glob('data.zip*')) == []


def test_cancel_extract_cleans_up(workdir):
    src = make_tree(workdir, {'a.txt': b'hello', 'sub/b.txt': b'world'})
    compress_folder(src)
    zip_path = src.parent / 'data.zip'
    shutil.rmtree(src)
    cancel = threading.Event()
    cancel.set()  # 立即取消
    with pytest.raises(Cancelled):
        extract_archive(zip_path, cancel=cancel)
    assert not (src.parent / 'data').exists()


# ---------------------------------------------------------------- 第三方兼容（可选）
def test_unzip_cli_compatible(workdir):
    unzip = shutil.which('unzip')
    if not unzip:
        pytest.skip('系统无 unzip 命令')
    src = make_tree(workdir, {'a.txt': b'hello zip', 'sub/b.txt': b'world'})
    res = compress_folder(src)
    proc = subprocess.run([unzip, '-t', str(res.volumes[0])],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
