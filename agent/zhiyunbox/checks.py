"""持续查证：租约、有界取证循环、事实校验、结果提交与提醒生成。

触发只携带稳定 watch_id 与原因；每次执行都重新读取现行状态，
不使用调用方传入的条件副本。

提交顺序上的硬约束（第二轮审查后的实现约束）：
1. 租约的读取、判断与写入在一个写事务里完成，代次与持有者一起校验。
2. 检查提交、任务进度、提醒与 Outbox 事件在同一事务里落盘；
   被判为 stale 的旧执行只记历史结果，不能改动任务、水位与现行状态。
3. 同一提醒同一修订只建立一条投递事件；停止或撤下后不再投递。
"""
from __future__ import annotations

import sys
import time
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Sequence

from .ids import new_id
from .models import (
    CheckRun,
    DecisionState,
    Document,
    Evidence,
    Fact,
    Notification,
    OutboxEvent,
    PresentationKind,
    Task,
    TaskKind,
    TaskStatus,
    TriggerReason,
    Watch,
    VerificationStatus,
    now_iso,
)
from .rules import (
    decide, format_fact, materialize_event, reconcile_income_facts,
    verify_candidate_fact,
)
from .sources import SourceUnavailable
from .react import unread_document_ids
from .storage import NotFound, Store
from .timeutil import period_bounds
# 在导入期完成 QwenPaw/AgentScope 的加载：框架启动成本不能挤占每轮取证的
# 总时限预算（否则极小预算的回归会还没开始调用工具就超时）
from .framework import run_retrieval  # noqa: E402

RETRY_BACKOFF_MINUTES = [5, 15, 60, 240]
BODY_CONTINUATION_SECONDS = 30


def cancelled_check_request(store: Store, owner_id: str, watch_id: str,
                            request_event_id: str) -> str:
    """只拒绝本人或可证明祖先的取消；未知来源和无根独立检查保持原语义。"""
    if not request_event_id:
        return ""
    try:
        event = store.get_outbox_event(request_event_id)
    except NotFound:
        return ""
    if (event.owner_id != owner_id or event.watch_id != watch_id
            or event.kind != "check.requested" or event.aggregate_type != "watch"
            or event.aggregate_id != watch_id or event.payload.get("watch_id") != watch_id):
        return ""
    if event.status == "cancelled":
        return "查证请求已取消"
    causal = store.retry_origin(event)
    return "查证根请求已取消" if causal is not None and causal[0].status == "cancelled" else ""


def _body_continuation(state: dict[str, Any], run: CheckRun) -> dict[str, Any]:
    """只加速已准入的连续正文预算进度，不借进度掩盖其它失败或覆盖缺口。"""
    progress = state.get("_body_read_progress") or {}
    unread = unread_document_ids(state)
    report = state.get("source_report") or {}
    if (not progress or not unread or not unread.issubset(progress)
            or run.runtime.get("error") or state.get("_planner_failures")
            or any(state.get(k) for k in ("_continuation_blocked", "_halt", "fetch_error", "coverage_gap"))
            or report.get("errors") or report.get("gaps") or report.get("truncated")
            or report.get("window_complete") is False
            or any(not call.get("ok") or call.get("error") for call in run.tool_trace)):
        return {}
    states = state.get("document_states") or {}
    if any((states.get(doc_id) or {}).get("status") != "extract_partial"
           or ((states.get(doc_id) or {}).get("read_coverage") or {}).get("stop_reason") != "document_budget"
           for doc_id in unread):
        return {}
    return {"reason": "document_budget", "cooldown_seconds": BODY_CONTINUATION_SECONDS,
            "documents": {doc_id: progress[doc_id] for doc_id in sorted(unread)}}


def _kept_document_states(states: dict[str, Any], cursor: str) -> dict[str, Any]:
    """只保留水位之后的逐文档状态。

    水位之前且已抽取的文档随游标推进算处理完，不回头重做；
    抽取失败/部分完成的带错误留下，下次同 hash 重读仍会重试。
    """
    kept: dict[str, Any] = {}
    for doc_id, entry in states.items():
        doc_cursor = str((entry or {}).get("cursor") or "")
        if doc_cursor and doc_cursor <= cursor and (entry or {}).get("status") == "extracted":
            continue
        kept[doc_id] = entry
    return kept


def _retrieval_coverage(coverage: dict[str, Any] | None, cursors: dict[str, str],
                        unfinished: int, cursor: str,
                        states: dict[str, Any] | None = None) -> dict[str, Any]:
    """整理覆盖率快照：纯计算，不改任务、不读写数据库。

    documents 保持调用方已有计数，cursor 反映当前水位，unfinished_documents
    由调用方给定（成功收尾与未完成收尾的统计口径不同）；只有给了逐文档
    状态才重算 document_states/failed_documents，没给就沿用原值。
    """
    snapshot = dict(coverage or {})
    snapshot["documents"] = snapshot.get("documents", 0)
    snapshot["cursor"] = dict(cursors or {})
    snapshot["unfinished_documents"] = unfinished
    if states is not None:
        kept = _kept_document_states(states, cursor)
        snapshot["document_states"] = kept
        snapshot["failed_documents"] = [
            {"doc_id": doc_id, "error": str((entry or {}).get("error") or "")}
            for doc_id, entry in kept.items()
            if (entry or {}).get("status") == "extract_failed"]
    return snapshot


class Budget:
    """有界 ReAct 预算：轮数、工具调用数、总时长、单工具时长与并发上限。

    这些上限必须真正约束执行：预算耗尽时停止继续取数/阅读，
    并把"本轮没覆盖到的范围"记进检查记录，不能假装全部查完了。
    """

    def __init__(self, rounds: int, tool_calls: int, seconds: float,
                 tool_seconds: float, concurrency: int) -> None:
        self.max_rounds = rounds
        self.max_tool_calls = tool_calls
        self.max_seconds = seconds
        self.max_tool_seconds = tool_seconds
        self.concurrency = concurrency
        self.rounds = 0
        self.tool_calls = 0
        self.started = time.monotonic()
        self.exhausted_reason = ""

    def _time_out(self) -> bool:
        if time.monotonic() - self.started > self.max_seconds:
            self.exhausted_reason = f"达到总时长上限 {self.max_seconds}s"
            return True
        return False

    def remaining(self) -> float:
        """剩余总时限：取数、阅读等每一步都受它约束。"""
        return max(0.0, self.max_seconds - (time.monotonic() - self.started))

    def can_round(self) -> bool:
        if self.rounds >= self.max_rounds:
            self.exhausted_reason = f"达到轮数上限 {self.max_rounds}"
            return False
        if self.tool_calls >= self.max_tool_calls:
            self.exhausted_reason = f"达到工具调用上限 {self.max_tool_calls}"
            return False
        return not self._time_out()

    def can_call(self) -> bool:
        if self.tool_calls >= self.max_tool_calls:
            self.exhausted_reason = f"达到工具调用上限 {self.max_tool_calls}"
            return False
        return not self._time_out()

    def note_call(self) -> None:
        self.tool_calls += 1

    def note_tool_elapsed(self, seconds: float) -> bool:
        """单个工具超时：记下原因并让后续调用停止。返回是否仍在预算内。"""
        if seconds > self.max_tool_seconds:
            self.exhausted_reason = (f"单个工具耗时 {seconds:.3f}s 超过上限 "
                                     f"{self.max_tool_seconds}s")
            return False
        return not self._time_out()

    def snapshot(self) -> dict[str, Any]:
        return {"rounds": self.rounds, "tool_calls": self.tool_calls,
                "max_rounds": self.max_rounds, "max_tool_calls": self.max_tool_calls,
                "max_seconds": self.max_seconds, "max_tool_seconds": self.max_tool_seconds,
                "concurrency": self.concurrency,
                "elapsed": round(time.monotonic() - self.started, 3),
                "exhausted_reason": self.exhausted_reason}


class LeaseBusy(Exception):
    def __init__(self, watch_id: str, reasons: list[str]) -> None:
        super().__init__(f"{watch_id} 正在检查中，触发原因已合并：{reasons}")
        self.reasons = reasons


class FactReviewIncomplete(RuntimeError):
    """No complete current assessment exists; never treat this as disproof."""


