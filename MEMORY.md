# MEMORY — 跨会话记忆索引（**只放指针，不写正文**）

> 用途：**接续时先读这个**（约 1~2K token，便宜），需要细节再按指针去读 `STATE.md` / `docs/*.md`。
> 做法借鉴 claude-mem 的三层检索（紧凑索引 → 时间线 → 按需取详情，宣称省 ~10× token），
> 但**不接它的服务**（原因见 ⑥）。
> ⚠️ **维护规则**：这里**只写"一行结论 + 指针"**，正文一律留在被指的文档里 —— 否则会变成两份、然后腐烂。
> 新建/更新文档时，顺手在本文件加或改一行即可。

## ① 环境速查

| 项 | 值 | 详情 |
|---|---|---|
| 服务器 | `10.2.248.34`，`/opt/ad_mining`，服务 `ad_mining`（uvicorn `:8009`），nginx `:80` 反代 | AGENTS.md「部署目标」 |
| 本机工作区 | `C:\Users\zhouhuajian\Desktop\prod`（**不是** git 仓库）；仓库在 `Desktop\data_mining` | AGENTS.md |
| 数据根 | 网盘 `/mnt/Data_Platform/zhj_datamining/test`；**索引/元数据在本地 NVMe** `/opt/ad_mining/index_store/<项目>/` | AGENTS.md |
| 跑临时脚本必带 | `AD_CLIP_PICK=8 AD_VLM_THUMB=448 AD_VLM_MAX_PX=768` | AGENTS.md |

## ② 红线（不许碰，详见 AGENTS.md）

- VLM 判定**只认 7B**；非 7B 要人工确认，**不许静默降级**。
- 不许降 token 预算 / 砍定向重问 / 降特征维度 / 降 imgsz / 减每段帧数 —— **质量优先，速度让位于质量**。
- **不许自行部署**（用户说"部署/上线"才动）；部署前先 `cp -p` 备份。
- 大目录操作先预估规模；**别用 `pkill -f`**（会匹配到自己），按 PID 或 `[x]xx` 写法。
- 交接文档可能进 public 仓库：**不许写密码/token/大段业务数据**。

## ③ 已确认结论（**别再重新推导**）

- **2026-10-27｜`clip_judge_status.json` 的 `done` 每轮重置**：一轮 45 分钟写"本轮完成 333 段"，下轮从 0 起 → 会被误读成"总共只判了 11 段"（我连错三次）。**判判定进度只认 `has_vlm=2` 的 total 或 `decisions.undecided`**。
- **2026-10-27｜段级判定实测 7 秒/段**（首判 5.9~8.5s，取帧+摘要 0.4s），≈ **8.2 段/分钟**。61,823 段 → 已判 1,845，剩 59,978 ≈ **5 天**。
- **2026-10-27｜判定门槛 8192MB 撞上索引常驻 = 每 10 分钟重启死循环**：`watchdog_clip_judge.py` 要可用 ≥8G，
  而 `project_cache` 常驻 12.26G（南美 8.3 + 东南亚 4.0）→ 判定永远起不来。**解法是让索引让路（已上线），不是调门槛**。
