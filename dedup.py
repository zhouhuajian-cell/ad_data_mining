# -*- coding: utf-8 -*-
"""
三级去重系统 - PRD 8.1-8.4
- 一级：SHA256 完全一致去重（入库时拦截）
- 二级：pHash 感知哈希近重复检测（汉明距离）
- 三级：SigLIP Cosine 语义相似度（标记供人工确认，禁止自动删除）
"""

import os
import hashlib
import threading
from typing import List, Dict, Optional, Tuple, Set
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor

import numpy as np

try:
    from PIL import Image
    import imagehash
    PHASH_AVAILABLE = True
except ImportError:
    PHASH_AVAILABLE = False
    print("[Dedup] imagehash 不可用，二级去重将跳过")

from db_service import get_db_session, Source, Asset, SourceType
from models import engine

def _log_dedup(msg):
    """写进 app 的日志（懒导入，避免 app↔dedup 循环导入）。"""
    try:
        from app import _log
        _log(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


@dataclass
class DuplicateGroup:
    """重复组"""
    group_id: str
    level: int  # 1=完全一致, 2=感知哈希, 3=语义相似
    assets: List[Dict]  # [{asset_id, image_path, score}]
    representative: str  # 保留的 asset_id


class DedupEngine:
    """三级去重引擎"""
    
    def __init__(self, 
                 phash_threshold: int = 5,      # pHash 汉明距离阈值
                 siglip_threshold: float = 0.95, # SigLIP 余弦相似度阈值
                 batch_size: int = 1000):
        self.phash_threshold = phash_threshold
        self.siglip_threshold = siglip_threshold
        self.batch_size = batch_size
        self._lock = threading.RLock()
    
    # ==================== 一级去重：SHA256 ====================
    
    @staticmethod
    def compute_sha256(filepath: str) -> Optional[str]:
        """计算文件 SHA256"""
        try:
            hasher = hashlib.sha256()
            with open(filepath, "rb") as f:
                for chunk in iter(lambda: f.read(8192), b""):
                    hasher.update(chunk)
            return hasher.hexdigest()
        except Exception:
            return None
    
    def check_exact_duplicate(self, project_id: int, file_hash: str) -> Optional[Source]:
        """检查是否已存在相同哈希的源文件（一级去重）"""
        if not file_hash:
            return None
        db = get_db_session()
        try:
            return db.query(Source).filter(
                Source.project_id == project_id,
                Source.file_hash == file_hash
            ).first()
        finally:
            db.close()
    
    # ==================== 二级去重：pHash ====================
    
    @staticmethod
    def compute_phash(filepath: str) -> Optional[str]:
        """计算感知哈希"""
        if not PHASH_AVAILABLE:
            return None
        try:
            img = Image.open(filepath).convert("RGB")
            return str(imagehash.phash(img))
        except Exception:
            return None
    
    @staticmethod
    def hamming_distance(hash1: str, hash2: str) -> int:
        """计算汉明距离"""
        if len(hash1) != len(hash2):
            return 999
        return sum(c1 != c2 for c1, c2 in zip(hash1, hash2))
    
    def find_phash_duplicates(self, project_id: int, phash: str, 
                              exclude_asset_id: str = None) -> List[Asset]:
        """查找 pHash 近似的资产（二级去重）"""
        if not phash or not PHASH_AVAILABLE:
            return []
        
        db = get_db_session()
        try:
            # 获取所有有 phash 的资产
            assets = db.query(Asset).join(Source).filter(
                Source.project_id == project_id,
                Source.phash.isnot(None)
            ).all()
            
            if exclude_asset_id:
                assets = [a for a in assets if a.asset_id != exclude_asset_id]
            
            duplicates = []
            for asset in assets:
                src_phash = asset.source.phash if asset.source else None
                if src_phash:
                    dist = self.hamming_distance(phash, src_phash)
                    if dist <= self.phash_threshold:
                        duplicates.append(asset)
            
            return duplicates
        finally:
            db.close()
    
    # ==================== 三级去重：SigLIP ====================
    
    def find_siglip_duplicates(self, project_id: int, vector_id: int,
                               exclude_asset_id: str = None) -> List[Tuple[Asset, float]]:
        """查找 SigLIP 语义相似的资产（三级去重，需 FAISS 索引）"""
        # 这个需要访问项目的 FAISS 索引，由上层调用
        # 这里返回接口定义，实际实现依赖 backend 中的 extract_and_index_project 上下文
        return []
    
    # ==================== 综合去重入口 ====================
    
    def process_new_asset(self, project_id: int, asset: Asset, 
                          filepath: str) -> Dict[str, any]:
        """
        新资产入库时执行三级去重检查
        返回: {
            'exact_duplicate': Source or None,
            'phash_duplicates': [Asset],
            'siglip_duplicates': [(Asset, score)],
            'action': 'skip' | 'mark_duplicate' | 'keep'
        }
        """
        result = {
            'exact_duplicate': None,
            'phash_duplicates': [],
            'siglip_duplicates': [],
            'action': 'keep',
            'duplicate_group_id': None,
        }
        
        # 1. 一级去重：SHA256
        file_hash = asset.source.file_hash if asset.source else None
        if not file_hash and os.path.exists(filepath):
            file_hash = self.compute_sha256(filepath)
            if file_hash and asset.source:
                # 更新 source 的 file_hash
                db = get_db_session()
                try:
                    src = db.query(Source).filter(Source.id == asset.source_id).first()
                    if src:
                        src.file_hash = file_hash
                        db.commit()
                finally:
                    db.close()
        
        if file_hash:
            exact_dup = self.check_exact_duplicate(project_id, file_hash)
            if exact_dup and exact_dup.id != asset.source_id:
                result['exact_duplicate'] = exact_dup
                result['action'] = 'skip'  # 完全一致直接跳过入库
                return result
        
        # 2. 二级去重：pHash
        phash = asset.source.phash if asset.source else None
        if not phash and os.path.exists(filepath):
            phash = self.compute_phash(filepath)
            if phash and asset.source:
                db = get_db_session()
                try:
                    src = db.query(Source).filter(Source.id == asset.source_id).first()
                    if src:
                        src.phash = phash
                        db.commit()
                finally:
                    db.close()
        
        if phash:
            phash_dups = self.find_phash_duplicates(project_id, phash, asset.asset_id)
            if phash_dups:
                result['phash_duplicates'] = phash_dups
                result['action'] = 'mark_duplicate'
                # 创建/分配 duplicate_group_id
                group_id = f"phash_{phash[:8]}"
                result['duplicate_group_id'] = group_id
                # 标记所有相关资产
                self._mark_duplicate_group(project_id, [asset] + phash_dups, group_id, level=2)
        
        return result
    
    def _mark_duplicate_group(self, project_id: int, assets: List[Asset], 
                              group_id: str, level: int):
        """标记重复组"""
        db = get_db_session()
        try:
            for asset in assets:
                meta = asset.asset_metadata or {}
                dup_groups = meta.get('duplicate_groups', [])
                if group_id not in dup_groups:
                    dup_groups.append(group_id)
                meta['duplicate_groups'] = dup_groups
                meta['duplicate_level'] = level
                asset.asset_metadata = meta
            db.commit()
        finally:
            db.close()
    
    # ==================== 批量扫描去重 ====================
    
    def scan_full_dedup(self, project_id: int, 
                        siglip_index=None, siglip_metadata=None) -> Dict:
        """
        全量扫描三级去重（用于 /api/dedup_stats）
        返回: 与原有 dedup_stats 兼容的格式
        """
        db = get_db_session()
        try:
            assets = db.query(Asset).join(Source).filter(
                Source.project_id == project_id
            ).all()
            
            total = len(assets)
            if total < 2:
                return {
                    "total_images": total,
                    "unique_images": total,
                    "duplicate_count": 0,
                    "dedup_rate": "0.0%",
                    "clusters": []
                }
            
            # 一级去重：按 SHA256 分组
            hash_groups = {}
            for asset in assets:
                if asset.source and asset.source.file_hash:
                    h = asset.source.file_hash
                    hash_groups.setdefault(h, []).append(asset)
            
            # 二级去重：按 pHash 聚类
            phash_groups = {}
            for asset in assets:
                if asset.source and asset.source.phash:
                    ph = asset.source.phash
                    phash_groups.setdefault(ph, []).append(asset)
            
            # 合并一二级去重结果
            visited = set()
            clusters = []
            duplicate_count = 0
            
            # 处理 SHA256 完全一致组
            for h, group in hash_groups.items():
                if len(group) > 1:
                    cluster_items = []
                    for asset in group:
                        visited.add(asset.asset_id)
                        cluster_items.append({
                            "asset_id": asset.asset_id,
                            "filename": os.path.basename(asset.image_path),
                            "path": asset.image_path,
                            "level": 1,
                            "score": 1.0
                        })
                        duplicate_count += 1
                    if cluster_items:
                        clusters.append({
                            "type": "exact",
                            "hash": h,
                            "items": cluster_items
                        })
            
            # 处理 pHash 近似组（排除已在一级去重中的）
            for ph, group in phash_groups.items():
                unvisited = [a for a in group if a.asset_id not in visited]
                if len(unvisited) > 1:
                    cluster_items = []
                    for asset in unvisited:
                        visited.add(asset.asset_id)
                        cluster_items.append({
                            "asset_id": asset.asset_id,
                            "filename": os.path.basename(asset.image_path),
                            "path": asset.image_path,
                            "level": 2,
                            "score": 1.0 - (self.phash_threshold / 64.0)  # 近似分数
                        })
                        duplicate_count += 1
                    if cluster_items:
                        clusters.append({
                            "type": "phash",
                            "phash": ph,
                            "items": cluster_items
                        })
            
            # 三级去重：SigLIP（如果提供了索引）
            if siglip_index is not None and siglip_metadata is not None:
                siglip_clusters = self._siglip_dedup(
                    siglip_index, siglip_metadata, visited
                )
                clusters.extend(siglip_clusters)
                for c in siglip_clusters:
                    duplicate_count += len(c['items']) - 1
            
            unique_images = total - duplicate_count
            rate = f"{(duplicate_count / total * 100):.2f}%" if total > 0 else "0.0%"
            
            return {
                "total_images": total,
                "unique_images": unique_images,
                "duplicate_count": duplicate_count,
                "dedup_rate": rate,
                "clusters": clusters
            }
        finally:
            db.close()
    
    def _siglip_dedup(self, index, metadata: List, visited: Set,
                      block: int = 2048, topk: int = 32) -> List[Dict]:
        """SigLIP 语义去重：**分块 KNN + 并查集**（内存 O(块×K)，与 N 无关）。

        ⚠️ 2026-10-09 换掉老实现：老代码 `sim_matrix = np.dot(feats, feats.T)` 要一张 N×N 全量矩阵 ——
        7 万帧 = 20GB（实测打满 swap、十几分钟跑不完）、90 万帧 = 3.25TB（根本分配不出）。
        新实现只按块取向量、对索引做 top-K 搜索，把"相似度≥阈值"的邻居用并查集连起来成簇，
        **内存从 O(N²) 降到 O(block×topk)**，结果等价（同一阈值下的连通关系不变）。
        仍然 O(N²·d) 的搜索量（IndexFlat 暴力自搜，C 层做），但不再炸内存/swap；
        真正上百万帧要再快得换 IVF/HNSW 近似索引。
        """
        total = index.ntotal
        if total < 2:
            return []
        thr = float(self.siglip_threshold)
        k = max(2, min(int(topk), total))

        parent = list(range(total))

        def find(x):
            r = x
            while parent[r] != r:
                r = parent[r]
            while parent[x] != r:
                parent[x], x = r, parent[x]
            return r

        _pairs = 0
        for s in range(0, total, block):
            e = min(s + block, total)
            try:
                q = index.reconstruct_n(s, e - s)      # 只重建这一块（(block,d)≈9MB），不整份拷特征
                scores, idxs = index.search(q, k)
            except Exception as _ex:
                _log_dedup("  [降重] SigLIP 块 %d-%d 搜索失败(跳过): %s" % (s, e, str(_ex)[:80]))
                continue
            for qi in range(e - s):
                gi = s + qi
                for sc, ni in zip(scores[qi], idxs[qi]):
                    ni = int(ni)
                    if ni < 0 or ni == gi:
                        continue
                    if float(sc) >= thr:
                        ra, rb = find(gi), find(ni)
                        if ra != rb:
                            parent[rb] = ra
                            _pairs += 1

        # 连通分量 → 簇
        groups = {}
        for i in range(total):
            groups.setdefault(find(i), []).append(i)

        clusters = []
        for members in groups.values():
            if len(members) < 2:
                continue
            items = []
            for i in members:
                aid = metadata[i].get('asset_id') or metadata[i].get('id')
                if aid in visited:
                    continue
                visited.add(aid)
                items.append({
                    "asset_id": aid,
                    "filename": metadata[i].get('filename', ''),
                    "path": metadata[i].get('path', ''),
                    "level": 3,
                    "score": 1.0,
                })
            if len(items) > 1:
                clusters.append({"type": "siglip", "items": items})
        _log_dedup("  [降重] SigLIP 级: %d 帧 / %d 块 / 合并 %d 对 / 成簇 %d 组"
                   % (total, (total + block - 1) // block, _pairs, len(clusters)))
        return clusters


# 全局实例
_dedup_engine = None
_dedup_lock = threading.Lock()

def get_dedup_engine() -> DedupEngine:
    global _dedup_engine
    with _dedup_lock:
        if _dedup_engine is None:
            _dedup_engine = DedupEngine()
        return _dedup_engine


if __name__ == "__main__":
    # 简单测试
    engine = DedupEngine()
    
    # 测试 SHA256
    import tempfile
    with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as f:
        f.write(b'test content')
        tmp_path = f.name
    
    hash1 = engine.compute_sha256(tmp_path)
    hash2 = engine.compute_sha256(tmp_path)
    print(f"SHA256: {hash1} == {hash2}: {hash1 == hash2}")
    
    # 测试 pHash
    if PHASH_AVAILABLE:
        phash = engine.compute_phash(tmp_path)
        print(f"pHash: {phash}")
    
    os.unlink(tmp_path)
    print("DedupEngine test passed!")

# ==================== 向量化阶段的帧级去重（2026-10-14 用户："去重就做在向量化那一步"）====================
# 为什么能"顺路算"：向量化循环里图**已经解码成张量**，pHash 直接对张量做 DCT 即可
#   零额外读盘、零额外解码（另起一遍扫哈希会慢 19%，实测口径见 docs/pipeline_throughput.md）。
# 为什么语义级只标记不删：实测 SigLIP 余弦**判不了"同一路段"** —— 跨行程最近邻中位 0.983
#   ≈ 同项目随机对 p99 0.984（东南亚 90 万帧实测，见 docs/scene_discovery_plan.md）。
# 所以：pHash(准) × 汉明距离 判近重复 → 只写 dup_of 标记；**绝不删帧、绝不改 frame_ids**
#   （改 frame_ids 会重建 clip_id，让现有判定与人工标注全部对不上）。

_PH_DCT32 = None


def _ph_dct32():
    global _PH_DCT32
    if _PH_DCT32 is None:
        n = 32
        k = np.arange(n, dtype=np.float64)
        m = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / (2.0 * n)) * np.sqrt(2.0 / n)
        m[0] /= np.sqrt(2.0)
        _PH_DCT32 = m.astype(np.float32)
    return _PH_DCT32


def phash_batch_tensor(t):
    """对**已解码张量**算 pHash，返回 uint64 数组（长度 B）。t: (B,3,H,W) float [0,1]。"""
    import torch
    import torch.nn.functional as F
    with torch.no_grad():
        g = t.mean(dim=1, keepdim=True)
        g = F.interpolate(g, size=(32, 32), mode="bilinear", align_corners=False).squeeze(1)
        D = torch.from_numpy(_ph_dct32()).to(g.device)
        c = torch.matmul(torch.matmul(D, g), D.t())          # 32x32 DCT
        low = c[:, :8, :8].reshape(c.shape[0], -1)           # 左上 8x8 低频
        bits = (low > low.median(dim=1, keepdim=True).values).to(torch.uint8).cpu().numpy()
    return np.packbits(bits, axis=1).view(">u8").reshape(-1)


class PhashDedup:
    """pHash 近重复索引（LSH：4×16bit 分块 + 单比特翻转）。

    为什么要 LSH：逐帧跟全库比汉明距离是 O(n²)。把 64bit 分 4 块、每块再枚举 16 个单比特翻转
    （4×17 = 68 次字典查询），**必然**覆盖"总距离 ≤ 5"的对 —— 5 个差异分到 4 块里，
    鸽巢保证必有一块的差异 ≤ 1。
    """

    def __init__(self, threshold=5):
        self.t = int(threshold)
        self.blocks = [dict() for _ in range(4)]
        self.n = 0
        self.dups = 0
        self.seeded = False

    def _cands(self, h):
        out = []
        for i in range(4):
            base = (h >> (16 * i)) & 0xFFFF
            for j in range(17):
                key = base if j == 0 else (base ^ (1 << (j - 1)))
                v = self.blocks[i].get(key)
                if v:
                    out.extend(v)
        return out

    def find(self, h, t=None, hamming=3, gap=1800):
        """查最近邻。返回 (帧id 或 None, 是否跨行程)。

        跨行程 = 与命中帧的**采集时间差 > gap**（两次不同行程录到同一画面 = 真重复）；
        同行程内（或任一时间取不到）→ cross=False，**不当作可丢弃的重复**
        （段内相邻帧本来就相似，丢了会让段级判定取不到帧）。
        """
        best, bd, bt = None, 99, None
        for fid, hh, tt in self._cands(int(h)):
            d = bin(int(hh) ^ int(h)).count("1")
            if d < bd:
                best, bd, bt = fid, d, tt
        if best is None or bd > hamming:
            return None, False
        self.dups += 1
        try:
            if t is None or bt is None or int(t) <= 0 or int(bt) <= 0:
                return best, False                 # 时间取不到 → 保守不丢
            return best, (abs(int(t) - int(bt)) > int(gap))
        except Exception:
            return best, False

    def add_many(self, ids, hashes, times=None):
        for i, (fid, h) in enumerate(zip(ids, hashes)):
            h = int(h)
            t = -1
            if times is not None:
                try:
                    t = int(times[i]) if times[i] is not None else -1
                except Exception:
                    t = -1
            for b in range(4):
                self.blocks[b].setdefault((h >> (16 * b)) & 0xFFFF, []).append((int(fid), h, t))
            self.n += 1

    def remove_many(self, ids, hashes):
        """撤销 add_many：用于"已判重但最终没入库"的批次（SigLIP 中途被卸载）。

        为什么必须有：判重索引里若留下**根本没入库**的哈希，以后同哈希的帧会被判成重复而丢弃
        —— 那是真丢数据。撤销后索引与「已入库帧」保持一致。
        """
        drop = set(int(i) for i in ids)
        if not drop:
            return
        for h in hashes:
            h = int(h)
            for i in range(4):
                key = (h >> (16 * i)) & 0xFFFF
                lst = self.blocks[i].get(key)
                if not lst:
                    continue
                kept = [x for x in lst if int(x[0]) not in drop]
                if kept:
                    self.blocks[i][key] = kept
                else:
                    del self.blocks[i][key]
        self.n = max(0, self.n - len(drop))


# ==================== 丢弃清单（新数据去重：命中跨行程重复就不入库）====================
import re as _re_t

_TIME_RE = _re_t.compile(r"^(\d{10})\.\d{1,6}\.(?:jpg|jpeg|png)$", _re_t.I)   # <unix秒>.<毫秒>.jpg
_MS_RE = _re_t.compile(r"_(\d{13})_")                                        # ..._<13位毫秒>_...


def frame_time_from_name(path):
    r"""从文件名解出采集时间（unix 秒）。**只认明确格式**，解不出返回 None（→ 判重时保守不丢）。

    为什么必须严格：实测 `27084_1783711786882_13_4.jpg`（`<帧id>_<13位毫秒>_<序号>`）若用宽松的
    `\d{9,10}`，正则会从**毫秒串中段**截出垃圾时间（实测截出 3711786882 ＝ 2087 年），
    于是同一次行程的两帧被算出巨大时间差 → **被误判成"跨行程重复"而丢弃**（最危险的失败模式）。
    所以：(a) 只认两种明确形态；(b) 再做合理区间校验（1e9~2e9 ≈ 2001~2033 年）。
    """
    try:
        name = os.path.basename(str(path))
        mm = _TIME_RE.match(name)
        if mm:
            v = int(mm.group(1))
        else:
            mm2 = _MS_RE.search(name)
            if not mm2:
                return None
            v = int(mm2.group(1)) // 1000
        return v if 1000000000 <= v <= 2000000000 else None
    except Exception:
        return None


def dropped_file(project):
    from app import PROJECT_DIR  # 懒导入，避免循环
    return os.path.join(PROJECT_DIR, "workspace", "dedup_dropped_%s.tsv" % project)


def record_dropped(project, path, dup_of, phash, t):
    """把"被丢弃的帧"记一行（可查、可回滚）。失败不影响主流程。"""
    try:
        f = dropped_file(project)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write("%s\t%s\t%s\t%s\n" % (path, dup_of, phash, t))
    except Exception:
        pass


def load_dropped(project):
    """已丢弃帧的路径集合（_vectorize_worker 用它从待办里排除，避免每次重跑都再试一遍）。"""
    out = set()
    try:
        with open(dropped_file(project), encoding="utf-8") as fh:
            for ln in fh:
                p = ln.split("\t")[0].strip()
                if p:
                    out.add(p)
    except Exception:
        pass
    return out


_dedup_by_project = {}
_dedup_lock = threading.Lock()


def get_project_dedup(project, threshold=5):
    """按项目取 pHash 去重索引（进程级单例）。"""
    with _dedup_lock:
        d = _dedup_by_project.get(project)
        if d is None:
            d = PhashDedup(threshold)
            _dedup_by_project[project] = d
        return d


def seed_from_metadata(project, metadata, dedup=None):
    """用 metadata 里**已存的 phash** 给索引做种子（进程重启后不必从零开始）。幂等。"""
    d = dedup or get_project_dedup(project)
    if d.seeded:
        return 0
    ids, hs = [], []
    for r in (metadata or []):
        h = r.get("phash") if isinstance(r, dict) else None
        if h:
            try:
                ids.append(int(r.get("id")))
                hs.append(int(h))
            except Exception:
                pass
    if ids:
        d.add_many(ids, hs)
    d.seeded = True
    return len(ids)