def _condition_support_ids(watch: Watch, facts: Sequence[Fact]) -> set[str]:
    """True facts need a matching conclusion; same-period conflicts cannot lend support.

    Income periods stay independent. Equivalent same-period receipts may support
    their own native amount binding, but explicitly superseded facts may not.
    """
    groups: dict[str, list[Fact]] = {}
    for fact in facts:
        if (fact.verification_status == VerificationStatus.ACCEPTED
                and (fact.owner_id, fact.watch_id, fact.company_id, fact.project_id)
                    == (watch.owner_id, watch.watch_id, watch.company_id, watch.project_id)
                and (watch.condition.mode.value == 'production' or fact.event_type.value == 'project_income')):
            key = fact.effective_period if watch.condition.mode.value != 'production' else fact.fact_id
            groups.setdefault(key, []).append(fact)
    supported = set()
    for group in groups.values():
        if decide(watch, group).state == DecisionState.MATCHED:
            superseded = {fid for fact in group for fid in fact.contradicts_fact_ids}
            supported.update(fact.fact_id for fact in group if fact.fact_id not in superseded
                             and decide(watch, [fact]).state == DecisionState.MATCHED)
    return supported


def _fact_scope_snapshot(store: Store, watch: Watch, evidence_ids=()) -> tuple:
    """Short, scoped raw reads for CAS; no long-text normalization in a write TX."""
    args = (watch.owner_id, watch.watch_id)
    facts = tuple(tuple(row) for row in store.conn.execute(
        "SELECT fact_id,data FROM fact WHERE owner_id=? AND watch_id=? ORDER BY fact_id", args))
    versions = tuple(tuple(row) for row in store.conn.execute(
        "SELECT evidence_id,retrieved_at,rowid FROM evidence WHERE owner_id=? AND watch_id=? ORDER BY rowid", args))
    evidence = []
    for identifier in sorted(evidence_ids):
        row = store.conn.execute("SELECT data FROM evidence WHERE evidence_id=? AND owner_id=? AND watch_id=?",
                                 (identifier, *args)).fetchone()
        evidence.append((identifier, row[0] if row else None))
    return facts, versions, tuple(evidence)


def _review_watch_scope(watch: Watch) -> tuple:
    return (watch.owner_id, watch.watch_id, watch.version, watch.company_id,
            watch.project_id, watch.project_name, watch.condition.model_dump_json())


@dataclass
class FactReview:
    """Owned full originals and assessed copies for this run only.

    `rejected` contains concrete verifier disproofs, not missing-source,
    partial-coverage or unfinished-budget cases. It cannot authorize a write.
    """
    facts: list[Fact]
    scope: tuple
    snapshot: tuple
    legacy_receipts: dict[str, bool]
    eligible_evidence: set[str] = field(default_factory=set)
    rejected: dict[str, dict[str, str]] = field(default_factory=dict)
    supporting_fact_ids: set[str] = field(default_factory=set)

    def matches(self, store: Store, watch: Watch) -> bool:
        if self.scope != _review_watch_scope(watch):
            return False
        identifiers = [identifier for identifier, _ in self.snapshot[2]]
        if self.snapshot != _fact_scope_snapshot(store, watch, identifiers):
            return False
        return all(store.has_committed_evidence_receipt(watch.owner_id, watch.watch_id, identifier) == supported
                   for identifier, supported in self.legacy_receipts.items())


def review_current_facts(store: Store, watch: Watch, budget: Budget, *,
                         read_evidence_ids: Sequence[str] = (),
                         fact_ids: Sequence[str] | None = None,
                         previous: FactReview | None = None) -> FactReview:
    """Recheck accepted copies, outside write TX, retaining historical objects.

    Explicit partial evidence cannot qualify. Legacy unknown coverage needs a
    successful receipt or this run's admitted full source read. Other statuses
    remain unchanged: revalidation cannot promote unmaterialized candidates.
    """
    def check_time():
        if budget._time_out():
            raise FactReviewIncomplete("现行事实复核未在总预算内完成")

    check_time()
    before = _fact_scope_snapshot(store, watch)
    if fact_ids is None:
        original = store.list_current_facts(watch.owner_id, watch.watch_id)
    else:
        # Completed requests retain their original support, even after an
        # independent source revision. Never read a foreign Fact by global ID.
        selected = set(fact_ids)
        original = [Fact.model_validate_json(raw) for identifier, raw in before[0] if identifier in selected]
        original = [fact for fact in original if (fact.owner_id, fact.watch_id) == (watch.owner_id, watch.watch_id)]
        owned = {identifier for identifier, _ in before[0]}
        original = [fact.model_copy(update={"contradicts_fact_ids": [fid for fid in fact.contradicts_fact_ids if fid in owned]})
                    for fact in original]
    identifiers = {fact.evidence_id for fact in original if fact.verification_status == VerificationStatus.ACCEPTED}
    snapshot = _fact_scope_snapshot(store, watch, identifiers)
    if before[:2] != snapshot[:2]:
        raise FactReviewIncomplete("复核准备期间事实或证据发生变化，请重试")
    evidence = {identifier: Evidence.model_validate_json(raw) if raw else None
                for identifier, raw in snapshot[2]}
    baseline = {identifier: Fact.model_validate_json(raw) for identifier, raw in snapshot[0]}
    owned_ids = set(baseline)
    receipts: dict[str, bool] = {}
    eligible: set[str] = set()
    rejected: dict[str, dict[str, str]] = {}
    prior_facts = {f.fact_id: f for f in previous.facts} if previous and previous.scope == _review_watch_scope(watch) else {}
    prior_raw = dict(previous.snapshot[0]) if prior_facts else {}
    prior_evidence = dict(previous.snapshot[2]) if prior_facts else {}
    raw_facts, raw_evidence = dict(snapshot[0]), dict(snapshot[2])
    facts = []
    for fact in original:
        check_time()
        stored = baseline[fact.fact_id].model_copy(update={"contradicts_fact_ids": [
            identifier for identifier in baseline[fact.fact_id].contradicts_fact_ids if identifier in owned_ids]})
        if fact != stored:
            raise FactReviewIncomplete("事实读取期间发生变化，请重试")
        assessed = fact.model_copy(deep=True)
        if fact.verification_status == VerificationStatus.ACCEPTED:
            ev = evidence.get(fact.evidence_id)
            why = ""
            if ev is None or (ev.owner_id, ev.watch_id) != (watch.owner_id, watch.watch_id):
                why = "历史事实缺少同一用户和事项的原证据"
            elif ev.company_id and ev.company_id != watch.company_id:
                why = "历史证据不属于当前公司"
            elif (ev.read_coverage.get("complete") is not None and ev.read_coverage.get("complete") is not True
                  or ev.read_coverage.get("error")):
                why = "历史证据明确未完整读取，不能复用已核实标签"
            elif ev.read_coverage.get("complete") is not True and ev.evidence_id not in read_evidence_ids:
                if ev.evidence_id not in receipts:
                    receipts[ev.evidence_id] = store.has_committed_evidence_receipt(
                        watch.owner_id, watch.watch_id, ev.evidence_id)
                if not receipts[ev.evidence_id]:
                    why = "历史证据覆盖未知且没有同事项成功读取收据"
            if why:
                assessed.verification_status = VerificationStatus.UNRESOLVED
                assessed.note = why
            else:
                eligible.add(ev.evidence_id)
                if (fact.fact_id in prior_facts and ev.evidence_id in previous.eligible_evidence
                        and prior_raw.get(fact.fact_id) == raw_facts[fact.fact_id]
                        and prior_evidence.get(ev.evidence_id) == raw_evidence[ev.evidence_id]):
                    assessed = prior_facts[fact.fact_id].model_copy(deep=True)
                else:
                    verify_candidate_fact(assessed, ev, watch)
                if (assessed.verification_status != VerificationStatus.ACCEPTED
                        and (fact.company_id, fact.project_id) == (watch.company_id, watch.project_id)
                        and ev.content and ev.source_id and ev.doc_id and ev.document_hash):
                    rejected.setdefault(ev.evidence_id, {})[fact.fact_id] = hashlib.sha256(
                        raw_facts[fact.fact_id].encode()).hexdigest()
        facts.append(assessed)
        check_time()
    review = FactReview(facts, _review_watch_scope(watch), snapshot, receipts, eligible, rejected)
    review.supporting_fact_ids = _condition_support_ids(watch, facts)
    if not review.matches(store, watch):
        raise FactReviewIncomplete("复核期间事实、证据或读取收据发生变化，请重试")
    check_time()
    return review


