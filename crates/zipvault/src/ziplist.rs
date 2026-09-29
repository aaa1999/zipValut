//! zip 中央目录解析：不解密、不构造解密句柄，直接读条目元数据。
//!
//! zip 8.6 的 by_index 系列对加密条目在构造句柄时就校验密码，无法用于
//! 无密码浏览；这里按规范手工解析中央目录（PK\x01\x02），覆盖 zip64
//! 大小/偏移的 extra 扩展。

use std::io::{Read, Seek, SeekFrom};

use crate::error::{EngineError, Result};

#[derive(Debug, Clone)]
pub struct CdEntry {
    pub index: usize,
    pub name: String,
    pub is_dir: bool,
    pub encrypted: bool,
    pub size: u64,
    pub crc: u32,
    pub dos_date: u16,
    pub dos_time: u16,
    pub header_offset: u64,
}

/// 读取全部中央目录条目（顺序即归档条目顺序）。
pub fn read_central<R: Read + Seek>(reader: &mut R) -> Result<Vec<CdEntry>> {
    let total = reader.seek(SeekFrom::End(0))?;
    let scan_len = (64 * 1024 + 22).min(total as usize) as u64;
    reader.seek(SeekFrom::Start(total - scan_len))?;
    let mut tail = vec![0u8; scan_len as usize];
    read_full(reader, &mut tail)?;

    // 找 EOCD（PK\x05\x06），取最后一次出现
    let mut eocd: Option<usize> = None;
    let mut i = 0;
    while i + 22 <= tail.len() {
        if &tail[i..i + 4] == b"PK\x05\x06" {
            eocd = Some(i);
        }
        i += 1;
    }
    let eocd = eocd.ok_or_else(|| EngineError::user("zip", "无法读取压缩包：找不到目录结尾记录。"))?;
    let e = &tail[eocd..];
    let disk = u16::from_le_bytes([e[4], e[5]]);
    let cd_disk = u16::from_le_bytes([e[6], e[7]]);
    let mut count = u16::from_le_bytes([e[10], e[11]]) as u64;
    let mut cd_offset = u32::from_le_bytes([e[16], e[17], e[18], e[19]]) as u64;
    let cd_size = u32::from_le_bytes([e[12], e[13], e[14], e[15]]) as u64;

    if disk != 0 || cd_disk != 0 || count == 0xFFFF || cd_offset == 0xFFFF_FFFF {
        // zip64：定位 PK\x06\x06
        let mut z64: Option<usize> = None;
        let mut j = 0;
        while j + 56 <= tail.len() {
            if &tail[j..j + 4] == b"PK\x06\x06" {
                z64 = Some(j);
            }
            j += 1;
        }
        let z = z64.ok_or_else(|| {
            EngineError::user("format", "该压缩包是其他工具生成的多卷 zip，本工具暂不支持。")
        })?;
        let zz = &tail[z..];
        let z_disk = u32::from_le_bytes([zz[16], zz[17], zz[18], zz[19]]);
        let z_cd_disk = u32::from_le_bytes([zz[20], zz[21], zz[22], zz[23]]);
        if z_disk != 0 || z_cd_disk != 0 {
            return Err(EngineError::user("format", "该压缩包是其他工具生成的多卷 zip，本工具暂不支持。"));
        }
        count = u64::from_le_bytes(zz[32..40].try_into().unwrap());
        cd_offset = u64::from_le_bytes(zz[48..56].try_into().unwrap());
    } else if count == 0 && cd_size > 0 {
        count = u64::MAX; // 极老写入器：条目数以遍历为准
    }

    reader.seek(SeekFrom::Start(cd_offset))?;
    let mut entries = Vec::new();
    for idx in 0..count {
        let mut fixed = [0u8; 46];
        read_full(reader, &mut fixed)?;
        if &fixed[..4] != b"PK\x01\x02" {
            break; // 目录结束
        }
        let flags = u16::from_le_bytes([fixed[8], fixed[9]]);
        let dos_time = u16::from_le_bytes([fixed[10], fixed[11]]);
        let dos_date = u16::from_le_bytes([fixed[12], fixed[13]]);
        let crc = u32::from_le_bytes(fixed[16..20].try_into().unwrap());
        let comp = u32::from_le_bytes(fixed[20..24].try_into().unwrap()) as u64;
        let uncomp = u32::from_le_bytes(fixed[24..28].try_into().unwrap()) as u64;
        let name_len = u16::from_le_bytes([fixed[28], fixed[29]]) as usize;
        let extra_len = u16::from_le_bytes([fixed[30], fixed[31]]) as usize;
        let comment_len = u16::from_le_bytes([fixed[32], fixed[33]]) as usize;
        let mut offset = u32::from_le_bytes(fixed[42..46].try_into().unwrap()) as u64;

        let mut name_raw = vec![0u8; name_len];
        read_full(reader, &mut name_raw)?;
        let mut extra = vec![0u8; extra_len];
        read_full(reader, &mut extra)?;
        let mut comment = vec![0u8; comment_len];
        read_full(reader, &mut comment)?;

        // zip64 extra（0x0001）：按需出现 uncomp/comp/offset
        let mut uncomp = uncomp;
        let mut offset2 = offset;
        let mut off = 0usize;
        while off + 4 <= extra.len() {
            let eid = u16::from_le_bytes([extra[off], extra[off + 1]]);
            let sz = u16::from_le_bytes([extra[off + 2], extra[off + 3]]) as usize;
            let body = &extra[off + 4..(off + 4 + sz).min(extra.len())];
            if eid == 0x0001 {
                let mut p = 0usize;
                if uncomp == 0xFFFF_FFFF && p + 8 <= body.len() {
                    uncomp = u64::from_le_bytes(body[p..p + 8].try_into().unwrap());
                    p += 8;
                }
                if comp == 0xFFFF_FFFF && p + 8 <= body.len() {
                    p += 8; // 压缩后大小，本工具暂不需要
                }
                if offset == 0xFFFF_FFFF && p + 8 <= body.len() {
                    offset2 = u64::from_le_bytes(body[p..p + 8].try_into().unwrap());
                }
            }
            off += 4 + sz;
        }
        offset = offset2;

        let utf8 = flags & 0x800 != 0;
        let name = if utf8 {
            String::from_utf8_lossy(&name_raw).into_owned()
        } else {
            // cp437 -> 近似 ASCII 兼容（本工具产物均为 UTF-8）
            name_raw.iter().map(|&b| b as char).collect()
        };
        let is_dir = name.ends_with('/');
        entries.push(CdEntry {
            name,
            index: idx as usize,
            is_dir,
            encrypted: flags & 1 != 0,
            size: uncomp,
            crc,
            dos_date,
            dos_time,
            header_offset: offset,
        });
    }
    Ok(entries)
}

fn read_full<R: Read>(reader: &mut R, buf: &mut [u8]) -> Result<()> {
    let mut filled = 0;
    while filled < buf.len() {
        let n = reader.read(&mut buf[filled..])?;
        if n == 0 {
            return Err(EngineError::user("zip", "压缩包结构异常：中央目录读取中断。"));
        }
        filled += n;
    }
    Ok(())
}

/// DOS 日期/时间 -> unix 秒（与写入端 dostime 模块一致按 UTC）。
pub fn dos_to_unix(dos_date: u16, dos_time: u16) -> i64 {
    let year = (dos_date >> 9) as i64 + 1980;
    let month = ((dos_date >> 5) & 0x0F) as i64;
    let day = (dos_date & 0x1F) as i64;
    let hour = (dos_time >> 11) as i64;
    let minute = ((dos_time >> 5) & 0x3F) as i64;
    let second = (dos_time & 0x1F) as i64 * 2;
    crate::dostime::parts_to_unix(year, month, day, hour, minute, second)
}
