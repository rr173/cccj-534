# 可重开的本地 PMTiles 瓦片编辑工作区

在 `pmtiles.patch`（把一批更正交付成另一份固定 PMTiles 档案）之外，本任务新增了一个
**可重开、带版本与快照、支持在线整理历史并真正回收磁盘** 的本地瓦片编辑工作区。

- 实现位置：`python/pmtiles/pmtiles/workspace.py`（标准库 + 同包 `pmtiles.tile` /
  `pmtiles.patch` 的 v3 解析，无第三方依赖）。
- 兼容导入名：`pmtiles.workspace`、`pmtiles.tileworkspace`，以及顶层包
  `tileworkspace`（`/workspace/tileworkspace/`，自动把 `python/pmtiles` 加入
  `sys.path`）。
- 命令行：`python -m pmtiles.workspace ...`、`python -m tileworkspace ...`，或
  可执行文件 `python/pmtiles/bin/pmtiles-workspace`（已加入 `setup.py` 的 scripts）。

## 核心语义（与任务条款一一对应）

| 任务要求 | 实现 |
| --- | --- |
| 关联内容固定的 PMTiles v3 底图，原文件不改动 | 底图以 `O_RDONLY` 打开并按字节区间读取；打开时记录并校验 SHA-256、大小、`tile_type`、`tile_compression`；任何写入都只发生在工作区目录 |
| 一个 Python 进程管理、同时服务多个调用者 | 进程内 `TileWorkspace` 线程安全（提交串行化，快照读取无锁并发）；另提供 `ThreadingHTTPServer` 与 `WorkspaceClient`，一个进程服务多个 HTTP 调用者 |
| 一次提交替换/新增/撤下多个 XYZ，整批生效，返回递增版本号 | `commit(changes)` 先全部规范化与校验（坐标合法、批次内坐标不重复、可选 SHA-256 校验），再落块、写不可变版本记录、更新指针；版本从 1 单调递增，`0` 为底图初始版本 |
| 使用档案实际存放的瓦片字节，沿用底图类型/压缩 | 底图瓦片按目录中的 offset/length 原样 `pread`（不做解压/转码）；提交字节原样作为“已存放字节”保存；`info()` 暴露底图 `tile_type`/`tile_compression` |
| 读已提交版本：未改坐标用底图，撤下坐标缺失 | 版本视图 = 底图 + 该版本为止的变更折叠；`put` 返回块字节，`remove`/不存在返回 `None` |
| 只读快照可随时读该版本任意坐标（含从未读过的） | `open_snapshot(v)` 打开时即解析并固定整幅覆盖视图，登记块引用；快照存活期间视图与块不受后续提交/整理影响 |
| 指定已提交版本为保留起点，在线整理旧历史 | `set_retention_start(v)` 原子持久化检查点清单与指针；`compact(v)` 同步整理，`start_compaction(v)` 后台线程整理并返回 `CompactionJob`；HTTP 为异步作业 |
| 整理后起点及以后各版可新开快照；更早版本新开明确报过期 | 检查点清单 + 保留的增量记录覆盖 `[C, head]`；`v < C` 新开快照抛 `VersionExpired`（HTTP 410，`code=version_expired`） |
| 已打开的旧快照继续读原版本 | 快照持有视图与块 pin（并惰性持有块文件 fd），GC 活集包含所有打开快照的引用 |
| 保留起点不倒退 | 重复设置更早版本默认返回 `advanced=False` 且保持现值；`strict=True` 抛 `RetentionRegression` |
| 整理期间旧快照可读、整理开始后的合法批次在结束前确认 | GC 仅在短临界区内持有元数据锁（2048 文件级整理约 0.15 s）；提交只在该临界区排队，快照读取完全不取工作区锁；验收脚本在整理期间用 4 线程连续读两个旧快照（实测 1307 轮） |
| 整理不改变任何已确认版本的瓦片 | 整理只删除检查点之前的版本记录与无引用块、重写检查点清单；保留版本的块字节永不被改写（内容寻址，按 SHA-256 命名） |
| 进程突然退出（含最后一截半写）后，已确认提交/起点保留 | 所有持久化都是“临时文件写全 + fsync + `os.replace` 原子改名 + 目录 fsync”；提交仅在版本记录原子落盘后返回；重开时扫描连续版本链、清理 `*.tmp/*.part`、以版本记录为真相恢复 head 与检查点并收敛 GC |
| 空间实际收回（2048×64KiB 场景 ≤ 32 MiB，含临时文件与仍打开旧文件，底图除外） | 块按内容寻址、逐块 GC；该场景整理后工作区实占 **≈ 2.15 MiB**（目录块口径），GC 回收 126 MiB；度量见 `measure_workspace_disk()`（目录 `st_blocks` + `/proc/<pid>/fd` 中已删除打开文件块） |

