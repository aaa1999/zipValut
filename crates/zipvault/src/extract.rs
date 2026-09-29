//! 解压引擎：识别 zip / 7z 及其分卷，支持 AES 密码；重名自动改名绝不覆盖；
//! 防路径穿越（zip-slip）、拒绝异常巨大的解压总量。

use std::collections::{HashMap, HashSet};
use std::fs::OpenOptions;
use std::io::{Read, Seek, Write};
use std::path::{Path, PathBuf};

use sevenz_rust::{Password, SevenZMethod, SevenZReader};
use zip::result::ZipError;
use zip::ZipArchive;

use crate::dostime::nt_to_unix;
use crate::error::{password_error, password_required, EngineError, Result};
use crate::fsutil::human_size;
use crate::ops::Progress;
use crate::volume::{detect_format, resolve_volumes, Format, VolumeSetReader};
use crate::ziplist::{dos_to_unix, read_central};

// 防解压炸弹的朴素上限：解压总量超过此值直接拒绝
const MAX_UNCOMPRESSED: u64 = 512 * 1024 * 1024 * 1024;
const CHUNK: usize = 256 * 1024;
/// 取消哨兵：7z 回调只能通过错误上抛取消。
const CANCEL_7Z: &str = "__zipvault_cancelled__";

#[derive(Debug, serde::Serialize)]
pub struct InspectInfo {
    pub fmt: String,
    pub volumes: Vec<String>,
    pub encrypted: bool,
    pub file_count: u64,
    pub uncompressed: u64,
    pub uncompressed_human: String,
}

/// 快速读取压缩包概要信息（不解压、不需要密码）。
pub fn inspect_archive(path: &Path) -> Result<InspectInfo> {
    let vols = resolve_volumes(path)?;
    let mut reader = VolumeSetReader::new(&vols)?;
    let fmt = detect_format(&mut reader)?;
    let (encrypted, file_count, uncompressed) = match fmt {
        Format::Zip => {
            let entries = read_central(&mut reader)?;
            (
                entries.iter().any(|e| e.encrypted),
                entries.iter().filter(|e| !e.is_dir).count() as u64,
                entries.iter().filter(|e| !e.is_dir).map(|e| e.size).sum(),
            )
        }
        Format::SevenZ => match inspect_7z(&mut reader) {
            Ok(info) => info,
            Err(EngineError::SevenZ(sevenz_rust::Error::PasswordRequired)) => (true, 0, 0),
            Err(e) => return Err(e),
        },
    };
    Ok(InspectInfo {
        fmt: match fmt {
            Format::Zip => "zip".into(),
            Format::SevenZ => "7z".into(),
        },
        volumes: vols.iter().map(|v| v.display().to_string()).collect(),
        encrypted,
        file_count,
        uncompressed,
        uncompressed_human: human_size(uncompressed as f64),
    })
}

fn inspect_7z(reader: &mut VolumeSetReader) -> Result<(bool, u64, u64)> {
    let total_len = reader.total();
    let r = SevenZReader::new(reader, total_len, Password::empty())?;
    // 数据加密探测：任一 folder 含 AES coder 即视为加密（头加密在打开时就报 PasswordRequired）
    let encrypted = r.archive().folders.iter().any(|folder| {
        folder
            .coders
            .iter()
            .any(|c| c.decompression_method_id() == SevenZMethod::ID_AES256SHA256)
    });
    let mut count = 0u64;
    let mut total = 0u64;
    for f in &r.archive().files {
        if f.is_directory {
            continue;
        }
        count += 1;
        total += f.size;
    }
    Ok((encrypted, count, total))
}

// ------------------------------------------------------------------ 路径安全
/// 校验条目名并把统一分隔符后的各段返回；非法路径（绝对/盘符/.. 穿越）直接报错。
pub fn safe_parts(name: &str) -> Result<Vec<String>> {
    let name = name.replace('\\', "/");
    if name.starts_with('/')
        || name.split('/').next().is_some_and(|s| s.contains(':'))
    {
        return Err(EngineError::user(
            "security",
            format!("压缩包内含非法路径（绝对路径/盘符）：{name}"),
        ));
    }
    let parts: Vec<String> = name
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .map(|s| s.to_string())
        .collect();
    if parts.iter().any(|p| p == "..") {
        return Err(EngineError::user(
            "security",
            format!("压缩包内含非法路径（.. 穿越）：{name}"),
        ));
    }
    Ok(parts)
}

/// 顶层名懒改名器：与磁盘已有内容冲突的顶层名改为 "name 2"，绝不覆盖。
struct TopRenamer {
    used: HashSet<String>,
    map: HashMap<String, String>,
}

