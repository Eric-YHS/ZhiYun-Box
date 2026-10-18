"""SQLite 持久化：现行状态、任务、事实、检查、提醒、变更与 Outbox。

首版单实例使用 WAL。WAL 只提供读写并行，不提供多写入者：
同事项串行 + 短事务 + 版本校验共同保证不互相覆盖。
模型推理、检索与外部取数都不持有写事务。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from .models import (
    BusinessEvent,
    ChangeSet,
    CheckRun,
    DisclosureEvent,
    Evidence,
    Fact,
    MemoryProjection,
    Notification,
    OutboxEvent,
    Task,
    Watch,
    WatchDraft,
    WatchExecution,
    now_iso,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_draft (
  draft_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, version INTEGER NOT NULL,
  status TEXT NOT NULL, created_watch_id TEXT, data TEXT NOT NULL,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS watch (
  watch_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, company_id TEXT, project_id TEXT,
  version INTEGER NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS task (
  task_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT NOT NULL,
  kind TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS watch_execution (
  owner_id TEXT NOT NULL, watch_id TEXT NOT NULL, data TEXT NOT NULL,
  updated_at TEXT, PRIMARY KEY (owner_id, watch_id)
);
CREATE TABLE IF NOT EXISTS evidence (
  evidence_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT,
  company_id TEXT, project_id TEXT, doc_id TEXT, document_hash TEXT,
  data TEXT NOT NULL, retrieved_at TEXT
);
CREATE TABLE IF NOT EXISTS fact (
  fact_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT, evidence_id TEXT,
  company_id TEXT, project_id TEXT, event_type TEXT, statement_type TEXT,
  effective_period TEXT, verification_status TEXT, data TEXT NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS disclosure_event (
  event_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, company_id TEXT, project_id TEXT,
  event_type TEXT, event_date_or_period TEXT, event_revision INTEGER,
  data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS check_run (
  run_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT NOT NULL, task_id TEXT,
  status TEXT NOT NULL, data TEXT NOT NULL, started_at TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS notification (
  notification_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT NOT NULL,
  event_fingerprint TEXT, event_id TEXT, presentation_kind TEXT,
  delivery_state TEXT, attention_state TEXT, rule_version INTEGER,
  data TEXT NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS change_set (
  change_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT,
  status TEXT NOT NULL, idempotency_key TEXT, data TEXT NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
  event_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT,
  aggregate_type TEXT, aggregate_id TEXT, version INTEGER, kind TEXT,
  status TEXT NOT NULL, available_at TEXT, claimed_by TEXT, claim_until TEXT,
  created_at TEXT, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS business_event (
  event_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, object_type TEXT,
  object_id TEXT, object_version INTEGER, kind TEXT, data TEXT NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS memory_projection (
  projection_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, watch_id TEXT,
  scope TEXT, status TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY, result TEXT NOT NULL, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_watch ON task(watch_id);
CREATE INDEX IF NOT EXISTS idx_fact_watch ON fact(watch_id);
CREATE INDEX IF NOT EXISTS idx_evidence_watch ON evidence(watch_id);
CREATE INDEX IF NOT EXISTS idx_notif_watch ON notification(watch_id);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, available_at);
CREATE INDEX IF NOT EXISTS idx_run_watch_started ON check_run(watch_id, started_at);
"""

# 老库补列：新增列对已存在的数据库用 ALTER TABLE 追加，不重建表、不丢数据
_MIGRATIONS: list[tuple[str, str, str]] = [
    ("outbox", "watch_id", "TEXT"),
    ("outbox", "claimed_by", "TEXT"),
    ("outbox", "claim_until", "TEXT"),
    ("outbox", "created_at", "TEXT"),
]


def _dumps(model: Any) -> str:
    return model.model_dump_json()


def _loads(row: sqlite3.Row, model: type) -> Any:
    return model.model_validate_json(row["data"])


class NotFound(Exception):
    pass


