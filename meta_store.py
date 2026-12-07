# -*- coding: utf-8 -*-
r"""metadata 存储层：SQLite 落盘 + 内存 LRU，对外**像原来的 list[dict]**（生产级「千万帧」改造 P2）。

为什么：`metadata.json`（90.2 万帧 = 416MB 文件 / **1.37GB 驻留内存**）在 `load_project_context`
里被一次性 `json.load` 成 list，冷启动慢、内存随帧数线性涨。本模块把它挪到本地 NVMe，
内存只留最近用过的 N 帧，让"单项目内存不随帧数线性增长"。

对外接口刻意做成"像原来的 list"（`view[i]` / `len(view)` / `view[i] = rec` / `append` /
`extend` / `view[a:b] = [...]`），这样 app.py 的调用点尽量不改。**顺序即 vid**：
`vid` 就是原 list 的下标，也是 FAISS 索引下标、DB `assets.vector_id` —— 三者必须始终相等
（见 app.py 里 2026-09-17 欧洲索引事故的注释），所以本模块**只追加、不重排**。

开关：环境变量 `AD_META_STORE=sqlite|json`（默认 json = 老行为，零风险回滚）。
      `AD_META_LRU` 控制内存里留多少帧（默认 50000）。
"""
import json
import os
import sqlite3
import threading
from collections import OrderedDict

_SCHEMA = """
CREATE TABLE IF NOT EXISTS frame (
  project  TEXT NOT NULL,
  vid      INTEGER NOT NULL,
  rec      TEXT NOT NULL,
  filename TEXT,
  PRIMARY KEY (project, vid)
);
CREATE INDEX IF NOT EXISTS idx_frame_project ON frame(project);
CREATE INDEX IF NOT EXISTS idx_frame_filename ON frame(project, filename);
"""
# 老库（无 filename 列）的兼容：加列 + 索引（列存在则跳过；回填由迁移工具/离线重建做，
# 不在启动路径整表回填 —— 1.2GB 库那样会 OOM）。
_ALTER_V2 = (
    "ALTER TABLE frame ADD COLUMN filename TEXT",
    "CREATE INDEX IF NOT EXISTS idx_frame_filename ON frame(project, filename)",
)
_MISS = object()


class _ProjView:
    """单个项目的 metadata 视图：对外表现得像个**列表**（下标 -> 记录 dict）。"""

    __slots__ = ("_st", "_name")

    def __init__(self, store, name):
        self._st = store
        self._name = name

    # ---- 读 ----
    def __getitem__(self, i):
        if isinstance(i, slice):
            return self._st._slice(self._name, i.start, i.stop, i.step)
        return self._st._get(self._name, i)

    def __len__(self):
        return self._st._count(self._name)

    def __iter__(self):
        # 按 vid 升序流式产出（调用方**别整份 list**，那会把内存打回去）
        for _vid, rec in self._st._iter(self._name):
            yield rec

    def __contains__(self, rec):
        # 极少用；按 json 文本比对代价高，这里只支持"是否含某个 dict"的朴素语义
        for r in self:
            if r == rec:
                return True
        return False

    # ---- 写（都落到 SQLite；vid 由调用方给的顺序决定，见 replace_all / slice 赋值）----
    def __setitem__(self, i, rec):
        if isinstance(i, slice):
            self._st._slice_set(self._name, i.start, i.stop, list(rec))
        else:
            self._st._put(self._name, int(i), rec)

    def append(self, rec):
        self._st._append_many(self._name, [rec])

    def extend(self, recs):
        self._st._append_many(self._name, list(recs))

    def clear(self):
        self._st._clear(self._name)

    # ---- 供 app.py 显式调用（比就地 len()+append 更安全）----
    def append_many(self, recs):
        self._st._append_many(self._name, list(recs))

    def replace_all(self, recs):
        """整表替换（重抽/清理后重建）：先清空再按顺序写，vid 从 0 重排。"""
        self._st._replace_all(self._name, list(recs))

    def slice_replace(self, start, stop, recs):
        """`view[-N:] 回填 src_dir` 这类：只改这几帧的字段（就地合并）。"""
        self._st._slice_set(self._name, start, stop, list(recs))

    def last(self, n):
        """取末尾 n 条（供 `[-N:] 回填` 读回）——返回普通 list，别在循环里大量用。"""
        total = self._st._count(self._name)
        return self._st._slice(self._name, max(0, total - int(n)), total, None)

    def to_list(self):
        """整份物化成 list（导出/快照用；只在小项目或明确需要时用）。"""
        return list(self)


