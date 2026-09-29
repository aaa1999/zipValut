//! 文件系统辅助：目录扫描、唯一化命名、人类可读大小。

use std::fs;
use std::path::{Path, PathBuf};

use crate::error::{EngineError, Result};

/// 若 path 已存在，返回同目录下不冲突的 "name 2.ext" 风格路径（保留完整后缀序列）。
pub fn unique_sibling(path: &Path) -> Result<PathBuf> {
    if !path.exists() {
        return Ok(path.to_path_buf());
    }
    let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let (base, ext) = match name.find('.') {
        Some(i) => (name[..i].to_string(), name[i..].to_string()),
        None => (name.clone(), String::new()),
    };
    for i in 2..10000 {
        let cand = path.with_file_name(format!("{base} {i}{ext}"));
        if !cand.exists() {
            return Ok(cand);
        }
    }
    Err(EngineError::user("fs", "目标目录下同名文件过多，无法生成不重复的文件名"))
}

/// 待归档的条目集合：文件 (真实路径, 归档内相对名) / 目录 / 总字节数。
pub struct Scan {
    pub files: Vec<(PathBuf, String)>,
    pub dirs: Vec<(PathBuf, String)>,
    pub total: u64,
}

/// 遍历文件夹（归档内以文件夹自身名字为根，条目按名称排序保证稳定）。
/// 不跟随符号链接目录；悬空/指向目录的符号链接跳过。
pub fn scan_folder(folder: &Path) -> Result<Scan> {
    let root_name = folder
        .file_name()
        .ok_or_else(|| EngineError::user("fs", format!("不是有效的文件夹：{}", folder.display())))?
        .to_string_lossy()
        .into_owned();
    let mut scan = Scan { files: Vec::new(), dirs: Vec::new(), total: 0 };
    for entry in walkdir::WalkDir::new(folder)
        .follow_links(false)
        .sort_by_file_name()
        .into_iter()
    {
        let entry = entry.map_err(|e| {
            EngineError::user("fs", format!("无法读取目录项：{}", e))
        })?;
        let path = entry.path();
        let rel = path.strip_prefix(folder).unwrap_or(path);
        let rel_str = rel.to_string_lossy().replace('\\', "/");
        let ft = entry.file_type();
        if ft.is_dir() {
            let arc_dir = if rel_str.is_empty() {
                root_name.clone()
            } else {
                format!("{root_name}/{rel_str}")
            };
            scan.dirs.push((path.to_path_buf(), arc_dir));
        } else if ft.is_file() || ft.is_symlink() {
            // 文件的归档名 = 父目录相对名 + 文件名（根下文件即 root/name）
            let parent_rel = path
                .parent()
                .and_then(|p| p.strip_prefix(folder).ok())
                .map(|p| p.to_string_lossy().replace('\\', "/"))
                .unwrap_or_default();
            let arc = if parent_rel.is_empty() {
                format!("{root_name}/{}", rel_str)
            } else {
                format!("{root_name}/{parent_rel}/{}", file_name(path))
            };
            if ft.is_symlink() {
                let Ok(meta) = fs::metadata(path) else { continue }; // 悬空链接跳过
                if !meta.is_file() {
                    continue;
                }
                scan.files.push((path.to_path_buf(), arc));
                scan.total += meta.len();
            } else {
                scan.files.push((path.to_path_buf(), arc));
                scan.total += entry.metadata().map(|m| m.len()).unwrap_or(0);
            }
        }
        // 套接字、FIFO 等特殊文件跳过
    }
    Ok(scan)
}

fn file_name(p: &Path) -> String {
    p.file_name().unwrap_or_default().to_string_lossy().into_owned()
}

pub fn human_size(mut num: f64) -> String {
    for unit in ["B", "KB", "MB", "GB", "TB"] {
        if num < 1024.0 || unit == "TB" {
            return if unit == "B" {
                format!("{num:.0} {unit}")
            } else {
                format!("{num:.1} {unit}")
            };
        }
        num /= 1024.0;
    }
    unreachable!()
}
