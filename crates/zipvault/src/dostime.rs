//! unix 时间戳 <-> zip DOS 时间的换算（统一按 UTC，保证本工具写入/读出往返一致）。

pub struct DosParts {
    pub year: u16,
    pub month: u8,
    pub day: u8,
    pub hour: u8,
    pub minute: u8,
    pub second: u8,
}

/// unix 秒 -> 公历年月日时分秒（Howard Hinnant civil_from_days 算法）。
pub fn unix_to_parts(unix: i64) -> DosParts {
    let days = unix.div_euclid(86400);
    let secs = unix.rem_euclid(86400);
    let (y, m, d) = civil_from_days(days);
    DosParts {
        year: y.clamp(1980, 2107) as u16,
        month: m.clamp(1, 12) as u8,
        day: d.clamp(1, 31) as u8,
        hour: (secs / 3600) as u8,
        minute: ((secs % 3600) / 60) as u8,
        second: (secs % 60) as u8,
    }
}

/// 公历 -> unix 秒（days_from_civil 算法）。
pub fn parts_to_unix(year: i64, month: i64, day: i64, hour: i64, minute: i64, second: i64) -> i64 {
    days_from_civil(year, month, day) * 86400 + hour * 3600 + minute * 60 + second
}

fn civil_from_days(z: i64) -> (i64, u8, u8) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u8;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u8;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u64;
    let doy = ((153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1) as u64;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe as i64 - 719_468
}

/// NT FILETIME（7z 用，100ns 单位）<-> unix 秒。
pub fn unix_to_nt(unix: i64) -> u64 {
    ((unix + 11_644_473_600) * 10_000_000) as u64
}

pub fn nt_to_unix(raw: u64) -> i64 {
    (raw as i64) / 10_000_000 - 11_644_473_600
}
