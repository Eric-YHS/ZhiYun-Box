"""调度、Outbox 消费与重启恢复。

APScheduler 只负责按稳定 watch_id 触发；事项级互斥由业务租约保证，
不给每种触发方式各建一把锁。

第二轮审查后的实现约束：
- 投递前必须校验事项状态、提醒修订与当前提醒状态；停止或撤下后不再投递。
- 领取是"带租约"的：进程崩溃后靠 claim_until 过期回收，事件不会永久卡在 processing。
- 常驻服务要扫描到期任务并真的执行重试，不能只在启动时对账一次；
  运行中新关注的事项要加入调度，停止/改计划的要同步。
"""
from __future__ import annotations

import contextlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from .checks import (CheckService, FactReviewIncomplete, LeaseBusy, cancelled_check_request,
                     review_current_facts)
from .ids import new_id
from .models import OutboxEvent, TriggerReason, now_iso
from .storage import NotFound, Store

OUTBOX_CLAIM_LEASE_SECONDS = 120

# 验证用短周期计划：`every:2s` / `every:0.5s`（真实 IntervalTrigger）
_INTERVAL_RE = re.compile(r"^every:\s*(\d+(?:\.\d+)?)\s*s$", re.I)


def _interval_seconds(schedule: str) -> float | None:
    m = _INTERVAL_RE.match((schedule or "").strip())
    if not m:
        return None
    value = float(m.group(1))
    return value if value > 0 else None


def _parse_until(text: str):
    """解析 `--until`：支持 ISO 时间（2026-10-18T00:05）与 HH:MM（当天）。

    时间一律按本机本地时区解释；跨午夜时若 HH:MM 已过则顺延到次日。
    """
    import datetime as _dt

    text = (text or "").strip()
    now = _dt.datetime.now()
    if not text:
        return now
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        parsed = _dt.datetime.combine(now.date(), _dt.time.fromisoformat(text))
        if parsed <= now:
            parsed += _dt.timedelta(days=1)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed

# 运行中的调度器注册表：新建/停止/改计划的关注要同步到已启动的调度器上
_LIVE_SCHEDULERS: dict[str, list[Any]] = {}


def _scheduler_key(ctx) -> str:
    return f"{ctx.store.db_path}|{ctx.owner_id}"


def register_live_scheduler(ctx, sched) -> None:
    _LIVE_SCHEDULERS.setdefault(_scheduler_key(ctx), []).append(sched)


def unregister_live_scheduler(ctx, sched) -> None:
    key = _scheduler_key(ctx)
    items = _LIVE_SCHEDULERS.get(key) or []
    if sched in items:
        items.remove(sched)
    if not items:
        _LIVE_SCHEDULERS.pop(key, None)


def sync_live_schedulers(ctx) -> dict[str, Any]:
    """按业务里的关注状态对账所有运行中调度器：新增、停止、计划变更。"""
    merged: dict[str, list[str]] = {"added": [], "removed": [], "updated": []}
    for sched in list(_LIVE_SCHEDULERS.get(_scheduler_key(ctx), [])):
        try:
            changed = sched.reconcile()
        except Exception:
            continue
        for k in merged:
            merged[k].extend(changed.get(k) or [])
    return merged


def _ensure_failure_retry(ctx, watch) -> tuple[bool, bool]:
    """返回(已覆盖, 本次补回)；不覆盖既有事件，不重置退避，补回要计入恢复统计。"""
    store = ctx.store
    with store.tx():
        current = store.get_watch(watch.watch_id)
        if (current.owner_id != ctx.owner_id or current.version != watch.version
                or current.status.value != "active"):
            return False, False
        run = store.latest_finished_attempt(ctx.owner_id, watch.watch_id, watch.version)
        if run is None or run.status != "failed" or run.source_status not in ("failed", "incomplete", "error"):
            return False, False
        prefix = "out-retry" if run.source_status == "failed" else "out-incomplete"
        try:
            retry = store.get_outbox_event(f"{prefix}-{watch.watch_id}-{run.run_id}")
        except NotFound:
            from datetime import datetime

            task = next((t for t in store.list_tasks(watch.watch_id) if t.kind.value == "retrieval"), None)
            root = (run.request_event_id if run.trigger_reason.value in ("initial", "rule_reevaluation")
                    else run.origin_request_event_id)
            if task is None or task.status.value != "failed" or not root:
                return False, False
            try:
                datetime.fromisoformat(task.next_run_at)
            except (TypeError, ValueError):
                return False, False
            retry = OutboxEvent(
                event_id=f"{prefix}-{watch.watch_id}-{run.run_id}", owner_id=ctx.owner_id,
                watch_id=watch.watch_id, aggregate_type="watch", aggregate_id=watch.watch_id,
                version=watch.version, kind="check.requested", available_at=task.next_run_at,
                payload={"watch_id": watch.watch_id, "reason": "scheduled_review", "retry": True,
                         "origin_run_id": run.run_id, "origin_request_event_id": root,
                         **({"body_continuation": run.runtime["body_continuation"]}
                            if run.runtime.get("body_continuation") else {}),
                         **({"incomplete": True} if run.source_status in ("incomplete", "error") else {})})
            causal = store.retry_origin(retry)
            if (causal is None or causal[1].run_id != run.run_id
                    or causal[0].version != watch.version or causal[0].status == "cancelled"):
                return False, False
            restored = store.enqueue_once(retry)
            return True, restored
        causal = store.retry_origin(retry)
        covered = bool(retry.status in ("pending", "processing") and causal is not None
                       and causal[1].run_id == run.run_id and causal[0].version == watch.version
                       and causal[0].status != "cancelled")
        return covered, False


