//! 暴力破解压缩包密码：按指定位数区间与字符集枚举候选并逐个校验。
//!
//! 仅用于找回**自己遗忘密码**的压缩包。校验方式按格式各有快慢：
//! - zip（WinZip AES）：PBKDF2-HMAC-SHA1 1000 轮派生密钥，取末 2 字节与条目头校验值比对；
//! - zip（传统 ZipCrypto）：12 字节密码头校验（约 1/256 误报），命中后真实解压复核；
//! - 7z：密钥派生需 2^19 轮 SHA-256，单次尝试数百毫秒，格式固有特性。
//! 无论哪种格式，命中候选后都会用真实解压流程复核一次，确认无误才返回。

use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::time::Instant;

use sevenz_rust::{Password, SevenZReader};
use zip::ZipArchive;

use crate::error::{EngineError, Result};
use crate::ops::Progress;
use crate::volume::{detect_format, resolve_volumes, Format, VolumeSetReader};

// 常用字符集预设（顺序即尝试顺序）
pub const DIGITS: &str = "0123456789";
pub const LOWERCASE: &str = "abcdefghijklmnopqrstuvwxyz";
pub const UPPERCASE: &str = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";
pub const SYMBOLS: &str = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~";
pub const SPACE: &str = " ";

const AES_EXTRA_ID: u16 = 0x9901;
const AES_KEY_LEN: [usize; 4] = [0, 16, 24, 32];
const AES_SALT_LEN: [usize; 4] = [0, 8, 12, 16];

#[derive(Debug, serde::Serialize)]
pub struct CrackResult {
    pub password: Option<String>,
    pub tried: u64,
    pub total: u64,
    pub elapsed: f64,
}

/// 拼接字符集并按出现顺序去重。
pub fn normalize_charset(parts: &str) -> String {
    let mut seen = std::collections::HashSet::new();
    parts.chars().filter(|c| seen.insert(*c)).collect()
}

/// 长度 min_len..=max_len、字符数 n 的组合总数（u64 饱和，用于展示）。
pub fn total_candidates(n_chars: usize, min_len: u32, max_len: u32) -> u64 {
    let mut total: u128 = 0;
    for len in min_len..=max_len {
        total += (n_chars as u128).pow(len);
        if total > u64::MAX as u128 {
            return u64::MAX;
        }
    }
    total as u64
}

pub fn crack_archive(
    path: &Path,
    charset: &str,
    min_len: u32,
    max_len: u32,
    progress: &Progress,
    cancelled: &dyn Fn() -> bool,
) -> Result<CrackResult> {
    let charset = normalize_charset(charset);
    if min_len < 1 {
        return Err(EngineError::user("input", "密码最短位数不能小于 1"));
    }
    if max_len < min_len {
        return Err(EngineError::user("input", "密码最长位数不能小于最短位数"));
    }
    if charset.is_empty() {
        return Err(EngineError::user("input", "字符集为空：请至少提供一种可能的字符"));
    }

    let vols = resolve_volumes(path)?;
    let mut reader = VolumeSetReader::new(&vols)?;
    let fmt = detect_format(&mut reader)?;
    let chars: Vec<char> = charset.chars().collect();
    let total = total_candidates(chars.len(), min_len, max_len);
    let started = Instant::now();
    let mut tried: u64 = 0;
    let mut found: Option<String> = None;

    match fmt {
        Format::Zip => {
            let mut tester = build_zip_tester(&mut reader)?;
            for_each_candidate(&chars, min_len, max_len, |pwd| {
                if cancelled() {
                    return Err(EngineError::Cancelled);
                }
                tried += 1;
                progress(pwd, tried, total);
                if tester(pwd) {
                    found = Some(pwd.to_string());
                    Ok(true)
                } else {
                    Ok(false)
                }
            })?;
        }
        Format::SevenZ => {
            let tester = build_7z_tester(&mut reader)?;
            for_each_candidate(&chars, min_len, max_len, |pwd| {
                if cancelled() {
                    return Err(EngineError::Cancelled);
                }
                tried += 1;
                progress(pwd, tried, total);
                if tester(&mut reader, pwd) {
                    found = Some(pwd.to_string());
                    Ok(true)
                } else {
                    Ok(false)
                }
            })?;
        }
    }

    Ok(CrackResult { password: found, tried, total, elapsed: started.elapsed().as_secs_f64() })
}

