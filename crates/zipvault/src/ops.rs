//! 引擎对外唯一 ABI：dispatch(op, args, ctx)。
//!
//! 宿主（hub / solo）只经由本函数调用引擎；op 集合即引擎的公开操作面。

use std::path::PathBuf;
use std::sync::Arc;

use serde::Deserialize;
use serde_json::{json, Value};

use crate::compress::{compress, SplitMode};
use crate::crack::crack_archive;
use crate::error::ToolError;
use crate::extract::{extract_archive, inspect_archive};
use crate::volume::Format;

/// 进度回调：(当前条目名, 已处理量, 总量)。Arc 以便跨线程/跨闭包共享。
pub type Progress = Arc<dyn Fn(&str, u64, u64) + Send + Sync>;

/// 任务上下文：宿主注入的进度通道与取消令牌。
pub struct Ctx {
    pub progress: Progress,
    pub cancelled: Arc<dyn Fn() -> bool + Send + Sync>,
}

impl Default for Ctx {
    fn default() -> Self {
        Ctx {
            progress: Arc::new(|_, _, _| {}),
            cancelled: Arc::new(|| false),
        }
    }
}

impl Ctx {
    fn cancelled(&self) -> bool {
        (self.cancelled)()
    }
}

/// 引擎公开的全部 op（xtask 契约校验用）。
pub const OPS: &[&str] = &["ping", "inspect", "compress", "extract", "crack"];

pub fn dispatch(op: &str, args: Value, ctx: &Ctx) -> Result<Value, ToolError> {
    let inner = || -> crate::error::Result<Value> {
        match op {
            "ping" => Ok(json!({ "ok": true, "tool": "zipvault" })),
            "inspect" => {
                #[derive(Deserialize)]
                struct Args {
                    path: String,
                }
                let a: Args = serde_json::from_value(args)
                    .map_err(|e| crate::error::EngineError::user("input", format!("参数错误：{e}")))?;
                let info = inspect_archive(&PathBuf::from(a.path))?;
                Ok(serde_json::to_value(info)
                    .map_err(|e| crate::error::EngineError::user("internal", e.to_string()))?)
            }
            "compress" => {
                #[derive(Deserialize)]
                struct Args {
                    targets: Vec<String>,
                    #[serde(default)]
                    password: Option<String>,
                    #[serde(default = "default_fmt")]
                    fmt: String,
                    #[serde(default = "default_aes")]
                    aes_bits: u16,
                    #[serde(default = "default_split")]
                    split_mode: String,
                    #[serde(default = "default_vol")]
                    volume_mb: u64,
                }
                fn default_fmt() -> String { "zip".into() }
                fn default_aes() -> u16 { 256 }
                fn default_split() -> String { "auto".into() }
                fn default_vol() -> u64 { 40 }
                let a: Args = serde_json::from_value(args)
                    .map_err(|e| crate::error::EngineError::user("input", format!("参数错误：{e}")))?;
                let fmt = match a.fmt.as_str() {
                    "zip" => Format::Zip,
                    "7z" => Format::SevenZ,
                    other => {
                        return Err(crate::error::EngineError::user(
                            "input",
                            format!("不支持的压缩格式：{other}（可选 zip / 7z；RAR 为专有格式无法支持）"),
                        ))
                    }
                };
                let split = match a.split_mode.as_str() {
                    "auto" => SplitMode::Auto,
                    "never" => SplitMode::Never,
                    other => {
                        return Err(crate::error::EngineError::user(
                            "input",
                            format!("无效的分卷模式：{other}"),
                        ))
                    }
                };
                let targets: Vec<PathBuf> = a.targets.iter().map(PathBuf::from).collect();
                let password = a.password.filter(|p| !p.is_empty());
                let progress = ctx.progress.clone();
                let cancelled = ctx.cancelled.clone();
                let result = compress(
                    &targets,
                    password.as_deref(),
                    a.volume_mb * 1024 * 1024,
                    split,
                    fmt,
                    a.aes_bits,
                    &progress,
                    &move || cancelled(),
                )?;
                Ok(serde_json::to_value(result)
                    .map_err(|e| crate::error::EngineError::user("internal", e.to_string()))?)
            }
            "extract" => {
                #[derive(Deserialize)]
                struct Args {
                    path: String,
                    #[serde(default)]
                    password: Option<String>,
                }
                let a: Args = serde_json::from_value(args)
                    .map_err(|e| crate::error::EngineError::user("input", format!("参数错误：{e}")))?;
                let password = a.password.filter(|p| !p.is_empty());
                let tops = extract_archive(
                    &PathBuf::from(a.path),
                    password.as_deref(),
                    &ctx.progress,
                    &|| ctx.cancelled(),
                )?;
                Ok(json!({ "tops": tops }))
            }
            "crack" => {
                #[derive(Deserialize)]
                struct Args {
                    path: String,
                    charset: String,
                    min_len: u32,
                    max_len: u32,
                }
                let a: Args = serde_json::from_value(args)
                    .map_err(|e| crate::error::EngineError::user("input", format!("参数错误：{e}")))?;
                let result = crack_archive(
                    &PathBuf::from(a.path),
                    &a.charset,
                    a.min_len,
                    a.max_len,
                    &ctx.progress,
                    &|| ctx.cancelled(),
                )?;
                Ok(serde_json::to_value(result)
                    .map_err(|e| crate::error::EngineError::user("internal", e.to_string()))?)
            }
            other => Err(crate::error::EngineError::user(
                "input",
                format!("未知操作：{other}"),
            )),
        }
    };
    inner().map_err(ToolError::from)
}
