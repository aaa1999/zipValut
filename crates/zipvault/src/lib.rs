//! ZipVault 引擎：zip / 7z 的压缩、解压、检视与密码找回。
//!
//! 纯逻辑、无 UI：不依赖 tauri / 窗口 / 全局配置；一切输入靠参数注入。
//! 宿主（hub / solo）通过 [`ops::dispatch`] 调用，op 集合见 [`ops::OPS`]。

pub mod compress;
pub mod crack;
pub mod dostime;
pub mod error;
pub mod extract;
pub mod fsutil;
pub mod ops;
pub mod volume;
pub mod ziplist;

pub use error::{EngineError, Result, ToolError};
pub use ops::{dispatch, Ctx, Progress};