## 磁盘布局

```
<root>/
  lock                         # flock，保证同一工作区只有一个管理进程
  workspace.json               # 格式版本 + 底图描述（路径/大小/SHA-256/类型/压缩）
  state.json                   # head/checkpoint 指针（冗余；恢复以 versions/ 为准）
  versions/v000000000001.json  # 不可变批次记录（changes: put{blob,sha256,length} | remove）
  versions/v000000002032.json
  blobs/ab/<sha256>.tile       # 不可变瓦片字节（内容寻址；临时文件为 .*.tmp）
  checkpoints/c000000002032.json  # 检查点 C 的完整覆盖视图（坐标 -> put/remove）
  tmp/                         # 通用临时文件
```

崩溃恢复规则：

1. 取得 `flock`（进程死亡后内核自动释放）；
2. 删除所有 `*.tmp` / `*.part` / `.tmp-*` 残片；
3. 扫描 `versions/v*.json` 并校验格式；无检查点时要求版本链从 1 连续；有检查点 C 时要求
   `[max(C,1), head]` 完整（C=0 表示底图），head 取最新版本记录（state 指针可能落后一笔）；
4. 读取/回退扫描 `checkpoints/c*.json` 得到保留起点，加载其完整视图；
5. 执行一次收敛 GC（清掉崩溃前未删完的旧记录/孤儿块），重写 `state.json`；
6. 之后可正常读取、提交、再次整理。

未确认的提交可能因“版本记录已落盘但响应丢失”而存在（恢复后成为正式 head 的一部分），
也可能只剩临时残片被清理；两种结果都完整可用，符合题目“可生效或舍弃，结果须完整”。

## Python API

```python
from pmtiles.workspace import TileWorkspace, VersionExpired

ws = TileWorkspace.open("/path/to/base.pmtiles", "/path/to/workspace")
# 也可直接 TileWorkspace(base_path, root_dir)；别名 Workspace / TileEditWorkspace

# 一次批次：多个坐标，put 给“档案存放形态”的瓦片字节，remove 为撤下
v = ws.commit([
    {"z": 8, "x": 100, "y": 200, "action": "replace", "data": tile_bytes},
    {"z": 8, "x": 101, "y": 200, "action": "add",     "data": new_tile_bytes},
    {"z": 8, "x": 102, "y": 200, "action": "remove"},
])
assert v == 1 and isinstance(v, int)

# 任意已提交版本直接读；未改坐标回底图，撤下/不存在 -> None
raw = ws.get_tile(v, 8, 100, 200)

# 只读快照：固定版本，关闭前可读任意坐标
snap = ws.open_snapshot(0)          # 0 = 底图初始版本；不传则为当前 head
try:
    b = snap.get_tile(8, 100, 200)  # 精确的已存放字节
finally:
    snap.close()                    # 也支持 with

# 管理员：保留起点 + 在线整理
ws.set_retention_start(2032)        # 单调；更早版本默认 no-op，strict=True 抛 RetentionRegression
report = ws.compact(2032)          # 同步整理，返回删除/回收统计
job = ws.start_compaction(2032)    # 后台线程；job.wait(timeout) / job.status / job.to_dict()

# 整理后
ws.open_snapshot(2032)             # 起点及以后 OK
try:
    ws.open_snapshot(1)            # 早于起点 -> VersionExpired
except VersionExpired:
    ...
```

`commit` 的入参非常宽松：`TileChange` 对象列表、dict 列表；dict 坐标可用
`z/x/y`、`zxy=[z,x,y]`（或 `"z/x/y"`）、`coord`/`xyz`；动作词支持
`put/replace/add/update/set/write/...` 与 `remove/delete/drop/retract/...`；
字节键支持 `data`(bytes)、`data_b64`、`b64`、`data_hex` 等；可带 `sha256` 做提交前校验。
单坐标便捷方法：`put_tile(z,x,y,data)`、`remove_tile(z,x,y)`。

