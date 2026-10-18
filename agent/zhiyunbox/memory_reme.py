"""ReMe 本地 BM25 记忆后端（直接嵌入，不依赖外部模型）。

为什么不用 `ReMeLightMemoryManager`：它读 QwenPaw 的 agent 配置与全局凭据，
在没有模型接口的环境里既不启动也不索引；而且它的 `memory_search` 会把调用方
附加的过滤参数丢掉。这里直接嵌入 reme-ai 0.4.1.11 的组件栈：

    tokenizer(regex) + keyword_index(bm25) + file_graph(local) + file_store(local)

写入必须走 `file_store.upsert([(FileNode, [FileChunk, ...])])`：只写
`keyword_index.add_docs` 不写 chunk 时，重启 `load()` 会按 chunk 重建 BM25，
把孤立索引清空——那是"写过但重启即丢"的假索引。每条记忆一个 chunk，
chunk.path = `notes/<projection_id>.md`，因此后端召回结果能反查回业务投影，
来源、事项、版本都由业务库（而不是模型或后端）决定。

资源生命周期：所有 ReMe 调用都在同一个后台事件循环线程里执行，
不反复 `asyncio.run`（反复建/关循环会让被放弃的调用随循环关闭，
也会让"超时立即返回"变成"等线程退出"）。
"""
from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from typing import Any

BACKEND_NAME = "reme_bm25"

# ReMe 组件装配：本地 BM25，不需要 embedding/LLM；jobs 关掉后台巡检，
# 记忆索引由业务写入驱动，不引入"空闲时自动改索引"的隐式行为。
REME_CONFIG: dict[str, Any] = {
    "metadata_dir": "metadata",
    "session_dir": "session",
    "mem_session_dir": "mem_session",
    "resource_dir": "resource",
    "daily_dir": "daily",
    "digest_dir": "digest",
    "service": {"backend": "http"},
    "enable_logo": False,
    "log_to_console": False,
    "components": {
        "tokenizer": {"default": {"backend": "regex"}},
        "keyword_index": {"default": {"backend": "bm25"}},
        "file_graph": {"default": {"backend": "local"}},
        "file_store": {"default": {"backend": "local", "embedding_store": "",
                                   "keyword_index": "default", "file_graph": "default"}},
    },
    "jobs": {},
}


class _Loop:
    """进程内单例后台事件循环（记忆专用）。

    超时时取消 future 但不关循环：晚回的结果没有写入权，循环仍可继续服务
    后续调用；关闭只在进程退出时发生一次。
    """

    _instance: "_Loop | None" = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="zhiyunbox-memory-loop",
                                        daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    @classmethod
    def get(cls) -> "_Loop":
        with cls._lock:
            if cls._instance is None or not cls._instance._thread.is_alive():
                cls._instance = cls()
            return cls._instance

    def run(self, coro, timeout: float = 30.0):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except FuturesTimeout:
            future.cancel()
            raise TimeoutError(f"ReMe 调用未在 {timeout:.1f}s 内完成") from None