class WatchExecutor:
    """统一入口：首次、定时、新材料、纠正重评与失败补查都走这里。"""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.checks = CheckService(ctx)

    def wake(self, watch_id: str, reason: str, *, request_event_id: str = "") -> dict[str, Any]:
        try:
            if request_event_id:
                run = self.checks.run(watch_id, reason, request_event_id=request_event_id)
            else:
                run = self.checks.run(watch_id, reason)
        except LeaseBusy as exc:
            return {"watch_id": watch_id, "status": "coalesced",
                    "message": str(exc), "pending": exc.reasons}
        except Exception as exc:
            return {"watch_id": watch_id, "status": "error", "message": str(exc),
                    "error": str(exc)}
        return self._describe(run)

    def _describe(self, run) -> dict[str, Any]:
        """只回本次执行真正产生的那条提醒，不拿事项里最后一条旧提醒凑数。"""
        notification = None
        if run.notification_id:
            try:
                n = self.ctx.store.get_notification(run.notification_id)
                notification = {"id": n.notification_id, "title": n.title,
                                "kind": n.presentation_kind.value,
                                "delivery": n.delivery_state, "attention": n.attention_state}
            except NotFound:
                notification = None
        return {
            "watch_id": run.watch_id, "run_id": run.run_id, "status": run.status,
            "request_event_id": run.request_event_id, "request_reused": run._request_reused,
            "origin_request_event_id": run.origin_request_event_id,
            "source_status": run.source_status,
            "trigger_reason": run.trigger_reason.value, "rule_version": run.rule_version,
            "documents": run.documents_seen, "decision": run.decision.value,
            "unread_documents": run.unread_documents,
            "decision_reason": run.decision_reason, "error": run.error,
            "stale_reason": run.stale_reason, "notification": notification,
            "budget": run.budget, "interpretation": run.interpretation,
        }

    def initial_check(self, watch_id: str, *, request_event_id: str = "") -> dict[str, Any]:
        return self.wake(watch_id, TriggerReason.INITIAL.value, request_event_id=request_event_id)