- **2026-10-27｜判定不碰 FAISS 索引**：判定 = 纯 VLM 推理 + 读 `clips.json`，一次都不查向量 → 释放别的项目索引零代价。
- **2026-10-27｜`_adaptive_flag()` 默认 False**（要环境变量为 1/true 才开），**想做"默认开"不能用它**，否则功能静默失效。
- **2026-10-27｜`assets.image_path` 是相对路径**（更正 10-25 那条已在 ⑥ 记过），查盘上帧要读 `metadata.db` 的 `rec.path`。
- **2026-10-25｜检测实测吞吐 ~10.6 帧/秒**（`[检测计时] 500 帧：YOLO 6s | 词表+闭集 32s | 细分类+数字 6~9s | 合计 43~47s`）。**词表+闭集（YW+TSR）占 2/3**。
- **2026-10-25｜`job.progress` 字段不刷新**：job 472 的 `updated_at` 停 06:12、progress 24.7%，实际已 50.1%。**判检测/向量化进度只认 `assets.detections` 计数**（`_chk_det.py`），别看 job 表。
- **2026-10-25｜"抽帧成功结束"≠ 抽出了帧**：cs_pipeline 打印"抽帧全部结束（4 分钟）"实际 0 帧。**必须核对 `db_stats.processed` 真的涨了**。
- **2026-10-25｜`assets.image_path` 是相对路径**，不是绝对路径；要扫盘用 `metadata.db` 里 `rec` 的 `path`（带 `/mnt/...` 全路径）。曾误用它扫盘得出"盘上 0 帧"的错结论。
- **2026-10-25｜服务器没有 ffmpeg/ffprobe**（只有 cv2 5.0.0）；临时脚本要依赖它们得先确认。
- **2026-10-16~18｜南美导入完成**：**826,116 → 1,887,698 帧**，`metadata == index.ntotal == assets`、`vector_id IS NULL` 计数 0、`pending=0`。口径 `step=5 / unit=count / mode=interval`（5 抽 1）；路径 = 14 个缺失日期 + `20260831` + `未验证/20260803-05`。**`未验证/` 的 1,933 个 avi 全是 0 字节空文件** → 0 帧是正确的（不是漏抽）。详见 `STATE.md`。
- **2026-10-16｜抽帧两处提速（已上线，服务器 `app.py` 现为 md5 `4de2524c…`，`05a5c35f` 是更早的版本）**：① **整条视频已登记 → 完全跳过解码**；② **盘上有但没登记 → 只登记、不解码不重写**（`_on_disk` 一次 `os.listdir`；`_save_frame` 遇盘上已有文件也不写）。效果：load 11→3.7，42 万帧快速登记完。判据：帧名按源帧号确定性生成（`<视频名>_<帧号:06d>.jpg`），**同名即同内容**，所以重跑是覆盖不是重复抽。
- **2026-10-16｜2M/8M 改按内容判（`auto_ingest.py` md5 `197df046…`）**：目录名只用来找候选 8M；**首帧 pHash 汉明 ≤5 才跳 2M**；算法与 `dedup.phash_batch_tensor` **逐位一致**（实测距离 0，注意中位数要用**下中位** `np.sort(low)[31]`）；判不了一律"两个都跑"。**对南美无效**（2M 分桶 / 8M 平铺，配不上候选）。
- **2026-10-17~18｜OOM 已 4 次**（10-16 11:04/13:43、10-17 03:30、10-18 03:30，RSS 22~28G）。**不要调小 `AD_PROJECT_CACHE_MAX`**：`app.py:1096` 明确写着 10-09 试过并否掉（冷加载 14~70 秒、用户报"搜索变慢"），且实盘只驻留 2 个项目（南美 8.7G + 东南亚 3.9G），调了没用。治本是**索引分片（P1）**。
- **2026-10-18｜13 条路径并行会把 CIFS 打死**：线程全卡在 `os.path.exists`（CIFS stat），**连急停信号都进不去**（`/api/cancel_task` 发 200 但一条不停），只能重启服务。**并发上限用 4**（auto_ingest 自己也是 3）。
- **判进度别看"已抽 N 张"**：它只在每条视频做完时更新，向量化一大批（2000+ 帧）期间看着像冻住；看 `metadata` 计数或面板"已处理数据"。
- **各环节效率与瓶颈** → `docs/pipeline_throughput.md`：网盘顺序 **105 MB/s**、**小文件单线程 30 张/秒**（创建封顶 ~42 个/秒）、本地 NVMe **2.6 GB/s**；**视频抽帧慢在解码** —— 产出 = 解码吞吐 ÷ 抽帧间隔 = 139÷10 = **13.9 张/秒**（不是编码/写盘）。
- **段级判定是第一瓶颈**：6.35 秒/段，占 1000 万帧全链路的 **~70%**。
- **闭集 TSR 模型** → `docs/sign_detector_plan.md`：7 个语义类、`src="sign"` 与 yolo/YW 合并成一条记录；**验收只认自有帧 A/B**；**val mAP 高 ≠ 自有帧好**（反例：`tsr_fine_det_v1` val 最高，自有帧门禁却不过）。
- **模型合并（牌子三合一）已否** → `docs/det_merge_plan.md`（自有帧漏 42.6~65.8%）。
- **平台 502 = OOM**：东南亚 `index.faiss` **3.9GB** + `project_cache` 默认可缓存 **8 个项目** → 冷加载即爆；本机 faiss **不支持 mmap（已实测，别再试）**。
- **规模推算** → `docs/scale_plan_10m.md` + `pipeline_throughput.md`：1000 万帧图片源 **≈3.5 天** / 视频源 **≈10.2 天**；**1B×10 的真墙是"读 6 PB ≈ 1.8 年"**（不是数据库）。
- **场景发现与去重** → `docs/scene_discovery_plan.md`：先做聚类挖掘 + 去重（段级省判定/标注、**帧级省存储/读盘**）；**去重必须"顺路算"，另起一遍扫会慢 19%**。
- **提速前必须先计时** → `docs/perf_timing_plan.md`：6 个待回答问题，含"检测 21 帧/秒 vs 3.4 帧/秒"的矛盾口径。
- **检索两档（2026-10-15 起）**：单次 `GET /api/search` 仍按设计压到 **5000**（`AD_SEARCH_TOPK_MAX`）；要几万条走 **`POST /api/search_big`**（上限 `AD_SEARCH_BIG_MAX` 默认 20 万）——服务端**每页 5000 排队跑、查询只编码一次**、结果落 `EXPORT_JSON_DIR/<siglip|Dino>/search_big_*.json`、进度写 `workspace/search_big_status.json`，前端 `top_k>5000` 自动转过去。实测 7 万条 ≈ 20~30 秒。
- **2026-10-15｜2M/8M 判据改「按内容」，别只看目录名**（用户："**不要丢场景**"）：抽首帧算 pHash，**汉明 ≤5 = 同内容 → 跳 2M**；对不上 = 两批不同录制 → **两个都要**；判不了一律都跑。实测反例：`DE/20260625` 的 2M 与 8M 时刻不重叠、pHash **26/30**（完全不同画面），按名字跳会丢 3 趟录制。`auto_ingest.py` 的 `_has_8m_sibling` 仍是旧（按名字）实现，改 ingest 时一并修。
- **2026-10-15｜交接/上下文规则**：`AGENTS.md` 已改为「**超过 85% 自动交接并新建对话**」；`STATE.md` 已按固定结构重写（①部署速查 ②当前状态 ③本次已完成 ④待办 ⑤检查命令 ⑥踩坑 16 条），旧版留 `STATE.md.bak_before_rewrite_20261015_174824`。
- **2026-10-15｜判重已提到 SigLIP 编码之前（已上线，A/B 逐字节验证）**：pHash 只依赖解码张量 → 先判重、只编码会入库的帧，被丢的帧**不烧 GPU**。等价性 A/B：改前/改后同批输入 → 入库/标记/丢弃三项一致 + **向量 md5 相同（85693791…）**。新分支实测日志：`本批 9 帧全部判为跨行程重复，跳过 SigLIP 编码`。**没做「判重提到拷贝前」**：净亏（多一次读+解码 38~135ms，只省一次 NAS 拷贝 ~14ms；改用降采样算哈希会让口径漂移 → 有误丢风险）。回退 `backups/rollback_20261015/`。
- **判重的真实边界（2026-10-15 查清）**：**同一次向量化调用内**跨行程重复会丢；**跨次/跨进程**因 `seed_from_metadata` 只种哈希、不带采集时间 → 按「时间取不到→保守不丢」处理 → **只标 dup_of、不丢**。⇒「新数据的重复不进库」严格说只在一次调用内完全成立。要跨次真丢，需让种子也带时间（数据口径决定，先问用户）。
  ⚠️ 查「phash 有没有落库」别用 `SELECT rec ... LIMIT N`（拿到的是**最老**的帧，那批还没上这个特性，会误判成"失效"）——**必须 `ORDER BY vid DESC`**（2026-10-15 我被这个误导过一次）。