class Store:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # 每线程独立连接：取证阶段会在有界线程池里并发读取，
        # 共享单一连接会让 BEGIN/COMMIT 交错，破坏短事务边界。
        self._local = threading.local()
        self._lock = threading.RLock()
        self._conns: list[sqlite3.Connection] = []
        self.init_db()

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            self._local.tx_depth = 0
            with self._lock:
                self._conns.append(c)
        return c

    # ---------------- 事务 ----------------
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """短事务：只包住校验与写入，不包住模型推理与外部取数。支持嵌套复用。

        写事务由全局锁串行化（单写入者），读操作仍可并发。
        """
        with self._lock:
            conn = self.conn
            depth = getattr(self._local, "tx_depth", 0)
            nested = depth > 0
            if not nested:
                conn.execute("BEGIN IMMEDIATE")
            self._local.tx_depth = depth + 1
            try:
                yield conn
            except BaseException:
                self._local.tx_depth = depth
                if not nested:
                    conn.execute("ROLLBACK")
                raise
            else:
                self._local.tx_depth = depth
                if not nested:
                    conn.execute("COMMIT")

    def _migrate(self) -> None:
        conn = self.conn
        for table, column, decl in _MIGRATIONS:
            try:
                cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            except sqlite3.Error:
                continue
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def init_db(self) -> None:
        with self._lock:
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_watch ON outbox(watch_id, status)")
            # Old outbox tables gain created_at before the index can refer to it.
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_owner_active ON outbox(owner_id, status, available_at, created_at) WHERE status IN ('pending','processing')")

    def close(self) -> None:
        """关闭本 Store 打开过的所有连接（含取证线程池里的按线程连接）。"""
        with self._lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local.conn = None

    # ---------------- 草稿 ----------------
    def save_draft(self, draft: WatchDraft) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO watch_draft VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(draft_id) DO UPDATE SET version=excluded.version, "
                "status=excluded.status, created_watch_id=excluded.created_watch_id, "
                "data=excluded.data, updated_at=excluded.updated_at",
                (draft.draft_id, draft.owner_id, draft.version, draft.status.value,
                 draft.created_watch_id, _dumps(draft), draft.created_at, draft.updated_at),
            )

    def get_draft(self, draft_id: str) -> WatchDraft:
        row = self.conn.execute("SELECT * FROM watch_draft WHERE draft_id=?", (draft_id,)).fetchone()
        if not row:
            raise NotFound(f"draft {draft_id}")
        return _loads(row, WatchDraft)

    def list_drafts(self, owner_id: str, statuses: Sequence[str] | None = None) -> list[WatchDraft]:
        sql = "SELECT * FROM watch_draft WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if statuses:
            sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
            args.extend(statuses)
        sql += " ORDER BY updated_at DESC"
        return [_loads(r, WatchDraft) for r in self.conn.execute(sql, args).fetchall()]

    # ---------------- 关注 ----------------
    def save_watch(self, watch: Watch) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO watch VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(watch_id) DO UPDATE SET company_id=excluded.company_id, "
                "project_id=excluded.project_id, version=excluded.version, "
                "status=excluded.status, data=excluded.data, updated_at=excluded.updated_at",
                (watch.watch_id, watch.owner_id, watch.company_id, watch.project_id,
                 watch.version, watch.status.value, _dumps(watch), watch.created_at, watch.updated_at),
            )

    def get_watch(self, watch_id: str) -> Watch:
        row = self.conn.execute("SELECT * FROM watch WHERE watch_id=?", (watch_id,)).fetchone()
        if not row:
            raise NotFound(f"watch {watch_id}")
        return _loads(row, Watch)

    def list_watches(self, owner_id: str, statuses: Sequence[str] | None = None) -> list[Watch]:
        sql = "SELECT * FROM watch WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if statuses:
            sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
            args.extend(statuses)
        sql += " ORDER BY created_at"
        return [_loads(r, Watch) for r in self.conn.execute(sql, args).fetchall()]

    # ---------------- 任务 ----------------
    def save_task(self, task: Task) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO task VALUES (?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                "status=excluded.status, data=excluded.data, updated_at=excluded.updated_at",
                (task.task_id, task.owner_id, task.watch_id, task.kind.value,
                 task.status.value, _dumps(task), task.updated_at),
            )

    def get_task(self, task_id: str) -> Task:
        row = self.conn.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            raise NotFound(f"task {task_id}")
        return _loads(row, Task)

    def list_tasks(self, watch_id: str) -> list[Task]:
        rows = self.conn.execute("SELECT * FROM task WHERE watch_id=? ORDER BY kind", (watch_id,)).fetchall()
        return [_loads(r, Task) for r in rows]

    def get_execution(self, owner_id: str, watch_id: str) -> WatchExecution:
        row = self.conn.execute(
            "SELECT * FROM watch_execution WHERE owner_id=? AND watch_id=?", (owner_id, watch_id)
        ).fetchone()
        if row:
            return _loads(row, WatchExecution)
        return WatchExecution(owner_id=owner_id, watch_id=watch_id)

    def save_execution(self, ex: WatchExecution) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO watch_execution VALUES (?,?,?,?) ON CONFLICT(owner_id, watch_id) "
                "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                (ex.owner_id, ex.watch_id, _dumps(ex), ex.updated_at),
            )

    # ---------------- 事项执行租约 ----------------
    def acquire_lease(self, owner_id: str, watch_id: str, lease_owner: str,
                      ttl_seconds: int, now: str) -> tuple[bool, int, list[str]]:
        """原子租约：读取、判断与写入必须在同一个写事务里完成。

        拆成"先读后写"会让两个执行者都读到空持有者、都拿到同一代次。
        返回 (是否取得, 代次, 被合并的触发原因)；未取得时返回当前代次与待合并原因。
        """
        with self.tx() as c:
            row = c.execute(
                "SELECT data FROM watch_execution WHERE owner_id=? AND watch_id=?",
                (owner_id, watch_id)).fetchone()
            ex = (_loads(row, WatchExecution) if row
                  else WatchExecution(owner_id=owner_id, watch_id=watch_id))
            current = datetime.fromisoformat(now)
            try:
                until = datetime.fromisoformat(ex.lease_until) if ex.lease_until else current
            except ValueError:
                until = current
            if ex.lease_owner and ex.lease_owner != lease_owner and until > current:
                return False, ex.lease_generation, list(ex.pending_trigger_reasons)
            generation = ex.lease_generation + 1
            if ex.lease_owner == lease_owner and until > current:
                generation = ex.lease_generation      # 同一次有效租约续期不重建代次
            ex.lease_owner = lease_owner
            ex.lease_generation = generation
            ex.lease_until = (current + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
            ex.updated_at = now
            c.execute(
                "INSERT INTO watch_execution VALUES (?,?,?,?) ON CONFLICT(owner_id, watch_id) "
                "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                (ex.owner_id, ex.watch_id, _dumps(ex), ex.updated_at))
            return True, generation, []

    def release_lease(self, owner_id: str, watch_id: str, lease_owner: str, now: str) -> bool:
        with self.tx() as c:
            row = c.execute(
                "SELECT data FROM watch_execution WHERE owner_id=? AND watch_id=?",
                (owner_id, watch_id)).fetchone()
            if not row:
                return False
            ex = _loads(row, WatchExecution)
            if ex.lease_owner != lease_owner:
                return False
            ex.lease_owner = ""
            ex.lease_until = now
            ex.updated_at = now
            c.execute("UPDATE watch_execution SET data=?, updated_at=? WHERE owner_id=? AND watch_id=?",
                      (_dumps(ex), now, owner_id, watch_id))
            return True

    def take_pending_reasons(self, owner_id: str, watch_id: str) -> list[str]:
        with self.tx() as c:
            row = c.execute(
                "SELECT data FROM watch_execution WHERE owner_id=? AND watch_id=?",
                (owner_id, watch_id)).fetchone()
            if not row:
                return []
            ex = _loads(row, WatchExecution)
            reasons = list(ex.pending_trigger_reasons)
            if reasons:
                ex.pending_trigger_reasons = []
                ex.updated_at = now_iso()
                c.execute("UPDATE watch_execution SET data=?, updated_at=? WHERE owner_id=? AND watch_id=?",
                          (_dumps(ex), ex.updated_at, owner_id, watch_id))
            return reasons

    def add_pending_reason(self, owner_id: str, watch_id: str, reason: str) -> None:
        with self.tx() as c:
            row = c.execute(
                "SELECT data FROM watch_execution WHERE owner_id=? AND watch_id=?",
                (owner_id, watch_id)).fetchone()
            ex = (_loads(row, WatchExecution) if row
                  else WatchExecution(owner_id=owner_id, watch_id=watch_id))
            if reason not in ex.pending_trigger_reasons:
                ex.pending_trigger_reasons.append(reason)
                ex.updated_at = now_iso()
                c.execute(
                    "INSERT INTO watch_execution VALUES (?,?,?,?) ON CONFLICT(owner_id, watch_id) "
                    "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                    (ex.owner_id, ex.watch_id, _dumps(ex), ex.updated_at))

    def save_execution(self, ex: WatchExecution) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO watch_execution VALUES (?,?,?,?) ON CONFLICT(owner_id, watch_id) "
                "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                (ex.owner_id, ex.watch_id, _dumps(ex), ex.updated_at),
            )

    # ---------------- 证据 ----------------
    def _guard_object_scope(self, c, table: str, key: str, identifier: str,
                            owner_id: str, watch_id: str) -> None:
        """An ID cannot change ownership or adopt/downgrade legacy scope."""
        row = c.execute(f"SELECT * FROM {table} WHERE {key}=?", (identifier,)).fetchone()
        if row is None:
            return
        data = json.loads(row["data"])
        expected = (owner_id, watch_id)
        if (data.get("owner_id", ""), data.get("watch_id", "")) != expected:
            raise PermissionError("既有对象不能更换 owner/watch 或降格为无归属历史")
        if "owner_id" in row.keys() and (row["owner_id"], row["watch_id"]) != expected:
            raise PermissionError("对象存储归属与正文归属不一致，不能覆盖")

    def save_evidence(self, ev: Evidence) -> None:
        with self.tx() as c:
            self._guard_object_scope(c, "evidence", "evidence_id", ev.evidence_id, ev.owner_id, ev.watch_id)
            c.execute(
                "INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(evidence_id) DO UPDATE SET "
                "data=excluded.data, retrieved_at=excluded.retrieved_at",
                (ev.evidence_id, ev.owner_id, ev.watch_id, ev.company_id, ev.project_id,
                 ev.doc_id, ev.document_hash, _dumps(ev), ev.retrieved_at),
            )

    def get_evidence(self, evidence_id: str) -> Evidence:
        row = self.conn.execute("SELECT * FROM evidence WHERE evidence_id=?", (evidence_id,)).fetchone()
        if not row:
            raise NotFound(f"evidence {evidence_id}")
        return _loads(row, Evidence)

    def find_evidence_by_doc(self, owner_id: str, watch_id: str, doc_id: str) -> Evidence | None:
        # 同一 doc_id 可能有多个正文版本（修订）：取最新入库的那个，
        # 旧版本继续保留可回看。retrieved_at 精度为秒，用 rowid 兜底定序
        row = self.conn.execute(
            "SELECT * FROM evidence WHERE owner_id=? AND watch_id=? AND doc_id=? "
            "ORDER BY retrieved_at DESC, rowid DESC",
            (owner_id, watch_id, doc_id),
        ).fetchone()
        return _loads(row, Evidence) if row else None

    def list_evidence(self, owner_id: str, watch_id: str | None = None) -> list[Evidence]:
        sql = "SELECT * FROM evidence WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if watch_id:
            sql += " AND watch_id=?"
            args.append(watch_id)
        return [_loads(r, Evidence) for r in self.conn.execute(sql + " ORDER BY retrieved_at, rowid", args).fetchall()]

    def list_current_evidence(self, owner_id: str, watch_id: str) -> list[Evidence]:
        """每个来源/文档最后成功读取的版本；空文档ID不能互相替代。"""
        latest: dict[tuple[str, str], Evidence] = {}
        for evidence in self.list_evidence(owner_id, watch_id):
            if (evidence.owner_id, evidence.watch_id) != (owner_id, watch_id):
                continue
            latest[(evidence.source_id, evidence.doc_id or evidence.evidence_id)] = evidence
        return list(latest.values())

    def list_current_facts(self, owner_id: str, watch_id: str) -> list[Fact]:
        """当前判断用每份文档最后成功读取的版本；list_facts 保留历史。

        不同文档的明确更正由断言规则处理，不能把原公告其他期间一起删除。
        抽取失败不写新 Evidence，自然保留上一个成功版本。
        """
        current = {e.evidence_id for e in self.list_current_evidence(owner_id, watch_id)}
        obsolete = {e.evidence_id for e in self.list_evidence(owner_id, watch_id)} - current
        facts = [fact for fact in self.list_facts(owner_id, watch_id=watch_id)
                 if (fact.owner_id, fact.watch_id) == (owner_id, watch_id)]
        owned_ids = {fact.fact_id for fact in facts}
        # Old raw history may contain foreign correction IDs. Do not rewrite or
        # adopt those edges into a current projection, even before reevaluation.
        return [fact.model_copy(update={"contradicts_fact_ids": [fid for fid in fact.contradicts_fact_ids
                                                               if fid in owned_ids]})
                for fact in facts if fact.evidence_id not in obsolete]

    # ---------------- 事实 ----------------
    def save_fact(self, fact: Fact) -> None:
        with self.tx() as c:
            self._guard_object_scope(c, "fact", "fact_id", fact.fact_id, fact.owner_id, fact.watch_id)
            c.execute(
                "INSERT INTO fact VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(fact_id) DO UPDATE SET "
                "verification_status=excluded.verification_status, data=excluded.data",
                (fact.fact_id, fact.owner_id, fact.watch_id, fact.evidence_id, fact.company_id,
                 fact.project_id, fact.event_type.value, fact.statement_type.value,
                 fact.effective_period, fact.verification_status.value, _dumps(fact), fact.created_at),
            )

    def get_fact(self, fact_id: str) -> Fact:
        row = self.conn.execute("SELECT * FROM fact WHERE fact_id=?", (fact_id,)).fetchone()
        if not row:
            raise NotFound(f"fact {fact_id}")
        return _loads(row, Fact)

    def list_facts(self, owner_id: str, watch_id: str | None = None,
                   project_id: str | None = None) -> list[Fact]:
        sql = "SELECT * FROM fact WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if watch_id:
            sql += " AND watch_id=?"
            args.append(watch_id)
        if project_id:
            sql += " AND project_id=?"
            args.append(project_id)
        return [_loads(r, Fact) for r in self.conn.execute(sql + " ORDER BY created_at", args).fetchall()]

    # ---------------- 披露事件 ----------------
    def save_event(self, ev: DisclosureEvent) -> None:
        if bool(ev.owner_id) != bool(ev.watch_id):
            raise ValueError("披露事件 owner/watch 必须同时指定")
        if ev.owner_id:
            from .ids import scoped_event_id

            if ev.event_id != scoped_event_id(ev.owner_id, ev.watch_id, ev.fingerprint):
                raise ValueError("披露事件身份与 owner/watch 不一致")
        with self.tx() as c:
            self._guard_object_scope(c, "disclosure_event", "event_id", ev.event_id, ev.owner_id, ev.watch_id)
            if ev.owner_id:
                for getter, table, key, identifiers in (
                        (self.get_fact, "fact", "fact_id", ev.fact_ids),
                        (self.get_evidence, "evidence", "evidence_id", ev.evidence_ids)):
                    for identifier in identifiers:
                        item = getter(identifier)
                        if (item.owner_id, item.watch_id) != (ev.owner_id, ev.watch_id):
                            raise PermissionError("披露事件不能关联其他 owner/watch 的对象")
                        self._guard_object_scope(c, table, key, identifier, ev.owner_id, ev.watch_id)
            c.execute(
                "INSERT INTO disclosure_event VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET "
                "event_revision=excluded.event_revision, data=excluded.data",
                (ev.event_id, ev.fingerprint, ev.company_id, ev.project_id, ev.event_type,
                 ev.event_date_or_period, ev.event_revision, _dumps(ev)),
            )

    def get_event(self, event_id: str) -> DisclosureEvent:
        row = self.conn.execute("SELECT * FROM disclosure_event WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            raise NotFound(f"event {event_id}")
        return _loads(row, DisclosureEvent)

    def find_event(self, fingerprint: str, *, owner_id: str = "",
                   watch_id: str = "") -> DisclosureEvent | None:
        """Exact business scope; omitted scope reads legacy history only.

        Legacy rows remain untouched. Their public identity or mixed Fact IDs
        cannot authorize adoption into a current owner/watch instance.
        """
        if bool(owner_id) != bool(watch_id):
            raise ValueError("披露事件查询须同时指定 owner/watch")
        row = self.conn.execute(
            "SELECT * FROM disclosure_event WHERE fingerprint=? "
            "AND COALESCE(json_extract(data,'$.owner_id'),'')=? "
            "AND COALESCE(json_extract(data,'$.watch_id'),'')=? "
            "ORDER BY event_revision DESC,rowid DESC LIMIT 1",
            (fingerprint, owner_id, watch_id),
        ).fetchone()
        return _loads(row, DisclosureEvent) if row else None

    # ---------------- 检查 ----------------
    def save_run(self, run: CheckRun) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO check_run VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "status=excluded.status, data=excluded.data, finished_at=excluded.finished_at",
                (run.run_id, run.owner_id, run.watch_id, run.task_id, run.status,
                 _dumps(run), run.started_at, run.finished_at),
            )

    def get_run(self, run_id: str) -> CheckRun:
        row = self.conn.execute("SELECT * FROM check_run WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise NotFound(f"run {run_id}")
        return _loads(row, CheckRun)

    def list_runs(self, watch_id: str, limit: int = 50) -> list[CheckRun]:
        rows = self.conn.execute(
            "SELECT * FROM check_run WHERE watch_id=? ORDER BY started_at DESC,rowid DESC LIMIT ?", (watch_id, limit)
        ).fetchall()
        return [_loads(r, CheckRun) for r in rows]

    def has_committed_evidence_receipt(self, owner_id: str, watch_id: str,
                                       evidence_id: str, *, exclude_run_id: str = "") -> bool:
        """该用户/事项是否已成功提交此精确证据；不靠时间或展示列表上限。

        多文档前缀提交中的完整 Evidence 也算成功收据，不要求整个请求未读数为零。
        当前提交先保存自身 run，调用方须显式排除它；失败与分块未完成不算收据。
        """
        try:
            evidence = self.get_evidence(evidence_id)
        except NotFound:
            return False
        coverage = evidence.read_coverage or {}
        if (evidence.owner_id != owner_id or evidence.watch_id != watch_id
                or ("complete" in coverage and coverage["complete"] is not True)
                or coverage.get("error")):
            return False
        rows = self.conn.execute(
            "SELECT data FROM check_run WHERE owner_id=? AND watch_id=? "
            "AND status='committed' AND run_id<>?", (owner_id, watch_id, exclude_run_id))
        for row in rows:
            run = _loads(row, CheckRun)
            if (run.owner_id == owner_id and run.watch_id == watch_id
                    and run.run_id != exclude_run_id and run.status == "committed"
                    and run.source_status in ("ok", "no_material") and run.finished_at
                    and not run.error and not run.stale_reason
                    and evidence_id in run.evidence_ids):
                return True
        return False

    def latest_finished_attempt(self, owner_id: str, watch_id: str, version: int) -> CheckRun | None:
        """最近已准入终态；不让展示列表上限或旧版/stale记录决定退避。"""
        rows = self.conn.execute(
            "SELECT data FROM check_run WHERE owner_id=? AND watch_id=? "
            "AND status IN ('failed','committed') ORDER BY finished_at DESC,rowid DESC",
            (owner_id, watch_id))
        for row in rows:
            run = _loads(row, CheckRun)
            if run.rule_version == version:
                return run
        return None

    def find_completed_request(self, owner_id: str, watch_id: str,
                               request_event_id: str, version: int) -> CheckRun | None:
        """精确请求的完整成功结果；不受列表最近 50 条的展示上限影响。

        调用方在短事务内与现行事项/请求一起核对，旧 JSON 的空请求字段不匹配。
        """
        rows = self.conn.execute(
            "SELECT data FROM check_run WHERE owner_id=? AND watch_id=? AND status='committed' "
            "ORDER BY started_at DESC,rowid DESC", (owner_id, watch_id))
        for row in rows:
            run = _loads(row, CheckRun)
            if (run.owner_id == owner_id and run.watch_id == watch_id
                    and ((run.trigger_reason.value in ("initial", "rule_reevaluation") and run.request_event_id == request_event_id)
                         or (run.trigger_reason.value == "scheduled_review"
                             and run.origin_request_event_id == request_event_id))
                    and run.rule_version == version and run.status == "committed"
                    and run.source_status in ("ok", "no_material") and run.finished_at
                    and run.unread_documents == 0
                    and not run.error and not run.stale_reason):
                return run
        return None

    def latest_request_attempt(self, owner_id: str, watch_id: str,
                               request_event_id: str, version: int) -> CheckRun | None:
        """Latest admitted terminal for this exact cause, without display limits."""
        if not request_event_id:
            return None
        rows = self.conn.execute(
            "SELECT data FROM check_run WHERE owner_id=? AND watch_id=? "
            "AND status IN ('failed','committed') ORDER BY finished_at DESC,rowid DESC",
            (owner_id, watch_id))
        for row in rows:
            run = _loads(row, CheckRun)
            root = (run.request_event_id if run.trigger_reason.value in ("initial", "rule_reevaluation")
                    else run.origin_request_event_id if run.trigger_reason.value == "scheduled_review" else "")
            if (root == request_event_id and run.rule_version == version and run.finished_at
                    and not run.stale_reason):
                return run
        return None

    # ---------------- 提醒 ----------------
    def save_notification(self, n: Notification) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO notification VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(notification_id) "
                "DO UPDATE SET delivery_state=excluded.delivery_state, "
                "attention_state=excluded.attention_state, data=excluded.data",
                (n.notification_id, n.owner_id, n.watch_id, n.event_fingerprint, n.event_id,
                 n.presentation_kind.value, n.delivery_state, n.attention_state, n.rule_version,
                 _dumps(n), n.created_at),
            )

    def get_notification(self, notification_id: str) -> Notification:
        row = self.conn.execute("SELECT * FROM notification WHERE notification_id=?", (notification_id,)).fetchone()
        if not row:
            raise NotFound(f"notification {notification_id}")
        return _loads(row, Notification)

    def list_notifications(self, owner_id: str, watch_id: str | None = None,
                           include_withdrawn: bool = True) -> list[Notification]:
        sql = "SELECT * FROM notification WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if watch_id:
            sql += " AND watch_id=?"
            args.append(watch_id)
        if not include_withdrawn:
            sql += " AND attention_state != 'withdrawn'"
        return [_loads(r, Notification) for r in self.conn.execute(sql + " ORDER BY created_at", args).fetchall()]

    def find_notification_by_fingerprint(self, owner_id: str, watch_id: str,
                                         fingerprint: str, event_id: str = "") -> Notification | None:
        sql = "SELECT * FROM notification WHERE owner_id=? AND watch_id=? AND event_fingerprint=?"
        args: list[Any] = [owner_id, watch_id, fingerprint]
        if event_id:
            sql += " AND event_id=?"
            args.append(event_id)
        row = self.conn.execute(sql + " ORDER BY created_at DESC, rowid DESC LIMIT 1", args).fetchone()
        return _loads(row, Notification) if row else None

    # ---------------- 变更 ----------------
    def save_change(self, ch: ChangeSet) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO change_set VALUES (?,?,?,?,?,?,?) ON CONFLICT(change_id) DO UPDATE SET "
                "status=excluded.status, data=excluded.data",
                (ch.change_id, ch.owner_id, ch.watch_id, ch.status, ch.idempotency_key,
                 _dumps(ch), ch.created_at),
            )

    def get_change(self, change_id: str) -> ChangeSet:
        row = self.conn.execute("SELECT * FROM change_set WHERE change_id=?", (change_id,)).fetchone()
        if not row:
            raise NotFound(f"change {change_id}")
        return _loads(row, ChangeSet)

    def list_changes(self, watch_id: str | None = None, owner_id: str | None = None) -> list[ChangeSet]:
        sql = "SELECT * FROM change_set WHERE 1=1"
        args: list[Any] = []
        if watch_id:
            sql += " AND watch_id=?"
            args.append(watch_id)
        if owner_id:
            sql += " AND owner_id=?"
            args.append(owner_id)
        return [_loads(r, ChangeSet) for r in self.conn.execute(sql + " ORDER BY created_at", args).fetchall()]

    def find_change_by_key(self, key: str) -> ChangeSet | None:
        row = self.conn.execute("SELECT * FROM change_set WHERE idempotency_key=?", (key,)).fetchone()
        return _loads(row, ChangeSet) if row else None

    # ---------------- Outbox ----------------
    def get_outbox_event(self, event_id: str) -> OutboxEvent:
        row = self.conn.execute("SELECT data FROM outbox WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            raise NotFound(f"outbox {event_id}")
        return _loads(row, OutboxEvent)

    def find_initial_request(self, owner_id: str, watch_id: str, version: int) -> OutboxEvent | None:
        """创建时写入的第一条初查请求，保留其原 event_id（不另造请求）。"""
        rows = self.conn.execute(
            "SELECT data FROM outbox WHERE owner_id=? AND watch_id=? AND version=? "
            "AND kind='check.requested' ORDER BY created_at,rowid", (owner_id, watch_id, version))
        for row in rows:
            ev = _loads(row, OutboxEvent)
            if (ev.aggregate_type == "watch" and ev.aggregate_id == watch_id
                    and ev.payload.get("watch_id") == watch_id and ev.payload.get("reason") == "initial"):
                return ev
        return None

    def is_check_request_root(self, ev: OutboxEvent) -> bool:
        """Prove a root's watch identity and, for reevaluation, applied change."""
        if (ev.kind != "check.requested" or not ev.owner_id or not ev.watch_id
                or ev.aggregate_type != "watch" or ev.aggregate_id != ev.watch_id
                or ev.payload.get("watch_id") != ev.watch_id):
            return False
        reason = ev.payload.get("reason")
        if reason == "initial":
            return True
        if reason != "rule_reevaluation":
            return False
        change_id = ev.payload.get("change_id")
        undo = ev.payload.get("undo", False)
        if not isinstance(change_id, str) or not change_id or type(undo) is not bool:
            return False
        try:
            change = self.get_change(change_id)
        except NotFound:
            return False
        targets = change.changed_watch_ids or change.target_watch_ids or [change.watch_id]
        expected = change.expected_versions_by_watch.get(ev.watch_id, change.expected_version)
        version_matches = (ev.version > expected + 1 if undo else ev.version == expected + 1)
        return bool(change.owner_id == ev.owner_id and ev.watch_id in targets and ev.version > 0
                    and expected > 0 and version_matches
                    and change.status in ("applied", "undone")
                    and (not undo or change.status == "undone"))

    def find_reevaluation_request(self, owner_id: str, watch_id: str, version: int,
                                  change_id: str, *, undo: bool = False) -> OutboxEvent | None:
        """Exact persisted apply/undo request; ambiguous duplicate IDs fail closed."""
        if not change_id or type(undo) is not bool:
            return None
        rows = self.conn.execute(
            "SELECT data FROM outbox WHERE owner_id=? AND watch_id=? AND version=? "
            "AND kind='check.requested' ORDER BY rowid", (owner_id, watch_id, version))
        matches = []
        for row in rows:
            ev = _loads(row, OutboxEvent)
            if (ev.payload.get("reason") == "rule_reevaluation"
                    and ev.payload.get("change_id") == change_id
                    and ev.payload.get("undo", False) is undo and self.is_check_request_root(ev)):
                matches.append(ev)
        return matches[0] if len(matches) == 1 else None

    def retry_origin(self, ev: OutboxEvent) -> tuple[OutboxEvent, CheckRun] | None:
        """证明补查来自哪条初查及哪次失败；不凭同事项/相近时间猜因果。

        旧事件只接受失败 writer 生成的完整确定性 event_id 与持久运行相互印证。
        缺少证明时返回 None，调用方仍执行该事件，不能把它当冗余取消。
        """
        if (ev.kind != "check.requested" or ev.payload.get("retry") is not True
                or ev.payload.get("reason") != "scheduled_review"
                or ev.aggregate_type != "watch" or ev.aggregate_id != ev.watch_id
                or ev.payload.get("watch_id") != ev.watch_id):
            return None
        origin_id = ev.payload.get("origin_run_id")
        root_id = ev.payload.get("origin_request_event_id")
        if origin_id or root_id:
            if not origin_id or not root_id:
                return None
            try:
                origins = [self.get_run(origin_id)]
            except NotFound:
                return None
        else:
            rows = self.conn.execute(
                "SELECT data FROM check_run WHERE owner_id=? AND watch_id=? AND status='failed'",
                (ev.owner_id, ev.watch_id))
            origins = [_loads(row, CheckRun) for row in rows]
        for origin in origins:
            root = (origin.request_event_id if origin.trigger_reason.value in ("initial", "rule_reevaluation")
                    else origin.origin_request_event_id)
            expected = (f"out-retry-{ev.watch_id}-{origin.run_id}" if origin.source_status == "failed"
                        else f"out-incomplete-{ev.watch_id}-{origin.run_id}")
            if (origin.owner_id != ev.owner_id or origin.watch_id != ev.watch_id
                    or origin.rule_version != ev.version or origin.status != "failed"
                    or origin.source_status not in ("failed", "incomplete", "error") or not origin.finished_at or not root
                    or (root_id and root_id != root) or ev.event_id != expected):
                continue
            try:
                request = self.get_outbox_event(root)
            except NotFound:
                continue
            if (request.owner_id == ev.owner_id and request.watch_id == ev.watch_id
                    and self.is_check_request_root(request)
                    and (request.payload.get("reason") == "initial" or request.version == origin.rule_version)):
                return request, origin
        return None

    def retire_request_retries(self, owner_id: str, watch_id: str, request_event_id: str,
                               version: int, completed_run_id: str) -> list[str]:
        """完整成功同事务撤下其已证明的 pending 补查，不抢在途 claim。"""
        retired = []
        with self.tx() as c:
            watch = self.get_watch(watch_id)
            completed = self.find_completed_request(owner_id, watch_id, request_event_id, version)
            if (watch.owner_id != owner_id or watch.version != version or watch.status.value != "active"
                    or completed is None or completed.run_id != completed_run_id):
                return retired
            rows = c.execute(
                "SELECT data FROM outbox WHERE owner_id=? AND watch_id=? AND version=? "
                "AND kind='check.requested' AND status='pending'", (owner_id, watch_id, version)).fetchall()
            for row in rows:
                ev = _loads(row, OutboxEvent)
                if ev.claim_owner:
                    continue
                causal = self.retry_origin(ev)
                if causal is None or causal[0].event_id != request_event_id or causal[0].version != version:
                    continue
                ev.status = "cancelled"
                ev.payload.update({"origin_run_id": causal[1].run_id,
                                   "origin_request_event_id": request_event_id,
                                   "superseded_by_run_id": completed_run_id,
                                   "cancel_reason": "origin_request_completed"})
                c.execute("UPDATE outbox SET status='cancelled', data=? WHERE event_id=? AND status='pending'",
                          (_dumps(ev), ev.event_id))
                retired.append(ev.event_id)
        return retired

    def _insert_outbox(self, c: sqlite3.Connection, ev: OutboxEvent) -> None:
        c.execute(
            "INSERT INTO outbox VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET "
            "watch_id=excluded.watch_id, status=excluded.status, available_at=excluded.available_at, "
            "data=excluded.data",
            (ev.event_id, ev.owner_id, ev.watch_id, ev.aggregate_type, ev.aggregate_id,
             ev.version, ev.kind, ev.status, ev.available_at, ev.claim_owner, ev.claim_until,
             ev.created_at, _dumps(ev)),
        )

    def enqueue(self, ev: OutboxEvent) -> None:
        with self.tx() as c:
            self._insert_outbox(c, ev)

    def enqueue_once(self, ev: OutboxEvent) -> bool:
        """同一业务事件只保留一条在途实例（事件 ID 由业务语义决定）。

        已存在且仍在途/已终态就不再新建——这是"同一提醒同修订只投递一次"的落点。
        只有失败且允许重试时才把它重新排进队列。
        """
        with self.tx() as c:
            row = c.execute("SELECT status FROM outbox WHERE event_id=?", (ev.event_id,)).fetchone()
            if row:
                if row["status"] in ("pending", "processing", "done", "cancelled"):
                    return False
                ev.status = "pending"
                ev.attempts = 0
                ev.claim_owner = ""
                ev.claim_until = ""
                c.execute("UPDATE outbox SET status='pending', available_at=?, data=?, "
                          "claimed_by='', claim_until='' WHERE event_id=?",
                          (ev.available_at, _dumps(ev), ev.event_id))
                return True
            self._insert_outbox(c, ev)
            return True

    def claim_outbox(self, limit: int = 20, now: str = "", claim_owner: str = "",
                     lease_seconds: int = 120, owner_id: str = "") -> list[OutboxEvent]:
        """原子领取：SELECT 与 UPDATE 在同一写事务里，并写入领取者与到期时间。

        领取按 owner 过滤：一个用户的消费者不能领走另一个用户的事件，
        否则"投递失败"会把别人的提醒记成 done 而永久丢失。
        过期未完成的 processing 事件会被重新领取，进程崩溃不会让事件永久卡住；
        未过期的领取不会被抢走。
        """
        now = now or now_iso()
        until = (datetime.fromisoformat(now) + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        with self.tx() as c:
            sql = ("SELECT * FROM outbox WHERE status IN ('pending','processing') "
                   "AND (available_at IS NULL OR available_at<=?) "
                   "AND (claim_until IS NULL OR claim_until<=?)")
            args: list[Any] = [now, now]
            if owner_id:
                sql += " AND owner_id=?"
                args.append(owner_id)
            rows = c.execute(sql + " ORDER BY available_at, created_at LIMIT ?",
                             args + [limit]).fetchall()
            events: list[OutboxEvent] = []
            for r in rows:
                ev = _loads(r, OutboxEvent)
                ev.status = "processing"
                ev.claim_owner = claim_owner
                ev.claim_until = until
                c.execute(
                    "UPDATE outbox SET status='processing', claimed_by=?, claim_until=?, data=? "
                    "WHERE event_id=? AND status IN ('pending','processing')",
                    (claim_owner, until, _dumps(ev), ev.event_id))
                events.append(ev)
        return events

    def finish_outbox(self, event_id: str, error: str = "", retry_at: str = "",
                      claim_owner: str = "") -> bool:
        """完成领取到的事件：领取/完成绑定同一身份。

        带上 claim_owner 时，只有当前持有者能落终态；领取已被回收或被
        其他消费者接管时返回 False，绝不把别人的在途事件标成 done。
        """
        row = self.conn.execute("SELECT data FROM outbox WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            return False
        ev = OutboxEvent.model_validate_json(row["data"])
        # 带身份的完成必须是当前持有者：事件已被回收、已被别人接管、
        # 或已落终态（持有者已清空）时，一律返回 False，
        # 绝不让非持有者把事件标成 done 造成重复记账。
        if claim_owner and ev.claim_owner != claim_owner:
            return False
        ev.last_error = error
        ev.attempts += 1
        ev.claim_owner = ""
        ev.claim_until = ""
        if error and retry_at:
            # 失败但可重试：回到可领取状态并安排下次时间
            ev.status = "pending"
            ev.available_at = retry_at
        else:
            ev.status = "failed" if error else "done"
        with self.tx() as c:
            c.execute("UPDATE outbox SET status=?, available_at=?, data=?, claimed_by='', claim_until='' "
                      "WHERE event_id=?" + (" AND claimed_by=?" if claim_owner else ""),
                      (ev.status, ev.available_at, _dumps(ev), event_id)
                      + ((claim_owner,) if claim_owner else ()))
        return True

    def release_outbox(self, event_id: str, claim_owner: str = "") -> bool:
        """交还领取（不改 attempts、不排退避）：用于本消费者无权处理的事件，
        让它对真正的属主消费者保持可领取，而不是被标成 done 丢失。"""
        row = self.conn.execute("SELECT data FROM outbox WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            return False
        ev = OutboxEvent.model_validate_json(row["data"])
        # 与 finish_outbox 同一纪律：只有当前持有者能交还；
        # 已落终态或已被接管的事件不能被"交还"回pending造成重复投递。
        if claim_owner and ev.claim_owner != claim_owner:
            return False
        ev.status = "pending"
        ev.claim_owner = ""
        ev.claim_until = ""
        with self.tx() as c:
            c.execute("UPDATE outbox SET status='pending', data=?, claimed_by='', claim_until='' "
                      "WHERE event_id=?" + (" AND claimed_by=?" if claim_owner else ""),
                      (_dumps(ev), event_id) + ((claim_owner,) if claim_owner else ()))
        return True

    def defer_outbox(self, event_id: str, available_at: str, claim_owner: str) -> bool:
        """按当前领取身份延期，不计失败/attempt、不抢他人的claim。"""
        with self.tx() as c:
            row = c.execute("SELECT * FROM outbox WHERE event_id=?", (event_id,)).fetchone()
            if not row:
                return False
            ev = _loads(row, OutboxEvent)
            if (not claim_owner or ev.status != "processing" or ev.claim_owner != claim_owner
                    or row["claimed_by"] != claim_owner):
                return False
            ev.status = "pending"
            ev.available_at = available_at
            ev.claim_owner = ev.claim_until = ""
            changed = c.execute(
                "UPDATE outbox SET status='pending',available_at=?,data=?,claimed_by='',claim_until='' "
                "WHERE event_id=? AND status='processing' AND claimed_by=?",
                (available_at, _dumps(ev), event_id, claim_owner))
            return changed.rowcount == 1

    def requeue_all_processing(self) -> int:
        """强制对账（单消费者维护用）：把领取后未完成的事件全部放回可领取状态。

        多消费者部署不要用它做恢复——那会抢走仍有效的其他消费者所有权，
        恢复请用按 claim_until 过期回收的 requeue_expired_claims。
        """
        with self.tx() as c:
            cur = c.execute(
                "UPDATE outbox SET status='pending', claimed_by='', claim_until='' "
                "WHERE status='processing'")
            return cur.rowcount or 0

    def requeue_expired_claims(self, now: str = "") -> int:
        """重启对账：领取后未完成的事件在租约到期后回到可领取状态。

        列与 data 必须一起改写：finish_outbox / claim_outbox 都从 data 读
        持有者身份，只改列会让已回收的事件在 data 里仍挂着旧属主，
        新消费者完成时被误判成 ownership_lost。
        """
        now = now or now_iso()
        n = 0
        with self.tx() as c:
            rows = c.execute(
                "SELECT event_id, data FROM outbox "
                "WHERE status='processing' AND (claim_until IS NULL OR claim_until<=?)",
                (now,)).fetchall()
            for r in rows:
                ev = OutboxEvent.model_validate_json(r["data"])
                ev.status = "pending"
                ev.claim_owner = ""
                ev.claim_until = ""
                c.execute(
                    "UPDATE outbox SET status='pending', claimed_by='', claim_until='', data=? "
                    "WHERE event_id=?", (_dumps(ev), ev.event_id))
                n += 1
        return n

    def cancel_outbox(self, aggregate_id: str, kinds: Sequence[str] | None = None) -> int:
        sql = "SELECT event_id, data FROM outbox WHERE aggregate_id=? AND status='pending'"
        args: list[Any] = [aggregate_id]
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args.extend(kinds)
        rows = self.conn.execute(sql, args).fetchall()
        with self.tx() as c:
            for r in rows:
                ev = OutboxEvent.model_validate_json(r["data"])
                ev.status = "cancelled"
                c.execute("UPDATE outbox SET status='cancelled', data=? WHERE event_id=?",
                          (_dumps(ev), r["event_id"]))
        return len(rows)

    def cancel_outbox_by_watch(self, watch_id: str, kinds: Sequence[str] | None = None) -> int:
        """按事项取消：提醒投递事件的 aggregate_id 是 notification_id，
        只按 aggregate_id 取消会漏掉它们，必须按 watch_id 取消。"""
        sql = "SELECT event_id, data FROM outbox WHERE watch_id=? AND status='pending'"
        args: list[Any] = [watch_id]
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args.extend(kinds)
        rows = self.conn.execute(sql, args).fetchall()
        with self.tx() as c:
            for r in rows:
                ev = OutboxEvent.model_validate_json(r["data"])
                ev.status = "cancelled"
                c.execute("UPDATE outbox SET status='cancelled', data=? WHERE event_id=?",
                          (_dumps(ev), r["event_id"]))
        return len(rows)

    def list_outbox(self, owner_id: str, status: str | None = None) -> list[OutboxEvent]:
        sql = "SELECT * FROM outbox WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if status:
            sql += " AND status=?"
            args.append(status)
        return [_loads(r, OutboxEvent) for r in
                self.conn.execute(sql + " ORDER BY created_at, available_at", args).fetchall()]

    # ---------------- 业务事件 / 记忆投影 ----------------
    def save_business_event(self, ev: BusinessEvent) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO business_event VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET "
                "data=excluded.data",
                (ev.event_id, ev.owner_id, ev.object_type, ev.object_id, ev.object_version,
                 ev.kind, _dumps(ev), ev.created_at),
            )

    def list_business_events(self, owner_id: str, object_id: str | None = None) -> list[BusinessEvent]:
        sql = "SELECT * FROM business_event WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if object_id:
            sql += " AND object_id=?"
            args.append(object_id)
        return [_loads(r, BusinessEvent) for r in self.conn.execute(sql + " ORDER BY created_at", args).fetchall()]

    def save_projection(self, p: MemoryProjection) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO memory_projection VALUES (?,?,?,?,?,?,?) ON CONFLICT(projection_id) DO UPDATE SET "
                "status=excluded.status, data=excluded.data",
                (p.projection_id, p.owner_id, p.watch_id, p.scope, p.status, _dumps(p), p.created_at),
            )

    def list_projections(self, owner_id: str, watch_id: str | None = None) -> list[MemoryProjection]:
        sql = "SELECT * FROM memory_projection WHERE owner_id=?"
        args: list[Any] = [owner_id]
        if watch_id:
            sql += " AND watch_id=?"
            args.append(watch_id)
        return [_loads(r, MemoryProjection) for r in self.conn.execute(sql + " ORDER BY created_at", args).fetchall()]

    # ---------------- 幂等 ----------------
    def get_idempotent(self, key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT result FROM idempotency WHERE key=?", (key,)).fetchone()
        return json.loads(row["result"]) if row else None

    def put_idempotent(self, key: str, result: dict[str, Any]) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO idempotency VALUES (?,?,?)",
                      (key, json.dumps(result, ensure_ascii=False), ""))
