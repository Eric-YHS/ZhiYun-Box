"""运行状态与可核对轨迹。

回答三个问题，且只展示真实存储里有的东西：
1. 现在跑的是什么：框架运行时、模型、记忆后端、数据源、调度；
2. 上一轮是怎么跑的：工具调用轨迹（含耗时与运行时）、预算、读取范围；
3. 为什么提醒：命中的事实、证据、提醒里的理由与条件快照。

不使用装饰性状态：没有接通的项显示 `degraded/disabled` 与原因，
不把降级写成成功。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .models import CheckRun, Evidence, Fact, Notification, now_iso


def collect_status(ctx, *, recent_runs: int = 3) -> dict[str, Any]:
    from .framework import RUNTIME_QWENPAW, availability

    ok, why = availability()
    watches = ctx.store.list_watches(ctx.owner_id)
    runs = _recent_runs(ctx, limit=recent_runs)
    mem = None
    try:
        from .memory import MemoryAdapter

        mem = MemoryAdapter(ctx)
        memory = mem.describe()
    except Exception as exc:
        memory = {"status": f"error:{type(exc).__name__}", "error": str(exc)[:200]}

    source = ctx.source
    mode = str(ctx.settings.source_mode).lower()
    notes = {"corpus": "本地受控语料样例", "http": "HTTP 披露来源；正文与覆盖状态以接口结果为准"}
    note = ("公开公告来源；主体登记与覆盖缺口见来源报告"
            if mode in ("announcements", "announcement", "szse")
            else notes.get(mode, "来源状态以实际配置与取数报告为准"))
    source_block = {
        "source_id": getattr(source, "source_id", type(source).__name__),
        "mode": ctx.settings.source_mode,
        "note": note,
    }
    if mode == "corpus":
        source_block["corpus_dir"] = str(ctx.settings.corpus_dir or "")
    describe = getattr(source, "describe", None)
    if callable(describe):
        try:
            source_block["announcement_source"] = describe()
        except Exception as exc:
            source_block["announcement_source"] = {"error": str(exc)[:200]}
    return {
        "at": now_iso(),
        "owner_id": ctx.owner_id,
        "db": str(ctx.store.db_path),
        "timezone": ctx.settings.timezone,
        "runtime": {
            "framework_mode": getattr(ctx.settings, "framework_mode", "auto"),
            "qwenpaw_available": ok,
            "qwenpaw_import_error": why,
            "framework_class": RUNTIME_QWENPAW,
            "model": ctx.describe_model(),
            "model_ready": ctx.model_ready(),
            "framework_model": getattr(ctx.settings, "framework_model", "auto"),
            "missing_model_reason": ctx.settings.missing_model_reason(),
        },
        "memory": memory,
        "source": source_block,
        "announcements": _announcements_status(ctx),
        "watches": [{
            "watch_id": w.watch_id, "status": w.status.value,
            "project": w.project_name, "condition": w.condition.mode.value,
            "version": w.version, "schedule": w.schedule,
            "tasks": [_task_summary(t) for t in ctx.store.list_tasks(w.watch_id)
                      if t.owner_id == ctx.owner_id and t.watch_id == w.watch_id],
        } for w in watches],
        "recent_runs": [_run_summary(r) for r in runs],
    }


def _task_summary(task) -> dict[str, Any]:
    """Current task progress only; a later checkpoint must not rewrite an old run."""
    summary = {"task_id": task.task_id, "kind": task.kind.value, "status": task.status.value,
               "plan_version": task.plan_version, "next_run_at": task.next_run_at,
               "last_error": task.last_error[:80]}
    states = task.coverage.get("document_states", {})
    if not isinstance(states, dict):
        states = {}
    progress = []
    for doc_id, state in sorted(states.items()):
        read = state.get("read_coverage") if isinstance(state, dict) else None
        if not isinstance(read, dict) or not read or read.get("complete") is True:
            continue
        progress.append({"document_id": doc_id, "status": state.get("status", ""),
                         "stop_reason": read.get("stop_reason", ""),
                         "next_offset": read.get("next_offset"),
                         "error": str(state.get("error") or read.get("error") or "")[:200]})
    if progress:
        summary.update(read_progress=progress[:5], remaining_progress_documents=max(0, len(progress)-5))
    return summary


def collect_trace(ctx, ident: str = "") -> dict[str, Any]:
    """按 run_id 或 watch_id 取一条运行记录，展示工具轨迹与提醒依据。"""
    if ident:
        runs = _owned_runs(ctx, run_id=ident, limit=1) or _owned_runs(ctx, watch_id=ident, limit=1)
    else:
        runs = _recent_runs(ctx, limit=1)
    run = runs[0] if runs else None
    if run is None:
        return {"found": False, "hint": "没有匹配的运行记录；先执行 check 或 serve"}
    data: dict[str, Any] = {"found": True}
    data.update(_run_summary(run))
    data["tool_trace"] = list(run.tool_trace or [])
    data["budget"] = dict(run.budget or {})
    data["evidence_ids"] = [eid for eid in (run.evidence_ids or [])
                            if _linked(ctx, Evidence, eid, run.watch_id) is not None]
    data["facts"] = []
    for fact_id in run.fact_ids or []:
        fact = _linked(ctx, Fact, fact_id, run.watch_id)
        if fact is None:
            continue
        evidence = _linked(ctx, Evidence, fact.evidence_id, run.watch_id)
        data["facts"].append({
            "fact_id": fact.fact_id, "event_type": fact.event_type.value,
            "statement_type": fact.statement_type.value,
            "verification": fact.verification_status.value,
            "value": fact.value, "unit": fact.unit,
            "span": fact.source_span, "note": fact.note,
            "event_date": fact.event_date, "effective_at": fact.effective_at,
            "effective_period": fact.effective_period, "time_source_span": fact.time_source_span,
            "evidence_id": evidence.evidence_id if evidence else "",
            "source_url": evidence.source_url if evidence else "",
            "document_hash": evidence.document_hash if evidence else "",
            "source_location": _locate(evidence.content, fact.source_span) if evidence else {"found": False},
        })
    if run.notification_id:
        try:
            n = _linked(ctx, Notification, run.notification_id, run.watch_id)
            if n is None:
                return data
            data["notification"] = {
                "notification_id": n.notification_id, "title": n.title,
                "kind": n.presentation_kind.value, "delivery": n.delivery_state,
                "attention": n.attention_state,
                "reason_snapshot": n.reason_snapshot,
                "condition_snapshot": n.condition_snapshot,
                "before": n.before, "after": n.after,
                "interpretation": n.interpretation,
                "evidence_ids": [eid for eid in (n.evidence_ids or [])
                                 if _linked(ctx, Evidence, eid, run.watch_id) is not None],
            }
        except Exception:
            data["notification"] = {}
    return data


def collect_memory(ctx, query: str, *, watch_id: str = "", limit: int = 5,
                   include_history: bool = False) -> dict[str, Any]:
    from .memory import MemoryAdapter

    memory = MemoryAdapter(ctx)
    info = memory.describe()
    info["query"] = query
    info["include_history"] = include_history
    info["hits"] = memory.search(query, watch_id=watch_id, limit=limit,
                                 include_history=include_history) if query else []
    return info


def _recent_runs(ctx, *, limit: int = 3) -> list[Any]:
    return _owned_runs(ctx, limit=limit)


def _owned_runs(ctx, *, run_id: str = "", watch_id: str = "", limit: int = 3) -> list[CheckRun]:
    """按目标查询，不让其他事项的活跃记录挤掉指定运行；SQL 先约束所有权。"""
    sql = ("SELECT r.data,r.run_id,r.watch_id FROM check_run r JOIN watch w ON w.watch_id=r.watch_id "
           "WHERE r.owner_id=? AND w.owner_id=?")
    args: list[Any] = [ctx.owner_id, ctx.owner_id]
    if run_id:
        sql += " AND r.run_id=?"
        args.append(run_id)
    if watch_id:
        sql += " AND r.watch_id=?"
        args.append(watch_id)
    sql += " ORDER BY r.started_at DESC,r.rowid DESC LIMIT ?"
    args.append(max(0, int(limit)))
    runs = []
    for row in ctx.store.conn.execute(sql, args):
        run = CheckRun.model_validate_json(row["data"])
        if run.owner_id == ctx.owner_id and run.run_id == row["run_id"] and run.watch_id == row["watch_id"]:
            runs.append(run)
    return runs


def _linked(ctx, model, ident: str, watch_id: str):
    """只读取本用户、同事项的关联对象，异常引用不能扩大轨迹范围。"""
    table, key = {Fact: ("fact", "fact_id"), Evidence: ("evidence", "evidence_id"),
                  Notification: ("notification", "notification_id")}[model]
    row = ctx.store.conn.execute(
        f"SELECT data FROM {table} WHERE {key}=? AND owner_id=? AND watch_id=?",
        (ident, ctx.owner_id, watch_id)).fetchone()
    if row is None:
        return None
    item = model.model_validate_json(row["data"])
    return item if item.owner_id == ctx.owner_id and item.watch_id == watch_id else None


def _locate(content: str, span: str) -> dict[str, Any]:
    from .quote_location import locate_quote

    location = locate_quote(content, span)
    if location is None:
        return {"found": False}
    start, end = location.start, location.end
    pages = [(m.start(), int(m.group(1))) for m in re.finditer(r"\[\[page (\d+)\]\]", content[:end])]
    return {"found": True, "start": start, "end": end,
            "match": location.match, "unique": location.unique,
            "page_start": next((page for pos, page in reversed(pages) if pos <= start), None),
            "page_end": pages[-1][1] if pages else None}


def _run_summary(run) -> dict[str, Any]:
    runtime = dict(run.runtime or {})
    return {
        "run_id": run.run_id, "watch_id": run.watch_id,
        "status": run.status, "source_status": run.source_status,
        "trigger": run.trigger_reason.value, "rule_version": run.rule_version,
        "started_at": run.started_at, "finished_at": run.finished_at,
        "documents_seen": run.documents_seen,
        "unread_documents": run.unread_documents,
        "decision": run.decision.value, "decision_reason": run.decision_reason,
        "error": run.error, "stale_reason": run.stale_reason,
        "framework": runtime.get("framework", ""),
        "model": runtime.get("model", ""),
        "fallback_reason": runtime.get("fallback_reason", ""),
        "tool_calls": len(run.tool_trace or []),
    }


def _announcements_status(ctx) -> dict[str, Any]:
    fetcher = getattr(ctx.source, "fetcher", None)
    active_index = getattr(fetcher, "index_path", None)
    root = Path(getattr(fetcher, "out_dir", None) or getattr(ctx.source, "out_dir", None)
                or getattr(ctx.settings, "announcement_dir", None)
                or Path(ctx.settings.root) / "data" / "announcements")
    index = Path(active_index) if active_index else root / "index.jsonl"
    root = index.parent
    if not index.exists():
        return {"dir": str(root), "samples": 0, "note": "尚未取样"}
    samples, invalid = 0, 0
    counts: dict[str, int] = {}
    last = {}
    try:
        with index.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        raise ValueError()
                except ValueError:
                    invalid += 1
                    continue
                samples += 1
                status = str(record.get("status") or "unknown")
                counts[status] = counts.get(status, 0) + 1
                last = record
    except (OSError, UnicodeError) as exc:
        return {"dir": str(root), "samples": samples, "status": "unavailable",
                "error": type(exc).__name__}
    return {
        "dir": str(root),
        "samples": samples,
        "ok": counts.get("ok", 0), "by_status": counts, "invalid_lines": invalid,
        "last": {"title": last.get("ann_title", ""),
                 "published": last.get("ann_publish_time", ""),
                 "status": last.get("status", ""),
                 "sha256": (last.get("sha256") or "")[:16]},
    }