- **2026-10-15｜检索结果格式（定稿）**：大批量检索只出 `.json` + `.jsonl`。字段 = **`filename / path / source_path / video_filename`（+`id`，页面缩略图必需）**；`source_path`=源数据路径（video_path → src_dir → 自带）。**`.json` 必须 `indent=1` 标准缩进**（用户："为啥只有一行，没有列"），`.jsonl` 保持一条一行供分页。**不要 width/height/file_size、不要 CSV、不要 score/url/phash/dup_of**。老文件转换：`tools/_big_json_slim.py`。
- **2026-10-15｜检索结果 = 精简 JSON（不要 CSV）**：大批量检索只出 `.json` + `.jsonl`（两者内容一致），每条**只有 7 个字段**：`filename, path, width, height, file_size, video_filename, id`（前 6 个是用户指定，`id` 是页面缩略图必需）。不再写 score/url/src_dir/phash/dup_of/video_source 细节。单条 694B→**381B**（7 万条约 27MB）。老文件转换：`tools/_big_json_slim.py`。**别再为压体积砍 `path`**（用户明确要它做匹配）。
- **2026-10-15｜检索产物「好打开」化 + 挪出交付目录（已上线）**：大批量检索跑完同时写 `.json`（完整交付+分页用）+ `.jsonl`（一条一行，供分页按行读）+ **`.csv`**（扁平、键名只写一次，**44.8MB→9.8MB**，Excel 直接开；必须 `utf-8-sig` 否则中文乱码）。产物目录挪到 **`json/<siglip|Dino>/search_big/`**，交付目录 `json/<sub>/` 只剩交付物。**交付匹配（`export_selected` + `_route_delivery` → `jiaofu/<sub>/<项目>_<时间>/{同名文件夹+原图}`）一行没动**；检索从不写 jiaofu。⚠️ 隐患已消除：`tools/_merge_export_json.py` 默认模式含 `*.jsonl`，会与同名 `.json` 重复合并。老文件转换：`tools/_big_json2csv.py`。
- **2026-10-15｜大批量检索结果可「分页浏览」（已上线）**：跑完后不再只给前 500 条 → 进入结果文件分页模式（每页 30，翻页按 offset **读那份结果文件**，不重跑检索、不占 GPU）。新检索写 `.jsonl` 边车按行读；老 `.json` 回退整份解析切片。接口 `GET /api/search_big/page?file=&offset=&limit=`，**只允许读交付 json 目录内的文件**（realpath 校验）。⚠️ 分页模式下排序/筛选只作用于当前页。
- **metadata 的真身是 `workspace/metadata.db`（SQLite，`AD_META_STORE=sqlite`）**：查"某项目有多少帧"要看 `SELECT COUNT(*) FROM frame WHERE project=?`（欧洲 2026-10-15 实测 **172,480**，与 `index.faiss` 向量数、`assets` 表行数三者一致）。
  ⚠️ **`index_store/<项目>/metadata.json` 是遗留文件，不是数据源**（欧洲那份停在 9月17、只有 76,532 条）—— 拿它当依据会得出"索引比元数据多 9.6 万"的错误结论（2026-10-15 我就被它误导过）。