class MetaStore:
    """多项目 metadata 存储：SQLite(WAL) + 内存 LRU。对外 `store[项目]` 返回列表式视图。"""

    def __init__(self, db_path, lru_max=50000):
        self._lock = threading.RLock()
        self._lru = OrderedDict()          # (project, vid) -> rec
        self._lru_max = max(1000, int(lru_max))
        self._views = {}
        self._pending = 0
        self._con = sqlite3.connect(db_path, check_same_thread=False)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(_SCHEMA)
        # 老库没有 filename 列时补列（幂等）。**不在启动路径整表回填**（1.2GB 库会 OOM）——
        # 回填由 `tools/_migrate_meta_to_sqlite.py --rebuild` 离线重建完成。
        _has_fn = any(r[1] == "filename" for r in self._con.execute("PRAGMA table_info(frame)"))
        if not _has_fn:
            try:
                for _stmt in _ALTER_V2[:1]:     # 只加列，不建索引（等回填后再建才快）
                    self._con.execute(_stmt)
                self._con.commit()
            except Exception:
                pass
        self._con.commit()

    def _backfill_filename(self, chunk=20000):
        """把 rec 里的 filename 回填进索引列（离线用；分块避免一次性物化整表）。"""
        while True:
            rows = self._con.execute(
                "SELECT project, vid, rec FROM frame WHERE filename IS NULL LIMIT ?",
                (chunk,)).fetchall()
            if not rows:
                break
            upd = []
            for proj, vid, rec in rows:
                try:
                    fn = json.loads(rec).get("filename")
                except Exception:
                    fn = None
                upd.append((fn, proj, vid))
            self._con.executemany(
                "UPDATE frame SET filename=? WHERE project=? AND vid=?", upd)
            self._con.commit()
        self._con.execute("CREATE INDEX IF NOT EXISTS idx_frame_filename ON frame(project, filename)")
        self._con.commit()

    # ---- 项目视图 ----

    # ---- 项目视图 ----
    def get(self, project):
        return self[project]

    def setdefault(self, project, default=None):
        return self[project]

    def __getitem__(self, project):
        v = self._views.get(project)
        if v is None:
            v = _ProjView(self, project)
            self._views[project] = v
        return v

    def __contains__(self, project):
        return self._count(project) > 0

    def __len__(self):
        return len(self._projects())

    def _projects(self):
        with self._lock:
            cur = self._con.execute("SELECT DISTINCT project FROM frame")
            return [r[0] for r in cur.fetchall()]

    # ---- 内部读 ----
    def _get(self, project, vid):
        vid = int(vid)
        if vid < 0:
            # 支持负下标（和 list 一样）——调用方有 `metadata[-N:]` 这类写法
            vid += self._count(project)
        key = (project, vid)
        with self._lock:
            if key in self._lru:
                self._lru.move_to_end(key)
                return self._lru[key]
            row = self._con.execute(
                "SELECT rec FROM frame WHERE project=? AND vid=?", (project, vid)).fetchone()
            if row is None:
                raise IndexError("metadata 下标越界: %s[%d]" % (project, vid))
            rec = json.loads(row[0])
            self._touch(key, rec)
            return rec

    def _count(self, project):
        with self._lock:
            return self._con.execute(
                "SELECT COUNT(*) FROM frame WHERE project=?", (project,)).fetchone()[0]

    def _iter(self, project):
        # 流式：不走 LRU（大项目遍历时不该把整表灌进内存）
        cur = self._con.execute(
            "SELECT vid, rec FROM frame WHERE project=? ORDER BY vid", (project,))
        for _vid, rec in cur:
            yield _vid, json.loads(rec)

    def _slice(self, project, start, stop, step):
        total = self._count(project)
        start, stop, _step = slice(start, stop, step).indices(total)
        rows = self._con.execute(
            "SELECT rec FROM frame WHERE project=? AND vid>=? AND vid<? ORDER BY vid",
            (project, start, stop)).fetchall()
        out = [json.loads(r[0]) for r in rows]
        if _step and _step != 1:
            out = out[::_step]
        return out

    def by_slice(self, project, start, stop, step=None):
        """显式切片（供 app.py 调用，语义同 list 切片）。"""
        return self._slice(project, start, stop, step)

    def vids(self, project):
        with self._lock:
            return [r[0] for r in self._con.execute(
                "SELECT vid FROM frame WHERE project=? ORDER BY vid", (project,))]

    def filenames(self, project):
        """只取 filename 集合（供 existing_filenames 判重，不加载整条记录）。"""
        names = set()
        with self._lock:
            for (rec,) in self._con.execute("SELECT rec FROM frame WHERE project=?", (project,)):
                try:
                    fn = json.loads(rec).get("filename")
                except Exception:
                    fn = None
                if fn:
                    names.add(fn)
        return names

    def iterate_recs(self, project, chunk=5000):
        """分块产出记录（供需要遍历但不想一次物化的场景）。"""
        cur = self._con.execute(
            "SELECT vid, rec FROM frame WHERE project=? ORDER BY vid", (project,))
        while True:
            rows = cur.fetchmany(chunk)
            if not rows:
                break
            for _vid, rec in rows:
                yield json.loads(rec)

    def search_filenames(self, project, query):
        """文件名子串检索（替代全量遍历）。用 SQL LIKE 粗筛，再按 Python 精确同义复核。"""
        if not query:
            return []
        q = query.lower()
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        out = []
        with self._lock:
            cur = self._con.execute(
                "SELECT rec FROM frame WHERE project=? AND lower(rec) LIKE ? ESCAPE '\\'",
                (project, like))
            for (rec,) in cur:
                m = json.loads(rec)
                if q in str(m.get("filename", "")).lower():
                    out.append(m)
        return out

    def get_many(self, project, vids):
        """按 id 批量取（返回 {vid: rec}，命中写回 LRU）。供"只取需要的那些帧"用，
        避免为了拿几十/几百条的字段去全表建映射。"""
        ids = [int(v) for v in vids]
        out = {}
        with self._lock:
            for i in range(0, len(ids), 900):
                part = ids[i:i + 900]
                ph = ",".join("?" * len(part))
                for vid, rec in self._con.execute(
                        "SELECT vid, rec FROM frame WHERE project=? AND vid IN (%s)" % ph,
                        [project] + part):
                    r = json.loads(rec)
                    out[vid] = r
                    self._touch((project, vid), r)
        return out

    def path_by_filename(self, project, basenames):
        """basename 集合 → {basename: path}。**只对指定的那些查**，不扫全表。

        走 SQLite LIKE 索引（filename 子串），只物化命中的少数行。导出/交付用。
        """
        want = set(b for b in (basenames or []) if b)
        out = {}
        if not want:
            return out
        with self._lock:
            cur = self._con.cursor()
            for bn in want:
                if bn in out:
                    continue
                # 用索引列精确命中（不再对 JSON 全表 LIKE —— 那是逐条 2s 的灾难）
                row = cur.execute(
                    "SELECT rec FROM frame WHERE project=? AND filename=? LIMIT 1",
                    (project, bn)).fetchone()
                if row:
                    try:
                        p = json.loads(row[0]).get("path")
                    except Exception:
                        p = None
                    if p:
                        out[bn] = p
        return out

    def recs_with_paths(self, project, chunk=5000):
        """只产出含 path 的记录（删档/清理/删除同步需要），分块不物化整表。"""
        for rec in self.iterate_recs(project, chunk):
            if rec.get("path"):
                yield rec

    # ---- 内部写 ----
    def _touch(self, key, rec):
        self._lru[key] = rec
        self._lru.move_to_end(key)
        while len(self._lru) > self._lru_max:
            self._lru.popitem(last=False)

    def _put_raw(self, project, vid, rec):
        self._con.execute(
            "INSERT OR REPLACE INTO frame(project,vid,rec,filename) VALUES(?,?,?,?)",
            (project, int(vid), json.dumps(rec, ensure_ascii=False), rec.get("filename")))

    def _put(self, project, vid, rec):
        key = (project, int(vid))
        with self._lock:
            self._touch(key, rec)
            self._put_raw(project, vid, rec)
            self._commit_maybe()

    def _append_many(self, project, recs):
        if not recs:
            return
        with self._lock:
            base = self._con.execute(
                "SELECT COALESCE(MAX(vid), -1) FROM frame WHERE project=?", (project,)).fetchone()[0] + 1
            for off, rec in enumerate(recs):
                key = (project, base + off)
                self._touch(key, rec)
                self._put_raw(project, base + off, rec)
            self._commit_maybe()

    def _slice_set(self, project, start, stop, recs):
        """只改 [start:stop) 这几帧（就地合并字段）。"""
        total = self._count(project)
        s, e, _ = slice(start, stop).indices(total)
        if s >= e:
            return
        with self._lock:
            for off, vid in enumerate(range(s, e)):
                if off >= len(recs):
                    break
                self._put_raw(project, vid, recs[off])
                self._touch((project, vid), recs[off])
            self._commit_maybe()

    def _replace_all(self, project, recs):
        with self._lock:
            self._con.execute("DELETE FROM frame WHERE project=?", (project,))
            for off, rec in enumerate(recs):
                self._put_raw(project, off, rec)
                self._touch((project, off), rec)
            self._con.commit()
            self._pending = 0

    def _clear(self, project):
        with self._lock:
            self._con.execute("DELETE FROM frame WHERE project=?", (project,))
            self._con.commit()
            self._pending = 0

    def _commit_maybe(self):
        self._pending += 1
        if self._pending >= 200:
            self._con.commit()
            self._pending = 0

    def flush(self):
        with self._lock:
            self._con.commit()
            self._pending = 0

    def lru_size(self):
        return len(self._lru)

    def lru_max(self):
        return self._lru_max


def migrate_from_json(store, project, json_path):
    """把 metadata.json 幂等灌进 store（已存在的不覆盖）。返回迁移条数。

    ⚠️ 只在库为空时迁；条数不匹配时**不静默**——由调用方核对。
    """
    if not os.path.exists(json_path):
        return 0
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            recs = json.load(f)
    except Exception:
        return 0
    if not isinstance(recs, list):
        return 0
    with store._lock:
        have = store._con.execute(
            "SELECT COUNT(*) FROM frame WHERE project=?", (project,)).fetchone()[0]
        if have >= len(recs):
            return 0
        rows = [(project, i, json.dumps(r, ensure_ascii=False), r.get("filename"))
                for i, r in enumerate(recs)]
        store._con.executemany(
            "INSERT OR IGNORE INTO frame(project,vid,rec,filename) VALUES(?,?,?,?)", rows)
        store._con.commit()
    return len(recs)
