# 工具仓契约（CONTRACT.md）

本仓库是 appHub 聚合体系下的一个**独立工具仓**。接入 hub 只需在 hub 的
`integrations.toml` 里声明本仓路径；本仓自身可独立开发、测试、出独立版。

> 本文是摘要版。**完整体系规约（子仓 + 主仓 + 红线 + 错误码约定）见
> appHub 仓的 `CONTRACT.md`**，以那份为准。

## 目录结构

```
manifest/manifest.toml   唯一身份声明（id/tier/platform/ops/配置 schema）
crates/zipvault/         引擎：纯逻辑，无 UI（本仓的全部业务）
packages/feature-*/      页面包：纯 TS，零 npm 依赖，接口注入
Cargo.toml               独立 workspace（不依赖 hub 也能 cargo test）
```

## 引擎规则（crates/zipvault）

1. 纯逻辑：禁止依赖 tauri、窗口、全局配置文件；一切输入靠参数注入。
2. 对外唯一 ABI：`dispatch(op, args: serde_json::Value, ctx) -> Result<Value, ToolError>`，
   op 集合 = `ops::OPS`，与 manifest 的 `[[ops]]` 一致。
3. 任务形状：进度经 `ctx.progress(label, done, total)` 节流上报；取消是协作式
   （`ctx.cancelled()` 置位后清理半成品再返回 `code="cancelled"`）。
4. 错误结构化：`ToolError { code, message }`，message 面向用户可读。
5. 长任务防重入：同任务重复发起要拒绝或排队，不得并发写同一输出路径。

## 页面包规则（packages/feature-*）

6. 只导出 `mount(el, ctx)` 与常量；不自带路由、不持久化、不注册快捷键。
7. **禁止** `import '@tauri-apps/*'`、禁止直接 fetch / 碰文件系统 —— CI lint 强制。
   一切宿主能力（调用引擎、文件选择、配置读写、进度事件）经 `ctx` 注入。

## 版本与发布

8. 语义化 tag；hub 只认 tag，不认分支头。
9. 破坏性变更（ops 参数/返回结构、manifest schema）必须升 `protocol` 或主版本。
10. 本仓不知道 hub 的存在：可以依赖 shell-kit 发布件，永不依赖 hub 仓库代码。

## 自检

```bash
cargo test -p zipvault          # 引擎全量测试
grep -r "@tauri-apps" packages/ && echo "违规" || echo "页面包干净"
```