class OutboxConsumer:
    """事务性 Outbox 消费者：按事件 ID 与业务版本幂等处理，拒绝旧事件覆盖新状态。

    所有权模型：领取按 owner 过滤 + 领取/完成/重试绑定同一 claim 身份。
    本用户的消费者看不到也别用户的事件；无权处理的事件交还队列，
    绝不标成 done——那会让属主消费者的提醒永久丢失。
    """

    def __init__(self, ctx, claim_owner: str = "", scheduler: Any = None) -> None:
        self.ctx = ctx
        self.executor = WatchExecutor(ctx)
        self.claim_owner = claim_owner or f"consumer:{new_id('c')}"
        self.scheduler = scheduler

    def _claim_events(self, limit, should_stop):
        """常驻运行逐条领取；收到停止信号后不把下一批留在 processing。"""
        store: Store = self.ctx.store
        remaining = max(0, limit)
        while remaining:
            if should_stop is not None and should_stop():
                return
            batch = 1 if should_stop is not None else remaining
            events = store.claim_outbox(limit=batch, now=now_iso(),
                                        claim_owner=self.claim_owner,
                                        lease_seconds=OUTBOX_CLAIM_LEASE_SECONDS,
                                        owner_id=self.ctx.owner_id)
            if not events:
                return
            yield from events
            remaining -= len(events)

    def process(self, limit: int = 50, *, should_stop=None) -> list[dict[str, Any]]:
        store: Store = self.ctx.store
        results = []
        for ev in self._claim_events(limit, should_stop):
            retry_at = ""
            released = False
            try:
                result = self._handle(ev)
                error = result.get("error", "")
                successor = self._body_successor(ev, result) if error and not result.get("deferred") else ""
                if result.get("deferred") is True:
                    # 事务内已按当前claim延期，不能再finish成done或增加attempt。
                    released = True
                elif result.get("result") == "cancelled_request":
                    error = ""  # 保留返回诊断，已取消因果链不再入队。
                elif error and successor:
                    # 业务仍是未完成；仅队列交接给已持久化的同根续读，不叠加通用退避。
                    result["continuation_event_id"] = successor
                    error = ""
                elif error:
                    retry_at = self._retry_time(ev)
                elif result.get("result") in ("forbidden", "ownership_lost"):
                    # 无权处理：交还队列（不算失败、不排退避），
                    # 属主消费者随后能领到；不能标 done 丢失事件
                    released = store.release_outbox(ev.event_id, claim_owner=self.claim_owner)
                    result["released"] = released
            except Exception as exc:      # 处理失败要能被重新领取，不能永久卡住
                result = {"kind": ev.kind, "result": "error", "error": str(exc)}
                error = str(exc)
                retry_at = self._retry_time(ev)
            if not released:
                finished = store.finish_outbox(ev.event_id, error=error, retry_at=retry_at,
                                               claim_owner=self.claim_owner)
                if not finished:
                    # 领取已被回收或被其他消费者接管：不写终态，只如实记录
                    result["ownership_lost"] = True
            results.append(result)
        return results

    def _body_successor(self, ev: OutboxEvent, result: dict[str, Any]) -> str:
        """队列ACK前核实事务已保存的正文续读后代；不信任返回值中的成功暗示。"""
        store = self.ctx.store
        with store.tx():
            try:
                run = store.get_run(result.get("run_id", ""))
                retry = store.get_outbox_event(f"out-incomplete-{ev.watch_id}-{run.run_id}")
                watch = store.get_watch(ev.watch_id)
            except NotFound:
                return ""
            continuation = run.runtime.get("body_continuation")
            causal = store.retry_origin(retry)
            if (not continuation or retry.payload.get("body_continuation") != continuation
                    or retry.status not in ("pending", "processing") or run.status != "failed"
                    or run.source_status != "incomplete" or run.request_event_id != ev.event_id
                    or watch.owner_id != self.ctx.owner_id or watch.status.value != "active"
                    or watch.version != run.rule_version or causal is None
                    or causal[1].run_id != run.run_id or causal[0].status == "cancelled"):
                return ""
            parent = store.retry_origin(ev) if ev.payload.get("retry") is True else None
            root_id = parent[0].event_id if parent else ev.event_id
            return retry.event_id if causal[0].event_id == root_id else ""

    def _retry_time(self, ev: OutboxEvent) -> str:
        from datetime import datetime, timedelta

        backoff = [1, 5, 15, 60]
        idx = min(max(ev.attempts, 0), len(backoff) - 1)
        try:
            base = datetime.fromisoformat(now_iso())
        except ValueError:
            base = datetime.now()
        return (base + timedelta(minutes=backoff[idx])).isoformat(timespec="seconds")

    def _handle(self, ev: OutboxEvent) -> dict[str, Any]:
        store: Store = self.ctx.store
        if ev.kind == "check.requested":
            deferred = self._defer_failed_request(ev)
            if deferred is not None:
                return deferred
            watch_id = ev.payload.get("watch_id")
            reason = ev.payload.get("reason", "scheduled_review")
            if (reason == "initial" or
                    (reason == "rule_reevaluation" and store.is_check_request_root(ev)) or
                    (reason == "scheduled_review" and ev.payload.get("retry") is True)):
                result = self.executor.wake(watch_id, reason, request_event_id=ev.event_id)
            else:
                result = self.executor.wake(watch_id, reason)
            if result.get("error"):
                cancelled = cancelled_check_request(store, self.ctx.owner_id, ev.watch_id, ev.event_id)
                if cancelled:
                    result.update(result="cancelled_request", message=cancelled)
            # 重试/补查同样是查证：结果也要进心跳统计，不能只看定时触发
            if (self.scheduler is not None and isinstance(result, dict)
                    and not result.get("request_reused")):
                with contextlib.suppress(Exception):
                    self.scheduler._record_check(watch_id, result)
            return result
        if ev.kind == "notification.dispatch":
            return self._dispatch(ev)
        if ev.kind == "watch.created":
            # 运行中新建的关注要立刻进入调度，不能等下次重启
            sync_live_schedulers(self.ctx)
            return {"watch_id": ev.aggregate_id, "result": "registered"}
        return {"kind": ev.kind, "result": "ignored"}

    def _defer_failed_request(self, ev: OutboxEvent) -> dict[str, Any] | None:
        """后台同一请求尊重最新失败退避；显式人工CheckService入口不变。"""
        from datetime import datetime

        store = self.ctx.store
        with store.tx():
            current = store.get_outbox_event(ev.event_id)
            if current.status != "processing" or current.claim_owner != self.claim_owner:
                return {"watch_id": ev.watch_id, "result": "ownership_lost"}
            if (current.kind != "check.requested" or current.owner_id != self.ctx.owner_id
                    or current.aggregate_type != "watch"
                    or current.aggregate_id != current.watch_id
                    or current.payload.get("watch_id") != current.watch_id):
                return None
            cancelled = cancelled_check_request(store, self.ctx.owner_id, current.watch_id, current.event_id)
            if cancelled:
                return {"watch_id": current.watch_id, "result": "cancelled_request",
                        "request_event_id": current.event_id, "message": cancelled}
            reason = current.payload.get("reason", "scheduled_review")
            if reason not in ("initial", "rule_reevaluation") and not (reason == "scheduled_review"
                                             and current.payload.get("retry") is True):
                return None
            watch = store.get_watch(current.watch_id)
            if (watch.owner_id != self.ctx.owner_id or watch.status.value != "active"
                    or watch.version != current.version):
                return None
            if reason in ("initial", "rule_reevaluation"):
                if not store.is_check_request_root(current):
                    return None
                root = current
            else:
                causal = store.retry_origin(current)
                if causal is None:
                    return None
                root = causal[0]
            if root.version != watch.version:
                return None
            # The exact latest attempt preserves backoff after a historical
            # success loses eligibility. Completed-request reuse is checked by
            # CheckService outside this transaction, under the same deadline.
            latest = store.latest_request_attempt(self.ctx.owner_id, watch.watch_id,
                                                  root.event_id, watch.version)
            if (latest is None or latest.status != "failed"
                    or latest.source_status not in ("failed", "incomplete", "error")):
                return None
            prefix = "out-retry" if latest.source_status == "failed" else "out-incomplete"
            try:
                retry = store.get_outbox_event(f"{prefix}-{watch.watch_id}-{latest.run_id}")
            except NotFound:
                return None
            causal = store.retry_origin(retry)
            if causal is None or causal[0].event_id != root.event_id or causal[1].run_id != latest.run_id:
                return None
            if latest.runtime.get("body_continuation") and latest.request_event_id == current.event_id:
                # 同步首查已保存续读后代；当前根无需等到期后再执行一遍。
                return self.executor._describe(latest)
            # 其它人工/来源触发可以成功并更新共享task；原请求仍沿用其失败
            # 同事务写入的补查时钟，不借其它cause的成功或失败绕过自己的退避。
            retry_at = retry.available_at
            last_watch_attempt = store.latest_finished_attempt(self.ctx.owner_id, watch.watch_id, watch.version)
            if last_watch_attempt is not None and last_watch_attempt.run_id == latest.run_id:
                retrieval = next((task for task in store.list_tasks(watch.watch_id)
                                  if task.kind.value == "retrieval"), None)
                if retrieval is not None and retrieval.status.value == "failed" and retrieval.next_run_at:
                    retry_at = max(retry_at, retrieval.next_run_at)
            try:
                if datetime.fromisoformat(retry_at) <= datetime.fromisoformat(now_iso()):
                    return None
            except (TypeError, ValueError):
                return None
            if not store.defer_outbox(current.event_id, retry_at, self.claim_owner):
                return {"watch_id": current.watch_id, "result": "ownership_lost"}
            return {"watch_id": current.watch_id, "status": "deferred", "deferred": True,
                    "request_event_id": current.event_id, "origin_request_event_id": root.event_id,
                    "cause_run_id": latest.run_id, "deferred_until": retry_at}

    def _dispatch(self, ev: OutboxEvent) -> dict[str, Any]:
        """Review evidence outside TX; claim/lifecycle/support CAS before send."""
        store: Store = self.ctx.store
        budget = self.executor.checks._budget()
        with store.tx():
            try:
                n = store.get_notification(ev.aggregate_id)
            except NotFound:
                return {"notification_id": ev.aggregate_id, "result": "missing"}
            if n.owner_id != self.ctx.owner_id:
                return {"notification_id": n.notification_id, "result": "forbidden"}
            want_revision = ev.payload.get("revision")
            if want_revision is not None and int(want_revision) != n.revision:
                return {"notification_id": n.notification_id, "result": "stale_revision"}
            if n.attention_state == "withdrawn":
                return {"notification_id": n.notification_id, "result": "blocked_withdrawn"}
            if n.delivery_state == "cancelled":
                return {"notification_id": n.notification_id, "result": "blocked_cancelled"}
            if n.delivery_state == "sent":
                # 同一提醒同一修订只投递一次：重复检查不得重复送达
                return {"notification_id": n.notification_id, "result": "already_sent"}
            if n.attention_state == "read":
                return {"notification_id": n.notification_id, "result": "already_read"}
            try:
                w = store.get_watch(n.watch_id)
            except NotFound:
                return {"notification_id": n.notification_id, "result": "blocked_watch_missing"}
            if w.status.value != "active":
                return {"notification_id": n.notification_id,
                        "result": f"blocked_watch_{w.status.value}"}
            if n.rule_version and n.rule_version != w.version:
                return {"notification_id": n.notification_id, "result": "blocked_rule_version"}
            if (ev.owner_id != n.owner_id or ev.watch_id != n.watch_id
                    or ev.aggregate_type != "notification"):
                # A malformed legacy event is not a lost claim. Finish it
                # without sending, rather than releasing/reclaiming it forever.
                return {"notification_id": n.notification_id, "result": "blocked_event_scope"}
            if n.attention_state == "snoozed":
                from datetime import datetime

                try:
                    future = datetime.fromisoformat(n.snooze_until) > datetime.fromisoformat(now_iso())
                except (TypeError, ValueError):
                    return {"notification_id": n.notification_id, "result": "review_incomplete",
                            "error": "稍后提醒的时间无法核对，保留队列等待处理"}
                if future:
                    current = store.get_outbox_event(ev.event_id)
                    if (current.model_dump_json() != ev.model_dump_json()
                            or current.status != "processing" or current.claim_owner != self.claim_owner
                            or not current.claim_until or current.claim_until <= now_iso()
                            or not store.defer_outbox(ev.event_id, n.snooze_until, self.claim_owner)):
                        return {"notification_id": n.notification_id, "result": "ownership_lost"}
                    return {"notification_id": n.notification_id, "result": "snoozed",
                            "deferred": True, "deferred_until": n.snooze_until}
            initial = n.model_dump_json()
            event = store.find_event(n.event_fingerprint, owner_id=w.owner_id, watch_id=w.watch_id)
            event_snapshot = event.model_dump_json() if event else None
        try:
            review = review_current_facts(store, w, budget)
        except FactReviewIncomplete as exc:
            return {"notification_id": n.notification_id, "error": str(exc), "result": "review_incomplete"}
        with store.tx():
            current = store.get_outbox_event(ev.event_id)
            if (current.model_dump_json() != ev.model_dump_json()
                    or current.status != "processing" or current.claim_owner != self.claim_owner
                    or not current.claim_until or current.claim_until <= now_iso()
                    or current.owner_id != self.ctx.owner_id or current.watch_id != n.watch_id
                    or current.aggregate_id != n.notification_id):
                return {"notification_id": n.notification_id, "result": "ownership_lost"}
            n = store.get_notification(n.notification_id)
            w = store.get_watch(n.watch_id)
            event = store.find_event(n.event_fingerprint, owner_id=w.owner_id, watch_id=w.watch_id)
            if n.model_dump_json() != initial or w.status.value != "active":
                return {"notification_id": n.notification_id, "result": "stale_revision"}
            if (event.model_dump_json() if event else None) != event_snapshot or not review.matches(store, w):
                return {"notification_id": n.notification_id, "error": "投递前事实或证据发生变化，请重试",
                        "result": "review_incomplete"}
            if budget._time_out():
                return {"notification_id": n.notification_id, "error": "投递事实复核总预算已耗尽",
                        "result": "review_incomplete"}
            supported = (event is not None and n.event_id == event.event_id
                         and n.event_revision == event.event_revision
                         and any(fact.fact_id in event.fact_ids
                                 and self.executor.checks._notification_supports_fact(n, fact, review.supporting_fact_ids)
                                 for fact in review.facts))
            if not supported:
                self.executor.checks._withdraw_notification(n)
                return {"notification_id": n.notification_id, "result": "blocked_unverified"}
            n.dispatch_claim_generation += 1
            n.delivery_state = "sent"
            store.save_notification(n)
        # 首版投递终点是本地收件箱，不对外发送任何消息
        return {"notification_id": n.notification_id, "result": "delivered_to_inbox"}


