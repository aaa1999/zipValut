//! 引擎共用错误与结果类型。

use serde::Serialize;

/// 引擎内部错误：User（面向用户可读）、Cancelled（协作式取消）、Io。
#[derive(Debug, thiserror::Error)]
pub enum EngineError {
    #[error("{1}")]
    User(&'static str, String),
    #[error("已取消")]
    Cancelled,
    #[error(transparent)]
    Io(#[from] std::io::Error),
    #[error("{0}")]
    Zip(#[from] zip::result::ZipError),
    #[error("{0}")]
    SevenZ(#[from] sevenz_rust::Error),
}

impl EngineError {
    pub fn user(code: &'static str, message: impl Into<String>) -> Self {
        EngineError::User(code, message.into())
    }

    /// 面向界面的错误码（hub 据此区分「取消」与「失败」）。
    pub fn code(&self) -> &'static str {
        match self {
            EngineError::User(c, _) => c,
            EngineError::Cancelled => "cancelled",
            EngineError::Io(_) => "io",
            EngineError::Zip(_) => "zip",
            EngineError::SevenZ(_) => "7z",
        }
    }

    pub fn message(&self) -> String {
        match self {
            EngineError::User(_, m) => m.clone(),
            other => other.to_string(),
        }
    }
}

/// 经过 dispatch 边界的可序列化错误（code + 用户可读消息）。
#[derive(Debug, Serialize)]
pub struct ToolError {
    pub code: String,
    pub message: String,
}

impl From<EngineError> for ToolError {
    fn from(e: EngineError) -> Self {
        ToolError { code: e.code().to_string(), message: e.message() }
    }
}

pub type Result<T> = std::result::Result<T, EngineError>;

/// 密码相关错误归一：错密码 / 需要密码。
pub fn password_error() -> EngineError {
    EngineError::user("password", "密码错误，请检查后重试。")
}

pub fn password_required() -> EngineError {
    EngineError::user("password", "该压缩包已加密，请输入密码后再解压。")
}
