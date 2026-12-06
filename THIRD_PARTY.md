# 开源调研与第三方依赖

各项目的仓库、发布页和许可证才是当前事实来源。没有把下列参考项目的代码、图标或二进制复制进应用；实际复用项列在后半部分。版本以构建锁文件为准。

| 项目与官方来源 | 维护 / 技术 / Windows | 评估 |
|---|---|---|
| [Files](https://github.com/files-community/Files) · [发布](https://github.com/files-community/Files/releases) | 有发布记录；C#、WinUI，面向 Windows；MIT | 限于标签、双栏等产品交互参考。与 Python Qt 不同栈。 |
| [Spacedrive](https://github.com/spacedriveapp/spacedrive) | 有较近期 nightly；Rust、TypeScript，Windows 稳定支持需逐版核实；仓库当前主许可证文件为 Apache-2.0，历史/子目录须另核 | 不接入虚拟分布式存储和守护进程。 |
| [Double Commander](https://github.com/doublecmd/doublecmd) | 活跃发布；Lazarus/Free Pascal，多平台含 Windows；GPL-2.0 | 参考双栏和快捷命令分工，不移植源文件。 |
| [Explorer++](https://github.com/derceg/explorerplusplus) | 有维护记录；C++、Win32；GPL-3.0 | 原生浏览候选，复用成本大；Qt QFileSystemModel 已提供异步目录模型。 |
| [Q-Dir](https://www.softwareok.com/?seite=Freeware/Q-Dir) | 原厂提供 Windows Freeware | 可参考四窗格设计，不能以免费软件身份当成开源依赖。 |
| [Everything SDK](https://www.voidtools.com/support/everything/sdk/) | Windows IPC、DLL，接口可用但独立 Everything 进程不是开源索引引擎 | 不打包、不强制管理员或服务，不宣称达到 Everything 的 NTFS 初始扫描速度。 |
| [fzf](https://github.com/junegunn/fzf) | 活跃的 Go 模糊匹配工具；MIT；有 Windows 可执行文件 | 匹配强但不是索引数据库，不引入外部进程。 |
| [Recoll](https://www.recoll.org/) | 官方更新及 Windows 构建；C++／Xapian，GPL 系列，以项目源码为准 | 适合作全文搜索底座，其转换器和部署规模不符合这一版；非依赖。 |
| [WinDirStat](https://github.com/windirstat/windirstat) | Windows C++，有发布记录；GPL-2.0 | 参考 treemap 使用方式；独立实现，不复制其代码。WizTree / SpaceSniffer 只作体验对照。 |
| [7-Zip](https://github.com/ip7z/7zip) | Windows C/C++，有发布；LGPL 为主，部分组件有例外 | 默认 ZIP 复用 Python 标准库；不自动执行 7z 或引入 7z/rar 第三方解压。 |
| [SharpCompress](https://github.com/adamhathcock/sharpcompress) | C#、MIT，.NET 可跨平台，有维护记录 | .NET 路线下可优先考虑，此版不采用。 |
| [ImageSharp](https://github.com/SixLabors/ImageSharp) | C#、Six Labors Split License，有维护、不同场景条款不同 | 省去额外许可条件，复用 Qt 图片插件与 Pillow。 |
| [FFmpeg](https://github.com/FFmpeg/FFmpeg) · [法律说明](https://ffmpeg.org/legal.html) | 活跃，LGPL/GPL 视配置；Windows 可用 | 不硬编码 CLI；媒体使用 Qt Multimedia，可能包含轮子所配的媒体后端。 |
| [Tesseract](https://github.com/tesseract-ocr/tesseract) | C++、Apache-2.0，仍有发布；Windows 可部署 | 未来作为可选 OCR，当前不读取图片文本。 |
| [dupeGuru](https://github.com/arsenetar/dupeguru) | Python，多平台含 Windows；GPL-3.0，发布节奏较慢 | 只参考分组与保留件交互，不依赖其 GUI。 |
| [Czkawka](https://github.com/qarmin/czkawka) | Rust、活跃，Windows；核心/CLI 与不同 GUI 许可证应分别核对 | 参考大小初筛与 SHA 校验思想；不调用其清理、压缩或近似检索功能。 |
| [Windows Search](https://learn.microsoft.com/en-us/windows/win32/search/-search-3x-wds-overview)／[USN 日志](https://learn.microsoft.com/en-us/windows/win32/fileio/change-journals) | Windows 系统能力，不是 GitHub 库；USN 适合特定 NTFS 卷，需要处理重置、权限、文件引用号和重解析点 | 此版用逐目录扫描、Watchdog 后端和校准作为可测试基线；未实现原生 USN/MFT。 |

## 实际使用

- [CPython 3.13.17](https://www.python.org/downloads/release/python-31317/) 嵌入式 Windows 发行包，PSF 条款；Python 的 `sqlite3`、`zipfile`、`hashlib`、`os.scandir` 等不另造轮子。
- [SQLite FTS5](https://www.sqlite.org/fts5.html) 公共领域。三元组分词可用就启用；索引不可用时降级到参数绑定的字面匹配。
- [PySide6/Qt for Python](https://doc.qt.io/qtforpython-6/) 以社区版本动态加载，具体模块的 LGPL/GPL 条款不同（包括 Qt PDF）。参见 wheel 的 `METADATA` 和 `licenses/`。应用源码与构建脚本一并交付，Qt DLL 和 Python 模块可替换，未加密锁死；[对应 Python 绑定源码标签](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/)，[Qt 6.12.1 发布源码](https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/)，[Qt PDF 源码入口](https://download.qt.io/archive/qtwebengine/6.140/)。使用稳定可核查的源码版本及完整许可清单后再对外分发。
- [Watchdog](https://github.com/gorakhargosh/watchdog) Apache-2.0，Windows 使用目录通知；监听不适用时采用低频扫描。
- [Send2Trash](https://github.com/arsenetar/send2trash) BSD-3-Clause；[pywin32](https://github.com/mhammond/pywin32) PSP/PSF 风格许可证，以发行包的许可为准。Windows 仅使用现代 IFileOperation 途径。
- [Pillow](https://github.com/python-pillow/Pillow) MIT-CMU 等条款，见发行包；图片转换时使用，不保留 EXIF。
- [regex](https://github.com/mrabarnett/mrab-regex) Apache-2.0 / CNRI 组合许可证，以发行包为准；用于限制用户正则替换的耗时。
- [NSIS](https://nsis.sourceforge.io/Docs/) 用于生成 Windows 安装器，不是运行依赖。NSIS 各组件按官方许可。
- pytest 只用于开发测试。依赖更新后应重跑测试并复核许可证和格式兼容性。

- 可选人物相册使用 OpenCV 无界面运行库以及 OpenCV Zoo YuNet（MIT）与 SFace（Apache-2.0）模型。应用只提供[独立的设置脚本和来源说明](docs/people-and-tags.md)，模型不随软件本体分发。
- 界面附带 [霞鹜文楷 GB 屏幕阅读版 v1.521](https://github.com/lxgw/LxgwWenKai-Screen/releases/tag/v1.521)，字体文件未修改，SIL Open Font License 1.1，完整许可见 `wise/assets/fonts/LXGWWenKaiScreen-OFL.txt`。