其他常用：`ws.info()`、`ws.list_versions()`、`ws.version_info(v)`、
`ws.list_snapshots()`、`ws.disk_usage()`、`ws.close()`（支持 `with`）。

## HTTP API（一个 Python 进程服务多个调用者）

启动：

```bash
python -m pmtiles.workspace serve \
  --base /path/to/base.pmtiles \
  --root /path/to/workspace \
  --host 127.0.0.1 --port 8765 \
  --ready-file /tmp/ws-ready.json
# 端口传 0 时由内核分配，就绪行打印 TILE_WORKSPACE_READY {"url": "...", "port": ...}
```

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查 + head/checkpoint |
| `GET /api/v1/info` | 底图类型/压缩、head、checkpoint、版本列表、快照数 |
| `GET /api/v1/versions` | 版本号列表 |
| `POST /api/v1/commit` | body `{"changes":[{z,x,y,op,data_b64|data_hex,sha256?}]}` → `{"version":N}`（201） |
| `POST /api/v1/snapshots` | body `{"version":V}`（可省略）→ `{"snapshot_id","version"}` |
| `GET /api/v1/snapshots/<id>/tile/<z>/<x>/<y>` | 原始瓦片字节；缺失返回 404 `tile_missing`；过期返回 410 |
| `DELETE /api/v1/snapshots/<id>` | 关闭快照 |
| `GET /api/v1/tiles/<v>/<z>/<x>/<y>` | 直接读某版本坐标 |
| `POST /api/v1/admin/retention` | `{"version":C,"strict":false}` |
| `POST /api/v1/admin/compact` | `{"checkpoint":C,"wait":false}` 异步作业（202）；`wait:true` 同步返回报告 |
| `GET /api/v1/admin/jobs/<id>` | 作业状态 `running/done/error` 与报告 |
| `GET /api/v1/disk` | 工作区磁盘度量 |

Python 客户端（仅标准库）：

```python
from pmtiles.workspace import WorkspaceClient
c = WorkspaceClient("http://127.0.0.1:8765")
v = c.commit([{"z":8,"x":1,"y":2,"action":"put","data":tile_bytes}])  # bytes 自动 base64
s = c.open_snapshot(0)
data = s.get_tile(8,1,2)      # 缺失返回 None
s.close()
job = c.compact(2032, wait=False)
report = c.wait_job(job["job_id"])
```

错误体统一为 `{"error":{"code":...,"message":...}}`，常见码：
`invalid_batch`(400)、`invalid_coordinate`(400)、`version_not_found`(404)、
`tile_missing`(404)、`version_expired`(410)、`retention_regression`(409)、
`workspace_locked`(409)。

## 自检脚本（可直接复现题目验收场景）

```bash
# 67 项检查：2048 次 64KiB 覆盖、两个旧快照跨整理存活/可读、
# 检查点 2032、整理中批次 v2049、过期语义、32MiB 磁盘上限、HTTP 并发、线程竞争
python3 /workspace/verify/run_acceptance.py

# 33 项检查：SIGKILL 杀 HTTP 服务（提交流中 / 整理中）、flock 互斥、
# 重开后已确认提交与检查点逐字节保留、残片清理、重启续作、SIGTERM 优雅退出
python3 /workspace/verify/run_crash.py

# 包内 unittest（48 项，含新增 test_workspace.py 的 6 项）
cd /workspace/python/pmtiles && PYTHONPATH=. python3 -m unittest discover -s test -p 'test_*.py'

# 另有 verify/run_http_disk.py：把题目最后的 2048×64KiB 场景完整跑在 CLI
# HTTP 子进程上，并用 /proc/<server-pid>/fd 做跨进程磁盘口径核算。

# 一键运行全部四套检查（单元 + 验收 + 崩溃 + HTTP 磁盘）：
bash /workspace/run_checks.sh
```

最近一次在本容器的实测结果：验收 67/67、崩溃 33/33、全包 48/48 通过；
2048 场景整理完成时工作区实占 **2.148 MiB**（预算 32 MiB），整理回收 126 MiB，
整理本身约 0.15 s；崩溃演练中 kill 时客户端已确认 79 笔、重开 head=80
（含一笔响应丢失但已落盘的在途提交），79 笔已确认瓦片逐字节一致。