class ReMeBm25Backend:
    """一个 owner 一个 ReMe 工作区；写入、索引、召回都在真实后端完成。"""

    name = BACKEND_NAME

    def __init__(self, workspace: Path, *, owner_id: str) -> None:
        self.workspace = Path(workspace)
        self.owner_id = owner_id
        self.status = "new"
        self.error = ""
        self._app = None
        self._store = None
        self._started_at = 0.0
        self._close_lock = threading.Lock()
        self._close_task = None

    # ---------------- 生命周期 ----------------
    def start(self, timeout: float = 60.0) -> dict[str, Any]:
        if self.ready or self._app is not None:
            # Failed/unfinished cleanup still owns this app; do not replace it.
            return self.stats()
        self.workspace.mkdir(parents=True, exist_ok=True)
        try:
            from reme import ReMe
        except Exception as exc:  # pragma: no cover - 取决于环境
            self.status = f"degraded:reme_import({type(exc).__name__})"
            self.error = str(exc)[:200]
            return self.stats()
        started = time.monotonic()
        try:
            app = ReMe(workspace_dir=str(self.workspace), **REME_CONFIG)

            async def _boot():
                await app.start()
                store = app.context.components["file_store"]["default"]
                return store

            self._store = _Loop.get().run(_boot(), timeout=timeout)
            self._app = app
            self.status = "ready"
            self.error = ""
        except Exception as exc:
            self.status = f"degraded:reme_start({type(exc).__name__})"
            self.error = str(exc)[:200]
            self._app = None
            self._store = None
        self._started_at = round(time.monotonic() - started, 3)
        return self.stats()

    def close(self, timeout: float = 30.0) -> None:
        if not self._close_lock.acquire(blocking=False):
            return
        try:
            # Only an actual asyncio Task completion proves the old close exited.
            if self._close_task is not None and not self._close_task.done():
                return
            app = self._app
            if app is None:
                return
            deadline = time.monotonic() + max(0.0, timeout)
            # Reserve a small part of the same budget for confirmed cancellation
            # and ReMe's resource hook; never add a second cleanup budget.
            work_deadline = deadline - min(max(0.0, timeout) * 0.1, 1.0)
            self.status = "closing"
            self._store = None
            failures = []

            async def _cleanup():
                self._close_task = asyncio.current_task()
                for _ in range(2):
                    remaining = work_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        # wait_for waits for the actual coroutine to acknowledge
                        # cancellation. Future.cancel() alone proves no such thing.
                        await asyncio.wait_for(app.close(), timeout=remaining)
                        return True
                    except Exception as exc:
                        failures.append(exc)
                # ReMe's existing shutdown hook serializes component cleanup and
                # closes its own pool. Keep the failure diagnostic, never fake its
                # started flag, if the outer lifecycle entry itself keeps failing.
                if not failures:
                    failures.append(TimeoutError("ReMe 正常关闭工作段已耗尽"))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("ReMe 关闭预算已耗尽")
                await asyncio.wait_for(app._close(), timeout=remaining)
                return False

            try:
                closed = _Loop.get().run(_cleanup(), timeout=max(0.0, deadline - time.monotonic()))
            except Exception as exc:
                failures.append(exc)
                closed = False
            error = failures[0] if failures else None
            if self._app is app:
                if closed:
                    self._app = None
                self.status = f"close_failed:{type(error).__name__}" if error else "closed"
                self.error = str(error)[:200] if error else ""
        finally:
            self._close_lock.release()

    @property
    def ready(self) -> bool:
        return self._store is not None and self.status == "ready"

    # ---------------- 写入 ----------------
    def upsert(self, projection_id: str, text: str, *, timeout: float = 30.0) -> dict[str, Any]:
        """把一条记忆写成 chunk 并落盘；返回真实索引状态。"""
        if not self.ready:
            return {"indexed": False, "reason": self.status or "not_ready"}
        path = _chunk_path(projection_id)

        async def _write():
            from reme.schema import FileChunk, FileFrontMatter, FileNode

            chunk = FileChunk(path=path, start_line=1,
                              end_line=max(1, len(text.splitlines())), text=text)
            chunk.set_hash_id()
            node = FileNode(path=path, st_mtime=time.time(), chunk_ids=[chunk.id],
                            front_matter=FileFrontMatter(name=path))
            await self._store.upsert([(node, [chunk])])
            # 立即落盘：进程被结束时也不丢索引；重启时 load() 按 chunk 重建 BM25
            await self._store.dump()
            return chunk.id

        try:
            chunk_id = _Loop.get().run(_write(), timeout=timeout)
        except Exception as exc:
            return {"indexed": False, "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
        present = chunk_id in getattr(self._store, "file_chunks", {})
        return {"indexed": present, "chunk_id": chunk_id, "path": path,
                "n_docs": self._n_docs()}

    # ---------------- 召回 ----------------
    def search(self, query: str, limit: int = 5, *, timeout: float = 20.0) -> list[dict[str, Any]]:
        """真实 BM25 召回：返回 chunk 路径、文本与分数，来源由调用方核对。"""
        if not self.ready or not (query or "").strip():
            return []

        async def _search():
            return await self._store.keyword_search(query, limit, {})

        try:
            chunks = _Loop.get().run(_search(), timeout=timeout)
        except Exception as exc:
            self.error = f"recall:{type(exc).__name__}: {str(exc)[:160]}"
            return []
        if self.error.startswith("recall:"):
            self.error = ""
        out: list[dict[str, Any]] = []
        for chunk in chunks or []:
            out.append({
                "projection_id": _projection_of(getattr(chunk, "path", "")),
                "path": getattr(chunk, "path", ""),
                "text": getattr(chunk, "text", "") or "",
                "score": float(getattr(chunk, "score", 0.0) or 0.0),
            })
        return out

    def recall_projection(self, projection_id: str, text: str,
                          timeout: float = 20.0) -> str | None:
        """按内容召回验证指定投影：返回被召回文本；空串=未召回；None=后端出错。"""
        if not self.ready:
            return None
        hits = self.search(text[:80], limit=max(3, self._n_docs() or 3), timeout=timeout)
        if self.error.startswith("recall:"):
            return None
        want = _norm(text)
        for hit in hits:
            if hit.get("projection_id") != projection_id:
                continue
            got = _norm(hit.get("text") or "")
            if want and (want in got or got in want) and got:
                return hit.get("text") or ""
        return ""

    async def memory_search(self, query: str, max_results: int = 5, min_score: float = 0):
        """兼容 `ReMeLightMemoryManager` 的形状：返回拼接后的召回文本。

        适配层优先用 `search` / `recall_projection` 做逐条来源核对；
        这个入口只用于"后端是否可用"的探测。
        """
        hits = self.search(query, limit=max_results)
        return "\n".join(h["text"] for h in hits if h.get("text"))

    # ---------------- 观测 ----------------
    def _n_docs(self) -> int:
        index = getattr(self._store, "keyword_index", None)
        return int(getattr(index, "n_docs", 0) or 0)

    def stats(self) -> dict[str, Any]:
        n_docs = self._n_docs() if self._store is not None else 0
        chunks = len(getattr(self._store, "file_chunks", {}) or {}) if self._store else 0
        index_file = self.workspace / "metadata" / "keyword_index"
        files = sorted(p.name for p in index_file.glob("bm25*.pkl")) if index_file.exists() else []
        return {
            "backend": BACKEND_NAME,
            "status": self.status,
            "error": self.error,
            "workspace": str(self.workspace),
            "owner_id": self.owner_id,
            "n_docs": n_docs,
            "chunks_in_store": chunks,
            "index_files": files,
            "index_persisted": bool(files),
            "start_seconds": self._started_at,
            "note": "本地 BM25（无外部模型）；重启时按 chunk 重建索引",
        }


def _chunk_path(projection_id: str) -> str:
    return f"notes/{projection_id}.md"


def _projection_of(path: str) -> str:
    name = (path or "").rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".md") else name


def _norm(text: str) -> str:
    return "".join((text or "").split())
