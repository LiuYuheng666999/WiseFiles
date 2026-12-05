# 照片检索

在「照片检索」选择相册，点击「后台继续建库」。界面分别显示已发现、已建库、待处理、失败或跳过以及离线数量。点击「停止」可暂停，已处理的批次会保留。

输入「蓝色帐篷旁边的雪山」一类描述，点击「搜索已建库」。结果按相似度排列，最多展示 100 条。选中一行可预览，双击可定位原文件。字节相同的照片会折叠成一条，选中后可用「打开其他位置」选择任一原文件。

输入框旁的「中文转英文」默认关闭。开启后，含中文的描述会先用本机的 Argos 中文到英文模型翻译，检索结果会显示使用的英文描述。原输入仍可编辑，纯英文直接检索。翻译仅使用搜索词，照片向量缓存可继续复用。本机翻译模型单独存放在 `%LOCALAPPDATA%\WiseFiles\EmbeddingGemma2\translation\translate-zh_en-1_9`，推理在同一个本地 Python 环境中通过 CTranslate2、SentencePiece 和 OpenCC 完成。

工具为所选目录及子目录保存文件清单。每批最多处理 300 张待建库照片，继续建库时承接已有进度。支持 JPEG、PNG、WebP、BMP、TIFF、GIF 和 AVIF，单文件上限 64 MiB。模型最近一次使用后可保留五分钟。文件清单和向量缓存保存在本机应用数据目录。

## 运行环境

照片检索使用 Google 的 [官方 EmbeddingGemma 2 权重](https://huggingface.co/google/embeddinggemma-2/tree/f9972ac22e696a105c482202646979e33e4b5a1e)。文件快速检索工具通过单独的本地 Python 进程运行模型，向量推理离线进行，图片和搜索词通过本机管道传递。每张图的 [视觉预算](https://gemma.ai/models/embeddinggemma/multimodal/#customizing-image-processing-parameters) 为 70，照片向量维度为 768。支持 BF16 的 CUDA 设备使用 BF16，其他设备使用 CPU FP32。

在新的 Windows 电脑上使用照片检索时，可通过 PowerShell 准备单独的 Python 3.12 环境和固定版本的模型。已有 NVIDIA PyTorch 环境时可在建环境时加 `--system-site-packages` 并按现有 CUDA 版本安装对应的 Torchvision。

```powershell
$gemma = Join-Path $env:LOCALAPPDATA 'WiseFiles\EmbeddingGemma2'
py -3.12 -m venv (Join-Path $gemma 'runtime')
$python = Join-Path $gemma 'runtime\Scripts\python.exe'
& $python -m pip install 'transformers==5.25.1' 'sentence-transformers==6.3.0' 'torchvision==0.26.0' Pillow
$hf = Join-Path $gemma 'runtime\Scripts\hf.exe'
& $hf download google/embeddinggemma-2 --revision f9972ac22e696a105c482202646979e33e4b5a1e --local-dir (Join-Path $gemma 'model')
Get-FileHash (Join-Path $gemma 'model\model.safetensors')
```

官方 `model.safetensors` 的 SHA-256 为 `197a32965d4b1105faf060417baa899e193fb73cd401f42ec9295234d5553d79`。模型和推理环境独立于本工具安装包。