/// 里程表式枚举 min_len..=max_len 的全部候选；回调返回 Ok(true) 提前终止。
fn for_each_candidate(
    chars: &[char],
    min_len: u32,
    max_len: u32,
    mut f: impl FnMut(&str) -> Result<bool>,
) -> Result<()> {
    let mut buf = String::with_capacity(max_len as usize);
    for length in min_len..=max_len {
        let n = length as usize;
        let mut idx = vec![0usize; n];
        'len: loop {
            buf.clear();
            buf.extend(idx.iter().map(|&i| chars[i]));
            if f(&buf)? {
                return Ok(());
            }
            let mut pos = n;
            loop {
                if pos == 0 {
                    break 'len; // 全部进位归零：该长度组合已穷尽
                }
                pos -= 1;
                idx[pos] += 1;
                if idx[pos] < chars.len() {
                    break;
                }
                idx[pos] = 0;
            }
        }
    }
    Ok(())
}

// ------------------------------------------------------------------ zip
struct ZipTarget {
    index: usize,
    header_offset: u64,
    crc: u32,
    time_byte: Option<u8>,
}

fn build_zip_tester(reader: &mut VolumeSetReader) -> Result<impl FnMut(&str) -> bool + '_> {
    // 中央目录选最小的加密条目做目标（复核时避免解压大文件），全程无需密码
    let cd = crate::ziplist::read_central(reader)?;
    let Some(t) = cd.iter().filter(|e| e.encrypted && !e.is_dir).min_by_key(|e| e.size) else {
        return Err(EngineError::user("input", "该压缩包未加密，无需破解。"));
    };
    let tgt = ZipTarget {
        index: t.index,
        header_offset: t.header_offset,
        crc: t.crc,
        time_byte: Some(((t.dos_time >> 8) & 0xFF) as u8),
    };

    // 读加密头：AES（salt + 2 字节校验）或 ZipCrypto（12 字节密码头）
    let (strength, data_off) = parse_local_header(&mut *reader, tgt.header_offset)?;
    reader.seek(SeekFrom::Start(data_off))?;

    enum Quick {
        Aes { salt: Vec<u8>, verify: [u8; 2], key_len: usize },
        ZipCrypto { hdr12: [u8; 12] },
    }
    let quick = if let Some(strength @ 1..=3) = strength {
        let key_len = AES_KEY_LEN[strength as usize];
        let salt_len = AES_SALT_LEN[strength as usize];
        let mut blob = vec![0u8; salt_len + 2];
        read_exact(&mut *reader, &mut blob)?;
        let mut verify = [0u8; 2];
        verify.copy_from_slice(&blob[salt_len..]);
        Quick::Aes { salt: blob[..salt_len].to_vec(), verify, key_len }
    } else {
        let mut hdr12 = [0u8; 12];
        read_exact(&mut *reader, &mut hdr12)?;
        Quick::ZipCrypto { hdr12 }
    };

    Ok(move |pwd: &str| {
        let quick_hit = match &quick {
            Quick::Aes { salt, verify, key_len } => {
                let mut dk = vec![0u8; key_len * 2 + 2];
                pbkdf2::pbkdf2_hmac::<sha1::Sha1>(pwd.as_bytes(), salt, 1000, &mut dk);
                dk[key_len * 2..] == *verify
            }
            Quick::ZipCrypto { hdr12 } => {
                zipcrypto_check(pwd.as_bytes(), hdr12, ((tgt.crc >> 24) & 0xFF) as u8, tgt.time_byte)
            }
        };
        quick_hit && confirm_zip(&mut *reader, &tgt, pwd)
    })
}

fn read_exact(reader: &mut VolumeSetReader, buf: &mut [u8]) -> Result<()> {
    let mut filled = 0;
    while filled < buf.len() {
        let n = reader.read(&mut buf[filled..])?;
        if n == 0 {
            return Err(EngineError::user("zip", "压缩包结构异常，无法读取加密头。"));
        }
        filled += n;
    }
    Ok(())
}

