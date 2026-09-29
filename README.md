# ZipVault — 跨平台文件夹压缩 / 解压工具

带图形界面的跨平台（macOS / Windows）文件夹/文件压缩工具：

- 选择一个**文件夹**、**单个文件**或**多个文件**，压缩为 **zip**（默认）或 **7z**，
  输出到它们的**同级目录**（单文件 `a.mp4` → `a.zip`；多文件 → `归档.zip`）；
- 两种格式均支持 **AES 对称加密**，算法可选：zip 支持 **AES-256（默认）/ AES-192 /
  AES-128** 三档密钥强度；7z 规范固定 AES-256。第三方工具（7-Zip / WinRAR / BetterZip
  等）均可打开加密包；
- 内容总大小 **超过 40MB 自动分卷**（`name.zip.001`、`name.7z.001`…，每卷 ≤ 40MB）；
  也可勾选 **“不分卷”**（默认自动），始终输出单个文件；
- 实时显示**压缩进度**（当前文件、百分比、速度），可随时取消（自动清理半成品）；
- **解压**：选择单个 zip/7z 或分卷中的任意一卷（推荐第一卷 `name.zip.001`），
  格式按文件头自动识别（不以扩展名为准）；加密包输入密码，
  解压到压缩包同级目录；与已有内容重名时自动改名（`name 2`），**绝不覆盖任何已有数据**；
- 防路径穿越（zip-slip）、拒绝异常巨大的解压总量，目录结构/空目录/修改时间完整保留；
- **找回密码**：加密包忘记密码时，可按指定位数区间与候选字符集**暴力枚举**
  （支持 zip AES / 传统 ZipCrypto / 7z），实时显示尝试进度与速度，
  命中后经真实解压流程复核，零误报。仅适用于找回**自己**遗忘的密码。

界面预览：

![压缩页](docs/screenshot.png)

## 运行

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

要求 Python 3.9+（开发环境为 Python 3.14 / PySide6 6.11 / pyzipper 0.4）。

## 使用说明

**压缩**：点击「浏览…」选择文件夹或文件（文件可多选，也可直接在输入框粘贴路径）→
选择格式（zip 默认 / 7z）→（可选）勾选“不分卷”/“使用密码保护” → 开始压缩。

- 分卷选项默认为“自动”：≤ 40MB 输出单个 `name.zip`；\> 40MB 输出 `name.zip.001`、
  `name.zip.002`…；
- 勾选“不分卷”后无论多大都输出单个 `name.zip`；
- 特殊情况：自动模式下若内容超过 40MB 但压缩后总体积不超过 40MB（高度可压缩），
  仍会收敛为单个 `name.zip`。

**解压**：选择 `name.zip` 或 `name.zip.001`（选任一分卷都会自动定位整个分卷组）→
加密包输入密码 → 开始解压。结果释放到压缩包所在目录，压缩时以文件夹名为根，
解压后得到同名文件夹。

**找回密码**：切到「找回密码」页 → 选择加密的压缩包（会自动识别格式与加密状态）→
勾选候选字符集（数字 0-9 / 小写 a-z / 大写 A-Z / 符号 / 空格，可一键「全选字符」，
也可再输入额外字符）→ 设定密码位数区间（如 4 至 6 位）→ 开始破解。

- 枚举**严格区分大小写**：`a` 与 `A` 是不同候选；各分组可自由组合，
  五个分组合计覆盖全部 95 个可打印 ASCII 字符，中文等其余字符用「其他字符」补充；
- 组合总数实时估算（含当前分组与字符数），空间巨大（> 1 亿）时会提示缩小范围；
- 校验速度由格式的密钥派生成本决定（本机实测）：zip AES 约 **2,500 次/秒**，
  7z 约 **25 次/秒**。6 位纯数字约 1 分钟（zip）；8 位以上大空间基本不可行，
  建议尽量缩小字符集与位数范围；
- 支持其他工具生成的传统 ZipCrypto（非 AES）加密 zip；
- 命中后自动用真实解压流程复核，可一键复制密码。仅用于找回自己遗忘的密码，
  请勿用于破解他人加密的内容。

## 分卷格式说明（第三方兼容）

分卷按字节顺序拼接即为一个**标准 zip**：

```bash
cat name.zip.* > full.zip   # macOS / Linux
copy /b name.zip.001+name.zip.002 full.zip   # Windows
```

7-Zip / WinRAR 可直接打开 `.zip.001` 分卷；加密分卷同样兼容（AES-256）。
注意：本工具不生成其他工具的 `.z01` 标准分卷格式，也暂不支持解压该格式
（会给出明确提示）。

## 打包发布（PyInstaller）

PyInstaller 不能跨平台打包：mac 的 app 在 mac 上构建，Windows 的 exe 需在 Windows 上构建。

**Windows（一键）**：把本项目整个文件夹拷到 Windows 电脑（需已安装
[Python 3.9+](https://www.python.org/downloads/)，安装时勾选 “Add python.exe to PATH”），
双击 `scripts\build-windows.bat` 即可，产物为单文件 `dist\ZipVault.exe`。

**手动命令**（两个平台通用思路）：

```bash
pip install pyinstaller -r requirements.txt
# Windows：单文件 exe
pyinstaller --noconfirm --clean --onefile --windowed --name ZipVault --icon docs/zipvault.ico main.py
# macOS：.app 包
pyinstaller --noconfirm --clean --windowed --name ZipVault --icon docs/zipvault.icns main.py
```

产物在 `dist/`。图标源文件由 `scripts/make_ico.py` / `scripts/make_icns.py` 生成。

## 开发

```bash
pip install -r requirements-dev.txt
pytest                       # 引擎测试（61 项，含 zip/7z/分卷开关/加密/文件压缩/暴力破解/取消/穿越防护）
python scripts/ui_smoke.py   # UI 离屏冒烟测试，输出截图到 docs/
```

目录结构：

```
main.py                  启动入口
app/core/archiver.py     压缩引擎（文件夹/文件入口、AES、分卷写入器、进度/取消）
app/core/extractor.py    解压引擎（分卷识别、密码、重名改名、清理回滚）
app/core/cracker.py      暴力破解引擎（zip AES / ZipCrypto / 7z 密码枚举与校验）
app/core/fsutil.py       目录扫描、唯一命名
app/core/errors.py       异常与回调类型
app/ui/main_window.py    PySide6 界面（压缩/解压双标签页、后台线程）
tests/test_core.py       引擎测试
tests/test_cracker.py    暴力破解测试
```

## 已知限制

- **不支持 RAR**：RAR 压缩算法是 WinRAR 公司的专有财产，法律上不允许第三方软件
  创建或解压 RAR 包（解压同样需要其授权组件）。选择 .rar 文件会得到明确提示，
  建议使用 zip / 7z；
- 不支持解压其他工具生成的 `.z01` 标准分卷；
- 符号链接按其目标文件内容收录，悬空/指向目录的链接会被跳过；
- Windows 超长路径（> 260 字符）未做特殊处理。
