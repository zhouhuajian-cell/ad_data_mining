# 换机器 / 换服部署说明书

> **用途**：把平台从一台机器搬到另一台，照着本文档从上到下做完即可。
> **适用**：新开发机（只改代码、连服务器跑）与全新服务器（完整部署）两种场景，请先看第 0 节选一种。
> **原则**：**git 里只有源码**，模型 / 数据 / 索引 / 配置全在机器上，本文档说明怎么在新机器上重建它们。
>
> 最后更新：2026-12-07（依据服务器 10.2.248.34 实测导出）

---

## 0. 先判断你要哪种

| 场景 | 你要做的 | 跳到 |
|---|---|---|
| **A. 换开发机**：只写代码，服务还跑在服务器 `10.2.248.34` 上 | clone 代码 + 配 SSH + 装 Python 校验依赖 | 第 1 节 |
| **B. 换服务器**：整套平台搬到新机器 | 全部章节 | 第 2 节起 |

**A 和 B 的共同点**：都是 `git clone` 下来就能拿到**全部源码**（约 45 个核心文件），不需要从老机器拷任何代码。

---

## 1. 场景 A：换开发机（最常见）

### 1.1 准备

| 项 | 要求 | 说明 |
|---|---|---|
| Git | 任意版本 | |
| Python | **3.10+**（仅用于本地语法校验） | **注意**：服务器是 3.8.10，本地版本不同没关系，本地只跑 `py_compile` |
| SSH 密钥 | 能免密登录 `root@10.2.248.34` | 找老机器要 `~/.ssh/id_ed25519`（**私钥别提交到 git**） |

### 1.2 三步搞定

```bash
# 1) 拿代码
git clone git@github.com:zhouhuajian-cell/data_mining.git
cd data_mining

# 2) 配 SSH（把老机器的私钥放到默认位置）
mkdir -p ~/.ssh && chmod 700 ~/.ssh
# 把 id_ed25519 复制进来，chmod 600 ~/.ssh/id_ed25519
ssh root@10.2.248.34 "echo OK"     # 能打印 OK 就通了

# 3) 自检语法
python -m py_compile *.py
```

### 1.3 验证成功的标准

```bash
python -m py_compile app.py vlm_clip.py clip_service.py dedup.py exporter.py && echo "编译通过"
ssh root@10.2.248.34 "systemctl is-active ad_mining"
```

---

## 2. 场景 B：换服务器（完整部署）

### 2.1 硬件与系统要求

| 项 | 最低 | 生产实测值（10.2.248.34） | 说明 |
|---|---|---|---|
| OS | Ubuntu 20.04+ | Ubuntu 20.04.6 LTS | 其它发行版需自行调整包名 |
| CPU | 8 核 | **20 核** | 抽帧并行 K=4 要核 |
| 内存 | 16 GB | **32 GB** | ⚠️ **这是硬性瓶颈**，见 2.9 |
| GPU | 12 GB 显存 | **RTX 4070 Ti 12 GB** | VLM 7B 4bit 约 10.5 GB |
| 显卡驱动 | ≥ 535 | **550.135** | |
| 磁盘 | 100 GB | **136 GB 已用** | 见 2.4 体积分解 |

### 2.2 系统软件安装

```bash
# 基础
apt update && apt install -y git curl wget build-essential \
    python3.8 python3.8-venv python3-pip \
    libgl1 libglib2.0-0 \
    cifs-utils cron nginx

# 模型下载要能连 HF（内网需配代理或提前下好）
export HF_ENDPOINT=https://hf-mirror.com    # 国内镜像，按需
```

### 2.3 Python 环境

服务器用**独立 venv 在 `/venv`**（不在项目目录内）：

```bash
python3.8 -m venv /venv
/venv/bin/pip install -U pip
```

**必须装的包（版本已锁定，与生产一致）**：

```bash
/venv/bin/pip install \
  torch==2.4.1 torchvision==0.19.1 \
  transformers==4.46.3 accelerate==1.0.1 bitsandbytes==0.45.5 \
  faiss-gpu==1.7.2 \
  opencv-python==5.0.0.93 numpy==1.24.4 pillow==10.4.0 \
  fastapi==0.124.4 uvicorn==0.33.0 SQLAlchemy==2.0.52 \
  sentencepiece==0.2.0 ultralytics==8.4.130 \
  open-clip-torch==2.32.0 timm==1.0.28 \
  psycopg2-binary==2.9.10 clickhouse-driver==0.2.9
```