/// 读取条目本地文件头，返回 (AES 强度字节或 None, 加密数据起始偏移)。
fn parse_local_header(reader: &mut VolumeSetReader, header_offset: u64) -> Result<(Option<u8>, u64)> {
    let pos = reader.stream_position()?;
    reader.seek(SeekFrom::Start(header_offset))?;
    let mut fixed = [0u8; 30];
    read_exact(reader, &mut fixed)?;
    if &fixed[..4] != b"PK\x03\x04" {
        return Err(EngineError::user("zip", "压缩包结构异常，无法读取条目头。"));
    }
    let fn_len = u16::from_le_bytes([fixed[26], fixed[27]]) as usize;
    let extra_len = u16::from_le_bytes([fixed[28], fixed[29]]) as usize;
    reader.seek(SeekFrom::Start(header_offset + 30 + fn_len as u64))?;
    let mut extra = vec![0u8; extra_len];
    read_exact(reader, &mut extra)?;
    let mut strength = None;
    let mut off = 0;
    while off + 4 <= extra.len() {
        let eid = u16::from_le_bytes([extra[off], extra[off + 1]]);
        let sz = u16::from_le_bytes([extra[off + 2], extra[off + 3]]) as usize;
        let body = &extra[off + 4..(off + 4 + sz).min(extra.len())];
        if eid == AES_EXTRA_ID && body.len() >= 5 {
            strength = Some(body[4]);
            break;
        }
        off += 4 + sz;
    }
    let data_off = header_offset + 30 + (fn_len + extra_len) as u64;
    reader.seek(SeekFrom::Start(pos))?;
    Ok((strength, data_off))
}

/// 真实解压整个目标条目复核密码（错密码会在校验值/CRC 处立即失败）。
fn confirm_zip(reader: &mut VolumeSetReader, tgt: &ZipTarget, pwd: &str) -> bool {
    if reader.seek(SeekFrom::Start(0)).is_err() {
        return false;
    }
    let mut za = match ZipArchive::new(reader) {
        Ok(z) => z,
        Err(_) => return false,
    };
    let mut f = match za.by_index_decrypt(tgt.index, pwd.as_bytes()) {
        Ok(f) => f,
        Err(_) => return false,
    };
    let mut sink = std::io::sink();
    std::io::copy(&mut f, &mut sink).is_ok()
}

// ------------------------------------------------------------------ ZipCrypto
fn crc_table() -> [u32; 256] {
    let mut tab = [0u32; 256];
    for (i, c) in tab.iter_mut().enumerate() {
        let mut v = i as u32;
        for _ in 0..8 {
            v = if v & 1 != 0 { (v >> 1) ^ 0xEDB8_8320 } else { v >> 1 };
        }
        *c = v;
    }
    tab
}

fn zipcrypto_update(k: &mut [u32; 3], tab: &[u32; 256], b: u8) {
    k[0] = (k[0] >> 8) ^ tab[((k[0] ^ b as u32) & 0xFF) as usize];
    k[1] = k[1].wrapping_add(k[0] & 0xFF);
    k[1] = k[1].wrapping_mul(13_4775_813).wrapping_add(1);
    k[2] = (k[2] >> 8) ^ tab[((k[2] ^ (k[1] >> 24)) & 0xFF) as usize];
}

fn zipcrypto_check(pwd: &[u8], hdr12: &[u8; 12], crc_byte: u8, time_byte: Option<u8>) -> bool {
    let tab = crc_table();
    let mut k = [0x1234_5678u32, 0x2345_6789u32, 0x3456_7890u32];
    for &b in pwd {
        zipcrypto_update(&mut k, &tab, b);
    }
    let mut last = 0u8;
    for &c in hdr12 {
        let temp = ((k[2] | 2) & 0xFFFF) as u32;
        last = c ^ (((temp.wrapping_mul(temp ^ 1)) >> 8) & 0xFF) as u8;
        zipcrypto_update(&mut k, &tab, last);
    }
    last == crc_byte || time_byte.is_some_and(|t| last == t)
}

