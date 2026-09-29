//! 分卷读写：把连续字节流切分为多个卷文件 / 把多卷按字节顺序拼接为一个读取器。
//!
//! 各卷按字节顺序拼接即为一个完整的标准 zip/7z（cat name.zip.* > full.zip），
//! 因此 7-Zip / WinRAR 等第三方工具可直接打开。

use std::fs::OpenOptions;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

use crate::error::{EngineError, Result};

pub const SEVENZ_MAGIC: [u8; 6] = [0x37, 0x7a, 0xbc, 0xaf, 0x27, 0x1c];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Format {
    Zip,
    SevenZ,
}

/// 把用户选择的文件解析为有序的分卷列表（单卷时长度为 1）。
pub fn resolve_volumes(path: &Path) -> Result<Vec<PathBuf>> {
    if !path.is_file() {
        return Err(EngineError::user("input", format!("文件不存在：{}", path.display())));
    }
    let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let lower = name.to_lowercase();
    if lower.ends_with(".rar") || {
        // .partN.rar
        if let Some(stripped) = lower.strip_suffix(".rar") {
            stripped.rsplit_once(".part").map(|(_, n)| !n.is_empty()).unwrap_or(false)
        } else {
            false
        }
    } {
        return Err(EngineError::user(
            "format",
            "RAR 是 WinRAR 公司的专有格式，其他软件无法合法创建或解压 RAR。请使用 WinRAR 处理，或把它转存为 zip / 7z。",
        ));
    }
    // 其他工具生成的 .z01 标准分卷（1~2 位数字）
    if lower.len() > 3 {
        let tail = &lower[lower.len() - 3..];
        if tail.starts_with(".z") && tail[2..].chars().all(|c| c.is_ascii_digit()) && tail.len() == 3 {
            return Err(EngineError::user(
                "format",
                "暂不支持其他工具生成的 .z01 标准分卷。请先用 7-Zip 等工具将其合并为单个 zip，或选择本工具生成的 .zip.001 分卷。",
            ));
        }
    }

    // name.zip.001 / name.7z.012（3 位以上数字）
    let Some((stem, _idx)) = split_volume_name(&lower) else {
        return Ok(vec![path.to_path_buf()]);
    };
    let parent = path.parent().unwrap_or(Path::new("."));
    let mut found: Vec<(u64, PathBuf)> = Vec::new();
    for entry in std::fs::read_dir(parent)? {
        let entry = entry?;
        let ename = entry.file_name().to_string_lossy().to_lowercase();
        if let Some((estem, eidx)) = split_volume_name(&ename) {
            if estem == stem {
                found.push((eidx, entry.path()));
            }
        }
    }
    found.sort();
    if found.is_empty() {
        return Err(EngineError::user("input", format!("找不到第一卷：{stem}.001")));
    }
    let contiguous = found.iter().enumerate().all(|(i, (idx, _))| *idx == i as u64 + 1);
    if !contiguous {
        return Err(EngineError::user("input", "分卷不连续（缺少某个 .00N 卷），无法解压。"));
    }
    Ok(found.into_iter().map(|(_, p)| p).collect())
}

/// 匹配 `<base>.zip.NNN` / `<base>.7z.NNN`，返回 (stem 含扩展名如 "a.zip", 卷号)。
fn split_volume_name(lower: &str) -> Option<(String, u64)> {
    let (stem_with_ext, digits) = lower.rsplit_once('.')?;
    if digits.len() < 3 || !digits.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let idx: u64 = digits.parse().ok()?;
    let ext = stem_with_ext.rsplit_once('.')?.1;
    if ext != "zip" && ext != "7z" {
        return None;
    }
    Some((stem_with_ext.to_string(), idx))
}

/// 按文件头魔数识别格式。
pub fn detect_format<R: Read + Seek>(reader: &mut R) -> Result<Format> {
    let pos = reader.stream_position()?;
    let mut head = [0u8; 6];
    let n = reader.read(&mut head)?;
    reader.seek(SeekFrom::Start(pos))?;
    if n >= 2 && head[0] == b'P' && head[1] == b'K' {
        return Ok(Format::Zip);
    }
    if n == 6 && head == SEVENZ_MAGIC {
        return Ok(Format::SevenZ);
    }
    if n >= 4 && &head[..4] == b"Rar!" {
        return Err(EngineError::user(
            "format",
            "RAR 是 WinRAR 公司的专有格式，本工具无法解压。请使用 WinRAR，或转换成 zip / 7z。",
        ));
    }
    Err(EngineError::user("format", "无法识别的压缩包格式（本工具支持 zip / 7z 及其分卷）。"))
}

/// 把连续字节流切分为多个卷文件的随机可写 sink。
///
/// - limit 为 None 时写入单个文件，永不切分；
/// - 否则每累计 limit 字节滚动到下一卷；
/// - 支持 seek/回写（zip/7z 收尾时会回写头部 CRC 与长度，回写位置可能位于之前的卷），
///   因此以读写模式重开旧卷并原地覆盖。
pub struct VolumeWriter {
    single: PathBuf,
    split_path_fn: Option<Box<dyn Fn(usize) -> PathBuf>>,
    limit: Option<u64>,
    pos: u64,
    size: u64,
    fh: Option<std::fs::File>,
    fh_idx: Option<usize>,
    max_idx: isize, // -1 = 尚未创建任何卷
}

impl VolumeWriter {
    /// 单文件模式（limit = None）或分卷模式。
    pub fn new(
        single: PathBuf,
        split_path_fn: Option<Box<dyn Fn(usize) -> PathBuf>>,
        limit: Option<u64>,
    ) -> Self {
        VolumeWriter { single, split_path_fn, limit, pos: 0, size: 0, fh: None, fh_idx: None, max_idx: -1 }
    }