- **面板"原始数据池"与"已处理数据"是两次独立测量，本来就可能短暂不等**：`processed` = FAISS `ntotal`（内存直读、实时）；`raw` = **扫 NAS 数 `img_dir` 里的文件**（一次 65~380 秒）+ 与 metadata 取 max，**带 60 秒缓存、过期时"先用旧值、后台刷新"** → 页面上那个数经常是几分钟前的。口径见 `app.py` 的 `_db_stats_count` / `_db_stats_raw_count`。
- **坑：`ctx["metadata"]` 是 meta_store 视图，不是 list** —— `len()` 会执行 `SELECT COUNT(*) FROM frame WHERE project=?`（东南亚 90 万行），**放进逐条循环 = 一页 5000 次全表计数**（实测每页卡 2~3 分钟，py-spy 定位）。取长度必须先 hoist 出循环；`ctx["metadata"][i]` 也是每条一次 DB 查询 + json 解析。

## ④ 进行中 / 待办（判据写清）

- **【2026-10-27 用户要求暂停】南美段级判定**：已判 1,845 / 61,823，**未判 59,978**，`CLIP_JUDGE_STOP="Oversea_南美"` 挡着。
  恢复：`rm -f workspace/CLIP_JUDGE_STOP && bash /tmp/_p1_resume_judge.sh`（重建被停的 cron）+ `POST /api/clips/judge`。
  **判进度只认 `/api/clips/list?...&has_vlm=2` 的 `total`** —— `clip_judge_status.json` 的 `done` **每轮重置**（害我判断错三次）。
  **全量约 5 天**（实测 7 秒/段 × 59,978），建议先按 AGENTS「试跑 100 段」验质量再全量。