> ⚠️ **torch 必须装 cu121 以上版本**（`--index-url https://download.pytorch.org/whl/cu121`），
> 否则 `faiss-gpu` 和 bitsandbytes 跑不起来。
>
> ⚠️ **transformers 必须锁 4.46.3**。升到 4.57+ 才能用 Qwen2.5-VL，但会影响 SigLIP/DINO 加载路径，
> 属**高风险改动**（见 `AGENTS.md`「VLM 硬规则」）。新机器先按 4.46.3 装，跑通再考虑升级。

### 2.4 目录结构（**必须严格照建**）

```
/opt/ad_mining/          ← 代码根（systemd 的 WorkingDirectory）
├── app.py               ← 主服务
├── front.html           ← 前端唯一入口
├── *.py                 ← 15 个模块（见 2.5）
├── ontology/scene.json  ← 本体（9 维标签定义）
├── scripts/             ← cron/systemd 调用的正式脚本
├── docs/                ← 文档
├── workspace/           ← 运行时数据（DB/开关），**新建，初始为空**
├── index_store/         ← 向量索引（本地盘！不要放网盘）
├── static_root/         ← 静态资源 9.4 MB
├── logs/                ← 日志
├── backups/             ← 回滚点
└── weights/             ← 额外权重

/venv/                   ← Python 虚拟环境（独立于项目）
/mnt/Data_Platform/      ← 网盘挂载（帧图，见 2.6）
/mnt/logs_new/           ← 网盘挂载（源视频）
```

**体积参考（新机器预留）**：

| 目录 | 大小 | 能否不搬 |
|---|---|---|
| `/opt/ad_mining` 代码部分 | ~10 MB | 从 git 拉 |
| `/venv` | **6.4 GB** | 按 2.3 重建 |
| `~/.cache/huggingface` | **29 GB** | 首次运行自动下载 |
| `workspace/mining.db` | **5.7 GB** | 数据，需迁移 |
| `workspace/detections.db` | **4.2 GB** | 数据，需迁移 |
| `workspace/metadata.db` | **2.5 GB** | 数据，需迁移 |
| `index_store/` | **15 GB** | 数据，需迁移 |
| 模型权重 `*.pt` | ~1.1 GB | 需迁移 |

### 2.5 部署代码

```bash
mkdir -p /opt/ad_mining && cd /opt/ad_mining
git clone git@github.com:zhouhuajian-cell/data_mining.git .

# 建运行时目录
mkdir -p workspace index_store logs backups reports static_root

# 校验
/venv/bin/python -m py_compile app.py && echo "编译通过"
```

**核心文件清单**（`app.py` 直接 import 的模块，缺一个服务就起不来）：

```
app.py  front.html
benchmark_engine.py  clip_service.py  db_patch.py  db_service.py
decision_engine.py   dedup.py         det_store.py exporter.py
gpu_patch.py         gpu_manager.py   meta_store.py models.py
settings.py          storage.py       sampling.py  tag_system.py
vlm_clip.py
ontology/scene.json
```

### 2.6 网盘挂载（CIFS）

```bash
# 凭据文件（权限必须 600）
cat > /root/.smbcred <<'EOF'
username=ningbo_new
password=<找管理员要>
EOF
chmod 600 /root/.smbcred

# 写 fstab（关键：nofail,_netdev 防止掉线导致开不了机）
cat >> /etc/fstab <<'EOF'
//192.168.20.206/Data_Platform /mnt/Data_Platform cifs credentials=/root/.smbcred,uid=1000,gid=1000,vers=3.1.1,file_mode=0755,dir_mode=0755,soft,nounix,mapposix,rsize=4194304,wsize=4194304,actimeo=1,closetimeo=1,nofail,_netdev 0 0
//192.168.20.206/logs_new /mnt/logs_new cifs credentials=/root/.smbcred,uid=1000,gid=1000,vers=3.1.1,file_mode=0755,dir_mode=0755,soft,nounix,mapposix,rsize=4194304,wsize=4194304,actimeo=1,closetimeo=1,nofail,_netdev 0 0
EOF

mkdir -p /mnt/Data_Platform /mnt/logs_new
mount -a && df -h | grep 192.168
```

