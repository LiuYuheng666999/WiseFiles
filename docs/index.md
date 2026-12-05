# 本地搜索索引

## 使用

1. 选中需要搜索的目录（支持选择多个**互不重叠**的索引根）。首次后台生成快照，然后处理该目录中的变更。不要为了搜索一个下载目录而索引整个系统盘。
2. 输入多个词时要求全部命中；双引号将其中的内容作为一整段，例如 `预算 "开题报告"`。按扩展名、分类、目录、时间、大小缩小范围。百分号和下划线是普通字符。
3. 暂停时可继续从最后一次已发布的索引查询；恢复可继续生成快照。移除根目录只更新索引库，不修改磁盘文件。
4. 若需要修复损坏索引，先完全退出程序，将索引库同名的 `-wal`、`-shm`、`-journal` 一起移到备份位置，然后再启动并重新指定索引目录。开发者可在没有任何打开连接时调用 `Index.preserve_damaged_database` 备份缓存。

## 数据库

| 表 | 内容 |
|---|---|
| `roots` | 索引根路径、平台规范化路径键、排除子树 JSON、系统项策略、上次发布快照时间 |
| `entries` | 每个索引根中的条目，含原始路径、折叠文件名、大小、创建/修改时间、扩展名、是否目录、类型分类 |
| `names_fts` | 可用时使用 SQLite FTS5 trigram 外部内容表；由 SQL 触发器同步；列内容来自 entries，不索引文档正文 |
| SQLite `temp.pending`、`temp.failed` | 单次扫描的文件型临时表；前者分批写入结果，后者保存发生权限/I/O 错误的子树 |

数据库使用 WAL，让查询继续读取上次提交的快照。遍历只读取元数据，不上传也不打开文件正文。首次遍历单线程进行，避免对机械盘同时发起大量随机读；扫描分批写入 SQLite，结果查询有分页上限。取消或根目录打不开时保留原索引；单独一个目录失败时保留这个子树的旧行并报告错误，不把它误判为已删除。排除的目录、系统项以及符号链接/重解析点不遍历。索引文件本身及其 SQLite 辅助文件不进入结果。浏览和后续文件操作应重新验证搜索结果，不能把索引当作文件存在或授权的证明。

文件名按 Unicode casefold 折叠。三字符起走全文索引；更短的词或缺少 FTS5 的 SQLite 走 SQL 字面匹配；通配符不作为正则。Windows 上的目录比较采用默认 Windows 大小写习惯；不支持在启用每目录大小写敏感的 NTFS 目录内区分仅有大小写差异的条目。Windows 优先使用出生时间，Python 3.11 回退为 Windows 的 `st_ctime`；无出生时间的其他平台也使用 `st_ctime`（它在 POSIX 上一般是状态变更时间）。大小是逻辑字节数，不是分配空间。

### 增量更新和 NTFS 路线取舍