// ------------------------------------------------------------------ 7z
/// 7z 校验函数：以候选密码重开压缩包，解压目标条目做 CRC 校验。
/// reader 按调用传入（闭包只携带预探测得到的只读事实）。
fn build_7z_tester(reader: &mut VolumeSetReader) -> Result<impl Fn(&mut VolumeSetReader, &str) -> bool> {
    let total_len = reader.total();

    // 探测：头是否加密（无密码连条目列表都读不到）
    reader.seek(SeekFrom::Start(0))?;
    let header_encrypted = match SevenZReader::new(&mut *reader, total_len, Password::empty()) {
        Ok(_) => false,
        Err(sevenz_rust::Error::PasswordRequired) => true,
        Err(e) => return Err(EngineError::user("7z", format!("无法读取压缩包：{e}"))),
    };

    // 头可读时：确认包确实加密，并按大小顺序找到第一个真正加密的条目作为目标
    let target_name: Option<String> = if !header_encrypted {
        reader.seek(SeekFrom::Start(0))?;
        let r = SevenZReader::new(&mut *reader, total_len, Password::empty())?;
        let mut files: Vec<String> = r
            .archive()
            .files
            .iter()
            .filter(|f| !f.is_directory && f.size() > 0)
            .map(|f| f.name().to_string())
            .collect();
        files.sort_by_key(|name| {
            r.archive().files.iter().find(|f| f.name() == name).map(|f| f.size()).unwrap_or(0)
        });
        if files.is_empty() {
            return Err(EngineError::user("input", "压缩包内没有可校验的加密数据，无法破解。"));
        }
        let probe_pwd = "ZipVault-wrong-probe";
        let mut hit: Option<String> = None;
        for name in files.iter().take(8) {
            reader.seek(SeekFrom::Start(0))?;
            let Ok(mut r) = SevenZReader::new(&mut *reader, total_len, Password::from(probe_pwd))
            else {
                continue;
            };
            let target = name.clone();
            // 用必错密码解目标条目：解得开 = 条目未加密；报错 = 找到加密目标
            let outcome = r.for_each_entries(|entry, data| {
                if entry.name() == target {
                    let mut sink = std::io::sink();
                    match std::io::copy(data, &mut sink) {
                        Ok(_) => Ok(true),
                        Err(_) => Err(sevenz_rust::Error::other("decrypt-failed")),
                    }
                } else {
                    let mut sink = std::io::sink();
                    let _ = std::io::copy(data, &mut sink);
                    Ok(false)
                }
            });
            if outcome.is_err() {
                hit = Some(target);
                break;
            }
        }
        match hit {
            Some(h) => Some(h),
            None => {
                return Err(EngineError::user(
                    "input",
                    "压缩包内找不到用密码加密的数据条目，无法破解。",
                ))
            }
        }
    } else {
        None
    };

    Ok(move |reader: &mut VolumeSetReader, pwd: &str| {
        if reader.seek(SeekFrom::Start(0)).is_err() {
            return false;
        }
        let mut r = match SevenZReader::new(reader, total_len, Password::from(pwd)) {
            Ok(r) => r,
            Err(_) => return false,
        };
        let target: String = match (&target_name, header_encrypted) {
            (Some(t), _) => t.clone(),
            (None, true) => {
                // 头已用候选密码解开：选最小数据条目复核
                let mut files: Vec<(String, u64)> = r
                    .archive()
                    .files
                    .iter()
                    .filter(|f| !f.is_directory && f.size() > 0)
                    .map(|f| (f.name().to_string(), f.size()))
                    .collect();
                files.sort_by_key(|(_, s)| *s);
                match files.first() {
                    Some((n, _)) => n.clone(),
                    None => return true, // 头已解开且包内无数据条目可复核
                }
            }
            (None, false) => return false,
        };
        let outcome = r.for_each_entries(|entry, data| {
            if entry.name() == target {
                let mut sink = std::io::sink();
                match std::io::copy(data, &mut sink) {
                    Ok(_) => Ok(true),
                    Err(_) => Err(sevenz_rust::Error::other("target-failed")),
                }
            } else {
                let mut sink = std::io::sink();
                let _ = std::io::copy(data, &mut sink);
                Ok(false)
            }
        });
        outcome.is_ok()
    })
}
