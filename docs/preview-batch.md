# 文件预览与批量工具

## 使用说明

- 在文件列表选择文件，预览侧栏显示内容和元数据；图像可缩放、旋转、全屏，退出全屏按 Esc。
- 文本支持 UTF-8、带 BOM 的 UTF-16 和 GB18030；Markdown 仅渲染常见标题、列表、加粗和行内代码，不加载图片、链接、原生 HTML 或远程资源。CSV/TSV 最多预览 60 行 24 列。JSON 尝试格式化，XML、HTML、SVG 和脚本文件都只作文本读取，高亮不是执行。
- PDF 通过 Qt PDF/PDFium 生成页面位图。预览读取最多 64 MiB 的快照，翻页期间可以移动或重命名源文件。暂未支持密码输入、交互式链接或表单。Office 预览读取 DOCX 正文或 XLSX 的工作表名称及内置 `sheet1.xml` 前 60 行。旧 `.doc`/`.xls` 暂未支持预览。
- 图片仅显示静态首帧；可读出基础 EXIF（不读位置）。视频、音频只会在点击“加载本地媒体”后交给 Qt 多媒体进行解码。播放器使用本地文件设备，限制 FFmpeg 嵌套协议；是否可播取决于 Qt、FFmpeg 插件及系统环境。不支持流媒体/播放列表。建议只预览来源可信的媒体和 PDF，此模块不是对第三方解析器的隔离沙箱。
- 批量清单记录选中项目（目录只记录元数据，不递归）并附文件 SHA-256。输出是 UTF-8-BOM CSV，前置单引号用于避免电子表格把类似公式的文件名直接解释成公式；它不是简单的可逆文件清单。
- 归档支持 ZIP。选择一个新的输出 ZIP 文件名；解压时选择一个不存在的目录。解包前检查整个文件清单；写入同卷临时目录并通过大小/CRC 校验才发布。在 Windows，目标文件/目录已存在时发布失败，不覆盖。
- 图像批量转换支持 PNG、JPEG、WEBP、BMP 和 TIFF；Pillow 不可用时不执行。JPEG/BMP 的透明部分填白，EXIF 不输出。每个输出不覆盖，先生成同一批再发布；发布时如果目录里出现冲突，可能留下先前已写入的部分结果。

## ZIP 安全限制

- 拒绝绝对路径、反斜杠、盘符、`..`、NTFS 备用数据流、Windows 保留名、隐式目录冲突、大小写/Unicode 正规化冲突、加密条目、软链接、重解析点和特殊文件。
- 中央目录 32 MiB、20,000 条、64 层、单个文件 4 GiB、总量 8 GiB、压缩比上限。ZIP 读取使用 Python 标准库，不调用外部程序。创建 ZIP 也检查这些约束。
- 不从可疑的共享目录执行敏感操作：该模块使用常规路径 API，不对抗拥有目标目录写权限的其他进程同时替换父目录的情况。
- Linux 测试平台上的退化路径保留无覆盖语义，但文件系统发布错误可能留下部分新建输出。Windows 仍需实测 FAT/exFAT、SMB 和 Win32 长路径边界。

## 依赖与验证

- [Python zipfile](https://docs.python.org/3/library/zipfile.html)、hashlib、csv 均使用标准库。
- [Pillow](https://github.com/python-pillow/Pillow) 用于图像转换及 EXIF 读取。
- [Qt for Python](https://doc.qt.io/qtforpython-6/) 提供 UI、图片读取和媒体播放器；[Qt PDF 许可说明](https://doc.qt.io/qt-6/qtpdf-licensing.html) 包含 PDFium 等组件的许可信息。
- `python -m unittest discover -s tests -p test_batch.py -v`。使用临时目录覆盖中文 ZIP 往返、空目录、覆盖保护、路径检查、链接拒绝、CRC 异常、资源限制、清单 SHA-256/公式处理、图像转换。Linux Qt offscreen 验证代码、Markdown（不渲染外链图片）、CSV、DOCX、图像旋转、PDF 翻页、WAV 时长读取，未查验真实声卡及 Windows 编解码器。