class CheckService:
    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def _budget(self) -> Budget:
        settings = self.ctx.settings
        return Budget(settings.max_react_rounds, settings.max_tool_calls,
                      settings.max_round_seconds, settings.max_tool_seconds,
                      settings.max_tool_concurrency)

    def _read_evidence_ids(self, watch: Watch, state: dict) -> list[str]:
        """Only this run's admitted, full same-body source reads qualify."""
        docs = {doc.doc_id: doc for doc in state.get("window_docs") or []}
        done = set(state.get("done_doc_ids") or [])
        supported = []
        for identifier in state.get("evidence_ids") or []:
            ev = self.ctx.store.get_evidence(identifier)
            doc = docs.get(ev.doc_id)
            if (doc is not None and doc.doc_id in done and doc.coverage_complete
                    and (ev.owner_id, ev.watch_id) == (watch.owner_id, watch.watch_id)
                    and doc.document_hash == ev.document_hash and doc.content == ev.content):
                supported.append(identifier)
        return supported

    def _reread_targets(self, watch: Watch, retrieval: Task, review: FactReview) -> dict:
        """Unprocessed concrete rejections, backed by a complete owned original."""
        receipts = (retrieval.coverage or {}).get("reread_receipts") or {}
        raw_facts, raw_evidence = dict(review.snapshot[0]), dict(review.snapshot[2])
        targets = {}
        for evidence_id, rejected in review.rejected.items():
            ev = Evidence.model_validate_json(raw_evidence[evidence_id])
            if ev.source_id != self.ctx.source.source_id:
                continue
            doc = Document(doc_id=ev.doc_id, source_id=ev.source_id, policy_id=ev.rights_policy_id,
                           company_id=ev.company_id, project_id=watch.project_id,
                           title=ev.title, published_at=ev.published_at, url=ev.source_url, content=ev.content)
            if doc.document_hash != ev.document_hash:
                continue
            identity = {"evidence_id": evidence_id, "source_id": ev.source_id,
                        "doc_id": ev.doc_id, "document_hash": ev.document_hash}
            receipt = receipts.get(evidence_id) if isinstance(receipts, dict) else None
            processed = (receipt.get("fact_fingerprints") or {}) if isinstance(receipt, dict) and all(
                receipt.get(key) == value for key, value in identity.items()) else {}
            pending = {fid: digest for fid, digest in rejected.items()
                       if not isinstance(processed, dict) or processed.get(fid) != digest}
            if pending:
                good = [fact for fact in review.facts if fact.evidence_id == evidence_id
                        and fact.verification_status == VerificationStatus.ACCEPTED]
                targets[ev.doc_id] = {**identity, "fact_fingerprints": pending,
                    "fact_raws": {fid: raw_facts[fid] for fid in set(pending) | {f.fact_id for f in good}},
                    "verified_facts": good,
                    "evidence_raw": raw_evidence[evidence_id], "document": doc}
        return targets

    def _save_task_progress(self, task: Task) -> None:
        """Do not overwrite receipts atomically saved by the read tool."""
        if task.kind == TaskKind.RETRIEVAL:
            receipts = (self.ctx.store.get_task(task.task_id).coverage or {}).get("reread_receipts")
            if receipts is not None:
                task.coverage = {**(task.coverage or {}), "reread_receipts": receipts}
        self.ctx.store.save_task(task)

    # ---------------- 租约 ----------------
    def acquire_lease(self, watch_id: str, lease_owner: str, ttl_seconds: int = 1800) -> tuple[int, str]:
        ok, generation, pending = self.ctx.store.acquire_lease(
            self.ctx.owner_id, watch_id, lease_owner, ttl_seconds, now_iso())
        if not ok:
            self.ctx.store.add_pending_reason(self.ctx.owner_id, watch_id, "")
            raise LeaseBusy(watch_id, pending)
        return generation, lease_owner

    def add_pending_reason(self, watch_id: str, reason: str) -> None:
        self.ctx.store.add_pending_reason(self.ctx.owner_id, watch_id, reason)

    def take_pending_reasons(self, watch_id: str) -> list[str]:
        return self.ctx.store.take_pending_reasons(self.ctx.owner_id, watch_id)

    def release_lease(self, watch_id: str, lease_owner: str) -> None:
        self.ctx.store.release_lease(self.ctx.owner_id, watch_id, lease_owner, now_iso())

    # ---------------- 一次检查 ----------------
    def run(self, watch_id: str, reason: str, force: bool = False,
            *, request_event_id: str = "") -> CheckRun:
        store: Store = self.ctx.store
        budget = self._budget()
        lease_owner = f"{self.ctx.owner_id}:{new_id('run')}"
        origin_request_event_id = ""
        review = None
        reviewed_run = ""
        # Pure verification can normalize long evidence; do it before the write
        # transaction, with the same budget later used by an actual run.
        if request_event_id:
            pre_watch = store.get_watch(watch_id)
            if pre_watch.owner_id == self.ctx.owner_id:
                event = store.get_outbox_event(request_event_id)
                causal = store.retry_origin(event) if reason == "scheduled_review" else None
                root_id = causal[0].event_id if causal else event.event_id
                candidate = store.find_completed_request(self.ctx.owner_id, watch_id, root_id, pre_watch.version)
                if candidate is not None:
                    try:
                        review = review_current_facts(store, pre_watch, budget, fact_ids=candidate.matched_fact_ids)
                        reviewed_run = candidate.run_id
                    except FactReviewIncomplete:
                        pass  # Normal execution persists the exhausted budget/retry.
        try:
            # 成功去重与租约准入在同一短事务内：不拿事务外旧快照决定执行，
            # 已完成同请求也不必无意义地推进 lease_generation。
            with store.tx():
                watch = store.get_watch(watch_id)
                if watch.owner_id != self.ctx.owner_id:
                    raise PermissionError("关注事项不属于当前用户")
                if watch.status.value != "active" and not force:
                    raise ValueError(f"关注事项已{watch.status.value}，不再检查")
                if request_event_id:
                    ev = store.get_outbox_event(request_event_id)
                    if (ev.owner_id != self.ctx.owner_id or ev.watch_id != watch_id
                            or ev.aggregate_type != "watch" or ev.aggregate_id != watch_id
                            or ev.kind != "check.requested"
                            or not ((reason in ("initial", "rule_reevaluation")
                                     and store.is_check_request_root(ev)) or
                                    (reason == "scheduled_review" and ev.payload.get("retry") is True))
                            or ev.payload.get("watch_id") != watch_id
                            or ev.payload.get("reason") != reason):
                        raise PermissionError("查证请求与当前用户、事项或动作不匹配")
                    if ev.status == "cancelled":
                        raise ValueError("查证请求已取消")
                    cancelled = cancelled_check_request(store, self.ctx.owner_id, watch_id, request_event_id)
                    if cancelled:
                        raise ValueError(cancelled)
                    causal = store.retry_origin(ev) if reason == "scheduled_review" else None
                    request = ev if reason in ("initial", "rule_reevaluation") else (causal[0] if causal else None)
                    origin_request_event_id = request.event_id if causal else ""
                    # 旧版本请求仍可触发现行查证，不能猜测它已有替代任务而丢弃。
                    # 但旧版本成功绝不能满足新版本或不同请求的幂等判断。
                    if (request is not None and request.version == ev.version == watch.version
                            and watch.status.value == "active"):
                        completed = store.find_completed_request(
                            self.ctx.owner_id, watch_id, request.event_id, watch.version)
                        supported = {fact.fact_id for fact in review.facts
                                     if fact.verification_status == VerificationStatus.ACCEPTED} if review else set()
                        if completed is not None and completed.decision == DecisionState.MATCHED:
                            supported &= review.supporting_fact_ids if review else set()
                        if (completed is not None and completed.run_id == reviewed_run and review is not None
                                and review.matches(store, watch) and not budget._time_out()
                                and set(completed.matched_fact_ids).issubset(supported)
                                and (completed.decision != DecisionState.MATCHED or completed.matched_fact_ids)):
                            store.retire_request_retries(self.ctx.owner_id, watch_id, request.event_id,
                                                         watch.version, completed.run_id)
                            completed._request_reused = True
                            return completed
                generation, owner = self.acquire_lease(watch_id, lease_owner)
        except LeaseBusy as exc:
            self.add_pending_reason(watch_id, reason)
            raise

        try:
            if request_event_id:
                return self._execute(watch_id, reason, generation, owner,
                                     request_event_id=request_event_id,
                                     origin_request_event_id=origin_request_event_id, budget=budget,
                                     previous_review=review)
            return self._execute(watch_id, reason, generation, owner, budget=budget)
        finally:
            failure = sys.exc_info()[1]
            try:
                self.release_lease(watch_id, owner)
            except Exception as release_error:
                if failure is not None:
                    raise RuntimeError(
                        f"{failure}；租约释放失败：{type(release_error).__name__}: {release_error}") from failure
                raise

    def _execute(self, watch_id: str, reason: str, generation: int, owner: str,
                 *, request_event_id: str = "", origin_request_event_id: str = "",
                 budget: Budget | None = None, previous_review: FactReview | None = None) -> CheckRun:
        """检查主体：任何异常都要在调用方 finally 里归还租约。"""
        store: Store = self.ctx.store
        watch = store.get_watch(watch_id)
        pending = self.take_pending_reasons(watch_id)
        tasks = {t.kind.value: t for t in store.list_tasks(watch_id)}
        retrieval: Task = tasks[TaskKind.RETRIEVAL.value]
        run = CheckRun(
            run_id=new_id("run"), task_id=retrieval.task_id, owner_id=self.ctx.owner_id,
            watch_id=watch_id, rule_version=watch.version,
            trigger_reason=TriggerReason(reason), lease_generation=generation,
            lease_owner=owner, request_event_id=request_event_id,
            origin_request_event_id=origin_request_event_id,
        )
        store.save_run(run)

        budget = budget or self._budget()

        cursor = retrieval.source_cursors_by_provider.get(self.ctx.source.source_id, "")

        def admission() -> tuple[bool, str]:
            """接受读取结果前的准入核对：执行代次与规则版本。

            旧执行晚返回、或取证期间条件已被纠正，结果都不能落库、
            不能进本轮判定/提醒/统计/进度。
            """
            try:
                current = store.get_watch(watch_id)
                ex = store.get_execution(self.ctx.owner_id, watch_id)
                why = self._stale_reason(run, current, ex, run.rule_version, now_iso())
                why = why or cancelled_check_request(store, self.ctx.owner_id, watch_id, run.request_event_id)
            except Exception as exc:
                return False, f"状态读取或核对失败：{exc}"
            return (not why), (why or "")

        # ---- 有界 plan -> tool -> observation 循环：取数、阅读与补查 ----
        # 逐文档处理状态从任务上恢复：上次抽取失败的文档同 hash 也要重试
        state: dict[str, Any] = {
            "company_id": watch.company_id,
            "project_id": watch.project_id,
            "watch_id": watch_id,
            "cursor": cursor,
            "document_states": dict((retrieval.coverage or {}).get("document_states") or {}),
            "_retrieval_task_id": retrieval.task_id,
            "_previous_review": previous_review,
        }
        trace: list[dict[str, Any]] = []
        try:
            return self._execute_stages(run, watch, retrieval, tasks, pending, budget,
                                        state, trace, admission, cursor)
        except FactReviewIncomplete as exc:
            self._record_run(run, state, trace)
            state["_continuation_blocked"] = str(exc)
            return self._finish_incomplete(run, watch, store.get_task(run.task_id),
                                           str(exc), budget, state)
        except Exception as exc:
            # Keep the original exception visible. Audit/retry is best effort if
            # storage itself failed; it must never fabricate a successful run.
            error = f"检查执行异常：{type(exc).__name__}: {exc}"
            try:
                persisted = store.get_run(run.run_id)
                if persisted.status not in ("committed", "stale"):
                    self._record_run(run, state, trace)
                    retrieval = store.get_task(run.task_id)
                    self._finish_incomplete(run, watch, retrieval, error, budget, state,
                                            source_status="error")
            except Exception as audit_error:
                raise RuntimeError(
                    f"{error}；异常收尾无法持久化：{type(audit_error).__name__}: {audit_error}") from exc
            raise

    def _execute_stages(self, run, watch, retrieval, tasks, pending, budget,
                        state, trace, admission, cursor) -> CheckRun:
        store = self.ctx.store
        watch_id = watch.watch_id
        review = review_current_facts(store, watch, budget, previous=state.pop("_previous_review", None))
        state["_reread_targets"] = self._reread_targets(watch, retrieval, review)
        originals = [target["document"] for target in state["_reread_targets"].values()]
        if originals:
            state["pending_documents"] = list(originals)
            state["window_docs"] = list(originals)
        first = self._run_retrieval_loop(watch, budget, state, "取新材料并按事实契约阅读",
                                         admission=admission)
        trace += first.trace()
        # 业务层确认本轮是否真正完成必需步骤：框架/模型"结束"不等于任务完成
        self._note_completion_gap(state, trace, budget)
        # 运行记录先落盘：失败、未完成、过期任何收尾路径都能回看本轮读到的范围
        self._record_run(run, state, trace)
        store.save_run(run)

        finished = self._unfinished_exit(run, watch, retrieval, state, budget, pending)
        if finished is not None:
            return finished

        reconcile_income_facts(store, watch)
        # 补查判断要用该事项已积累的全部事实，不能只看本轮新抽取的几条
        try:
            review = review_current_facts(store, watch, budget,
                                         read_evidence_ids=self._read_evidence_ids(watch, state), previous=review)
        except FactReviewIncomplete as exc:
            return self._finish_incomplete(run, watch, retrieval, str(exc), budget, state)
        trial = decide(watch, review.facts)
        if trial.state == DecisionState.UNRESOLVED and budget.can_round() and cursor:
            state["pending_documents"] = []
            second = self._run_retrieval_loop(watch, budget, state,
                                              "判定仍待核实，放宽水位补查更早材料",
                                              admission=admission)
            trace += second.trace()
            self._note_completion_gap(state, second.trace(), budget)
            reconcile_income_facts(store, watch)
            self._record_run(run, state, trace)
            store.save_run(run)
            # 放宽补查同样可能取数失败/超时/执行过期：收尾判断两个循环后都要做
            finished = self._unfinished_exit(run, watch, retrieval, state, budget, pending)
            if finished is not None:
                return finished

        try:
            if not review.matches(store, watch):
                review = review_current_facts(store, watch, budget,
                                             read_evidence_ids=self._read_evidence_ids(watch, state), previous=review)
            if budget._time_out():
                raise FactReviewIncomplete("现行事实复核未在总预算内完成")
        except FactReviewIncomplete as exc:
            return self._finish_incomplete(run, watch, retrieval, str(exc), budget, state)

        evidence_ids = list(state.get("evidence_ids") or [])
        leftover = len(state.get("pending_documents") or [])
        unfinished = list(state.get("unfinished_documents") or [])
        failed_docs = [d for d in (state.get("document_states") or {}).values()
                       if d.get("status") == "extract_failed"]
        self._record_run(run, state, trace)
        store.save_run(run)

        if not evidence_ids and not leftover:
            run.source_status = "no_material"
            run.decision_reason = "本次未取到新材料"
            run.budget = budget.snapshot()
            progress = [self._touch_retrieval(retrieval, watch, cursor, 0, success=True,
                                              states=state.get("document_states"))]
            for kind in (TaskKind.VERIFY.value, TaskKind.NOTIFY.value):
                t = tasks.get(kind)
                if t:
                    t.evaluated_version = watch.version
                    t.last_success_at = now_iso()
                    t.status = TaskStatus.DONE
                    t.updated_at = now_iso()
                    progress.append(t)
            return self.commit(run, watch, watch.version, [], progress, pending,
                               review=review, budget=budget).get("run", run)

        # 稳定游标：披露日|文档ID，同日多份材料不会因为 limit 被永久跳过。
        # 游标只推进"连续成功前缀"——乱序阅读、跳过或部分失败时，
        # 第一份没处理完成的文档之后全部不推进，下次按水位重新取到。
        new_cursor = self._advance_cursor(state, cursor)
        if run.source_status == "ok" and new_cursor:
            retrieval.source_cursors_by_provider[self.ctx.source.source_id] = new_cursor
        run.budget = budget.snapshot()
        if leftover or unfinished or budget.exhausted_reason:
            run.interpretation = self._unfinished_note(leftover, budget, len(failed_docs))

        progress = [self._touch_retrieval(retrieval, watch, new_cursor, leftover, success=True,
                                          states=state.get("document_states"))]
        for kind in (TaskKind.VERIFY.value, TaskKind.NOTIFY.value):
            t = tasks.get(kind)
            if t:
                t.evaluated_version = watch.version
                t.last_success_at = now_iso()
                t.status = TaskStatus.DONE
                t.updated_at = now_iso()
                progress.append(t)
        return self.commit(run, watch, watch.version, evidence_ids, progress, pending,
                           review=review, budget=budget).get("run", run)

    def _note_completion_gap(self, state: dict[str, Any],
                             trace: list[dict[str, Any]], budget: Budget) -> str:
        """业务层确认本轮是否真正完成必需的查询与读取覆盖。

        框架/模型说"结束"不等于业务任务完成。三种情况必须分开：
        - 未执行查询：本轮没有成功的取数调用（source.search 没被调用），
          既没有访问来源，也没有证据说明来源为空 -> 未完成；
        - 未读完：取到材料但本轮一份都没读，或模型在预算还没用尽时就停下
          （还有材料没读）-> 未完成；
        - 单份正文只读了部分分块：不建立该文档的正式 Evidence/Fact，按
          incomplete 保留合法检查点，不能把部分正文当完整材料提交；
        - 多文档批次受预算约束：已完整读取的文档可作为前缀提交，游标只
          推进连续成功前缀；未读文档仍保留，不代表整个请求已覆盖完整；
        - 成功查询但没有材料：取数成功且返回 0 份 -> 正常完成（no_material）。

        缺少必需步骤时写 incomplete，由 _finish_incomplete 收尾：
        不写成功水位、不推进游标，并安排可执行重试。取数失败本身由
        fetch_error 路径记账，不在这里重复判定。
        """
        if state.get("fetch_error") or state.get("incomplete") or state.get("_halt"):
            return str(state.get("incomplete") or "")
        calls = [c for c in (trace or []) if c.get("tool") == "fetch_disclosures"]
        if not calls:
            gap = "本轮没有执行取数查询（source.search 未被调用），不能按已完成收尾"
        elif not any(c.get("ok") for c in calls):
            # 参数拒绝等失败可能尚未进入来源处理器，不能依赖 fetch_error。
            gap = "本轮未成功执行取数查询，不能按已完成收尾"
        else:
            leftover = len(unread_document_ids(state))
            coverage = str(state.get("coverage_gap") or "")
            read_calls = [c for c in (trace or [])
                          if c.get("tool") == "read_project_evidence" and c.get("ok")]
            blocked = bool(budget.exhausted_reason) or \
                budget.rounds >= budget.max_rounds or budget.tool_calls >= budget.max_tool_calls
            gap = ""
            if coverage:
                # 来源覆盖不完整（公告分页截断 / 缺页 / 下载解析失败）：
                # 沿用业务层 incomplete 规则，不把"只取到一部分"说成已查完
                gap = f"来源覆盖不完整：{coverage}"
            elif any(entry.get("status") == "extract_failed"
                     for entry in (state.get("document_states") or {}).values()):
                gap = "本轮有材料抽取失败，未读取成功，不能按没有新材料收尾"
            elif leftover and not read_calls:
                gap = f"本轮取到 {leftover} 份材料但一份都没读，不能按已完成收尾"
            elif leftover and not blocked:
                # 预算没用尽却留下未读材料：是模型提前停下，不是预算约束，
                # 不能记成"查完了"
                gap = (f"本轮取到材料后有 {leftover} 份未读（预算未用尽），"
                       "不能按已查完收尾")
            elif self._unfinished_ids(state):
                gap = (f"本轮有 {len(self._unfinished_ids(state))} 份材料未读完"
                       f"（{', '.join(self._unfinished_ids(state)[:3])}），不能按已查完收尾")
        if gap:
            state["incomplete"] = gap
        return gap

    @staticmethod
    def _unfinished_ids(state: dict[str, Any]) -> list[str]:
        """本轮被明确记为未读完的文档（读取/抽取未在预算内完成）。"""
        return [str(d) for d in (state.get("unfinished_documents") or []) if d]

    def _record_run(self, run: CheckRun, state: dict[str, Any],
                    trace: list[dict[str, Any]]) -> None:
        """把本轮实际读到的范围写进运行记录。

        任何收尾路径（提交、失败、未完成、过期）之前都调用一次，
        运行记录如实反映本轮读过什么，失败路径也不会丢已读范围。
        """
        run.evidence_ids = list(state.get("evidence_ids") or [])
        run.fact_ids = [f["fact_id"] for f in (state.get("facts") or [])]
        run.documents_seen = len(run.evidence_ids)
        run.unread_documents = len(unread_document_ids(state))
        run.finished_at = now_iso()
        run.tool_trace = list(trace)
        run.runtime = dict(state.get("_runtime") or {})
        if state.get("_reread_new_fact_ids"):
            run.runtime["reread_new_fact_ids"] = list(dict.fromkeys(state["_reread_new_fact_ids"]))

    def _unfinished_exit(self, run: CheckRun, watch: Watch, retrieval: Task,
                         state: dict[str, Any], budget: Budget, pending: Sequence[str]):
        """取数失败 / 预算未完成 / 执行已过期：按对应路径收尾。

        返回 None 表示本轮可以继续走提交路径。三种情况都不是
        "没有新材料"：都不能显示成 no_material 或 committed。
        """
        if state.get("fetch_error"):
            # 取数失败不等于没有变化：失败、退避重试事件与任务记账在一个事务里落地
            return self._finish_failure(run, watch, retrieval, str(state["fetch_error"]), budget)
        if state.get("incomplete"):
            # 已接受完整文档与合法检查点保留，未完成范围按实安排重试。
            return self._finish_incomplete(run, watch, retrieval, str(state["incomplete"]),
                                           budget, state)
        if state.get("_halt"):
            # 取证期间执行代次/规则版本已变化：本轮结果不被接受，只记历史
            return self.commit(run, watch, watch.version, [], [], pending).get("run", run)
        return None

    def _run_retrieval_loop(self, watch: Watch, budget: Budget, state: dict[str, Any], goal: str,
                            admission=None):
        """检索与阅读由真实 QwenPaw 循环驱动；框架缺失时降级并标记。

        模型只选工具与参数，不越过业务层；降级到自建循环时运行记录里
        framework 会写成 builtin_toolloop，不会被显示成 QwenPaw 成功。
        """
        result = run_retrieval(self.ctx, watch, budget, state, goal, admission=admission)
        runtime = state.setdefault("_runtime", {})
        if runtime.get("framework") == "builtin_toolloop":
            runtime["model_name"] = getattr(self.ctx.model, "model", "")
            runtime["model_requests"] = state.get("_planner_requests", 0)
            runtime["model_rounds"] = budget.rounds
            runtime["planner_failures"] = list(state.get("_planner_failures") or [])
            runtime["offline_planning_reasons"] = list(state.get("_offline_planning_reasons") or [])
            if runtime["planner_failures"]:
                failure = runtime["planner_failures"][-1]
                runtime["error"] = failure["error"]
                runtime["error_category"] = failure["category"]
                runtime["fallback_reason"] = failure["error"]
        return result

    def _unfinished_note(self, leftover: int, budget: Budget, failed: int = 0) -> str:
        parts = []
        if leftover:
            parts.append(f"本轮还有 {leftover} 份材料未处理，将在下次按游标继续")
        if failed:
            parts.append(f"{failed} 份材料抽取失败，已留错误待重试")
        if budget.exhausted_reason:
            parts.append(f"预算约束：{budget.exhausted_reason}")
        return "；".join(parts) + "。未完成的材料不算已查完。"

    def _advance_cursor(self, state: dict[str, Any], cursor: str) -> str:
        """游标只推进连续成功前缀。

        按本轮取数窗口的顺序逐份检查：已抽取成功（或本就在水位之前）
        才推进；第一份没处理完成的文档之后全部不推进——乱序阅读、
        跳过、部分失败、超时都不会漏材料。
        """
        window = list(state.get("window_docs") or [])
        states = state.get("document_states") or {}
        cursor_of = getattr(self.ctx.source, "cursor_of", None)
        new_cursor = cursor
        for doc in window:
            doc_id = getattr(doc, "doc_id", "")
            doc_cursor = ""
            if callable(cursor_of):
                try:
                    doc_cursor = str(cursor_of(doc))
                except Exception:
                    doc_cursor = ""
            if not doc_cursor:
                doc_cursor = f"{getattr(doc, 'published_at', '') or ''}|{doc_id}"
            if doc_cursor and doc_cursor <= cursor:
                continue          # 水位之前的文档：已处理完，不回头
            entry = states.get(doc_id) or {}
            if entry.get("status") != "extracted":
                break            # 第一份未完成：其后全部不推进
            new_cursor = doc_cursor
        return new_cursor

    def _touch_retrieval(self, retrieval: Task, watch: Watch, cursor: str,
                         unfinished: int, success: bool,
                         states: dict[str, Any] | None = None) -> Task:
        now = now_iso()
        retrieval.last_attempt_at = now
        retrieval.evaluated_version = watch.version
        retrieval.updated_at = now
        if success:
            if cursor:
                retrieval.source_cursors_by_provider[self.ctx.source.source_id] = cursor
            retrieval.last_success_at = now
            retrieval.consecutive_failures = 0
            retrieval.last_error = ""
            retrieval.status = TaskStatus.DONE
        retrieval.coverage = _retrieval_coverage(
            retrieval.coverage, retrieval.source_cursors_by_provider, unfinished, cursor, states)
        return retrieval

    def _admit_twice(self, run: CheckRun, watch_id: str) -> tuple[Watch | None, str]:
        """同一事务内连续核对两次：校验必须紧贴写入。

        第一次通过后、写入前发生的变化（如并发纠正提交）必须让本次写入
        失效，所以只要第一次没被拒绝就再核对一次。返回 (现行 watch, 拒绝原因)。
        """
        current, stale = self._admit_in_tx(run, watch_id, run.rule_version)
        if not stale:
            current, stale = self._admit_in_tx(run, watch_id, run.rule_version)
        return current, stale

    @staticmethod
    def _mark_retrieval_retry(retrieval: Task, next_at: str, error: str) -> None:
        """任务记为失败并排下一次运行；退避还是短冷却由调用方先算好 next_at。"""
        retrieval.next_run_at = next_at
        retrieval.last_attempt_at = now_iso()
        retrieval.last_error = error
        retrieval.status = TaskStatus.FAILED
        retrieval.updated_at = now_iso()

    def _finish_failure(self, run: CheckRun, watch: Watch, retrieval: Task,
                        error: str, budget: Budget) -> CheckRun:
        """取数失败：失败状态、退避重试事件与任务记账在同一事务里落地。

        代次/版本/持有者准入先生效：旧执行晚返回的失败只记历史结果，
        不改任务状态、来源水位、重试事件与提醒——所有现行状态副作用
        走同一道准入。

        读取、校验与写入必须在同一个短事务里完成，且校验紧贴写入：
        拆开会出现"准入校验通过 → 并发纠正提交 → 失败路径按旧版本
        写任务"的覆盖窗口（retrieval 被写成 plan1/failed，而 watch
        已是 v2）。无法读取当前状态时拒绝写入，只记历史结果。
        """
        store: Store = self.ctx.store
        run.error = error
        run.source_status = "failed"
        run.finished_at = now_iso()
        run.decision = DecisionState.UNRESOLVED
        run.decision_reason = "取数失败，不等于没有变化"
        run.budget = budget.snapshot()

        with store.tx():
            current, stale = self._admit_twice(run, watch.watch_id)
            if stale:
                # 过期失败：只记历史，不碰任务/水位/重试事件/提醒
                run.status = "stale"
                run.stale_reason = (stale if stale.startswith("状态读取或核对失败")
                                    else f"取数失败且执行已过期：{stale}")
                store.save_run(run)
                return store.get_run(run.run_id)

            run.status = "failed"
            retrieval.consecutive_failures += 1
            idx = min(retrieval.consecutive_failures - 1, len(RETRY_BACKOFF_MINUTES) - 1)
            delta = timedelta(minutes=RETRY_BACKOFF_MINUTES[idx]) if idx >= 0 else timedelta(minutes=5)
            next_at = (datetime.fromisoformat(now_iso()) + delta).isoformat(timespec="seconds")
            self._mark_retrieval_retry(retrieval, next_at, error)

            retry = OutboxEvent(
                event_id=f"out-retry-{watch.watch_id}-{run.run_id}", owner_id=watch.owner_id,
                watch_id=watch.watch_id, aggregate_type="watch", aggregate_id=watch.watch_id,
                version=current.version, kind="check.requested",
                payload={"watch_id": watch.watch_id, "reason": "scheduled_review", "retry": True,
                         **self._retry_origin_payload(run)},
                available_at=next_at,
            )
            store.save_run(run)
            self._save_task_progress(retrieval)
            store.enqueue(retry)
        return store.get_run(run.run_id)

    def _finish_incomplete(self, run: CheckRun, watch: Watch, retrieval: Task,
                           reason: str, budget: Budget,
                           state: dict[str, Any] | None = None, *,
                           source_status: str = "incomplete") -> CheckRun:
        """本轮未在预算内完成：不等于没有变化，也不是来源失败。

        与失败路径共用同一道准入与同一短事务，但区别记账：
        source_status=incomplete 表示取数/阅读未完整，error 表示执行异常。
        合法正文前缀与候选检查点保留，未完成范围不准入正式业务事实。
        决策保持待核实，不写成功水位或推进游标；可证明的连续正文预算
        进度用 30 秒冷却，其余沿用原退避。无法准入时同样只记历史结果。
        """
        store: Store = self.ctx.store
        run.error = reason
        run.source_status = source_status
        run.finished_at = now_iso()
        run.decision = DecisionState.UNRESOLVED
        run.decision_reason = (f"检查执行异常，未提交业务结果：{reason}" if source_status == "error" else
                               f"本轮未在预算内完成取数/阅读：{reason}。"
                               "未完成的范围不算已查完，也不算没有变化。")
        run.budget = budget.snapshot()

        with store.tx():
            current, stale = self._admit_twice(run, watch.watch_id)
            if stale:
                run.status = "stale"
                run.stale_reason = (stale if stale.startswith("状态读取或核对失败")
                                    else f"执行未完成且已过期：{stale}")
                store.save_run(run)
                return store.get_run(run.run_id)

            run.status = "failed"
            # 仅明确正文预算进度短冷却；其它未完成/执行异常保持原 5 分钟，
            # 不在此升级来源失败计数（来源失败由 _finish_failure 处理）。
            continuation = (_body_continuation(state or {}, run)
                            if source_status == "incomplete" and self._retry_origin_payload(run) else {})
            run.runtime = {**run.runtime, "body_continuation": continuation}
            delta = (timedelta(seconds=BODY_CONTINUATION_SECONDS) if continuation
                     else timedelta(minutes=RETRY_BACKOFF_MINUTES[0]))
            next_at = (datetime.fromisoformat(now_iso()) + delta).isoformat(timespec="seconds")
            self._mark_retrieval_retry(retrieval, next_at, reason)

            # 未完成范围如实落盘：覆盖率与逐文档状态随任务保存，重试时
            # 从同一个水位重新取到未读完的材料，不会把未覆盖范围标成完成
            states = dict(((state or {}).get("document_states") or {}))
            unfinished_ids = sorted(unread_document_ids(state or {}))
            unfinished_ids = [doc_id for doc_id in unfinished_ids if doc_id]
            # 沿用既有的未完成说明措辞（本轮还有 N 份材料未处理…）；
            # 真正的收尾由 failed/incomplete/可执行重试驱动，不靠这段文字
            run.interpretation = self._unfinished_note(len(unfinished_ids), budget)
            cursor_now = (retrieval.source_cursors_by_provider or {}).get(
                self.ctx.source.source_id, "")
            retrieval.coverage = _retrieval_coverage(
                retrieval.coverage, retrieval.source_cursors_by_provider,
                len(unfinished_ids), cursor_now, states)

            retry = OutboxEvent(
                event_id=f"out-incomplete-{watch.watch_id}-{run.run_id}", owner_id=watch.owner_id,
                watch_id=watch.watch_id, aggregate_type="watch", aggregate_id=watch.watch_id,
                version=current.version, kind="check.requested",
                payload={"watch_id": watch.watch_id, "reason": "scheduled_review",
                         "retry": True, "incomplete": True, **self._retry_origin_payload(run),
                         **({"body_continuation": continuation} if continuation else {})},
                available_at=next_at,
            )
            store.save_run(run)
            self._save_task_progress(retrieval)
            store.enqueue(retry)
        return store.get_run(run.run_id)

    @staticmethod
    def _retry_origin_payload(run: CheckRun) -> dict[str, str]:
        root = (run.request_event_id if run.trigger_reason.value in ("initial", "rule_reevaluation")
                else run.origin_request_event_id)
        return {"origin_run_id": run.run_id, "origin_request_event_id": root} if root else {}

    # ---------------- 提交与提醒 ----------------
    def commit(self, run: CheckRun, watch: Watch, expected_version: int,
               evidence_ids: Sequence[str], progress: Sequence[Task] = (),
               pending: Sequence[str] = (), *, review: FactReview | None = None,
               budget: Budget | None = None) -> dict[str, Any]:
        """提交检查结果：代次 + 持有者 + 版本校验后复算三态并按稳定事件身份去重。

        整个"接受性判断 → 结果 → 任务进度 → 提醒 → Outbox"在一个事务里完成：
        要么一起生效，要么一起不生效，不会出现"已提交但没有投递事件"的半状态。
        """
        store: Store = self.ctx.store
        if isinstance(watch, str):          # 兼容按 watch_id 调用
            watch = store.get_watch(watch)
        if isinstance(run, str):            # 兼容按 run_id 调用
            run = store.get_run(run)
        # Direct callers can be stale before any CPU work. The authoritative
        # admission is repeated below, after the out-of-transaction assessment.
        with store.tx():
            _, stale = self._admit_in_tx(run, watch.watch_id, expected_version)
            if stale:
                result = self._mark_stale(run, stale)
                result["run"] = store.get_run(run.run_id)
                return result
        budget = budget or self._budget()
        review = review or review_current_facts(store, watch, budget)
        result: dict[str, Any] = {}
        with store.tx() as c:
            current, stale = self._admit_in_tx(run, watch.watch_id, expected_version)
            if not stale:
                # 写入前再核对一次：读取、校验与写入在同一短事务内完成，
                # 校验后、写入前发生的变化不能让旧执行覆盖新状态
                current, stale = self._admit_in_tx(run, watch.watch_id, expected_version)
            if stale:
                result = self._mark_stale(run, stale)
            elif budget._time_out():
                raise FactReviewIncomplete("提交前现行事实复核预算已耗尽")
            elif not review.matches(store, current):
                raise FactReviewIncomplete("提交前事实、证据或读取收据发生变化，请重试")
            else:
                run.budget = budget.snapshot()
                result = self._apply_commit(run, current, list(evidence_ids), now_iso(),
                                            list(progress), review.facts, review.supporting_fact_ids)

            if pending:
                run.decision_reason = f"[合并触发 {','.join(pending)}] " + run.decision_reason
                store.save_run(run)
            result["run"] = store.get_run(run.run_id)
        return result

    def _stale_reason(self, run: CheckRun, watch: Watch, ex, expected_version: int, now: str) -> str:
        # 1) 执行代次栅栏：旧执行晚返回只能记历史结果
        if run.lease_generation and ex.lease_generation != run.lease_generation:
            return f"执行代次已推进到 {ex.lease_generation}，本次为 {run.lease_generation}"
        # 2) 当前持有者：同一代次被另一执行者接管时也不能提交
        if run.lease_generation and run.lease_owner and ex.lease_owner != run.lease_owner:
            return f"当前执行者为 {ex.lease_owner or '无'}，本次为 {run.lease_owner}"
        if ex.lease_until and ex.lease_until <= now:
            return "租约已过期"
        # 3) 规则版本：提交前条件已改则按新条件重查
        if watch.version != expected_version or watch.version != run.rule_version:
            return f"条件版本已变化：当前 {watch.version}，本次基于 {run.rule_version}"
        # 4) 事项状态
        if watch.status.value != "active":
            return f"关注事项已{watch.status.value}"
        return ""

    def _admit_in_tx(self, run: CheckRun, watch_id: str,
                     expected_version: int) -> tuple[Watch | None, str]:
        """同一短事务内重读现行状态并核对准入。

        返回 (当前 watch, 空串) 表示可以写入；(None, 原因) 表示拒绝。
        读取失败同样拒绝——无法读取现行状态时不能写。
        调用方把读取与写入放进同一个 store.tx()，校验紧贴写入，
        "校验通过后、写入前"发生的变化会在下一次核对时现形。
        """
        try:
            current = self.ctx.store.get_watch(watch_id)
            ex = self.ctx.store.get_execution(self.ctx.owner_id, watch_id)
            reason = self._stale_reason(run, current, ex, expected_version, now_iso())
            reason = reason or cancelled_check_request(self.ctx.store, self.ctx.owner_id,
                                                       watch_id, run.request_event_id)
        except Exception as exc:
            # 读取失败、核对逻辑本身出错，都按"无法确认现行状态"处理：
            # 拒绝写入，只记历史结果，绝不让旧执行覆盖新状态
            return None, f"状态读取或核对失败：{exc}"
        return current, reason

    def _mark_stale(self, run: CheckRun, why: str) -> dict[str, Any]:
        """旧执行被拒绝：只写本次的历史结果，不触碰任务、水位与现行状态。"""
        run.status = "stale"
        run.stale_reason = why
        run.error = ""
        run.finished_at = now_iso()
        self.ctx.store.save_run(run)
        return {"accepted": False, "stale_reason": why, "decision": run.decision.value,
                "decision_reason": run.decision_reason, "notification_id": "",
                "presentation_kind": PresentationKind.NO_ALERT.value}

    def _apply_commit(self, run: CheckRun, watch: Watch,
                      evidence_ids: list[str], now: str,
                      progress: Sequence[Task] = (), facts: Sequence[Fact] = (),
                      supporting_fact_ids: set[str] = frozenset()) -> dict[str, Any]:
        store: Store = self.ctx.store
        # 任务进度（含来源水位）与结果在同一个事务里落盘
        for t in progress:
            self._save_task_progress(t)
        self._retire_superseded_notifications(watch, facts, supporting_fact_ids)
        decision = decide(watch, facts)
        run.decision = decision.state
        run.decision_reason = decision.reason
        run.matched_fact_ids = decision.matched_fact_ids
        run.finished_at = now
        if not run.error:
            run.status = "committed"
        store.save_run(run)
        # 同事务在成功退休 pending 后代之前核实原因；自身正常退休不是业务取消。
        presentation_trigger = self._presentation_trigger(watch, run)
        root = (run.request_event_id if run.trigger_reason.value in ("initial", "rule_reevaluation")
                else run.origin_request_event_id)
        if root:
            store.retire_request_retries(watch.owner_id, watch.watch_id, root, watch.version, run.run_id)

        if decision.state != DecisionState.MATCHED:
            run.interpretation = (run.interpretation or "") + \
                ("" if run.interpretation else "未满足提醒条件的相关材料已保存在事项回看")
            store.save_run(run)
            return {"accepted": True, "decision": decision.state.value,
                    "decision_reason": decision.reason, "notification_id": "",
                    "presentation_kind": PresentationKind.NO_ALERT.value, "stale_reason": ""}

        matched = next(fact for fact in facts if fact.fact_id == decision.matched_fact_ids[0])
        event = store.find_event(_fingerprint_of(matched), owner_id=watch.owner_id,
                                 watch_id=watch.watch_id)
        notification, created = self._build_notification(watch, run, matched, event, decision,
                                                         evidence_ids, supporting_fact_ids,
                                                         presentation_trigger=presentation_trigger)
        if notification is None:
            # 定时复查本身不通知：没有新变化就只留结论，不建提醒也不投递
            return {"accepted": True, "decision": decision.state.value,
                    "decision_reason": decision.reason, "notification_id": "",
                    "notification_created": False,
                    "presentation_kind": PresentationKind.NO_ALERT.value, "stale_reason": ""}
        run.notification_id = notification.notification_id
        store.save_run(run)
        # 同一提醒同一修订只保留一条在途投递事件：重复检查不会重复投递
        store.enqueue_once(OutboxEvent(
            event_id=f"out-disp-{notification.notification_id}-r{notification.revision}",
            owner_id=watch.owner_id, watch_id=watch.watch_id, aggregate_type="notification",
            aggregate_id=notification.notification_id, version=watch.version,
            kind="notification.dispatch",
            payload={"notification_id": notification.notification_id,
                     "revision": notification.revision}))
        return {
            "accepted": True, "decision": decision.state.value,
            "decision_reason": decision.reason, "notification_id": notification.notification_id,
            "notification_created": created,
            "presentation_kind": notification.presentation_kind.value,
            "event_fingerprint": notification.event_fingerprint,
            "title": notification.title, "stale_reason": "",
        }

    def _retire_superseded_notifications(self, watch: Watch, facts: Sequence[Fact],
                                          supporting_fact_ids: set[str]) -> None:
        """成功读取修订后撤下已无现行事实支持的未处理提醒，保留历史原件。"""
        active: dict[str, list[Fact]] = {}
        for fact in facts:
            if fact.verification_status == VerificationStatus.ACCEPTED:
                active.setdefault(_fingerprint_of(fact), []).append(fact)
        store = self.ctx.store
        for notification in store.list_notifications(watch.owner_id, watch.watch_id):
            if notification.attention_state not in ("unread", "snoozed"):
                continue
            event = store.find_event(notification.event_fingerprint, owner_id=watch.owner_id,
                                     watch_id=watch.watch_id)
            outdated = (not any(self._notification_supports_fact(notification, fact, supporting_fact_ids)
                                for fact in active.get(notification.event_fingerprint, [])) or
                        (event is not None and notification.event_revision < event.event_revision))
            if not outdated:
                continue
            self._withdraw_notification(notification)

    def _notification_supports_fact(self, notification: Notification, fact: Fact,
                                   supporting_fact_ids: set[str]) -> bool:
        """Bind the stored conclusion, not just a period-level event or document.

        `after` is the native business summary saved when the notice was built;
        missing legacy summaries cannot prove which same-document Fact it meant.
        """
        return (fact.fact_id in supporting_fact_ids
                and (notification.owner_id, notification.watch_id) == (fact.owner_id, fact.watch_id)
                and notification.event_fingerprint == _fingerprint_of(fact)
                and fact.evidence_id in notification.evidence_ids
                and bool(notification.after)
                and notification.after == self._before_after(fact)[1])

    def _withdraw_notification(self, notification: Notification) -> None:
        if notification.attention_state not in ("unread", "snoozed"):
            return
        notification.attention_state = "withdrawn"
        if notification.delivery_state != "sent":
            notification.delivery_state = "cancelled"
        notification.revision += 1
        self.ctx.store.save_notification(notification)
        self.ctx.store.cancel_outbox(notification.notification_id, kinds=["notification.dispatch"])

    def _build_notification(self, watch: Watch, run: CheckRun, fact: Fact, event,
                            decision, evidence_ids: list[str], supporting_fact_ids: set[str], *,
                            presentation_trigger: str | None = None) -> tuple[Notification | None, bool]:
        store: Store = self.ctx.store
        fp = _fingerprint_of(fact)
        revision = event.event_revision if event else 1
        prior = store.find_notification_by_fingerprint(watch.owner_id, watch.watch_id, fp,
                                                       event.event_id if event else "")
        new_evidence = self._is_new_evidence(watch, fact, current_run_id=run.run_id)
        trigger = presentation_trigger if presentation_trigger is not None else self._presentation_trigger(watch, run)
        kind = self._presentation_kind(trigger, new_evidence)
        if fact.fact_id in (run.runtime.get("reread_new_fact_ids") or []):
            # A newly verified result from a complete reread is feedback about
            # the archived original, not a new issuer disclosure.
            kind = PresentationKind.EXISTING_RESULT
        if kind == PresentationKind.NO_ALERT:
            # 定时动作本身不通知：找到的仍是既有结果时只留结论，不建提醒也不投递
            return None, False
        if prior is not None and not self._notification_supports_fact(prior, fact, supporting_fact_ids):
            self._withdraw_notification(prior)
            prior = None
        snooze_until = ""
        if prior is not None and prior.event_revision >= revision:
            # Sent/read records retain their generation-time rule and text.
            # They still suppress duplicate delivery after a reassessment.
            if prior.delivery_state == "sent" or prior.attention_state == "read":
                return prior, False
            if prior.rule_version == watch.version:
                return prior, False
            # A current-version result must not borrow an obsolete pending
            # record's snapshots or its withdrawn/cancelled delivery state.
            # Only this exact event/revision inherits the user's defer intent.
            if prior.attention_state == "snoozed" and prior.event_revision == revision:
                snooze_until = prior.snooze_until
            self._withdraw_notification(prior)

        before, after = self._before_after(fact)
        title, body = self._compose(watch, fact, decision, before, after, kind)
        n = Notification(
            notification_id=new_id("notif"), owner_id=watch.owner_id, watch_id=watch.watch_id,
            rule_version=watch.version, evidence_ids=[fact.evidence_id],
            event_id=event.event_id if event else "", event_fingerprint=fp,
            trigger_reason=run.trigger_reason.value, event_revision=revision,
            presentation_kind=kind, reason_snapshot=watch.reason_current,
            condition_snapshot=watch.condition.label(),
            before=before, after=after, interpretation=decision.reason,
            title=title, body=body,
            attention_state="snoozed" if snooze_until else "unread",
            snooze_until=snooze_until,
        )
        store.save_notification(n)
        return n, True

    def _is_new_evidence(self, watch: Watch, fact: Fact, *, current_run_id: str = "") -> bool:
        """本轮之外尚无成功提交收据；缓存存在或失败读过都不等于已消费。"""
        return not self.ctx.store.has_committed_evidence_receipt(
            watch.owner_id, watch.watch_id, fact.evidence_id, exclude_run_id=current_run_id)

    def _presentation_trigger(self, watch: Watch, run: CheckRun) -> str:
        """执行触发保持原值；同版本、已证明的初查/重评后代继承呈现语义。"""
        actual = run.trigger_reason.value
        if actual != "scheduled_review" or not run.request_event_id or not run.origin_request_event_id:
            return actual
        try:
            child = self.ctx.store.get_outbox_event(run.request_event_id)
        except NotFound:
            return actual
        causal = self.ctx.store.retry_origin(child)
        if causal is None:
            return actual
        root, _origin = causal
        if (root.owner_id == child.owner_id == run.owner_id == watch.owner_id == self.ctx.owner_id
                and root.watch_id == child.watch_id == run.watch_id == watch.watch_id
                and root.version == child.version == run.rule_version == watch.version
                and root.event_id == run.origin_request_event_id
                and root.status != "cancelled" and child.status != "cancelled"):
            return root.payload["reason"]
        return actual

    def _presentation_kind(self, trigger: str, new_evidence: bool) -> PresentationKind:
        if trigger in ("initial", "rule_reevaluation"):
            return PresentationKind.EXISTING_RESULT
        if trigger == "scheduled_review":
            return PresentationKind.NEW_CHANGE if new_evidence else PresentationKind.NO_ALERT
        if trigger == "source_update":
            return PresentationKind.NEW_CHANGE if new_evidence else PresentationKind.NO_ALERT
        return PresentationKind.NO_ALERT

    def _before_after(self, fact: Fact) -> tuple[str, str]:
        if fact.event_type.value != "project_income":
            return "", format_fact(fact)
        current = f"{_fmt(fact.value)}{fact.unit}" if fact.value is not None else "金额未披露"
        prev = None
        for fid in fact.contradicts_fact_ids:
            try:
                old = self.ctx.store.get_fact(fid)
            except Exception:
                continue
            if old.value is not None:
                prev = f"{_fmt(old.value)}{old.unit}"
        if prev:
            return prev, current
        return "", current

    def _compose(self, watch: Watch, fact: Fact, decision, before: str, after: str,
                 kind: PresentationKind) -> tuple[str, str]:
        project = watch.project_name or watch.project_id
        company = watch.company_name or watch.company_id
        # `after` remains the historical binding token; this is human display only.
        display_after = "金额尚未核定" if fact.event_type.value == "project_income" and fact.value is None else after
        if fact.event_type.value == "project_income":
            period = fact.effective_period
            conclusion = (f"{company}{project}在{period}已实现营业收入{after}"
                          if fact.value is not None else
                          f"{company}{project}在{period}原文明示已实现收入（{display_after}）")
        else:
            conclusion = (f"{company}{project}已于{fact.event_date}正式投产" if fact.event_date
                          else f"截至{fact.effective_at}，{company}{project}已正式投产")
        title = f"{'既有结果' if kind == PresentationKind.EXISTING_RESULT else '新变化'}：{conclusion}"
        lines = [f"结论：{conclusion}"]
        if before:
            lines.append(f"原来 / 现在：{before} → {display_after}")
        else:
            lines.append(f"现在：{display_after}")
        if watch.reason_current:
            lines.append(f"关联关注理由：{watch.reason_current}")
        ev = self.ctx.store.get_evidence(fact.evidence_id)
        lines.append(f"出处：{ev.title}（披露于 {ev.published_at}）")
        lines.append(f"原文：「{fact.source_span[:80]}」")
        lines.append(f"依据：{decision.reason}")
        if kind == PresentationKind.EXISTING_RESULT:
            lines.append(f"说明：这是{fact.effective_period or (fact.event_date or fact.effective_at)}"
                         "的既有披露结果，不是今天新发生的变化。")
        return title, "\n".join(lines)


def _fingerprint_of(fact: Fact) -> str:
    from .rules import build_fingerprint

    return build_fingerprint(fact)


def _fmt(v: float | None) -> str:
    if v is None:
        return ""
    return f"{int(v):,}" if float(v).is_integer() else f"{v:,.2f}"