class SchedulerService:
    """APScheduler 触发 + 业务执行器。cron 为 5 段表达式。"""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.consumer = OutboxConsumer(ctx, scheduler=self)
        self.sched = None
        # 运行统计：心跳与退出报告要能说清"跑多久、触发了几次、执行了什么"。
        # 查证结果按状态分开记账——持续失败必须能从心跳看出来，不能只靠翻库；
        # coalesced（触发合并）与 stale（执行已过期）是正常状态，不算失败。
        self.stats: dict[str, Any] = {
            "triggers": [], "ticks": 0, "errors": 0, "scheduler_errors": 0,
            "checks": {"attempted": 0, "committed": 0, "no_material": 0, "failed": 0,
                       "incomplete": 0, "stale": 0, "coalesced": 0, "error": 0},
            "last_failure": {},
        }
        # 关闭调度后 get_jobs() 为空：退出心跳要保留关闭前的任务快照
        self._last_jobs: list[dict[str, Any]] = []
        self._tick_lock = threading.Lock()
        self._stats_lock = threading.RLock()
        self._stopping = threading.Event()
        self._stop_deadline: float | None = None
        self._stop_file = ""

    def _stop_requested(self) -> bool:
        return (self._stopping.is_set()
                or (self._stop_deadline is not None and time.monotonic() >= self._stop_deadline)
                or bool(self._stop_file and Path(self._stop_file).exists()))

    def _shutdown(self, sched) -> None:
        """停止接收新工作，等待已开始的有界查证收尾后才允许关库。"""
        self._stopping.set()
        try:
            if sched is not None and sched.running:
                sched.pause()
                self._last_jobs = [
                    {"id": str(j.id), "next_run": str(getattr(j, "next_run_time", "") or "")}
                    for j in sched.get_jobs()
                ]
                sched.shutdown(wait=True)
        finally:
            unregister_live_scheduler(self.ctx, self)

    # ---------------- 查证结果记账 ----------------
    def _record_check(self, watch_id: str, result: dict[str, Any]) -> None:
        """把一次查证的真实结果计入统计：成功/失败/未完成/合并分开。"""
        with self._stats_lock:
            self._record_check_locked(watch_id, result)

    def _record_check_locked(self, watch_id: str, result: dict[str, Any]) -> None:
        counters = self.stats["checks"]
        status = str(result.get("status") or "")
        source_status = str(result.get("source_status") or "")
        counters["attempted"] += 1
        if status == "coalesced":
            counters["coalesced"] += 1
            return
        if status == "error":
            counters["error"] += 1
        elif status == "committed":
            counters["committed"] += 1
            if source_status == "no_material":
                counters["no_material"] += 1
            return
        elif status == "stale":
            # 执行代次/版本已变化：本轮只记历史，不算查证失败
            counters["stale"] += 1
            return
        elif status == "failed":
            if source_status == "incomplete":
                counters["incomplete"] += 1
            else:
                counters["failed"] += 1
        else:
            counters[status] = counters.get(status, 0) + 1
        self.stats["last_failure"] = {
            "watch_id": watch_id, "run_id": result.get("run_id", ""),
            "at": now_iso(), "status": status, "source_status": source_status,
            "error": str(result.get("error") or ""),
            "decision": str(result.get("decision") or ""),
            "reason": str(result.get("decision_reason") or ""),
            "stale_reason": str(result.get("stale_reason") or ""),
        }

    def _error_count(self) -> int:
        """心跳里的 errors：调度器自身异常 + 查证失败/未完成/异常。

        coalesced 与 stale 是正常状态，不计入错误；committed（含确实没有
        新材料的成功查询）也不计入。
        """
        with self._stats_lock:
            c = self.stats["checks"]
            return int(self.stats.get("scheduler_errors", 0)) + \
                int(c.get("failed", 0)) + int(c.get("incomplete", 0)) + int(c.get("error", 0))

    # ---------------- 调度构建与对账 ----------------
    def _cron_trigger(self, schedule: str):
        from apscheduler.triggers.cron import CronTrigger

        text = (schedule or "").strip()
        interval = _interval_seconds(text)
        if interval is not None:
            # 验证用短周期：仍然是真实触发器、真实墙钟时间，
            # 生产计划仍用 5 段 cron；非法值直接报错而不是静默退化。
            from apscheduler.triggers.interval import IntervalTrigger

            return IntervalTrigger(seconds=interval, timezone=self.ctx.settings.timezone)
        try:
            return CronTrigger.from_crontab(text or self.ctx.settings.default_cron,
                                            timezone=self.ctx.settings.timezone)
        except Exception:
            # 非法 cron 退化为每日默认时间
            return CronTrigger.from_crontab(self.ctx.settings.default_cron,
                                            timezone=self.ctx.settings.timezone)

    def build(self):
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.interval import IntervalTrigger

        sched = BackgroundScheduler(timezone=self.ctx.settings.timezone)
        self.sched = sched
        for w in self.ctx.store.list_watches(self.ctx.owner_id, statuses=["active"]):
            sched.add_job(
                self._fire_watch, self._cron_trigger(w.schedule),
                id=f"watch:{w.watch_id}", args=[w.watch_id],
                misfire_grace_time=600, max_instances=1, coalesce=True,
                replace_existing=True,
            )
        sched.add_job(self._tick, IntervalTrigger(seconds=30), id="outbox",
                      max_instances=1, coalesce=True, replace_existing=True)
        register_live_scheduler(self.ctx, self)
        return sched

    def reconcile(self, sched=None) -> dict[str, Any]:
        """按业务状态对账调度：新关注加入、停止的移除、计划变更的重建。"""
        sched = sched or self.sched
        if sched is None:
            return {"added": [], "removed": [], "updated": []}
        desired: dict[str, str] = {}
        for w in self.ctx.store.list_watches(self.ctx.owner_id, statuses=["active"]):
            desired[w.watch_id] = w.schedule
        existing: dict[str, Any] = {}
        for job in sched.get_jobs():
            if str(job.id).startswith("watch:"):
                existing[str(job.id).split(":", 1)[1]] = job

        added, removed, updated = [], [], []
        for watch_id, schedule in desired.items():
            job = existing.get(watch_id)
            if job is None:
                sched.add_job(self._fire_watch, self._cron_trigger(schedule),
                              id=f"watch:{watch_id}", args=[watch_id],
                              misfire_grace_time=600, max_instances=1, coalesce=True,
                              replace_existing=True)
                added.append(watch_id)
            elif getattr(job, "trigger", None) is not None and \
                    str(getattr(job.trigger, "__str__", lambda: "")()) != str(self._cron_trigger(schedule)):
                sched.reschedule_job(f"watch:{watch_id}", trigger=self._cron_trigger(schedule))
                updated.append(watch_id)
        for watch_id in existing:
            if watch_id not in desired:
                try:
                    sched.remove_job(f"watch:{watch_id}")
                    removed.append(watch_id)
                except Exception:
                    pass
        return {"added": added, "removed": removed, "updated": updated}

    def enqueue_due_checks(self) -> int:
        """仅取证任务到期才重查；依赖核验/提醒的等待不能绕过取证退避。"""
        store: Store = self.ctx.store
        now = now_iso()
        queued = 0
        for w in store.list_watches(self.ctx.owner_id, statuses=["active"]):
            for t in store.list_tasks(w.watch_id):
                if (t.kind.value == "retrieval" and t.status.value in ("failed", "pending")
                        and t.next_run_at and t.next_run_at <= now):
                    if t.status.value == "failed":
                        covered, restored = _ensure_failure_retry(self.ctx, w)
                        if covered:
                            queued += int(restored)
                            continue
                    ev = OutboxEvent(
                        event_id=f"out-due-{w.watch_id}-{t.next_run_at}", owner_id=w.owner_id,
                        watch_id=w.watch_id, aggregate_type="watch", aggregate_id=w.watch_id,
                        version=w.version, kind="check.requested",
                        payload={"watch_id": w.watch_id, "reason": "scheduled_review",
                                 "due_retry": True},
                    )
                    if store.enqueue_once(ev):
                        queued += 1
        return queued

    def _fire_watch(self, watch_id: str) -> None:
        if self._stop_requested():
            return
        with self._stats_lock:
            self.stats["triggers"].append({"watch_id": watch_id, "at": now_iso(),
                                           "reason": TriggerReason.SCHEDULED_REVIEW.value})
            # 只保留最近 200 条，长时间运行不无限增长
            if len(self.stats["triggers"]) > 200:
                del self.stats["triggers"][:-200]
        result = self.consumer.executor.wake(watch_id, TriggerReason.SCHEDULED_REVIEW.value)
        # 触发不等于成功：查证的真实结果要进心跳，否则持续失败只能翻库才发现
        self._record_check(watch_id, result if isinstance(result, dict) else {})
        return result

    def _tick(self) -> None:
        # 调度任务与手动对账都可能调用这里：同一时刻只允许一处在跑，
        # 避免同一批事件被两个线程同时领取、重复执行。
        if self._stop_requested():
            return
        lock = self._tick_lock
        if not lock.acquire(blocking=False):
            return
        try:
            with self._stats_lock:
                self.stats["ticks"] += 1
            # 周期性对账：运行中新增/停止/改计划的关注都能被发现，不只靠事件钩子
            self.reconcile()
            self.enqueue_due_checks()
            self.consumer.process(should_stop=self._stop_requested)
        except Exception as exc:
            # 调度器自身异常如实记账：心跳里要能看出是调度出错，而不是静默跳过
            with self._stats_lock:
                self.stats["scheduler_errors"] += 1
                self.stats["last_failure"] = {
                    "watch_id": "", "run_id": "", "at": now_iso(),
                    "status": "scheduler_error", "source_status": "",
                    "error": f"{type(exc).__name__}: {exc}", "decision": "",
                    "reason": "调度器轮询异常", "stale_reason": "",
                }
        finally:
            lock.release()

    def _drain_outbox(self) -> None:
        self._tick()

    # ---------------- 有界运行 + 心跳 ----------------
    def heartbeat(self, *, started_wall: str, started_mono: float, deadline: float | None,
                  state: str, exit_reason: str = "", ended_wall: str = "") -> dict[str, Any]:
        import datetime as _dt
        import os

        now = _dt.datetime.now().astimezone()
        jobs = list(self._last_jobs)
        if self.sched is not None and getattr(self.sched, "running", False):
            jobs = []
            for job in self.sched.get_jobs():
                jobs.append({"id": str(job.id),
                             "next_run": str(getattr(job, "next_run_time", "") or "")})
            self._last_jobs = list(jobs)
        with self._stats_lock:
            stats = {"triggers": list(self.stats["triggers"]), "ticks": self.stats["ticks"],
                     "errors": self._error_count(),
                     "scheduler_errors": int(self.stats.get("scheduler_errors", 0)),
                     "checks": dict(self.stats["checks"]),
                     "last_failure": dict(self.stats["last_failure"] or {})}
        data: dict[str, Any] = {
            "pid": os.getpid(),
            "state": state,
            "timezone": self.ctx.settings.timezone,
            "started_at": started_wall,
            "now": now.isoformat(timespec="seconds"),
            "uptime_seconds": round(time.monotonic() - started_mono, 2),
            "deadline_at": (_dt.datetime.fromtimestamp(
                _dt.datetime.now().timestamp() + deadline - time.monotonic()
            ).isoformat(timespec="seconds") if deadline else ""),
            "jobs": jobs,
            **stats,
            "watches": len(self.ctx.store.list_watches(self.ctx.owner_id, statuses=["active"])),
            "exit_reason": exit_reason,
            "stop_requested": self._stop_requested(),
            "deadline_overrun_seconds": round(max(0.0, time.monotonic() - deadline), 2)
                if deadline is not None else 0.0,
        }
        if ended_wall:
            data["ended_at"] = ended_wall
        return data

    def _write_heartbeat(self, path: str, payload: dict[str, Any]) -> None:
        if not path:
            return
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # Windows ordinary readers can briefly deny replacement. Keep the old
        # complete heartbeat until atomic replacement succeeds; persistent
        # permission failures still surface after this small bounded wait.
        deadline = time.monotonic() + .25
        while True:
            try:
                tmp.replace(target)
                return
            except PermissionError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.01, remaining))

    def run_until(self, *, seconds: float | None = None, until: str = "",
                  heartbeat_file: str = "", stop_file: str = "",
                  tick_seconds: float = 1.0, heartbeat_every: float = 5.0,
                  log=print) -> dict[str, Any]:
        """有界常驻运行：真实 APScheduler + 真实时间，可被截止时间/停止文件结束。

        截止时间与停止文件阻止下一项工作；已经开始的查证按自身预算收尾。
        心跳用 draining 表示正在收尾，全部结束后才写 stopped，允许安全关库。
        Outbox 由现有单实例调度任务消费；主线程只写心跳与检查停止信号。
        """
        import datetime as _dt

        started_mono = time.monotonic()
        started_wall = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        deadline = None
        if seconds is not None:
            deadline = started_mono + max(0.0, float(seconds))
        elif until:
            target = _parse_until(until)
            deadline = started_mono + max(0.0, (target - _dt.datetime.now()).total_seconds())

        self._stopping.clear()
        self._stop_deadline = deadline
        self._stop_file = stop_file
        sched = None
        exit_reason = "deadline" if deadline is not None else "stop_file_or_interrupt"
        tick_interval = max(0.05, float(tick_seconds))
        beat_interval = max(0.05, float(heartbeat_every))
        try:
            self._write_heartbeat(heartbeat_file, self.heartbeat(
                started_wall=started_wall, started_mono=started_mono,
                deadline=deadline, state="starting"))
            sched = self.build()
            # 复用已有 outbox job；max_instances=1/coalesce 保证慢查证不堆积。
            sched.reschedule_job("outbox", trigger="interval", seconds=tick_interval,
                                 timezone=self.ctx.settings.timezone)
            sched.start()
            self._write_heartbeat(heartbeat_file, self.heartbeat(
                started_wall=started_wall, started_mono=started_mono,
                deadline=deadline, state="running"))
            last_beat = time.monotonic()
            log(f"调度已启动（PID={self.heartbeat(started_wall=started_wall, started_mono=started_mono, deadline=deadline, state='running')['pid']}，"
                f"时区={self.ctx.settings.timezone}），任务："
                f"{[j.id for j in sched.get_jobs()]}")
            while True:
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    exit_reason = "deadline"
                    break
                if stop_file and Path(stop_file).exists():
                    exit_reason = "stop_file"
                    break
                if now - last_beat >= beat_interval:
                    self._write_heartbeat(heartbeat_file, self.heartbeat(
                        started_wall=started_wall, started_mono=started_mono,
                        deadline=deadline, state="running"))
                    last_beat = now
                wait = min(tick_interval, beat_interval, 1.0)
                if deadline is not None:
                    wait = min(wait, max(0.0, deadline - time.monotonic()))
                time.sleep(wait)
        except KeyboardInterrupt:
            exit_reason = "interrupt"
        except Exception:
            exit_reason = "error"
            raise
        finally:
            self._stopping.set()
            try:
                self._write_heartbeat(heartbeat_file, self.heartbeat(
                    started_wall=started_wall, started_mono=started_mono,
                    deadline=deadline, state="draining", exit_reason=exit_reason))
            finally:
                try:
                    self._shutdown(sched or self.sched)
                except Exception as exc:
                    failed = self.heartbeat(
                        started_wall=started_wall, started_mono=started_mono,
                        deadline=deadline, state="shutdown_failed", exit_reason="error")
                    failed["shutdown_error"] = f"{type(exc).__name__}: {exc}"
                    self._write_heartbeat(heartbeat_file, failed)
                    raise
            ended = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
            final = self.heartbeat(started_wall=started_wall, started_mono=started_mono,
                                   deadline=deadline, state="stopped",
                                   exit_reason=exit_reason, ended_wall=ended)
            self._write_heartbeat(heartbeat_file, final)
        return final

    def run_forever(self, poll_seconds: float = 2.0, reconcile_every: int = 15) -> None:
        import datetime as _dt

        self._stopping.clear()
        self._stop_deadline = None
        self._stop_file = ""
        sched = None
        ticks = 0
        try:
            sched = self.build()
            # 接手首批队列不等30秒；仍由同一个有计账的单实例job执行。
            sched.modify_job("outbox", next_run_time=_dt.datetime.now().astimezone())
            sched.start()
            print(f"调度已启动（{self.ctx.settings.timezone}），任务："
                  f"{[j.id for j in sched.get_jobs()]}，Ctrl+C 结束")
            while True:
                time.sleep(poll_seconds)
                ticks += 1
                if ticks % max(1, reconcile_every) == 0:
                    changed = self.reconcile()
                    if changed["added"] or changed["removed"] or changed["updated"]:
                        print(f"调度对账：{changed}")
        except KeyboardInterrupt:
            pass
        finally:
            self._shutdown(sched or self.sched)
            print("调度已停止")


