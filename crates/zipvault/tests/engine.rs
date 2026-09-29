//! 引擎端到端测试：压缩/解压/分卷/加密/改名/穿越防护/破解。

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

use serde_json::json;
use zipvault::{dispatch, Ctx};

struct TempDir(PathBuf);
impl TempDir {
    fn new(tag: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("zipvault-test-{tag}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        TempDir(dir)
    }
    fn path(&self) -> &Path {
        &self.0
    }
    fn file(&self, rel: &str, content: &[u8]) -> PathBuf {
        let p = self.0.join(rel);
        if let Some(parent) = p.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(&p, content).unwrap();
        p
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn ctx() -> Ctx {
    Ctx::default()
}

fn counting_ctx() -> (Ctx, Arc<AtomicU64>) {
    let count = Arc::new(AtomicU64::new(0));
    let c = count.clone();
    let ctx = Ctx {
        progress: Arc::new(move |_, _, _| {
            c.fetch_add(1, Ordering::Relaxed);
        }),
        cancelled: Arc::new(|| false),
    };
    (ctx, count)
}

fn ok(v: Result<serde_json::Value, zipvault::ToolError>) -> serde_json::Value {
    v.unwrap()
}

// ------------------------------------------------------------------ 基础往返
#[test]
fn zip_folder_roundtrip_keeps_structure_and_empty_dirs() {
    let src = TempDir::new("src");
    src.file("a.txt", b"hello zipvault");
    src.file("sub/b.bin", &[7u8; 300_000]); // 跨压缩块
    fs::create_dir_all(src.path().join("empty-dir")).unwrap();

    let out = TempDir::new("out");
    // 临时把源目录复制到 out 下，避免压缩包与源混在一起
    let copy_root = out.path().join("proj");
    fs::create_dir_all(&copy_root).unwrap();
    copy_tree(src.path(), &copy_root);

    let volumes = ok(dispatch("compress", json!({
        "targets": [copy_root.to_str().unwrap()],
        "fmt": "zip",
        "split_mode": "never",
    }), &ctx()))["volumes"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(volumes.len(), 1);
    let archive = PathBuf::from(volumes[0].as_str().unwrap());
    assert!(archive.file_name().unwrap().to_str().unwrap().starts_with("proj"));

    let info = ok(dispatch("inspect", json!({ "path": archive.to_str().unwrap() }), &ctx()));
    assert_eq!(info["fmt"], "zip");
    assert_eq!(info["file_count"], 2);
    assert_eq!(info["encrypted"], false);

    let tops = ok(dispatch("extract", json!({ "path": archive.to_str().unwrap() }), &ctx()))["tops"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(tops.len(), 1, "单个顶层文件夹");
    let extracted = PathBuf::from(tops[0].as_str().unwrap());
    assert_eq!(fs::read(extracted.join("a.txt")).unwrap(), b"hello zipvault");
    assert_eq!(fs::read(extracted.join("sub/b.bin")).unwrap(), vec![7u8; 300_000]);
    assert!(extracted.join("empty-dir").is_dir(), "空目录保留");
}

#[test]
fn multi_files_archive_named_archive() {
    let t = TempDir::new("multi");
    t.file("one.txt", b"1");
    t.file("two.txt", b"2");
    let dir = t.path();
    let v = ok(dispatch("compress", json!({
        "targets": [
            dir.join("one.txt").to_str().unwrap(),
            dir.join("two.txt").to_str().unwrap()
        ],
        "fmt": "zip",
        "split_mode": "never",
    }), &ctx()));
    let vol = v["volumes"][0].as_str().unwrap();
    assert!(vol.ends_with("归档.zip"), "多文件归档名：{vol}");
    let tops = ok(dispatch("extract", json!({ "path": vol }), &ctx()))["tops"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(tops.len(), 2);
}

// ------------------------------------------------------------------ 分卷
#[test]
fn volume_split_and_extract_from_first_volume() {
    let t = TempDir::new("vol");
    // 伪随机数据：确保 deflate 压不动，才会真正分卷
    let mut rnd = 0x2545F4914F6CDD1Du64;
    let big: Vec<u8> = (0..3 * 1024 * 1024)
        .map(|_| {
            rnd ^= rnd << 13;
            rnd ^= rnd >> 7;
            rnd ^= rnd << 17;
            (rnd >> 33) as u8
        })
        .collect();
    t.file("big.bin", &big);
    let dir = t.path().to_path_buf();

    let v = ok(dispatch("compress", json!({
        "targets": [dir.join("big.bin").to_str().unwrap()],
        "fmt": "zip",
        "split_mode": "auto",
        "volume_mb": 1,
    }), &ctx()));
    let volumes: Vec<String> = v["volumes"].as_array().unwrap()
        .iter().map(|s| s.as_str().unwrap().to_string()).collect();
    assert!(volumes.len() >= 3, "3MB 随机内容按 1MB 分卷：{:?}", volumes);
    assert!(volumes[0].ends_with(".zip.001"));

    // 从第一卷解压
    let tops = ok(dispatch("extract", json!({ "path": volumes[0] }), &ctx()))["tops"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(tops.len(), 1);
    assert_eq!(fs::read(tops[0].as_str().unwrap()).unwrap(), big);
}

#[test]
fn auto_split_converges_to_single_file_when_small() {
    let t = TempDir::new("converge");
    t.file("small.txt", b"tiny");
    let dir = t.path().to_path_buf();
    let v = ok(dispatch("compress", json!({
        "targets": [dir.join("small.txt").to_str().unwrap()],
        "fmt": "zip",
        "split_mode": "auto",
        "volume_mb": 1,
    }), &ctx()));
    let volumes = v["volumes"].as_array().unwrap();
    assert_eq!(volumes.len(), 1);
    assert!(volumes[0].as_str().unwrap().ends_with(".zip"), "小内容收敛为单个 .zip");
}

// ------------------------------------------------------------------ 加密
#[test]
fn zip_aes_roundtrip_wrong_password_rejected() {
    let t = TempDir::new("aes");
    t.file("secret.txt", b"top secret");
    let dir = t.path().to_path_buf();
    let v = ok(dispatch("compress", json!({
        "targets": [dir.join("secret.txt").to_str().unwrap()],
        "fmt": "zip", "password": "p@ss", "aes_bits": 256, "split_mode": "never",
    }), &ctx()));
    let archive = v["volumes"][0].as_str().unwrap();

    let info = ok(dispatch("inspect", json!({ "path": archive }), &ctx()));
    assert_eq!(info["encrypted"], true);

    // 无密码 → 明确报错
    let err = dispatch("extract", json!({ "path": archive }), &ctx()).unwrap_err();
    assert_eq!(err.code, "password", "无密码应报 password 错：{}", err.message);

    // 错密码 → 报错
    let err = dispatch("extract", json!({ "path": archive, "password": "wrong" }), &ctx()).unwrap_err();
    assert_eq!(err.code, "password");

    // 对密码 → 解出
    let tops = ok(dispatch("extract", json!({ "path": archive, "password": "p@ss" }), &ctx()))["tops"]
        .as_array().unwrap().clone();
    assert_eq!(fs::read(tops[0].as_str().unwrap()).unwrap(), b"top secret");
}

#[test]
fn sevenz_roundtrip_plain_and_encrypted() {
    let t = TempDir::new("7z");
    t.file("data.bin", &[9u8; 100_000]);
    let dir = t.path().to_path_buf();

    // 明文
    let v = ok(dispatch("compress", json!({
        "targets": [dir.join("data.bin").to_str().unwrap()],
        "fmt": "7z", "split_mode": "never",
    }), &ctx()));
    let plain = v["volumes"][0].as_str().unwrap();
    assert!(plain.ends_with(".7z"));
    let info = ok(dispatch("inspect", json!({ "path": plain }), &ctx()));
    assert_eq!(info["fmt"], "7z");
    let tops = ok(dispatch("extract", json!({ "path": plain }), &ctx()))["tops"]
        .as_array().unwrap().clone();
    assert_eq!(fs::read(tops[0].as_str().unwrap()).unwrap(), vec![9u8; 100_000]);

    // AES-256（7z 规范固定）
    t.file("data2.bin", &[5u8; 50_000]);
    let v = ok(dispatch("compress", json!({
        "targets": [dir.join("data2.bin").to_str().unwrap()],
        "fmt": "7z", "password": "七z密码", "split_mode": "never",
    }), &ctx()));
    let enc = v["volumes"][0].as_str().unwrap();
    let info = ok(dispatch("inspect", json!({ "path": enc }), &ctx()));
    assert_eq!(info["encrypted"], true, "数据加密可被探测");
    let tops = ok(dispatch("extract", json!({ "path": enc, "password": "七z密码" }), &ctx()))["tops"]
        .as_array().unwrap().clone();
    assert_eq!(fs::read(tops[0].as_str().unwrap()).unwrap(), vec![5u8; 50_000]);
}

// ------------------------------------------------------------------ 重名不覆盖
#[test]
fn extract_renames_on_collision_never_overwrites() {
    let t = TempDir::new("rename");
    let dir = t.path().to_path_buf();
    fs::write(dir.join("a.txt"), b"NEW").unwrap();

    // 压一个 a.txt（内容 OLD），再解到同目录 → 应改名而不是覆盖
    let stage = TempDir::new("rename-stage");
    stage.file("a.txt", b"OLD");
    let v = ok(dispatch("compress", json!({
        "targets": [stage.path().join("a.txt").to_str().unwrap()],
        "fmt": "zip", "split_mode": "never",
    }), &ctx()));
    let archive = v["volumes"][0].as_str().unwrap();
    let tops = ok(dispatch("extract", json!({ "path": archive }), &ctx()))["tops"]
        .as_array().unwrap().clone();
    assert_eq!(tops.len(), 1);
    assert!(tops[0].as_str().unwrap().contains("a 2"), "重名改名：{}", tops[0]);
    assert_eq!(fs::read(dir.join("a.txt")).unwrap(), b"NEW", "已有文件绝不被覆盖");
    assert_eq!(fs::read(tops[0].as_str().unwrap()).unwrap(), b"OLD");
}

// ------------------------------------------------------------------ 安全
#[test]
fn safe_parts_rejects_traversal() {
    let bad = ["/abs/path.txt", "C:\\win\\path", "../escape.txt", "a/../../escape"];
    for name in bad {
        assert!(zipvault::extract::safe_parts(name).is_err(), "应拒绝：{name}");
    }
    let ok_names = ["normal/file.txt", "ok/..b/still-ok", ".hidden", "a/./b/c.txt"];
    for name in ok_names {
        assert!(zipvault::extract::safe_parts(name).is_ok(), "应放行：{name}");
    }
}

#[test]
fn unknown_volume_gap_reports_error() {
    let t = TempDir::new("gap");
    t.file("x.zip.002", b"PK\x03\x04 partial");
    let err = dispatch("extract", json!({ "path": t.path().join("x.zip.002").to_str().unwrap() }), &ctx()).unwrap_err();
    // 找不到连续分卷 → input 错误
    assert_eq!(err.code, "input");
}

// ------------------------------------------------------------------ 破解
#[test]
fn crack_zip_aes_small_space() {
    let t = TempDir::new("crack");
    t.file("locked.txt", b"locked content");
    let dir = t.path().to_path_buf();
    let v = ok(dispatch("compress", json!({
        "targets": [dir.join("locked.txt").to_str().unwrap()],
        "fmt": "zip", "password": "ca", "split_mode": "never",
    }), &ctx()));
    let archive = v["volumes"][0].as_str().unwrap();

    let (ctx, _progress_calls) = counting_ctx();
    let r = ok(dispatch("crack", json!({
        "path": archive, "charset": "abc", "min_len": 1, "max_len": 2,
    }), &ctx));
    assert_eq!(r["password"], "ca");
    assert!(r["tried"].as_u64().unwrap() >= 4); // a..c, aa..cc 顺序命中
}

#[test]
fn crack_rejects_unencrypted() {
    let t = TempDir::new("crack-plain");
    t.file("open.txt", b"nothing");
    let v = ok(dispatch("compress", json!({
        "targets": [t.path().join("open.txt").to_str().unwrap()],
        "fmt": "zip", "split_mode": "never",
    }), &ctx()));
    let err = dispatch("crack", json!({
        "path": v["volumes"][0].as_str().unwrap(), "charset": "ab", "min_len": 1, "max_len": 2,
    }), &ctx()).unwrap_err();
    assert_eq!(err.code, "input");
}

// ------------------------------------------------------------------ 取消
#[test]
fn cancel_cleans_up_partial_volumes() {
    let t = TempDir::new("cancel");
    t.file("f.bin", &[1u8; 3 * 1024 * 1024]);
    let dir = t.path().to_path_buf();
    // 第 3 次进度回报后触发取消（确定性，不依赖时序）
    let flag = Arc::new(AtomicBool::new(false));
    let f2 = flag.clone();
    let seen = Arc::new(AtomicU64::new(0));
    let s2 = seen.clone();
    let ctx = Ctx {
        progress: Arc::new(move |_, _, _| {
            if s2.fetch_add(1, Ordering::Relaxed) >= 3 {
                f2.store(true, Ordering::SeqCst);
            }
        }),
        cancelled: Arc::new(move || flag.load(Ordering::Relaxed)),
    };
    let err = dispatch("compress", json!({
        "targets": [dir.join("f.bin").to_str().unwrap()],
        "fmt": "zip", "split_mode": "never",
    }), &ctx).unwrap_err();
    assert_eq!(err.code, "cancelled", "取消应返回 cancelled：{}", err.message);
    let leftovers: Vec<_> = fs::read_dir(&dir).unwrap()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().ends_with(".zip"))
        .collect();
    assert!(leftovers.is_empty(), "半成品已清理：{leftovers:?}");
}

// ------------------------------------------------------------------ 工具
fn copy_tree(src: &Path, dst: &Path) {
    for entry in fs::read_dir(src).unwrap() {
        let entry = entry.unwrap();
        let to = dst.join(entry.file_name());
        if entry.path().is_dir() {
            fs::create_dir_all(&to).unwrap();
            copy_tree(&entry.path(), &to);
        } else {
            fs::copy(entry.path(), &to).unwrap();
        }
    }
}