impl TopRenamer {
    fn new(dest_dir: &Path) -> Result<Self> {
        let mut used = HashSet::new();
        for entry in std::fs::read_dir(dest_dir)? {
            let entry = entry?;
            used.insert(entry.file_name().to_string_lossy().into_owned());
        }
        Ok(TopRenamer { used, map: HashMap::new() })
    }

    fn get(&mut self, top: &str) -> Result<String> {
        if let Some(hit) = self.map.get(top) {
            return Ok(hit.clone());
        }
        let assigned = unique_top_name(top, &mut self.used)?;
        self.map.insert(top.to_string(), assigned.clone());
        Ok(assigned)
    }
}

/// 文件插入序号到扩展名之前：video.mp4 -> video 2.mp4；无后缀追加在末尾。
fn unique_top_name(name: &str, used: &mut HashSet<String>) -> Result<String> {
    if !used.contains(name) {
        used.insert(name.to_string());
        return Ok(name.to_string());
    }
    let (stem, suffix) = match name.rsplit_once('.') {
        // 名字以点开头（如 .hidden）视为无扩展名整体
        Some((s, ext)) if !s.is_empty() => (s.to_string(), format!(".{ext}")),
        _ => (name.to_string(), String::new()),
    };
    for i in 2..10000 {
        let cand = format!("{stem} {i}{suffix}");
        if !used.contains(&cand) {
            used.insert(cand.clone());
            return Ok(cand);
        }
    }
    Err(EngineError::user("fs", format!("无法为 {name} 生成不重复的解压路径")))
}

// ------------------------------------------------------------------ 回滚
struct Rollback {
    created: Vec<(PathBuf, bool)>, // (路径, 是否目录)，倒序清理
}

impl Rollback {
    fn new() -> Self {
        Rollback { created: Vec::new() }
    }

    fn track_dir(&mut self, p: &Path) {
        if !self.created.iter().any(|(q, _)| q == p) {
            self.created.push((p.to_path_buf(), true));
        }
    }

    fn track_file(&mut self, p: &Path) {
        self.created.push((p.to_path_buf(), false));
    }

    /// 创建 target 的缺失父目录链（到 dest_dir 为止），并全部登记。
    fn ensure_parents(&mut self, target: &Path, dest_dir: &Path) -> Result<()> {
        let mut missing: Vec<PathBuf> = Vec::new();
        let mut cur = target.parent();
        while let Some(dir) = cur {
            if dir == dest_dir || dir.as_os_str().is_empty() {
                break;
            }
            if dir.exists() {
                break;
            }
            missing.push(dir.to_path_buf());
            cur = dir.parent();
        }
        for dir in missing.into_iter().rev() {
            std::fs::create_dir(&dir)?;
            self.track_dir(&dir);
        }
        Ok(())
    }

    fn cleanup(&self) {
        for (p, is_dir) in self.created.iter().rev() {
            if *is_dir {
                let _ = std::fs::remove_dir(p); // 子项已先行删除，正常应为空目录
            } else {
                let _ = std::fs::remove_file(p);
            }
        }
    }
}