- [watchdog 的 Windows 后端](https://github.com/gorakhargosh/watchdog/blob/master/src/watchdog/observers/read_directory_changes.py) 复用 [ReadDirectoryChangesW](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-readdirectorychangesw)。订阅后生成首个快照，再消费防抖队列；移动会处理源路径和目标路径。变动时只刷新该文件或该子树，不为每次搜索扫描磁盘。
- 当无法启动监听时使用低频轮询。原生监听也低频校准，以补偿休眠、变更缓存溢出和关闭程序期间的变更。轮询默认 120 秒，十万条及以上索引范围至少 10 分钟；原生监听校准至少 30 分钟。间隔还会根据上次扫描耗时增加，避免慢 HDD/网络盘长期连续扫描。单次事件积压超过 4096 个路径会合并为一次校准。
- [NTFS USN Journal](https://learn.microsoft.com/en-us/windows/win32/fileio/change-journals) 是后续全卷优化方向，不属于本版。用 [FSCTL_READ_USN_JOURNAL](https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_read_usn_journal) 涉及卷句柄、记录版本解析、文件引用号到路径的映射、双向重命名和持久化 USN 游标；日志回卷或更换时需要重新校准。没有在 Windows 调通之前不引入默认提权或依赖卷专有结构。
- [Everything SDK](https://www.voidtools.com/support/everything/sdk/) 可作为检测到现有客户端后的可选外部查询，不作为核心依赖。 [Windows Search](https://learn.microsoft.com/en-us/windows/win32/search/-search-3x-wds-qryidx-overview) 的系统服务和覆盖范围不由本软件控制，不替代自管根目录索引。
- [SQLite FTS5](https://www.sqlite.org/fts5.html) 由 Python 内置 sqlite3 使用，不依赖部署 SQLite 服务。没有 FTS5 时工作，但大型目录的短词或无索引匹配更慢。

### 代码调用

```python
from wise.index import Index

idx = Index("index.sqlite3")
report = idx.scan(root, exclude=("缓存", "备份"), ignored_system=True)
results = idx.search("报告 完稿", ext="pdf", min_size=4096, sort="mtime",
                     descending=True, limit=100, offset=0)
watch = idx.watch(root, on_update=lambda report: print(report["error_count"]))
# on_update 在后台线程中调用，Qt UI 需通过信号队列转发。
idx.pause()
idx.resume()
watch.stop()
```

`scan` 和 `rebuild` 可传入 `threading.Event` 或无参数取消回调；`progress(count)` 接收当前扫描计数。也可用 `apply_changes(root, paths)` 注入已知历史变动。移除索引根或更改监听配置前先停止其旧 watcher。仅观察有权访问的目录；UNC 路径的实时事件取决于 SMB 服务端实现。

## 验证

Linux 云环境、Python 3.12、SQLite 3.53.1。分别启用 watchdog（Linux inotify）及省略 watchdog（轮询）运行 `python -m unittest discover -s tests -p test_index.py -v`，12 项均通过，覆盖中文/符号文件名、筛选和排序、分页、增量变化、取消/暂停、根目录掉线、局部权限错误、链接、排除项和数据库恢复触发器。尚未在 Windows 实机验证 ReadDirectoryChangesW、SMB、HDD 或卷重连。

实际文件系统基准在 Linux tmpfs 创建空文件：按 1,000 个文件每目录分组，文件名类似 `报告_0050_0545.txt`。文件创建时间单独计时，不计入索引；含 100,000 个文件的首次快照耗时 1.52 秒，后续扩大到 1,000,000 个文件进行完整校准耗时 15.87 秒，均无条目错误。百万档选取指标：精确文件名查询中位数 1.42 毫秒，限定前缀的字面查询中位数 13.16 毫秒，双字符查询前 250 条中位数 0.72 毫秒；进程峰值常驻内存约 23 MiB。SQLite 文件约 843 MiB（依路径长度、数据库页复用和 FTS 内容变化），另需为 WAL 和扫描临时表预留磁盘空间。以上不是 Windows 实机、SSD 或机械盘数据，不作真实性能承诺。

可在项目根目录用以下脚本复测（仅创建并清理临时目录，不接触个人文件；百万档需要超过一百万个可用文件节点以及充足磁盘空间）：

```python
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from wise.index import Index

with TemporaryDirectory(prefix="wisefiles-index-") as tmp:
    root = Path(tmp) / "fixture"
    root.mkdir()
    idx = Index(Path(tmp) / "bench.sqlite3")
    for low, high in ((0, 100), (100, 1000)):
        for folder in range(low, high):
            parent = root / f"{folder:04}"
            parent.mkdir()
            for n in range(1000):
                (parent / f"报告_{folder:04}_{n:04}.txt").touch()
        t = perf_counter()
        report = idx.scan(root)
        print(report["count"], "scan seconds:", round(perf_counter() - t, 3))
        assert report["count"] == high * 1001 and not report["error_count"]
        for query in ("报告", "报告_0050", "报告_0050_0545"):
            samples = []
            for _ in range(20):
                t = perf_counter()
                assert idx.search(query, limit=100)
                samples.append((perf_counter() - t) * 1000)
            print(query, "median ms:", round(median(samples), 3))
```
