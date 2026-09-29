//! 压缩引擎：zip（可选 WinZip AES-128/192/256）+ 7z（规范固定 AES-256）+ 自动分卷。

use std::fs::File;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use sevenz_rust::nt_time::FileTime;
use sevenz_rust::{
    AesEncoderOptions, MethodOptions, Password, SevenZArchiveEntry, SevenZMethod,
    SevenZMethodConfiguration, SevenZWriter,
};
use zip::write::SimpleFileOptions;
use zip::{AesMode, CompressionMethod, DateTime, ZipWriter};

use crate::dostime::{unix_to_nt, unix_to_parts};
use crate::error::{EngineError, Result};
use crate::fsutil::{scan_folder, unique_sibling, Scan};
use crate::ops::Progress;
use crate::volume::{Format, VolumeWriter};

pub const VOLUME_SIZE: u64 = 40 * 1024 * 1024;
const CHUNK: usize = 256 * 1024;

/// 取消哨兵：7z 计数读取器只能通过 io::Error 上抛取消。
const CANCEL_IO: &str = "__zipvault_cancelled__";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SplitMode {
    Auto,
    Never,
}

#[derive(Debug, serde::Serialize)]
pub struct CompressionResult {
    pub volumes: Vec<String>,
    pub original_bytes: u64,
    pub compressed_bytes: u64,
    pub elapsed: f64,
}

