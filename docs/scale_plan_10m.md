# 生产级「千万帧」内存与加载改造方案

> 用户 2026-10-03 明确：**往生产千万帧方向改造，稳定且加载快**。本文件是待执行的方案（尚未动手）。
> 现状依据为 2026-10-03 在服务器 10.2.248.34 上的实测。

## 一、背景与实测证据（2026-10-03）

东南亚项目导入 59.1 万新帧后，底库达 **90.2 万帧**，随后出现内存吃紧：

| 指标 | 实测值 |
|---|---|
| 服务进程 RSS | **22,835 MB** |
| 机器内存 | 31,865 MB，**可用仅 ~5 GB** |
| swap | 2,047 MB **全满** |

`GET /api/perf_stats` 与隔离进程探测得到的分解：

| 组成 | 大小 | 可否节省 |
|---|---|---|
| FAISS `IndexFlatIP`（90.2 万 × 1152 维 float32） | **3,964 MB** | ❌ 本机 faiss 版本不支持 mmap（已实测，见下） |
| 逐帧检测记录 `detections_cache`（**全项目** 144 万条） | **~4 GB** | ✅ 可省，且**随帧数线性增长** |
| 模型（SigLIP + YOLO/YW/闭集/细分类） | ~3 GB | ❌ 必需 |
| `metadata.json`（416 MB JSON）+ `clips.json`（53 MB） | ~1.5 GB | ✅ 可落库 |
| PyTorch/CUDA 上下文 + 内存碎片 + 其他 | ~9 GB | 部分，靠重启/回收 |

**关键实测（mmap 不可用）**：

```
faiss.read_index(p, faiss.IO_FLAG_MMAP)    -> 类型 IndexFlat，但 RSS 仍涨到 4,005 MB（等于全量读入）
faiss.read_index(p, faiss.IO_FLAG_MMAP_IFC) -> AttributeError: 该版本无此常量
```

单帧检测记录内存实测（按代码真实结构合成，递归测算）：每帧 6 框 ≈ 2.6 KB、10 框 ≈ 3.5 KB、15 框 ≈ 4.5 KB。
→ 144 万条 ≈ 3.5~4.7 GB，**且每次检测新帧就往上加**（东南亚还要再加 43 万条 ≈ +1.5 GB）。

**根因**：每帧的检测框（Python 里每个 float 24 字节、每个 list 56+ 字节）**永久常驻内存**，全项目不区分冷热；
向量索引与 metadata 也是全量常驻、启动时一次性反序列化。三者都随帧数线性增长。

## 二、目标

- **千万帧（10M+）** 单项目可稳定运行：内存**不随帧数线性增长**，或增长极缓。
- **加载快**：冷启动从现在的「几十秒~几分钟」降到**秒级**。
- **不减功能、不降质量**：搜索 / 人工审核 / 播放器 bbox / 段级判定 全部不变。
- 迁移幂等、可回滚。

## 三、改造方案（分阶段，每阶段可独立上线、可回滚）

### P0 —— 检测记录落库 + 内存 LRU（收益最大，优先做）
- 存储换 **SQLite**（WAL 模式）或 LMDB：`detections(project TEXT, frame_id INT, nbox INT, payload BLOB, PRIMARY KEY(project,frame_id))`。
- `payload` 用 `numpy.float32` / `struct` **紧凑序列化**（替代 Python 嵌套 list：每个 float 24B → 4B，预计再省 60%+）。
- 内存只保留 **LRU 缓存**（如最近 5 万帧），冷帧按需读库。
- 把读写入口收敛成 `get_detections(project, fid)` / `put_detections(project, fid, rec)`，替换所有直接访问
  `A.detections_cache` 的位置（检测写入、播放器 `/api/detections`、审核、判定读取）。
- **预期**：RSS −4 GB，且**不再随帧数增长**。

### P1 —— 向量索引分片 / 按需加载
- 本机 faiss 不支持 mmap（已实测）→ 选一条：
  - **a. 分片**：每 N 帧（如 100 万）一个 `index_<shard>.faiss` + shard 元数据表；搜索只加载命中 shard（faiss `IndexShards` 或应用层路由）。
  - **b. 换支持 mmap 的 ANN 库**：`usearch` / `hnswlib`（均支持文件映射），或自建 `np.memmap` 的 float32 矩阵 + IVF 分段检索。