- **【2026-10-27 已完成】P1 第一步「判定期间索引让路」**（用户"跑 clip 时其他模型就不常驻了吧"）：新增
  `app.py:_free_project_indexes_for_judge()`，判定**加载 VLM 前**释放非当前项目的 `project_cache`。
  实测 `index_resident 12260→8296MB`，释放东南亚 3964MB。开关 `AD_CLIP_JUDGE_FREE_INDEX`（**默认开**，
  注意不能用 `_adaptive_flag`——它默认 False）。回滚 `backups/rollback_20261027/app.py.bak_before_p1_freeindex`。
  服务器 `app.py` md5 **`516d1157`**。
- **【下一步】P1 索引分片**：南美自己 8.3G 判定期间释放不掉（要读 metadata）→ 可用只剩 5.5G，OOM 风险仍在。
  按 100 万帧切 shard、搜索只加载命中 shard。见 `docs/scale_plan_10m.md` P1。**开窗要停判定 + 用户说"部署"才做**。
  落盘合计 15.0G（南美 8.3 / 东南亚 4.0 / 欧洲 2.4 / mapillary 465M / 俄罗斯 311M）。
- **【2026-10-27 发现，未修】`_auto_resume_interrupted` 续跑过滤有潜在断链**：条件是 `~Job.error.like("%已自动续跑%")`，
  当续跑出来的任务**又**被打断时它已带该标记 → 后继任务被排除 → **连续两次 OOM 就不续了**。建议改成
  「最近一次 TAG 是否 FAILED 且项目仍有待检帧」。
- **【2026-10-25 新】独联体（Oversea_独联体）是死路**：`scripts/cis_pipeline.py` 抽帧"成功结束"但 **0 帧** —— `Russia/Overseas` 下 **4,224 个 avi 全是 5,686 字节空壳**（有 `hdrl`、`movi` 空、`idx1` len=0），真数据在 `.vin`（300~950MB/个，总量 TB 级）。**要数据方给标准可播 avi 或解 `.vin` 的工具；别再重跑 cis_pipeline**（只会再"成功"一次 0 帧）。
- **检测进度（10-27 实测）**：**南美已 100%**（10-26 15:02 job 474 SUCCESS）、东南亚 100%、欧洲 99.6%（余 2,111）、mapillary 0.1%、俄罗斯 0%。
- **OOM 已持续一周**（10-21~10-26 每天一次、多为 03:30；10-27 是判定门槛撞墙引发的每 10 分钟重启，已被索引让路缓解）。当前 RSS 23.3G / 可用 8.0G。
- **`AUTO_VEC_OFF` 现在存在属正常**（可用 <4G 被看护写的），各项目 `pending=0`，不用手动补。
- **本地 `app.py` 与服务器已分叉**（本地 `05a5c35f` / 服务器 `4de2524c`）：**两个方向都不许整份覆盖**；改 `app.py` 只能拉服务器版打补丁再传。
- 待用户拍板：**索引分片（P1）开窗**、**俄罗斯数据是否并入训练集**、判重种子是否带采集时间、`_light_project_ctx` 是否上线。
- 收尾类：`ad_mining_br_backfill` cron 空转可删；欧洲重切段后新段是 `REVIEW`，需再放行一次。

## ⑤ 常用命令（最高频 3 条；全量见 `STATE.md` ①）

- 服务：`systemctl is-active ad_mining`；重启 `systemctl restart ad_mining`（会打断在跑的任务）
- 训练进度：`tail -2 /opt/datasets/tsr_runs/tsr_v1-3/results.csv`；权重 `ls -lt /opt/datasets/tsr_runs/*/weights/best.pt`
- 部署核对：本地与服务器同名文件 `md5sum` 对一遍