> ⚠️ **2026-10-19 教训**：这些挂载曾是手动挂的、没写 fstab，服务器硬重启后**全部丢失**，
> 平台所有项目显示 `"missing": true`，看着像"数据全没了"（数据其实完好）。

### 2.7 运行时配置文件

**① `/opt/ad_mining/data_config.json`**（数据根与 DB 路径，**必须在 git 外手工创建**）：

```json
{
  "data_root": "/mnt/Data_Platform/zhj_datamining/test",
  "db_path": "/opt/ad_mining/workspace/mining.db",
  "db_type": "sqlite"
}
```

**② systemd unit `/etc/systemd/system/ad_mining.service`**：

```ini
[Unit]
Description=Maxieye AD Scene Mining Service
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/ad_mining
Environment="PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True"
Environment="AD_VLM_MAX_PX=768"
Environment="AD_VLM_THUMB=768"
Environment="AD_VLM_JOINT_THUMB=512"
Environment="AD_JOINT_PICK=6"
Environment="AD_JOINT_SEG=30"
ExecStart=/venv/bin/uvicorn app:app --host 0.0.0.0 --port 8009 --workers 1
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

**③ systemd drop-in（`/etc/systemd/system/ad_mining.service.d/*.conf`）**
—— 这些是**生产环境变量，漏一个行为就不一样**，全部要建：

```ini
# adaptive.conf —— 抽帧/向量化并行与内存地板
[Service]
Environment=AD_VEC_ADAPTIVE=1
Environment=AD_VEC_BATCH_MAX=32
Environment=AD_VEC_WORKERS_MAX=4
Environment=AD_EXTRACT_ADAPTIVE=1
Environment=AD_EXTRACT_WORKERS_MAX=4
Environment=AD_MEM_FLOOR_MB=4096
Environment=AD_VEC_CHUNK=6000
Environment=AD_CLIP_PICK=8
Environment=AD_VLM_THUMB=448
Environment=AD_PEND_MAX=25
Environment=AD_PEND_SEC=90
Environment=AD_FINE_PRELOAD_CHUNK=8
```

```ini
# clip.conf —— 检测结束自动接力段级判定
[Service]
Environment=AD_AUTO_CLIP=1
Environment=AD_AUTO_DETECT=1
```

```ini
# detstore.conf —— 检测记录落 SQLite（P0 改造，省 ~10 GB 内存）
[Service]
Environment=AD_DET_STORE=sqlite
```

```ini
# metastore.conf —— metadata 落 SQLite
[Service]
Environment=AD_META_STORE=sqlite
Environment=AD_META_LRU=50000
```

```ini
# extract_workers.conf
[Service]
Environment=AD_EXTRACT_WORKERS=4
```

```ini
# healthwatch.conf —— 过载期不误判卡死
[Service]
Environment=AD_HEALTH_WATCH_SEC=25
Environment=AD_HEALTH_FAILS=6
Environment=AD_HEALTH_COOLDOWN_SEC=300
```

```ini
# inplace.conf —— 直导就地登记（不回拷）
[Service]
Environment=AD_IMPORT_INPLACE=1
```

```bash
systemctl daemon-reload && systemctl enable --now ad_mining
sleep 90 && curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8009/   # 期望 200
```

> ⚠️ **服务启动要 ~60~90 秒**才能监听，刚重启 `curl` 返回 000 是正常的，
> 先看 `journalctl -u ad_mining | grep "Application startup complete"`。

### 2.8 模型权重（**必须单独搬，不在 git 里**）

从老服务器 `scp` 到新服务器 `/opt/ad_mining/`：

| 文件 | 大小 | 作用 | 代码里怎么引用 |
|---|---|---|---|
| `yolov8x.pt` | 131 MB | **YOLO 主检测**（COCO 80 类） | 默认路径 |
| `yolov8m-worldv2.pt` | 55 MB | **YOLO-World 开放词表** | `AD_YW_WEIGHTS` |
| `tsr_sign.pt` | 22 MB | **闭集交通标志模型（生产）** | `AD_SIGN_MODEL` |
| `traffic-signs.pt` | 50 MB | 交通牌备用权重 | |
| `best.pt` | 50 MB | 细分类 | |
| `lane_obj_v2.pt` | 521 MB | 车道目标 | |

**另外两个权重不在项目目录**（`app.py` 里硬编码，**必须也搬**）：

```
/opt/datasets/cls_runs/tsr_fine_cls/weights/best.pt     ← 牌面细分类
/opt/datasets/cls_runs/digit_cls/weights/best.pt        ← 数字识别
```

**HF 缓存（29 GB）**：`Qwen/Qwen2-VL-7B-Instruct` 与 `google/siglip-so400m-patch14-384`。
两种迁移方式：
- **推荐**：新机器首次启动会自动从 HF 下载（需外网，约 29 GB）
- 或直接 `rsync -av old:~/.cache/huggingface/ new:~/.cache/huggingface/`

**一键搬权重**（在老机器执行）：

```bash
tar czf /tmp/weights.tar.gz -C /opt/ad_mining *.pt
scp /tmp/weights.tar.gz new-host:/tmp/ && ssh new-host "tar xzf /tmp/weights.tar.gz -C /opt/ad_mining/"
```

### 2.9 ⚠️ 内存：这台平台最大的坑

| 组成 | 占用 |
|---|---|
| FAISS 索引常驻（南美 8.3 G + 东南亚 4.0 G） | **12.3 GB** |
| VLM 7B 4bit（跑判定时） | 10.5 GB |
| 检测模型（YOLO+YW+TSR） | ~3 GB |
| 剩余（Python/CUDA 上下文等） | ~6 GB |

**32 GB 机器刚好够，但会周期性 OOM**：实测 10-21~10-26 **每天 03:30 被杀一次**（anon-rss 22 GB）。

**新机器如果内存 < 32 GB，必须做以下至少一项**，否则服务起不来：

1. **减少常驻项目**：`AD_PROJECT_CACHE_MAX` **不要**调小（10-09 试过，冷加载 14~70 秒，用户报"搜索变慢"）
2. **开启索引让路**（已内置）：判定开始前自动释放非当前项目的索引，`AD_CLIP_JUDGE_FREE_INDEX` 默认开
3. **真治本**：索引分片（P1），见 `docs/scale_plan_10m.md`，**尚未实施**

### 2.10 数据迁移（**与代码分开搬**）

以下目录**不在 git 里**，需单独 rsync：

```bash
# 在老机器执行（停服务后搬，避免数据写半个）
systemctl stop ad_mining

rsync -av --progress /opt/ad_mining/workspace/  new-host:/opt/ad_mining/workspace/
rsync -av --progress /opt/ad_mining/index_store/ new-host:/opt/ad_mining/index_store/
```

| 目录 | 体积 | 说明 |
|---|---|---|
| `workspace/mining.db` | 5.7 GB | **主库**（350 万 assets、项目、任务） |
| `workspace/detections.db` | 4.2 GB | 检测记录（P0 改造后的存储） |
| `workspace/metadata.db` | 2.5 GB | 帧元数据 |
| `index_store/` | 15 GB | FAISS 向量索引 + clips.json |
| `workspace/*.json` | 小 | 开关与配置（`clip_seconds.json`、`auto_ingest.json` 等） |

**不搬**（可重新生成或无所谓）：`logs/`、`__pycache__/`、`backups/`（留老机器做回滚）、
`workspace/detections_cache.json`（812 MB 遗留文件，已迁移到 SQLite，不需要）。

### 2.11 cron 任务

```bash
# 每日备份（03:30）
cat > /etc/cron.d/ad_mining_backup <<'EOF'
SHELL=/bin/bash
30 3 * * * root /venv/bin/python -u /opt/ad_mining/scripts/daily_backup.py >> /opt/ad_mining/logs/backup.log 2>&1
EOF
```

**另外两个看护（按需启用，默认可以不加）**：

```bash
# OOM 守护：每 2 分钟，<4G 暂停向量化、<2G 主动重启
#   echo "*/2 * * * * root /venv/bin/python /opt/ad_mining/scripts/watchdog_oom.py >> /opt/ad_mining/logs/oom_guard_cron.log 2>&1" > /etc/cron.d/ad_mining_oom_guard