- **预期**：冷启动不再一次性 3.9 GB；千万帧可扩展到 40 GB+ 而不爆内存（按需换入）。

### P2 —— metadata 落库
- `metadata.json`（416 MB）→ SQLite 表（`id, filename, path, url, frame_index, timestamp, video_source, src_dir, directory_chain`）。
- 按需查询 + 分页；启动只建连接。
- **预期**：冷启动分钟级 → 秒级；内存 −~1 GB。

### P3 —— 模型生命周期与碎片
- 模型卸载后 `gc.collect()` + `torch.cuda.empty_cache()`；避免反复 load/unload 造成 CUDA 分配器碎片。
- 在流水线**阶段间隙**做一次进程回收（或定期重启），回收碎片。

## 四、验收口径

1. **千万帧项目**：服务 RSS < 12 GB；冷启动 < 10 s；语义搜索 P99 不劣化；审核/播放 bbox 正常。
2. **现有 90 万帧项目**：RSS 从 22 GB 降到 ~14 GB。
3. **迁移幂等**：旧 JSON 只读兜底，可反复重跑。

## 五、风险与回滚

- 风险：**中高**（触及检测写入/读取全链路）。
- 做法：新存储层带开关 `AD_DET_STORE=json|sqlite`；先 **dual-write**（两写），验证一致后再切读，最后才停写旧格式。
- 回滚：切回 `AD_DET_STORE=json` 即可；改动前备份 `workspace/detections_cache.json`、`index_store/<项目>/clips.json`。
- 上线流程按 AGENTS：本地改 → `py_compile` → 服务器解释器校验 → 备份 → 部署 → 立刻验证 → 出问题马上回退。

## 六、明确不做（属于「削质量换内存」，与质量优先口径冲突）

- 降 `FEAT_DIM`（1152）或把索引压成 fp16/int8 —— 会影响检索质量。
- 降 VLM token 预算、砍定向重问 —— 明令禁止。

## 七、配套：导入期间与 VLM 判定串行（运维 + 根治）

**2026-10-03 踩到**：大导入的向量化跑到一半会断——因为平台自动巡检在此期间拉起 VLM 判定，
而 `ensure_vlm()` 里有一句「VLM 加载前**无条件卸载** SigLIP」（`free_siglip()`，**不打日志**），
向量化循环遇到 `siglip_model is None` 就 `break` 收工。实测导入只做到 3,680 帧就"完成"。

- **本次绕法（运维手段）**：`tools/_import_sea_quiet.py` —— 导入期间把 `auto_ingest.json` 里该项目的
  `enabled` 置 false（暂停自动判定），跑完在任何退出路径恢复 true（并留 `.bak`）。
- **根治（待做）**：在仲裁层做"导入/向量化期间屏蔽 VLM 任务"，而不是靠运维手动停。
  属 AGENTS/STATE 里挂着的「GPU 仲裁层待修」，高风险，需先取证再动。

---

## 八、实施进度（2026-10-07）

**P0 已部署并验证通过（用户 2026-10-07 "部署"）。**

### 实测效果（东南亚项目，索引已加载）

| 指标 | 改造前 | 改造后 |
|---|---|---|
| 服务进程 RSS | **22.8 GB** | **12.3 GB**（省 ~10.5 GB） |
| 机器可用内存 | 5 GB / swap 满 | **15.7 GB** / swap 满 |
| 检测记录 | 全项目全量常驻内存，随帧数线性涨 | **SQLite 1,018 MB + 内存 LRU 5 万帧**（不再随帧数涨） |

迁移：1,441,273 条 / 38.3 秒（各项目条数与老 JSON 逐一核对一致；东南亚 902,166 ✅）。


