# ZipVault — 跨平台压缩 / 解压 / 找回密码工具仓

appHub 体系下的**独立工具仓**：Rust 引擎 + TS 页面包，由 hub / solo 宿主加载；
本仓可独立开发、测试。体系规约见 [CONTRACT.md](CONTRACT.md)。

引擎能力（平台：macOS / Windows / Linux）：

- 压缩**文件夹**、**单个文件**或**多个文件**为 **zip**（默认）或 **7z**，
  输出到它们的**同级目录**（单文件 `a.mp4` → `a.zip`；多文件 → `归档.zip`）；
- 两种格式均支持 **AES 对称加密**：zip 支持 **AES-256（默认）/ AES-192 / AES-128**
  三档密钥强度；7z 规范固定 AES-256。第三方工具（7-Zip / WinRAR / BetterZip 等）
  均可打开加密包；
- 内容总大小**超过 40MB 自动分卷**（`name.zip.001`、`name.7z.001`…，每卷 ≤ 40MB），
  也可强制不分卷，始终输出单个文件；
- 进度经 `ctx.progress` 节流上报，取消为协作式（置位后清理半成品再返回）；
- **解压**：输入单个 zip/7z 或分卷中的任意一卷，格式按文件头自动识别
  （不以扩展名为准）；与已有内容重名时自动改名（`name 2`），**绝不覆盖任何已有数据**；
  防路径穿越（zip-slip）、拒绝异常巨大的解压总量，目录结构/空目录/修改时间完整保留；
- **找回密码**：按位数区间与候选字符集暴力枚举（支持 zip AES / 传统 ZipCrypto / 7z），
  命中后经真实解压流程复核，零误报。仅适用于找回**自己**遗忘的密码。

## 开发自检

```bash
cargo test -p zipvault                              # 引擎端到端测试
grep -r "@tauri-apps" packages/ && echo 违规 || echo "页面包干净"
```

实测速度（密钥派生成本决定）：破解 zip AES 约 2,500 次/秒，7z 约 25 次/秒；
6 位纯数字约 1 分钟（zip），8 位以上大空间基本不可行，建议缩小字符集与位数范围。

## 目录结构

```
crates/zipvault/            引擎（纯逻辑、无 UI）：compress / extract / crack / volume /
                            ziplist。对外唯一 ABI dispatch(op, args, ctx)，
                            op = ping / inspect / compress / extract / crack
packages/feature-zipvault/  页面包（纯 TS、零 npm 依赖），导出 mount(el, ctx)
manifest/manifest.toml      唯一身份声明（id / tier / platform / ops / 配置 schema）
CONTRACT.md                 工具仓契约摘要
docs/                       应用图标（zipvault.icns / zipvault.ico，宿主打包复用）
```

## 分卷格式说明（第三方兼容）

分卷按字节顺序拼接即为一个**标准 zip**：

```bash
cat name.zip.* > full.zip   # macOS / Linux
copy /b name.zip.001+name.zip.002 full.zip   # Windows
```

7-Zip / WinRAR 可直接打开 `.zip.001` 分卷；加密分卷同样兼容（AES-256）。
注意：本工具不生成其他工具的 `.z01` 标准分卷格式，也暂不支持解压该格式
（会给出明确提示）。

## 已知限制

- **不支持 RAR**：RAR 压缩算法是 WinRAR 公司的专有财产，法律上不允许第三方软件
  创建或解压 RAR 包（解压同样需要其授权组件）。选择 .rar 文件会得到明确提示，
  建议使用 zip / 7z；
- 不支持解压其他工具生成的 `.z01` 标准分卷；
- 符号链接按其目标文件内容收录，悬空/指向目录的链接会被跳过；
- Windows 超长路径（> 260 字符）未做特殊处理。