/// 压缩入口（文件夹或文件列表），输出到同级目录。
/// 规则与 Python 版一致：单文件 a.mp4 -> a.zip；多文件 -> 归档.zip；文件夹 -> 文件夹名.zip。
#[allow(clippy::too_many_arguments)]
pub fn compress(
    targets: &[PathBuf],
    password: Option<&str>,
    volume_size: u64,
    split_mode: SplitMode,
    fmt: Format,
    aes_bits: u16,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<CompressionResult> {
    if let Some(p) = password {
        if p.is_empty() {
            return Err(EngineError::user("input", "密码不能为空"));
        }
    }
    if !matches!(aes_bits, 128 | 192 | 256) {
        return Err(EngineError::user("input", "无效的加密强度（可选 AES-128 / 192 / 256）"));
    }

    let scan: Scan;
    let dest_dir: PathBuf;
    let base_name: String;
    if targets.len() == 1 && targets[0].is_dir() {
        let src = &targets[0];
        scan = scan_folder(src)?;
        dest_dir = src.parent().map(|p| p.to_path_buf()).unwrap_or_else(|| PathBuf::from("."));
        base_name = src.file_name().unwrap_or_default().to_string_lossy().into_owned();
    } else {
        if targets.is_empty() {
            return Err(EngineError::user("input", "未选择任何文件"));
        }
        let mut files = Vec::new();
        let mut total = 0u64;
        for p in targets {
            if !p.is_file() {
                return Err(EngineError::user("input", format!("不是有效的文件：{}", p.display())));
            }
            total += std::fs::metadata(p)?.len();
            files.push((p.clone(), p.file_name().unwrap_or_default().to_string_lossy().into_owned()));
        }
        let names: Vec<_> = files.iter().map(|(_, n)| n.clone()).collect();
        let uniq: std::collections::HashSet<&String> = names.iter().collect();
        if uniq.len() != names.len() {
            return Err(EngineError::user("input", "所选文件中存在同名文件，无法一并压缩"));
        }
        dest_dir = common_parent(targets);
        base_name = if files.len() == 1 {
            targets[0].file_stem().unwrap_or_default().to_string_lossy().into_owned()
        } else {
            "归档".to_string()
        };
        scan = Scan { files, dirs: Vec::new(), total };
    }

    run_compress(&dest_dir, &base_name, &scan, password, volume_size, split_mode, fmt, aes_bits, progress, cancelled)
}

fn common_parent(paths: &[PathBuf]) -> PathBuf {
    // 对「各目标的父目录」求公共前缀；单文件时即其父目录
    let mut iter = paths.iter().map(|p| p.parent().unwrap_or(Path::new(".")));
    let mut prefix: Vec<std::ffi::OsString> = match iter.next() {
        Some(p) => p.components().map(|c| c.as_os_str().to_os_string()).collect(),
        None => return PathBuf::from("."),
    };
    for p in iter {
        let comps: Vec<_> = p.components().map(|c| c.as_os_str().to_os_string()).collect();
        let mut i = 0;
        while i < prefix.len() && i < comps.len() && prefix[i] == comps[i] {
            i += 1;
        }
        prefix.truncate(i);
    }
    if prefix.is_empty() {
        PathBuf::from(".")
    } else {
        prefix.iter().collect()
    }
}

#[allow(clippy::too_many_arguments)]
fn run_compress(
    dest_dir: &Path,
    base_name: &str,
    scan: &Scan,
    password: Option<&str>,
    volume_size: u64,
    split_mode: SplitMode,
    fmt: Format,
    aes_bits: u16,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<CompressionResult> {
    let ext = match fmt {
        Format::Zip => ".zip",
        Format::SevenZ => ".7z",
    };
    let split = split_mode == SplitMode::Auto && scan.total > volume_size;

    let writer = if split {
        let first = unique_sibling(&dest_dir.join(format!("{base_name}{ext}.001")))?;
        let stem = first.file_name().unwrap().to_string_lossy().into_owned();
        let stem = stem[..stem.len() - 4].to_string();
        let dir = dest_dir.to_path_buf();
        let split_fn: Box<dyn Fn(usize) -> PathBuf> = Box::new(move |i: usize| {
            dir.join(format!("{stem}.{:03}", i + 1))
        });
        VolumeWriter::new(first, Some(split_fn), Some(volume_size))
    } else {
        let single = unique_sibling(&dest_dir.join(format!("{base_name}{ext}")))?;
        VolumeWriter::new(single, None, None)
    };

    let started = Instant::now();
    let mut writer = writer;
    let result = (|| -> Result<()> {
        match fmt {
            Format::Zip => write_zip(&mut writer, scan, password, aes_bits, progress, cancelled)?,
            Format::SevenZ => write_7z(&mut writer, scan, password, progress, cancelled)?,
        }
        Ok(())
    })();

    match result {
        Ok(()) => {
            writer.close()?;
            let mut vols = writer.volumes()?;
            // 分卷模式下若压缩后总体积没超过单卷上限，收敛为单个文件
            if split && vols.len() == 1 {
                let single = unique_sibling(&dest_dir.join(format!("{base_name}{ext}")))?;
                std::fs::rename(&vols[0], &single)?;
                vols = vec![single];
            }
            let compressed: u64 = vols.iter().filter_map(|v| std::fs::metadata(v).ok().map(|m| m.len())).sum();
            Ok(CompressionResult {
                volumes: vols.iter().map(|v| v.display().to_string()).collect(),
                original_bytes: scan.total,
                compressed_bytes: compressed,
                elapsed: started.elapsed().as_secs_f64(),
            })
        }
        Err(e) => {
            let _ = writer.close();
            if let Ok(vols) = writer.volumes() {
                cleanup_files(&vols);
            }
            Err(e)
        }
    }
}

fn cleanup_files(paths: &[PathBuf]) {
    for p in paths {
        let _ = std::fs::remove_file(p);
    }
}

// ------------------------------------------------------------------ zip
fn write_zip(
    writer: &mut VolumeWriter,
    scan: &Scan,
    password: Option<&str>,
    aes_bits: u16,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<()> {
    let mut zf = ZipWriter::new(writer);
    let total = scan.total;
    let mut done: u64 = 0;

    // 目录条目：保留空目录与层级结构（不加密，纯结构信息）
    for (_, d_arc) in &scan.dirs {
        let opts = SimpleFileOptions::default()
            .compression_method(CompressionMethod::Stored)
            .unix_permissions(0o755);
        zf.add_directory(d_arc.clone(), opts)?;
    }

    let aes_mode = match aes_bits {
        128 => AesMode::Aes128,
        192 => AesMode::Aes192,
        _ => AesMode::Aes256,
    };
    for (fp, arc) in &scan.files {
        if cancelled() {
            return Err(EngineError::Cancelled);
        }
        let st = std::fs::metadata(fp)?;
        let mtime = st.modified().unwrap_or(SystemTime::now());
        let unix = mtime.duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0);
        let p = unix_to_parts(unix);
        let dt = DateTime::from_date_and_time(p.year, p.month, p.day, p.hour, p.minute, p.second)
            .unwrap_or_default();
        let mut opts = SimpleFileOptions::default()
            .compression_method(CompressionMethod::Deflated)
            .last_modified_time(dt)
            .unix_permissions(0o644)
            .large_file(true);
        if let Some(pwd) = password {
            opts = opts.with_aes_encryption(aes_mode, pwd);
        }
        zf.start_file(arc.clone(), opts)?;
        let mut fsrc = File::open(fp)?;
        let mut buf = vec![0u8; CHUNK];
        loop {
            if cancelled() {
                return Err(EngineError::Cancelled);
            }
            let n = fsrc.read(&mut buf)?;
            if n == 0 {
                break;
            }
            zf.write_all(&buf[..n])?;
            done += n as u64;
            progress(&fp.file_name().unwrap_or_default().to_string_lossy(), done, total);
        }
    }
    zf.finish()?;
    Ok(())
}

// ------------------------------------------------------------------ 7z
struct CountingReader<'a, R: Read> {
    inner: R,
    label: String,
    done: u64,
    total: u64,
    progress: Progress,
    cancelled: Box<dyn Fn() -> bool + 'a>,
}

impl<R: Read> Read for CountingReader<'_, R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if (self.cancelled)() {
            return Err(io::Error::other(CANCEL_IO));
        }
        let n = self.inner.read(buf)?;
        if n > 0 {
            self.done += n as u64;
            (self.progress)(&self.label, self.done, self.total);
        }
        Ok(n)
    }
}

