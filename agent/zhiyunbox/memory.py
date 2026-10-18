"""来源可核对的记忆投影与检索。

ReMe 本地 BM25 和本地降级共用业务库登记、正文摘要与生命周期校验。
索引只负责找到片段；用户/事项归属、当前理由和规则版本以业务库为准。
历史可以回看，但不把过时规则或原对话重新当成现行要求。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable

from .ids import new_id
from .models import MemoryProjection, now_iso

_QWENPAW_IMPORT_ERROR = ""
try:  # 真实框架可用时走 ReMe
    from qwenpaw.agents.memory.reme_light_memory_manager import ReMeLightMemoryManager  # type: ignore
except Exception as exc:  # pragma: no cover - 取决于是否安装框架
    ReMeLightMemoryManager = None  # type: ignore
    _QWENPAW_IMPORT_ERROR = str(exc)


class MemoryAdapter:
    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.owner_id = ctx.owner_id
        self.agent_id = f"{ctx.settings.memory_agent_id}-{_hash(ctx.owner_id)}"
        self.working_dir = Path(ctx.settings.memory_working_dir or
                                (ctx.settings.root / "data" / "memory" / ctx.owner_id))
        self._reme = None
        self._backend = None            # ReMeBm25Backend（真实本地 BM25）
        self._upserts: dict[str, dict[str, Any]] = {}
        self.status = "disabled"
        self.start_error = ""
        self._init_backend()

    # ---------------- 后端选择 ----------------
    def _init_backend(self) -> None:
        if not self.ctx.settings.memory_enabled:
            self.status = "disabled"
            return
        kind = str(getattr(self.ctx.settings, "memory_backend", "local") or "local").lower()
        if kind != "reme":
            # 没有配置真实后端时明确降级：本地投影仍可写可检索，
            # 但不宣称"已进入记忆后端"。
            self.status = "degraded:backend_not_configured"
            return
        try:
            backend = getattr(self.ctx, "memory_backend", None)
            if backend is None:
                from .memory_reme import ReMeBm25Backend

                backend = ReMeBm25Backend(self.working_dir / "reme", owner_id=self.owner_id)
                info = backend.start()
                # 同一进程内复用同一个 ReMe 实例：不反复 start/close，
                # 也不为每个 Orchestrator 各起一套索引
                try:
                    setattr(self.ctx, "memory_backend", backend)
                except Exception:
                    pass
                if not backend.ready:
                    self.start_error = str(info.get("error") or info.get("status") or "")
            self._backend = backend
            self._reme = backend
            self.status = "reme_bm25" if backend.ready else f"degraded:{backend.status}"
        except Exception as exc:
            self._reme = None
            self._backend = None
            self.status = f"degraded:{type(exc).__name__}:{str(exc)[:80]}"
            self.start_error = str(exc)

    # ---------------- 写入 ----------------
    @staticmethod
    def _resolve_kind(kind: str, *, source_event_id: str = "", scope: str = "") -> str:
        """推断生命周期类型：没显式给出时按来源判定，不用同一把尺子处理。

        rule（规则/条件）会随事项版本更替而被替代；reason（关注理由与主体）
        与 fact（有证据出处的事实）不因条件版本变化而失效；history 是纠正/
        撤销等来由记录。撤销与历史证据因此不会被"新版来了就删"误伤。
        """
        text = (kind or "").strip().lower()
        if text:
            return text
        if source_event_id:
            return "fact"
        if (scope or "").strip().lower() == "preference":
            return "preference"
        return "rule"

    def record(self, text: str, *, watch_id: str = "", scope: str = "watch",
               source_event_id: str = "", business_version: int = 0,
               kind: str = "") -> MemoryProjection:
        """写入记忆：状态按真实落点记账，不提前宣布成功。

        pending  -> 只落了投影记录，vault 文件还没写成
        degraded-> 没有记忆后端（或后端不可用）：本地可落盘可检索，
                   但绝不冒充"已进入记忆后端"
        saved   -> 本地 vault 已落盘；后端是否存在、是否召回，由
                   record_verified 单独验证后才可能升级
        indexed -> 指定后端检索召回验证通过（唯一能叫"已索引"的状态）

        不能只因为"构造了一个 ReMe 实例"就标 indexed，
        也不能因为本地 notes 命中就证明后端已索引。
        """
        # 同一正文在 Windows/Linux 落盘后使用相同摘要。
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        file_ref = ""
        resolved_kind = self._resolve_kind(kind, source_event_id=source_event_id, scope=scope)
        p = MemoryProjection(
            projection_id=new_id("mem"), owner_id=self.owner_id, agent_id=self.agent_id,
            working_dir=str(self.working_dir), watch_id=watch_id, scope=scope,
            source_event_id=source_event_id, business_version=business_version,
            kind=resolved_kind, content_hash=content_hash, status="pending",
        )
        if resolved_kind == "reason" and watch_id:
            watch = self.ctx.store.get_watch(watch_id)
            if watch.owner_id != self.owner_id:
                raise PermissionError("不能记录其他用户的关注理由")
            p.reason_snapshot = watch.reason_current
        try:
            vault = self.working_dir / "notes"
            vault.mkdir(parents=True, exist_ok=True)
            path = vault / f"{p.projection_id}.md"
            payload = {
                "owner_id": self.owner_id, "watch_id": watch_id, "scope": scope,
                "source_event_id": source_event_id, "business_version": business_version,
                "kind": resolved_kind, "recorded_at": now_iso(),
            }
            path.write_text(f"---\n{json.dumps(payload, ensure_ascii=False)}\n---\n{text}\n",
                            encoding="utf-8")
            file_ref = str(path)
            p.file_ref = file_ref
            # 有记忆后端才可能走向 saved/indexed；没有就明确降级
            p.status = "saved" if self._reme is not None else "degraded"
            upsert = self._upsert_backend(p, text)
            if upsert is not None:
                # 后端写入失败只说明"没进索引"，本地仍可读：保持 saved 并记下原因
                self._upserts[p.projection_id] = upsert
                if not upsert.get("indexed"):
                    p.status = "saved"
        except Exception:
            p.status = "degraded"
        self.ctx.store.save_projection(p)
        return p

    def _upsert_backend(self, p: MemoryProjection, text: str) -> dict[str, Any] | None:
        """把投影写进真实后端并落盘；后端不可用/写入失败都如实返回。"""
        backend = self._backend
        if backend is None or not getattr(backend, "ready", False):
            return None
        try:
            return backend.upsert(p.projection_id, text)
        except Exception as exc:
            return {"indexed": False, "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}

    def mark_indexed(self, projection_id: str, verified: bool) -> None:
        """检索验证后才允许标 indexed；验证失败退回 degraded 并说明原因。"""
        try:
            p = [x for x in self.ctx.store.list_projections(self.owner_id)
                 if x.projection_id == projection_id][0]
        except Exception:
            return
        p.status = "indexed" if verified else "degraded"
        self.ctx.store.save_projection(p)

    def record_verified(self, text: str, *, watch_id: str = "", scope: str = "watch",
                        source_event_id: str = "", business_version: int = 0,
                        kind: str = "") -> dict[str, Any]:
        """写入并逐项验证，返回真实状态与各项证据，不把替身当真实端到端。

        返回 breakdown：
        local_disk            本地 vault 是否落盘
        local_search          本地投影检索是否命中
        backend               后端状态：unavailable / error / empty_recall / recalled
        backend_recall_verified 指定后端是否真正召回到本条内容
        """
        p = self.record(text, watch_id=watch_id, scope=scope,
                        source_event_id=source_event_id, business_version=business_version,
                        kind=kind)
        upsert = self._upserts.pop(p.projection_id, {}) or {}
        result: dict[str, Any] = {
            "projection_id": p.projection_id, "status": p.status, "file_ref": p.file_ref,
            "kind": p.kind,
            "local_disk": bool(p.file_ref), "local_search": False,
            "backend": "unavailable", "backend_recall_verified": False,
            # 后端写入（真实索引）与后端召回分开记账：
            # 写进去不等于能召回，召回一条也不能证明索引文件已落盘。
            # None = 没有可观测的写入结果（后端由外部注入/未启用），
            # 不因此否定召回证据；False = 后端明确报告没写进索引。
            "backend_indexed": (bool(upsert.get("indexed")) if upsert else None),
            "backend_n_docs": int(upsert.get("n_docs", 0) or 0),
            "backend_write_error": str(upsert.get("reason", "") or ""),
        }
        # 本地可检索：与后端状态分开记账
        try:
            local_hits = self._local_search(text, len(self.ctx.store.list_projections(self.owner_id)))
            result["local_search"] = any(h["projection_id"] == p.projection_id for h in local_hits)
        except Exception:
            result["local_search"] = False

        if self._reme is not None:
            backend = self._backend
            if backend is not None and hasattr(backend, "recall_projection"):
                recalled = backend.recall_projection(p.projection_id, text)
            else:
                recalled = self._backend_recall(text)
            if recalled is None:
                result["backend"] = "error"
                p.status = "saved"          # 后端检索异常：不宣称已索引，也不假装没写
            elif recalled and result["backend_indexed"] is not False:
                result["backend"] = "recalled"
                result["backend_recall_verified"] = True
                p.status = "indexed"
            elif recalled and result["backend_indexed"] is False:
                # 召回命中但不能证明本条已写入索引：不升级状态
                result["backend"] = "recalled_unverified"
                p.status = "saved"
            else:
                result["backend"] = "empty_recall"
                # 后端返回空：本地命中不能证明后端已索引，保持 saved
                p.status = "saved"
            self.ctx.store.save_projection(p)
        result["status"] = p.status
        return result

    def _backend_recall(self, text: str) -> str | None:
        """指定后端召回验证：返回按内容范围归属到本条的文本；空串表示未召回；
        None 表示后端调用本身出错。"""
        try:
            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                return None
            chunk = asyncio.run(self._reme.memory_search(text[:80], max_results=3, min_score=0))
            raw = _chunk_to_text(chunk)
            if not raw or _NON_CONTENT.search(raw):
                return ""
            matched = self._match_projection(raw)
            if matched is None:
                return ""
            projection, owned = matched
            if not owned:
                return ""
            want = _norm_ws(text)
            return "\n".join(owned) if want and any(want[:24] in _norm_ws(line) for line in owned) else ""
        except Exception:
            return None

    # ---------------- 检索 ----------------
    def search(self, query: str, *, watch_id: str = "", limit: int = 5,
               include_history: bool = False) -> list[dict[str, Any]]:
        """检索历史与修改来由；结果按业务来源约束过滤。

        返回的每条都必须带可核对来源（本地投影文件或 ReMe 检索路径）；
        来源无法核对的一律不进结果，不能当执行依据。

        include_history=False（默认）只返回**当前有效**的记忆：已被更高版本
        替代的规则不作为现行规则返回，因此不会进入执行或需求理解上下文。
        include_history=True 时额外返回被替代的条目，并标注
        `valid=false` / `historical=true` / `superseded_by_version`。
        """
        if limit <= 0 or not query.strip():
            return []
        # 先过滤归属与有效性，再截取结果；旧规则不能挤掉现行规则。
        candidate_limit = max(limit, len(self.ctx.store.list_projections(self.owner_id)))
        snippets: list[dict[str, Any]] = []
        if self._backend is not None and getattr(self._backend, "ready", False):
            # 真实 ReMe BM25 召回：chunk 路径反查业务投影，逐条核对来源
            snippets.extend(self._reme_chunk_search(query, candidate_limit))
        elif self._reme is not None:
            snippets.extend(self._reme_search(query, candidate_limit))
        snippets.extend(self._local_search(query, candidate_limit))
        # 来源核对后的业务词命中优先；同一投影保留更相关的片段，等分仍优先后端。
        snippets.sort(key=lambda s: s.get("query_match_score", 0), reverse=True)
        return self._filter(snippets, watch_id, limit, include_history=include_history)

    def search_history(self, query: str, *, watch_id: str = "", limit: int = 5
                       ) -> list[dict[str, Any]]:
        """显式回看历史：被替代的规则与历史来由一起返回，且逐条标注失效原因。"""
        return self.search(query, watch_id=watch_id, limit=limit, include_history=True)

    # ---------------- 有效性（来源真实 ≠ 当前有效） ----------------
    def project_change(self, change, watch, *, undo: bool = False) -> None:
        """把已提交变更投影到记忆；确认、直接修改和撤销共用一个入口。

        业务库仍是权威状态。投影按事项/版本/类型去重，重复确认不新增记忆；
        理由只在该字段改动时重写，不随条件升级被无故替代。
        """
        if watch.owner_id != self.owner_id or change.owner_id != self.owner_id:
            raise PermissionError("不能投影其他用户的变更")
        before = change.after if undo else change.before_by_watch.get(watch.watch_id, change.before)
        after = change.before_by_watch.get(watch.watch_id, change.inverse_patch) if undo else change.after
        action = "撤销" if undo else "纠正"
        notes = {
            "history": f"{action}：{before} → {after}",
            "rule": f"关注规则（v{watch.version}）：{watch.condition.label()}",
        }
        if "reason" in after:
            notes["reason"] = f"关注理由：{watch.reason_current}"
        existing = {(p.kind, p.business_version, p.source_event_id)
                    for p in self.ctx.store.list_projections(self.owner_id)
                    if p.watch_id == watch.watch_id}
        event = f"{change.change_id}:{'undo' if undo else 'apply'}"
        for kind, text in notes.items():
            if (kind, watch.version, event) not in existing:
                self.record_verified(text, watch_id=watch.watch_id, scope="watch",
                                     source_event_id=event, business_version=watch.version, kind=kind)

    def _current_version(self, watch_id: str) -> int | None:
        """业务库里本用户事项的当前版本；来源未知时不授予现行规则身份。"""
        if not watch_id:
            return None
        version: int | None = None
        try:
            watch = self.ctx.store.get_watch(watch_id)
            if watch.owner_id != self.owner_id:
                return None
            version = int(getattr(watch, "version", 0) or 0)
        except Exception:
            version = None
        return version

    def _projection_body(self, projection: MemoryProjection) -> str | None:
        """只读取业务登记且正文未变的本用户投影，不信任目录中的孤立文件。"""
        if projection.owner_id != self.owner_id or not projection.file_ref:
            return None
        try:
            raw = Path(projection.file_ref).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        parts = raw.split("\n---\n", 1)
        if len(parts) != 2:
            return None
        body = parts[1].removesuffix("\n")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
        if projection.content_hash and digest != projection.content_hash:
            return None
        return body

    @staticmethod
    def _snippet(projection: MemoryProjection, text: str, source: str, *, query: str = "",
                 body: str | None = None, **extra) -> dict[str, Any]:
        """后端与本地降级共用业务库中的归属和生命周期元数据。"""
        kind = projection.kind or MemoryAdapter._resolve_kind(
            "", source_event_id=projection.source_event_id, scope=projection.scope)
        reason_snapshot = projection.reason_snapshot
        projected_reason = False
        if kind == "reason" and "原话=" in text:
            # 早期整句请求投影只提供理由；旧条件不能借长期理由重新进入上下文。
            match = re.search(r"理由=(.*?)\s+原话=", text, re.DOTALL)
            if match:
                reason_snapshot = match.group(1).strip()
                text = f"关注理由：{reason_snapshot}"
                projected_reason = True
        keys = _keywords(query)
        excerpt, truncated = _excerpt(text, keys)
        folded, excerpt_folded = text.casefold(), excerpt.casefold()
        start = body.find(excerpt) if body is not None and not projected_reason else -1
        return {"projection_id": projection.projection_id, "text": excerpt,
                "source": source, "watch_id": projection.watch_id, "scope": projection.scope,
                "source_event_id": projection.source_event_id,
                "business_version": projection.business_version,
                "kind": kind, "reason_snapshot": reason_snapshot,
                "matched_terms": [key for key in keys if key in excerpt_folded],
                "query_match_score": sum(1 for key in keys if key in folded),
                "excerpt_start": start if start >= 0 else None,
                "excerpt_end": start + len(excerpt) if start >= 0 else None,
                "excerpt_truncated": truncated,
                "excerpt_basis": ("reason_projection" if projected_reason else
                                  "projection_body" if start >= 0 else "verified_recall"),
                "file_ref": projection.file_ref, "verified": True, **extra}

    def _validity(self, snippet: dict[str, Any]) -> tuple[bool, str]:
        """规则随事项版本替代；理由仅被显式更新的理由替代。"""
        kind = str(snippet.get("kind") or "rule").strip().lower()
        if kind in ("fact", "history", "preference"):
            return True, ""
        sid = str(snippet.get("watch_id") or "")
        version = int(snippet.get("business_version") or 0)
        current = self._current_version(sid)
        if kind == "reason":
            if sid and current is not None and snippet.get("reason_snapshot") is not None:
                watch = self.ctx.store.get_watch(sid)
                if snippet["reason_snapshot"] != watch.reason_current:
                    return False, "该理由与事项当前确认的理由不一致"
            # 当前理由的版本独立于提醒条件。先查所有登记理由，再按查询词召回，
            # 否则只命中旧理由的检索会让它错误复活。
            versions = [p.business_version for p in self.ctx.store.list_projections(self.owner_id)
                        if p.watch_id == sid and p.kind == "reason"
                        and (current is None or p.business_version <= current)]
            latest = max(versions, default=version)
            if version < latest:
                return False, f"该理由属于 v{version}，已被 v{latest} 的理由替代"
        if not sid or not version:
            return True, ""
        if current is None:
            return False, "无法核对该事项的当前版本"
        if version > current:
            return False, f"该记忆版本 v{version} 高于事项当前 v{current}，未生效"
        if kind == "rule" and version < current:
            return False, f"该规则属于 v{version}，已被当前 v{current} 替代"
        return True, ""

    def _reme_chunk_search(self, query: str, limit: int) -> list[dict[str, Any]]:
        """真实后端召回 + 来源核对。

        后端返回的是 chunk（path/text/score）；path 也只能证明"命中了哪条投影"，
        是否仍属于当前事项、哪个版本、什么范围，全部以业务库记录为准。
        chunk 文本必须能在投影正文里逐字对上，否则不采信。
        """
        try:
            hits = self._backend.search(query, limit=max(limit, 5))
        except Exception as exc:
            return [{"text": "", "source": "reme_error", "watch_id": "", "scope": "unknown",
                     "business_version": 0, "file_ref": "", "error": str(exc)}]
        if not hits:
            return []
        projections = {p.projection_id: p
                       for p in self.ctx.store.list_projections(self.owner_id)}
        out: list[dict[str, Any]] = []
        for hit in hits:
            p = projections.get(str(hit.get("projection_id") or ""))
            if p is None or not p.file_ref or p.owner_id != self.owner_id:
                continue
            body = self._projection_body(p)
            if body is None:
                continue
            chunk_text = str(hit.get("text") or "").strip()
            if not chunk_text or _norm_ws(chunk_text) not in _norm_ws(body):
                continue          # 后端内容与业务投影对不上：来源不可证，不采信
            out.append(self._snippet(p, chunk_text, "reme", query=query, body=body, backend="reme_bm25",
                                     chunk_path=hit.get("path", ""), score=hit.get("score", 0.0)))
        return out

    def _reme_search(self, query: str, limit: int) -> list[dict[str, Any]]:
        """ReMe 检索：返回的片段必须能对上业务侧某条投影才算来源可核对。

        逐行按内容范围归属：前缀相同只证明开头一致，
        返回内容里掺的其他项目/其他事项文字不算本投影的来源。
        """
        try:
            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                return []  # 已在事件循环中时不嵌套执行，降级为本地检索
            chunk = asyncio.run(self._reme.memory_search(query, max_results=limit, min_score=0))
            text = _chunk_to_text(chunk)
            if not text or _NON_CONTENT.search(text):
                return []
            matched = self._match_projection(text)
            if matched is None:
                # 无法对应到任何已知投影：来源、范围、版本都核不上，不作为执行依据
                return []
            projection, owned = matched
            if not owned:
                return []
            return [self._snippet(projection, "\n".join(owned), "reme", query=query,
                                  body=self._projection_body(projection))]
        except Exception as exc:
            return [{"text": "", "source": "reme_error", "watch_id": "", "scope": "unknown",
                     "business_version": 0, "file_ref": "", "error": str(exc)}]

    def _match_projection(self, text: str):
        """把 ReMe 返回内容对上业务侧投影：按逐行内容范围核验归属。

        返回 (投影, 归属于该投影的内容)；范围核不上就不采信：
        - 行整体落在投影正文内 -> 整行可证，归并行；
        - 行里掺了投影正文之外的内容（同行追加、前缀追加）-> 只归还
          已知正文本身，不把整行当成本投影的来源——无换行时"已存正文；
          其他内容"里的"其他内容"归属无法证明，一律不授予当前事项；
        - 部分重合（既不包含也不被包含）-> 不可证，不归还。
        """
        lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
        if not lines:
            return None
        best: tuple[Any, list[str]] | None = None
        for p in self.ctx.store.list_projections(self.owner_id):
            content = self._projection_body(p)
            if content is None:
                continue
            content_n = _norm_ws(content)
            if not content_n:
                continue
            owned: list[str] = []
            for ln in lines:
                ln_n = _norm_ws(ln)
                if not ln_n:
                    continue
                if ln_n in content_n:
                    # 整行都在投影正文内：整行可证
                    owned.append(ln)
                elif content_n in ln_n:
                    # 行内含投影正文但也含别的内容：只归还已知正文本身
                    if content not in owned:
                        owned.append(content)
            if not owned:
                continue
            if best is None or len(owned) > len(best[1]):
                best = (p, owned)
        return best

    def _local_search(self, query: str, limit: int) -> list[dict[str, Any]]:
        """降级检索：直接读业务侧投影文件，按关键词命中。"""
        out: list[dict[str, Any]] = []
        keys = [k for k in _keywords(query)]
        for projection in self.ctx.store.list_projections(self.owner_id):
            body = self._projection_body(projection)
            if body is None:
                continue
            folded = body.casefold()
            score = sum(1 for k in keys if k in folded)
            if score:
                out.append(self._snippet(projection, body, "local_projection", query=query,
                                         body=body, score=score))
        out.sort(key=lambda s: s.get("score", 0), reverse=True)
        return out[:limit]

    def _filter(self, snippets: Iterable[dict[str, Any]], watch_id: str,
                limit: int, include_history: bool = False) -> list[dict[str, Any]]:
        """只纳入来源可核对、属于当前事项、且**仍然有效**的片段。

        来源真实与当前有效是两件事：后端召回真的召回了旧规则，不代表它可以
        作为现行规则参与执行或理解。已被更高版本替代的规则默认不返回；
        明确回看历史时才带上，并标注失效原因。后端召回与本地降级走同一条
        有效性约束，不会一边过滤一边放行。
        """
        kept: list[dict[str, Any]] = []
        seen: set[str] = set()
        for s in snippets:
            if not s.get("text"):
                continue
            if s.get("source") == "reme_error":
                continue
            if s.get("source") == "reme" and not s.get("verified"):
                continue
            sid = s.get("watch_id") or ""
            scope = s.get("scope") or "watch"
            kind = str(s.get("kind") or self._resolve_kind(
                "", source_event_id=str(s.get("source_event_id") or ""), scope=scope))
            s["kind"] = kind
            valid, why = self._validity(s)
            if not valid:
                if not include_history:
                    continue
                # 历史回看：展示但明确标注不是现行规则，不能当执行依据
                s["valid"] = False
                s["historical"] = True
                s["superseded_reason"] = why
                s["superseded_by_version"] = self._current_version(sid)
            else:
                s["valid"] = True
            s["historical"] = bool(s.get("historical") or kind == "history")
            if watch_id and sid and sid != watch_id and scope != "preference":
                # 其他事项只有明确跨事项请求时才作为标注范围的背景
                s["out_of_scope"] = True
                continue
            if watch_id and not sid and scope != "preference":
                # 来源核不上事项：不能当成当前事项的记忆参与执行
                s["out_of_scope"] = True
                continue
            identity = str(s.get("projection_id") or s.get("file_ref") or "")
            if identity in seen:
                continue
            seen.add(identity)
            kept.append(s)
        # 当前理由/规则优先，历史来由不能挤掉用户正在使用的设置。
        kept.sort(key=lambda s: bool(s.get("historical")))
        return kept[:limit]

    def describe(self) -> dict[str, Any]:
        from collections import Counter

        projections = self.ctx.store.list_projections(self.owner_id)
        by_status = dict(Counter(p.status for p in projections))
        recoverable = sum(self._projection_body(p) is not None for p in projections)
        backend_label = "未开启" if not self.ctx.settings.memory_enabled else self.status
        backend_stats: dict[str, Any] = {}
        if self._backend is not None:
            try:
                backend_stats = self._backend.stats()
            except Exception as exc:
                backend_stats = {"error": str(exc)[:160]}
        return {
            "status": self.status,
            "summary": (f"记忆后端：{backend_label}；本地业务投影：{recoverable}/{len(projections)}条可按来源恢复。"
                        "当前有效性与本次查询命中另行判断。"),
            "backend_enabled": bool(self.ctx.settings.memory_enabled),
            "local_recovery": {"available": recoverable > 0, "registered_projections": len(projections),
                               "source_verified_projections": recoverable,
                               "note": "只统计本用户业务登记且正文来源校验通过的记录，包含可回看的历史"},
            "start_error": self.start_error,
            "agent_id": self.agent_id,
            "working_dir": str(self.working_dir),
            "backend": backend_stats,
            "reme_available": ReMeLightMemoryManager is not None,
            "memory_search_kwargs_filter": False,
            "projections": len(projections),
            "projections_by_status": by_status,
            "status_meaning": {
                "pending": "只落了投影记录，vault 文件尚未写成",
                "saved": "本地 vault 已落盘且本地可检索；后端存在但召回未验证",
                "indexed": "指定后端检索召回验证通过（唯一可称已索引的状态）",
                "degraded": "没有记忆后端或写入失败，仅保留本地投影，不冒充已入后端",
            },
            "note": "隔离在构造期确定；memory_search 的额外参数会被上游丢弃，过滤与来源核对由本层完成；"
                    "本地命中不等于后端已索引，后端召回按逐行内容范围归属",
        }


def _norm_ws(text: str) -> str:
    return "".join((text or "").split())


_NON_CONTENT = re.compile(r"ReMe is not started|not started|no memory", re.I)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _keywords(query: str) -> list[str]:
    # 中文无空格时不能要求整句与保存的原话相同；双字片段提供轻量词面召回。
    # 完整短词仍保留，扩展片段排除常见操作词，避免泛问句命中所有事项。
    folded = query.casefold()
    # 先隔开既有通用词，防止“关注这家公司”生成“我关/注这/家公”伪业务词。
    # 独立短词查询仍保留；完整泛问句没有业务词时不扩大为全库召回。
    if folded.strip() not in _QUERY_FILLERS:
        folded = re.sub("|".join(sorted(_QUERY_FILLERS, key=len, reverse=True)), " ", folded)
    out = []
    for word in _TOKEN.findall(folded):
        if len(word) >= 2:
            out.append(word)
        for chinese in re.findall(r"[\u4e00-\u9fa5]{3,}", word):
            out.extend(chinese[i:i + 2] for i in range(len(chinese) - 1)
                       if chinese[i:i + 2] not in _QUERY_FILLERS)
    return list(dict.fromkeys(out))[:64]


def _excerpt(text: str, keys: list[str], limit: int = 400) -> tuple[str, bool]:
    """围绕最长命中保留完整句及邻近原文；不在引文中插入省略号或改写。"""
    text = text.strip()
    if len(text) <= limit:
        return text, False
    folded = text.casefold()
    matches = [(len(key), folded.find(key)) for key in keys if key in folded]
    if not matches:
        return text[:limit], True
    size, anchor = max(matches, key=lambda item: (item[0], -item[1]))
    # casefold 对某些非 ASCII 字符会改变长度；回映原字符，避免偏移后藏掉命中。
    positions = [i for i, char in enumerate(text) for _ in char.casefold()]
    anchor, anchor_end = positions[anchor], positions[anchor + size - 1] + 1
    boundaries = "。！？；\n"
    sentence_start = max((text.rfind(mark, 0, anchor) for mark in boundaries), default=-1) + 1
    ends = [at + 1 for mark in boundaries if (at := text.find(mark, anchor_end)) >= 0]
    sentence_end = min(ends, default=len(text))
    start = max(0, anchor - 100)
    if sentence_end - sentence_start <= limit:
        start = max(0, min(start, sentence_start), sentence_end - limit)
    end = min(len(text), start + limit)
    return text[start:end], start > 0 or end < len(text)


_TOKEN = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]+")
_QUERY_FILLERS = {"什么", "怎么", "为何", "关注", "公司", "项目", "提醒", "是否",
                  "这个", "那个", "这家", "那家", "一下", "帮我"}


def _chunk_to_text(chunk: Any) -> str:
    if chunk is None:
        return ""
    if isinstance(chunk, str):
        return chunk
    for attr in ("content", "text"):
        v = getattr(chunk, attr, None)
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            parts = []
            for item in v:
                t = getattr(item, "text", None) or (item.get("text") if isinstance(item, dict) else None)
                if t:
                    parts.append(t)
            return "\n".join(parts)
    return ""