新增/改动（均已上线）：
| 文件 | 改动 |
|---|---|
| `det_store.py`（新增，顶层） | **检测记录存储层**：SQLite(WAL) 落盘 + 内存 LRU。对外做成"像原来的 dict-of-dict"（`store[项目]` / `.get(帧号)` / `[帧号]=记录` / `len()` / `.items()`），app.py 调用点几乎不用改。`migrate_from_json()` 把老 JSON 幂等灌库。 |
| `app.py` | ① 检测缓存初始化分支：`AD_DET_STORE=sqlite` 时用 `DetStore`（DB = `workspace/detections.db`），默认 `json` = 老行为；② `_persist_detections()` 在 SQLite 模式只 flush；③ 修 `/api/get_all_detections`（DetStore 不能直接 JSON 序列化）；④ **新增 `/api/detections?project=&fids=1,2,3`（按帧批量取，最多 512 帧）**。 |
| `tools/_migrate_det_to_sqlite.py` | 一次性迁移工具（**必须停服务跑**）。 |
| `tools/_enable_det_sqlite.sh` | 启用脚本：停服务 → 迁移 → **迁移成功才装开关** → 起服务（失败则保持老模式，绝不出现"启用后检测全空"）。 |
| systemd drop-in `detstore.conf` | `Environment=AD_DET_STORE=sqlite`。回滚：删掉它 + `daemon-reload` + 重启。 |

上线实测（都已通过）：
- 服务器解释器 `py_compile` OK
- 存储层单测（读写 / 合并写 / 重开持久化 / `migrate_from_json` / LRU 上限）OK
- **读路径**：`/api/detections?fids=...` 命中真实框 ✅
- **写路径端到端**：mapillary 帧 0 原本无记录 → 跑真实检测 → 重开库确认**真落 SQLite** ✅
- 语义检索正常（code=200，5.0s）

（历史：部署前先以 `AD_DET_STORE` 默认 json 上传并重启，确认老路径功能不变，再启用开关。）

**✅ 第二步（前端）也已完成（2026-10-07）**：`front.html` 从"一次性拉全量"改成**按帧批量拉取**。

- 新增 `ensureDetectionsFor(fids)`：只拉需要的帧，512 帧一批，单飞 + `detRequested` 集合防重复请求；
  换项目整块作废（`detCacheProject`）。`cachedDetections[fid] = null` 表示"后端确认该帧无框"，避免反复重拉。
- 新增 `ensureDetectionsForItems(items)`、`invalidateDetections(fids)`（重新检测后作废该批缓存）。
- 前端调用点全部改完：批量检测 4 处（复用判断）、列表回填 1 处、缓存失效 3 处、
  **三个播放器（全屏 / 审核 stage / 评测 stage）+ 放大查看器**改为"按当前帧拉取，回来重画"。
- 旧的 `detectionsDirty / detectionsLoadedFor / detectionsLoadingPromise` 已全部移除（`ensureDetectionsLoaded`
  留成空壳仅为兼容）。

验证：`node --check` 对 10 个内联 script 块全过；**浏览器内实测**——新函数均已定义、
`/api/detections` 返回 200 且命中真实框（帧 0：10 个框、1280×520 坐标空间）、
无框帧记为 `null`、二次调用 **0 次请求**（命中缓存）、切项目缓存整块作废。

**⚠️ 兼容性提醒**：`tools/` 下 5 个维护脚本（`_clean_light_cavity.py` / `_find_light_sign_overlap.py` /
`_probe_light_cleanup_scope.py` / `_probe_player_boxes.py` / `_probe_wh_mismatch.py`）直接遍历并**原地改** `A.detections_cache`，
在 SQLite 模式下原地改不会写回库 —— **跑这些脚本必须 `AD_DET_STORE=json`**（或后续给它们加显式落库）。

**建议的上线步骤（可回滚）**：
1. 备份 `workspace/detections_cache.json` + `app.py`
2. 传 `app.py` + `det_store.py`（此时开关还是默认 json，**行为不变**）→ 重启 → 确认功能正常
3. 等一个空窗：停服务 → `AD_DET_STORE=sqlite` 跑一次迁移（`migrate_from_json`）→ 起服务 → 核对
   `len(store[项目])` 与 JSON 条数一致、RSS 明显下降
4. 出问题：删掉 `AD_DET_STORE` 这个 drop-in → 重启即回到 JSON 模式

---

**当前状态（2026-10-07）**：P0 代码已完成并验证，**待部署**（见第八节）。东南亚大流水线已跑完
（90.2 万帧检测 + 21,025 段全判，三方对账一致），GPU 已空闲，随时可开窗口。