def recover(ctx) -> dict[str, Any]:
    """启动对账：回收过期领取、恢复过期租约、按任务表补查、重建调度。

    只回收已过期的领取：未过期的在途事件可能属于其他仍在工作的消费者，
    不能无条件抢走——抢走再标 done 会让原属主的提醒丢失。
    """
    store: Store = ctx.store
    now = now_iso()
    requeued_events = store.requeue_expired_claims(now=now)
    released, requeued = 0, 0
    for w in store.list_watches(ctx.owner_id, statuses=["active"]):
        # 读、判断、回收共用写事务：不能用事务外的旧快照清掉刚续期的租约。
        with store.tx() as c:
            ex = store.get_execution(ctx.owner_id, w.watch_id)
            if ex.lease_owner and ex.lease_until and ex.lease_until < now:
                ex.lease_owner = ""
                ex.lease_until = ""
                ex.updated_at = now
                c.execute("UPDATE watch_execution SET data=?, updated_at=? WHERE owner_id=? AND watch_id=?",
                          (ex.model_dump_json(), now, ctx.owner_id, w.watch_id))
                released += 1
        for t in store.list_tasks(w.watch_id):
            if (t.kind.value == "retrieval" and t.status.value in ("failed", "pending")
                    and (not t.next_run_at or t.next_run_at <= now)):
                if t.status.value == "failed":
                    covered, restored = _ensure_failure_retry(ctx, w)
                    if covered:
                        requeued += int(restored)
                        continue
                store.enqueue(OutboxEvent(
                    event_id=new_id("out"), owner_id=ctx.owner_id, watch_id=w.watch_id,
                    aggregate_type="watch", aggregate_id=w.watch_id, version=w.version,
                    kind="check.requested",
                    payload={"watch_id": w.watch_id, "reason": "scheduled_review",
                             "recovery": True}))
                requeued += 1
    return {"released_leases": released, "requeued_checks": requeued,
            "requeued_outbox_events": requeued_events,
            "watches": len(store.list_watches(ctx.owner_id))}