## ⑥ 决策记录（时间线，新 → 旧）

- **2026-10-15｜`create_source` 并发竞态已修（已上线）**：原「先查再插」在并发抽帧（K=4，同一视频被多个 worker 分片、都要登记同一个 source）下会撞 `uq_source_project_path` → 异常把**整批任务打断**（欧洲 DE 三个视频目录一帧没入库）。改成 SQLite `INSERT ... ON CONFLICT DO NOTHING` + 回查。**没走 SAVEPOINT/rollback**（rollback 会连带丢调用方已完成的写入）。A/B 实测：旧 6/8 线程报错 → 新 0 报错。**图片抽帧不撞这个**（每图独立 source），只有视频会。回退：`backups/rollback_20261015/db_service.py.bak_*`。
- **2026-10-15｜导出按 DINO / SigLIP 分目录归档**：`tag` 决定进 `test/json|jiaofu/{siglip,Dino}`，判定收敛在服务端 **`_export_sub(tag)` 一处**；前端两个按钮**显式传 tag**——「导出已勾选 (DINO-JSON)」→ `dino`、「导出粗筛 (SigLIP-JSON)」→ `siglip`。**别再从导出文件名去猜 tag**（原来就是这么写的 `prefix.indexOf('dino')`，而前缀里根本没有 dino → DINO 的产物全进了 siglip，实测 `json/Dino` 自 10-08 起为空）。「交付数据」是另一条路（输出目录手填，不走 tag）。
- **2026-10-15｜大批量检索上线（分批 + 单槽排队）**：`POST /api/search_big` 接受几万条 top_k，服务端按 5000/页排队跑、**查询只编码一次**（GPU 只占一小段，FAISS 检索是 CPU）、边跑边写盘、进度可查，跑完给一份合并结果文件；前端 `top_k>5000` 自动转过去。**踩坑见 ③**（`meta_store` 视图的 `len()` 是 COUNT(*)）。回退：`backups/rollback_20261015/`。
- **2026-10-14｜判定提示词 v3 被实测否掉并回退**：给模型完整**句子**示例 → 被逐字照抄（boiler/criteria/generic 全变差、慢了 5 倍），只有"引用帧号"这一项改善。**示例别给句式，只写要写什么，并避开 `_BOILER_RE` 词表**（详见 `docs/clip_prompt_v3_trial.md`）。
- **2026-10-15｜本地 `app.py` 已按服务器版重建，分叉收敛到「一个待定项」**：现在**本地 = 服务器 + `_light_project_ctx`（导出省内存，治 502/OOM，尚未决定是否上线）**，其余全部一致（服务器那边的 `_pipeline_submit_lock`/`_pipeline_run_ai_batch_admitted`、`_fine_digit_fill` 的 `_mem_chunk`、去重"跨行程重复不入库"、导出 `source_path` 本地现在都有了）。**`weak`/`_gate_clip_result` 定向重问已从本地删除** —— 那是 `docs/clip_prompt_v3_trial.md` 里实测否掉并回退的改动，本地先前还留着（**若从本地部署会把否掉的改动带上去**，这是这次重建的直接原因），补丁脚本 `_patch_reask.py` 只作留痕、别再执行。
- **2026-10-12｜不直接接入 claude-mem**（`github.com/thedotmack/claude-mem`）：① 它的记忆靠**生命周期钩子**注入，宿主是 Claude Code / Codex / OpenCode 等，**ZCode 不在支持列表**，装不到我这儿；② 默认要登录其托管 provider（cmem.ai 云同步）→ **会话内容外发**，与我们"交接文档不进 public、不写凭据"的隐私红线冲突（会话里有服务器路径、代码片段）；③ 项目还挂着第三方代币合约地址，企业环境更该谨慎。**改为只吸收它的分层思路**，落地成本文件（本地、零依赖、零外发）。
- **2026-10-12｜训练提速的错误假设已纠正**：train 相位实测 **GPU 93.7%~98%、功率 175~180W** → **GPU 是瓶颈**（此前"卡在 dataloader"的判断是把 val 相位的 37% 当成了 train）。故**不加 worker、不重启**；下轮可做"**val 每 N 轮一次**"省 ~5%（无质量损失）。