# 段级判定看护：每 10 分钟续一轮
#   echo "*/10 * * * * root /venv/bin/python /opt/ad_mining/scripts/watchdog_clip_judge.py >> /opt/ad_mining/logs/clip_judge_cron.log 2>&1" > /etc/cron.d/ad_mining_clip_judge
```

### 2.12 nginx 反代（对外 80 端口）

```bash
cat > /etc/nginx/sites-available/ad_mining <<'EOF'
server {
    listen 80;
    server_name _;
    client_max_body_size 200M;
    location / {
        proxy_pass http://127.0.0.1:8009;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
EOF
ln -sf /etc/nginx/sites-available/ad_mining /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
```

---

## 3. 验收清单（新机器部署完逐条打勾）

```bash
# ① 服务在跑
systemctl is-active ad_mining                                    # 期望 active
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8009/  # 期望 200

# ② 网盘挂载正常
mount | grep -c 192.168.20.206                                    # 期望 ≥2

# ③ 数据库三方一致（把项目名换成实际项目）
/venv/bin/python -c "
import sqlite3, os
m = sqlite3.connect('file:/opt/ad_mining/workspace/mining.db?mode=ro', uri=True)
print('assets:', m.execute('SELECT COUNT(*) FROM assets').fetchone()[0])
md = sqlite3.connect('file:/opt/ad_mining/workspace/metadata.db?mode=ro', uri=True)
print('metadata:', md.execute('SELECT COUNT(*) FROM frame').fetchone()[0])
f = '/opt/ad_mining/index_store/Oversea_南美/index.faiss'
print('ntotal:', (os.path.getsize(f)-45)//(1152*4))
"

# ④ 平台面板可访问
curl -s http://127.0.0.1:8009/api/db_stats | head -c 200

# ⑤ VLM 是 7B（/api/vlm_status，warm=1 会真加载）
curl -s 'http://127.0.0.1:8009/api/vlm_status' | head -c 300
```

### 三个数必须相等，否则说明数据没搬全

`metadata == index.ntotal == assets`

生产基线（2026-12-07）：

| 项目 | 帧数 |
|---|---|
| Oversea_南美 | 1,887,698 |
| Oversea_东南亚 | 902,166 |
| Oversea_欧洲 | 537,650 |
| mapillary | 105,830 |
| 俄罗斯_公开数据集 | 70,776 |
| **合计** | **3,504,120** |

---

## 4. 常见问题

**Q1：服务起不来，日志说 `front.html 不存在`**
→ `/opt/ad_mining/front.html` 没在顶层。`app.py` 的首页路由**直接读这个文件**，不能挪到子目录。

**Q2：`/api/db_stats` 显示 `"missing": true`**
→ 网盘没挂上。`mount | grep 192.168` 检查，然后 `mount -a`。

**Q3：搜索一直 503**
→ 正常。跑检测/判定期间显存不够，搜索接口主动拒绝是**设计好的保护**，等任务结束即可。

**Q4：VLM 落到了 2B，不是 7B**
→ 显存不足时加载链会静默降级。看日志 `[VLM] 实际规模: hidden=3584`（7B）而不是 `hidden=1536`（2B）。
详见 `AGENTS.md`「VLM 硬规则」。

**Q5：`new-host` 上 Python 3.8 装不上 torch 2.4.1**
→ torch 2.4.1 支持 Python 3.8，但需指定 cu121 源。若换 Python 3.10+，**所有包版本都要重新验证**。

**Q6：能不能直接用 PG / ClickHouse 替代 SQLite？**
→ 代码支持（`data_config.json` 里 `db_type` 改 `postgresql`），但**生产实测走的是 SQLite**，
PG 库 3.3 GB 是试装后停用的。**新机器不要轻易切**，切换要改 `models.py` 的连接池与迁移脚本。

---

## 5. 回滚（新机器部署失败怎么办）

1. 服务没起来：`systemctl status ad_mining` + `journalctl -u ad_mining -n 100` 看原因
2. 代码问题：`git checkout <上一个 commit>` + 重启
3. 数据问题：**老机器的 `workspace/` 和 `index_store/` 保持不动**，随时可以重新 rsync
4. 配置问题：drop-in 全部删掉 + `daemon-reload` + 重启即可回到裸配置

---

## 附：本文档没覆盖的（按需查）

| 主题 | 文档 |
|---|---|
| 长期协作规矩、部署流程红线 | `AGENTS.md` |
| 当前状态 / 待办 / 踩过的坑 | `STATE.md` |
| 各环节吞吐与瓶颈 | `docs/pipeline_throughput.md` |
| 千万帧内存改造方案（P1 索引分片） | `docs/scale_plan_10m.md` |
| 目录归类约定 | `docs/LAYOUT.md` |