// ------------------------------------------------------------------ 解压入口
/// 解压到压缩包同级目录，返回本次实际创建的顶层条目路径列表。
pub fn extract_archive(
    path: &Path,
    password: Option<&str>,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<Vec<String>> {
    let vols = resolve_volumes(path)?;
    let dest_dir = vols[0]
        .parent()
        .map(|p| p.to_path_buf())
        .unwrap_or_else(|| PathBuf::from("."));
    let mut reader = VolumeSetReader::new(&vols)?;
    let fmt = detect_format(&mut reader)?;
    let result = match fmt {
        Format::Zip => extract_zip(&mut reader, &dest_dir, password, progress, cancelled),
        Format::SevenZ => extract_7z(&mut reader, &dest_dir, password, progress, cancelled),
    };
    drop(reader); // 释放句柄后再动文件
    result
}

struct ZipMeta {
    name: String,
    is_dir: bool,
    mtime_unix: Option<i64>,
}

fn extract_zip(
    reader: &mut VolumeSetReader,
    dest_dir: &Path,
    password: Option<&str>,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<Vec<String>> {
    // 元数据来自中央目录（不需要密码）
    let cd = read_central(reader)?;
    let any_encrypted = cd.iter().any(|e| e.encrypted);
    let total: u64 = cd.iter().filter(|e| !e.is_dir).map(|e| e.size).sum();
    if any_encrypted && password.is_none() {
        return Err(password_required());
    }
    if total > MAX_UNCOMPRESSED {
        return Err(EngineError::user(
            "security",
            format!("解压后总大小超过安全上限（{}），已拒绝。", human_size(MAX_UNCOMPRESSED as f64)),
        ));
    }
    let metas: Vec<ZipMeta> = cd
        .iter()
        .map(|e| ZipMeta {
            name: e.name.clone(),
            is_dir: e.is_dir,
            mtime_unix: Some(dos_to_unix(e.dos_date, e.dos_time)),
        })
        .collect();

    let mut za = ZipArchive::new(reader)?;
    let mut rollback = Rollback::new();
    let mut renamer = TopRenamer::new(dest_dir)?;
    let mut tops: Vec<String> = Vec::new();
    let mut dir_mtimes: Vec<(PathBuf, i64)> = Vec::new();
    let mut done = 0u64;
    let pwd_bytes: Vec<u8> = password.map(|p| p.as_bytes().to_vec()).unwrap_or_default();

    let outcome = (|| -> Result<()> {
        for (i, meta) in metas.iter().enumerate() {
            if cancelled() {
                return Err(EngineError::Cancelled);
            }
            let parts = safe_parts(&meta.name)?;
            let top = renamer.get(&parts[0])?;
            let mut segs: Vec<std::ffi::OsString> = parts[1..].iter().map(|s| s.into()).collect();
            segs.insert(0, top.clone().into());
            let target: PathBuf = dest_dir.join(segs.iter().collect::<PathBuf>());
            let is_top = parts.len() == 1;

            if meta.is_dir {
                if !target.exists() {
                    rollback.ensure_parents(&target, dest_dir)?;
                    std::fs::create_dir(&target)?;
                    rollback.track_dir(&target);
                } else if !target.is_dir() {
                    return Err(EngineError::user(
                        "fs",
                        format!("解压目标不是文件夹：{}", target.display()),
                    ));
                }
                if let Some(unix) = meta.mtime_unix {
                    dir_mtimes.push((target.clone(), unix));
                }
                if is_top {
                    mark_top(&mut tops, &target);
                }
                continue;
            }

            rollback.ensure_parents(&target, dest_dir)?;
            let fdst = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&target)
                .map_err(|_| EngineError::user("fs", format!("解压目标已存在：{}", target.display())))?;
            rollback.track_file(&target);
            let mut fdst = fdst;
            let mut fsrc = open_entry(&mut za, i, &pwd_bytes)?;
            let mut buf = vec![0u8; CHUNK];
            loop {
                if cancelled() {
                    return Err(EngineError::Cancelled);
                }
                let n = fsrc.read(&mut buf).map_err(zip_read_err)?;
                if n == 0 {
                    break;
                }
                fdst.write_all(&buf[..n])?;
                done += n as u64;
                progress(&file_base(&meta.name), done, total);
            }
            drop(fsrc);
            drop(fdst);
            if let Some(unix) = meta.mtime_unix {
                let _ = filetime::set_file_mtime(&target, filetime::FileTime::from_unix_time(unix, 0));
            }
            if is_top {
                mark_top(&mut tops, &target);
            }
        }
        // 恢复目录时间戳（由深到浅，避免子项写入更新父目录时间）
        dir_mtimes.sort_by_key(|(p, _)| std::cmp::Reverse(p.components().count()));
        for (dir, unix) in &dir_mtimes {
            let _ = filetime::set_file_mtime(dir, filetime::FileTime::from_unix_time(*unix, 0));
        }
        Ok(())
    })();

    match outcome {
        Ok(()) => Ok(tops),
        Err(e) => {
            rollback.cleanup();
            Err(e)
        }
    }
}

fn mark_top(tops: &mut Vec<String>, target: &Path) {
    let shown = target.display().to_string();
    if !tops.contains(&shown) {
        tops.push(shown);
    }
}

fn open_entry<'a, R: Read + Seek>(
    za: &'a mut ZipArchive<R>,
    i: usize,
    pwd: &[u8],
) -> Result<zip::read::ZipFile<'a, R>> {
    let f = if pwd.is_empty() { za.by_index(i) } else { za.by_index_decrypt(i, pwd) };
    f.map_err(|e| match e {
        ZipError::InvalidPassword => {
            if pwd.is_empty() {
                password_required()
            } else {
                password_error()
            }
        }
        other => EngineError::user("zip", format!("解压失败：{other}")),
    })
}

fn zip_read_err(e: std::io::Error) -> EngineError {
    let msg = e.to_string().to_lowercase();
    if msg.contains("password") {
        password_error()
    } else {
        EngineError::user("zip", format!("解压失败：{e}"))
    }
}

fn file_base(name: &str) -> String {
    name.rsplit('/').next().unwrap_or(name).to_string()
}