fn write_7z(
    writer: &mut VolumeWriter,
    scan: &Scan,
    password: Option<&str>,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<()> {
    // 取消闭包的生命周期必须覆盖整个写入过程：先把 &dyn 复制成局部引用
    let cancelled_fn = cancelled;
    let mut zf = SevenZWriter::new(writer)?;
    if let Some(pwd) = password {
        // 7z 规范仅定义 AES-256；头不加密，保留无密码可见目录结构的体验
        zf.set_encrypt_header(false);
        let mut iv = [0u8; 16];
        let mut salt = [0u8; 16];
        getrandom::fill(&mut iv).map_err(io::Error::other)?;
        getrandom::fill(&mut salt).map_err(io::Error::other)?;
        zf.set_content_methods(vec![
            SevenZMethodConfiguration::new(SevenZMethod::LZMA2),
            SevenZMethodConfiguration {
                method: SevenZMethod::AES256SHA256,
                options: Some(MethodOptions::Aes(AesEncoderOptions {
                    password: Password::from(pwd),
                    iv,
                    salt,
                    num_cycles_power: 19,
                })),
            },
        ]);
    }

    // 目录条目（真实路径，保留目录属性与空目录）
    for (_dp, d_arc) in &scan.dirs {
        let mut entry = SevenZArchiveEntry::new();
        entry.name = d_arc.clone();
        entry.is_directory = true;
        entry.has_stream = false;
        zf.push_archive_entry::<std::io::Empty>(entry, None)?;
    }

    for (fp, arc) in &scan.files {
        if cancelled() {
            return Err(EngineError::Cancelled);
        }
        let st = std::fs::metadata(fp)?;
        let mtime = st.modified().unwrap_or(SystemTime::now());
        let unix = mtime.duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0);
        let mut entry = SevenZArchiveEntry::new();
        entry.name = arc.clone();
        entry.has_stream = true;
        entry.size = st.len();
        entry.has_last_modified_date = true;
        entry.last_modified_date = FileTime::new(unix_to_nt(unix));
        let counting = CountingReader {
            inner: File::open(fp)?,
            label: fp.file_name().unwrap_or_default().to_string_lossy().into_owned(),
            done: 0,
            total: scan.total,
            progress: progress.clone(),
            cancelled: Box::new(move || cancelled_fn()),
        };
        match zf.push_archive_entry(entry, Some(counting)) {
            Ok(_) => {}
            Err(sevenz_rust::Error::Io(e, _)) if e.to_string().contains(CANCEL_IO) => {
                return Err(EngineError::Cancelled)
            }
            Err(e) => return Err(e.into()),
        }
    }
    let _ = zf.finish()?;
    Ok(())
}