    fn vol_index(&self, pos: u64) -> usize {
        match self.limit {
            None => 0,
            Some(limit) => (pos / limit) as usize,
        }
    }

    fn vol_path(&self, idx: usize) -> Result<PathBuf> {
        if idx == 0 {
            return Ok(self.single.clone());
        }
        match &self.split_path_fn {
            Some(f) => Ok(f(idx)),
            None => Err(EngineError::user("internal", "内部错误：未配置分卷却发生了切分")),
        }
    }

    fn switch(&mut self, idx: usize) -> Result<()> {
        if self.fh_idx == Some(idx) {
            return Ok(());
        }
        self.flush_handle()?;
        let path = self.vol_path(idx)?;
        if idx as isize > self.max_idx {
            // 独占创建：若目标名意外被占用则报错，绝不覆盖已有文件
            let fh = OpenOptions::new()
                .read(true).write(true).create_new(true)
                .open(&path)
                .map_err(|_| EngineError::user("io", format!("目标文件已存在：{}", path.display())))?;
            self.fh = Some(fh);
            self.max_idx = idx as isize;
        } else {
            self.fh = Some(
                OpenOptions::new().read(true).write(true).open(&path)?,
            );
        }
        self.fh_idx = Some(idx);
        Ok(())
    }

    fn flush_handle(&mut self) -> io::Result<()> {
        if let Some(fh) = self.fh.take() {
            fh.sync_all()?;
        }
        self.fh_idx = None;
        Ok(())
    }

    pub fn volumes(&self) -> Result<Vec<PathBuf>> {
        match self.limit {
            None => Ok(vec![self.single.clone()]),
            Some(_) => {
                let top = if self.size == 0 { 0 } else { self.vol_index(self.size - 1) };
                let mut v = Vec::new();
                for i in 0..=top {
                    v.push(self.vol_path(i)?);
                }
                Ok(v)
            }
        }
    }

    pub fn close(&mut self) -> Result<()> {
        self.flush_handle()?;
        Ok(())
    }
}

impl Write for VolumeWriter {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let mut view = buf;
        while !view.is_empty() {
            let idx = self.vol_index(self.pos);
            self.switch(idx).map_err(io::Error::other)?;
            let off = match self.limit {
                None => self.pos,
                Some(limit) => self.pos - idx as u64 * limit,
            };
            let room = match self.limit {
                None => view.len() as u64,
                Some(limit) => limit - off,
            };
            let fh = self.fh.as_mut().expect("switch 保证句柄存在");
            fh.seek(SeekFrom::Start(off))?;
            let n = fh.write(&view[..room.min(view.len() as u64) as usize])?;
            if n == 0 {
                return Err(io::Error::other("卷写入失败"));
            }
            view = &view[n..];
            self.pos += n as u64;
            self.size = self.size.max(self.pos);
        }
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        self.flush_handle()
    }
}

impl Seek for VolumeWriter {
    fn seek(&mut self, off: SeekFrom) -> io::Result<u64> {
        let new = match off {
            SeekFrom::Start(o) => o as i64,
            SeekFrom::Current(d) => self.pos as i64 + d,
            SeekFrom::End(d) => self.size as i64 + d,
        };
        if new < 0 {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "negative seek"));
        }
        self.pos = new as u64;
        Ok(self.pos)
    }
}

/// 把多个卷文件按字节顺序拼接到一个只读读取器。
pub struct VolumeSetReader {
    paths: Vec<PathBuf>,
    sizes: Vec<u64>,
    offsets: Vec<u64>,
    total: u64,
    pos: u64,
    fh: Option<std::fs::File>,
    fh_idx: Option<usize>,
}

impl VolumeSetReader {
    pub fn new(paths: &[PathBuf]) -> Result<Self> {
        let mut sizes = Vec::with_capacity(paths.len());
        let mut offsets = Vec::with_capacity(paths.len());
        let mut acc = 0u64;
        for p in paths {
            let s = std::fs::metadata(p)?.len();
            sizes.push(s);
            offsets.push(acc);
            acc += s;
        }
        Ok(VolumeSetReader {
            paths: paths.to_vec(),
            sizes,
            offsets,
            total: acc,
            pos: 0,
            fh: None,
            fh_idx: None,
        })
    }

    pub fn total(&self) -> u64 {
        self.total
    }

    fn locate(&self, pos: u64) -> usize {
        match self.offsets.binary_search(&pos) {
            Ok(i) => i,
            Err(i) => i.saturating_sub(1),
        }
    }

    fn switch(&mut self, idx: usize) -> io::Result<()> {
        if self.fh_idx == Some(idx) {
            return Ok(());
        }
        self.fh = Some(std::fs::File::open(&self.paths[idx])?);
        self.fh_idx = Some(idx);
        Ok(())
    }
}

impl Read for VolumeSetReader {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.pos >= self.total {
            return Ok(0);
        }
        let idx = self.locate(self.pos);
        let off = self.pos - self.offsets[idx];
        let avail = (self.sizes[idx] - off).min((self.total - self.pos).min(buf.len() as u64)) as usize;
        self.switch(idx)?;
        let fh = self.fh.as_mut().unwrap();
        fh.seek(SeekFrom::Start(off))?;
        let n = fh.read(&mut buf[..avail])?;
        self.pos += n as u64;
        Ok(n)
    }
}

impl Seek for VolumeSetReader {
    fn seek(&mut self, off: SeekFrom) -> io::Result<u64> {
        let new = match off {
            SeekFrom::Start(o) => o as i64,
            SeekFrom::Current(d) => self.pos as i64 + d,
            SeekFrom::End(d) => self.total as i64 + d,
        };
        if new < 0 {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "negative seek"));
        }
        self.pos = new as u64;
        Ok(self.pos)
    }
}