// ------------------------------------------------------------------ 7z
fn extract_7z(
    reader: &mut VolumeSetReader,
    dest_dir: &Path,
    password: Option<&str>,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<Vec<String>> {
    let total_len = reader.total();
    let pwd: Password = password.map(Password::from).unwrap_or_else(Password::empty);
    let mut r = SevenZReader::new(reader, total_len, pwd).map_err(sevenz_open_err)?;

    // 预读：穿越校验（防御纵深）+ 总量炸弹检查
    let mut total = 0u64;
    for f in &r.archive().files {
        safe_parts(f.name())?;
        if f.is_anti_item {
            continue;
        }
        if !f.is_directory {
            total += f.size();
        }
    }
    if total > MAX_UNCOMPRESSED {
        return Err(EngineError::user(
            "security",
            format!("解压后总大小超过安全上限（{}），已拒绝。", human_size(MAX_UNCOMPRESSED as f64)),
        ));
    }

    let mut rollback = Rollback::new();
    let mut renamer = TopRenamer::new(dest_dir)?;
    let mut tops: Vec<String> = Vec::new();
    let mut dir_mtimes: Vec<(PathBuf, i64)> = Vec::new();
    let done = std::cell::Cell::new(0u64);

    let outcome = r.for_each_entries(|entry, data| {
        if entry.is_anti_item {
            return Ok(false);
        }
        if cancelled() {
            return Err(sevenz_rust::Error::io(std::io::Error::other(CANCEL_7Z)));
        }
        let parts = safe_parts(entry.name())
            .map_err(|e| sevenz_rust::Error::other(e.message()))?;
        let top = renamer
            .get(&parts[0])
            .map_err(|e| sevenz_rust::Error::other(e.message()))?;
        let mut segs: Vec<std::ffi::OsString> = parts[1..].iter().map(|s| s.into()).collect();
        segs.insert(0, top.clone().into());
        let target: PathBuf = dest_dir.join(segs.iter().collect::<PathBuf>());
        let is_top = parts.len() == 1;
        let mtime_unix = entry
            .has_last_modified_date
            .then(|| nt_to_unix(entry.last_modified_date.to_raw()));

        if entry.is_directory {
            if !target.exists() {
                if let Err(e) = rollback.ensure_parents(&target, dest_dir) {
                    return Err(sevenz_rust::Error::other(e.message()));
                }
                if let Err(e) = std::fs::create_dir(&target) {
                    return Err(sevenz_rust::Error::io(e));
                }
                rollback.track_dir(&target);
            }
            if let Some(unix) = mtime_unix {
                dir_mtimes.push((target.clone(), unix));
            }
            if is_top {
                mark_top(&mut tops, &target);
            }
            return Ok(false);
        }

        if let Err(e) = rollback.ensure_parents(&target, dest_dir) {
            return Err(sevenz_rust::Error::other(e.message()));
        }
        let mut fdst = match OpenOptions::new().write(true).create_new(true).open(&target) {
            Ok(f) => f,
            Err(e) => return Err(sevenz_rust::Error::io(e)),
        };
        rollback.track_file(&target);
        let mut buf = vec![0u8; CHUNK];
        loop {
            if cancelled() {
                return Err(sevenz_rust::Error::io(std::io::Error::other(CANCEL_7Z)));
            }
            let n = data.read(&mut buf)?;
            if n == 0 {
                break;
            }
            if let Err(e) = fdst.write_all(&buf[..n]) {
                return Err(sevenz_rust::Error::io(e));
            }
            done.set(done.get() + n as u64);
            progress(&file_base(entry.name()), done.get(), total);
        }
        drop(fdst);
        if let Some(unix) = mtime_unix {
            let _ = filetime::set_file_mtime(&target, filetime::FileTime::from_unix_time(unix, 0));
        }
        if is_top {
            mark_top(&mut tops, &target);
        }
        Ok(false) // false = 继续遍历
    });

    let result = outcome.map_err(sevenz_extract_err);
    dir_mtimes.sort_by_key(|(p, _)| std::cmp::Reverse(p.components().count()));
    for (dir, unix) in &dir_mtimes {
        let _ = filetime::set_file_mtime(dir, filetime::FileTime::from_unix_time(*unix, 0));
    }
    match result {
        Ok(()) => Ok(tops),
        Err(e) => {
            rollback.cleanup();
            Err(e)
        }
    }
}

fn sevenz_open_err(e: sevenz_rust::Error) -> EngineError {
    match e {
        sevenz_rust::Error::PasswordRequired => password_required(),
        other => EngineError::user("7z", format!("无法读取压缩包：{other}")),
    }
}

fn sevenz_extract_err(e: sevenz_rust::Error) -> EngineError {
    if e.to_string().contains(CANCEL_7Z) {
        return EngineError::Cancelled;
    }
    match e {
        sevenz_rust::Error::PasswordRequired => password_required(),
        sevenz_rust::Error::MaybeBadPassword(_) => password_error(),
        sevenz_rust::Error::ChecksumVerificationFailed
        | sevenz_rust::Error::NextHeaderCrcMismatch => {
            EngineError::user("password", "密码错误或压缩包已损坏，请检查后重试。")
        }
        other => EngineError::user("7z", format!("解压失败：{other}")),
    }
}
