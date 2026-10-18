"""业务服务：需求草稿、关注事项、变更与撤销、提醒处理。

所有写操作都在短事务内完成，并校验 owner、预期版本与幂等键。
模型推理与外部取数不持有写事务。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any, Sequence

from .ids import new_id
from .models import (
    BusinessEvent,
    ChangeSet,
    ConditionMode,
    DraftStatus,
    Intent,
    Notification,
    OutboxEvent,
    Task,
    TaskKind,
    TaskStatus,
    UnderstandingResult,
    UnknownCondition,
    Watch,
    WatchCondition,
    WatchDraft,
    WatchStatus,
    now_iso,
)
from .storage import NotFound, Store

TASK_DEPENDENCIES: dict[str, list[str]] = {
    TaskKind.RETRIEVAL.value: ["company_id", "project_id", "question", "condition"],
    TaskKind.VERIFY.value: ["project_id", "condition"],
    TaskKind.NOTIFY.value: ["condition", "reason"],
}


class ClarificationNeeded(Exception):
    def __init__(self, draft: WatchDraft, question: str, missing: list[str]) -> None:
        super().__init__(question)
        self.draft = draft
        self.question = question
        self.missing = missing


# --------------------------------------------------------------------------
# 草稿
# --------------------------------------------------------------------------
class DraftService:
    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def save(self, owner_id: str, original_text: str,
             understanding: UnderstandingResult,
             draft_id: str = "", expected_version: int | None = None,
             clarification_answer: str = "", idempotency_key: str = "",
             accepted_proposal: str = "") -> WatchDraft:
        options = dict(draft_id=draft_id, expected_version=expected_version,
                       clarification_answer=clarification_answer, idempotency_key=idempotency_key,
                       accepted_proposal=accepted_proposal)
        if accepted_proposal:
            # 模型调用已结束；提案版本、资格和落盘在同一短事务核对。
            with self.ctx.store.tx():
                return self._save(owner_id, original_text, understanding, **options)
        return self._save(owner_id, original_text, understanding, **options)

    def _save(self, owner_id: str, original_text: str,
              understanding: UnderstandingResult,
              draft_id: str = "", expected_version: int | None = None,
              clarification_answer: str = "", idempotency_key: str = "",
              accepted_proposal: str = "") -> WatchDraft:
        store: Store = self.ctx.store
        if idempotency_key and not accepted_proposal:
            cached = store.get_idempotent(idempotency_key)
            if cached:
                return store.get_draft(cached["draft_id"])

        if draft_id:
            draft = store.get_draft(draft_id)
            if draft.owner_id != owner_id:
                raise PermissionError("草稿不属于当前用户")
            if expected_version is not None and draft.version != expected_version:
                raise ValueError(f"草稿版本已变化：期望 {expected_version}，当前 {draft.version}")
            if draft.status == DraftStatus.CREATED and not accepted_proposal:
                return draft  # 已完成草稿不能重新变成READY并生成第二个关注。
            if accepted_proposal:
                if (expected_version is None or (clarification_answer and clarification_answer != original_text)
                        or accepted_proposal != accepted_draft_offer(draft, original_text, self.ctx.registry)):
                    raise ValueError("当前草稿没有与本次完整肯定回答相符的具体提案")
            draft.version += 1
        else:
            if accepted_proposal:
                raise ValueError("接受创建提案必须绑定已有草稿和版本")
            draft = WatchDraft(draft_id=new_id("draft"), owner_id=owner_id,
                               original_user_text=original_text)

        from .understand import (UNSUPPORTED_REMINDER_REASON, _pure_unknown_removal,
                                 explicit_condition_modes, validate_user_condition)

        if accepted_proposal:
            understanding = UnderstandingResult()  # 只消费已保存提案，不借候选更改其它字段。
        source_text = original_text + "\n" + clarification_answer
        validation_text = clarification_answer if _pure_unknown_removal(clarification_answer) else source_text
        understanding = validate_user_condition(understanding, validation_text, answer_context=bool(draft_id))
        _, negated_modes = explicit_condition_modes(validation_text, answer_context=bool(draft_id))
        pending_subject = "subject_confirmation" in draft.missing_required_fields
        prior_question = draft.next_question
        subject_issue = _apply_draft_subject(draft, understanding, self.ctx.registry, source_text)
        if pending_subject and not subject_issue:
            confirmed = self.ctx.registry.match_project(source_text, draft.resolved_company_id)
            if not confirmed or confirmed != draft.resolved_project_id:
                subject_issue = prior_question or "请先明确确认草稿的公司和项目，再补充提醒条件"
        removed: list[str] = []
        removed_items = []
        if not subject_issue:
            if accepted_proposal:
                removed = [item.text for item in draft.unknown_conditions]
            elif understanding.drop_unknown_conditions:
                selector = _draft_removal_selector(clarification_answer or original_text, understanding)
                if selector:
                    try:
                        removed = _select_unknown_condition_texts(draft.unknown_conditions, selector,
                            source_turns=_draft_unknown_turns(draft))
                    except ValueError as exc:
                        subject_issue = str(exc)
            if not subject_issue:
                if draft.condition and draft.condition.mode in negated_modes:
                    draft.condition = None
                if understanding.condition and understanding.condition.mode and not any(
                        item.reason == UNSUPPORTED_REMINDER_REASON for item in understanding.unknown_conditions):
                    # 对已说明不支持的负向条件，明确正向修正或绑定澄清短答才替换；其它附加要求保留。
                    if draft_id and (re.search(r"改成|改为|换为|只按|就按", source_text)
                                     or _missing_fields(draft) == ["condition", "unresolved_additional_condition"]):
                        draft.unknown_conditions = [item for item in draft.unknown_conditions
                                                    if item.reason != UNSUPPORTED_REMINDER_REASON]
                removed_items = [u for u in draft.unknown_conditions if u.text in removed]
                draft.unknown_conditions = [u for u in draft.unknown_conditions if u.text not in removed]
                _apply_understanding(draft, understanding, removed_unknown=removed,
                                     source_turns=_draft_unknown_turns(draft, original_text, clarification_answer))
                _clear_removed_threshold(draft, removed_items)
        continuation = clarification_answer or (original_text if draft_id else "")
        if continuation:
            record = {"answer": continuation, "at": now_iso()}
            if accepted_proposal:
                record["accepted_proposal"] = accepted_proposal
            if removed:
                record["removed_unknown"] = json.dumps(removed, ensure_ascii=False)
            draft.clarification_answers.append(record)

        missing = _missing_fields(draft)
        subject_issue = subject_issue or self.ctx.registry.subject_error(
            draft.resolved_company_id, draft.resolved_project_id)
        if subject_issue:
            missing.append("subject_confirmation")
        draft.missing_required_fields = missing
        draft.status = DraftStatus.READY if not missing else DraftStatus.NEEDS_CLARIFICATION
        draft.next_question = subject_issue or ("" if not missing else _clarify_question(draft, missing))
        draft.updated_at = now_iso()
        store.save_draft(draft)
        if idempotency_key:
            store.put_idempotent(idempotency_key, {"draft_id": draft.draft_id, "version": draft.version})
        return draft


def _apply_draft_subject(draft: WatchDraft, u: UnderstandingResult, registry, text: str) -> str:
    """用本轮原话核对主体；条件短答不授予模型改写已明确主体的权限。"""
    company = registry.match_company(text) or ""
    project = (registry.match_project(text, company or draft.resolved_company_id)
               or registry.match_project(text) or "")
    if not company and not project:
        # 无主体的新信息只更新条件等字段，保留原来的规范对象。
        if not draft.resolved_project_id:
            draft.subject_candidates = u.subject_candidates
        return ""
    company = company or (registry.projects[project]["company_id"] if project else "")
    issue = registry.subject_error(company, project)
    if issue:
        return issue
    if u.subject_candidates:
        top = u.subject_candidates[0]
        issue = registry.subject_error(top.company_id, top.project_id)
        if issue:
            return issue
        if ((top.company_id and top.company_id != company)
                or (top.project_id and project and top.project_id != project)):
            return "本轮主体候选与原话不一致，请确认公司和项目"
    if ((company and draft.resolved_company_id and company != draft.resolved_company_id)
            or (project and draft.resolved_project_id and project != draft.resolved_project_id)):
        return "本轮提到了另一公司或项目，未改写原草稿。若要新增关注，请不带旧--draft另起需求；或明确保留原主体。"
    if company:
        draft.resolved_company_id = company
        draft.resolved_company_name = registry.companies[company]["name"]
    if project:
        draft.resolved_project_id = project
        draft.resolved_project_name = registry.projects[project]["name"]
    draft.subject_candidates = u.subject_candidates
    return ""


def _draft_removal_selector(text: str, u: UnderstandingResult) -> str | None:
    from .understand import unknown_removal_command

    parts = []
    for part in re.split(r"[，,；;\n]", text):
        part = part.strip()
        answer = re.sub(r"^(?:(?:先|只|仅|按|以)\s*)+", "", part)
        if u.condition and u.condition.mode and answer == u.condition.source_span:
            continue  # 完整支持条件回答 + 明确删除请求可在一次草稿补充中表达。
        if part:
            parts.append(part)
    return unknown_removal_command("，".join(parts))


def _apply_understanding(draft: WatchDraft, u: UnderstandingResult, *,
                         removed_unknown: Sequence[str] = (), source_turns: Sequence[str] = ()) -> None:
    if u.question:
        draft.question = u.question
        draft.question_source_span = u.question_source_span
    if u.reason:
        draft.reason = u.reason
        draft.reason_source_span = u.reason_source_span
    if u.condition and u.condition.mode:
        draft.condition = WatchCondition(
            mode=u.condition.mode, raw_text=u.condition.raw_text,
            source_span=u.condition.source_span,
        )
    if u.negated_conditions:
        draft.negated_conditions = u.negated_conditions
    if u.unknown_conditions:
        from .understand import merge_unknown_conditions

        draft.unknown_conditions = merge_unknown_conditions(
            draft.unknown_conditions + [item for item in u.unknown_conditions if item.text not in removed_unknown],
            source_turns=source_turns or _draft_unknown_turns(draft))


def _draft_unknown_turns(draft: WatchDraft, *current: str) -> list[str]:
    return [text for text in [draft.original_user_text] + [
        record["answer"] for record in draft.clarification_answers if record.get("answer")] + list(current) if text]


def _current_condition(mode: ConditionMode | str, source: str = "") -> WatchCondition:
    condition = WatchCondition(mode=mode, source_span=source)
    condition.raw_text = condition.label()
    return condition


def _clear_removed_threshold(draft: WatchDraft, removed: Sequence[UnknownCondition]) -> None:
    """只清理已明确撤下的同一金额要求；原话与授权保留在草稿续接历史。"""
    from .understand import _unknown_amount_key

    if not draft.condition or not removed:
        return
    source = draft.condition.source_span or draft.condition.raw_text
    current = _unknown_amount_key(UnknownCondition(text=source, source_span=source))
    if current and any((parsed := _unknown_amount_key(item)) and parsed[0] == current[0] for item in removed):
        # 当前规则是移除附加要求后派生的可读语义，不伪造新的逐字原话。
        draft.condition = _current_condition(draft.condition.mode)


def _missing_fields(draft: WatchDraft) -> list[str]:
    missing = []
    if not draft.resolved_company_id:
        missing.append("company")
    if not draft.resolved_project_id:
        missing.append("project")
    if draft.condition is None:
        missing.append("condition")
    if draft.unknown_conditions:
        missing.append("unresolved_additional_condition")
    return missing


def _clarify_question(draft: WatchDraft, missing: list[str]) -> str:
    if "unresolved_additional_condition" in missing:
        extra = "、".join(u.text for u in draft.unknown_conditions)
        if draft.condition is None:
            reasons = "；".join(dict.fromkeys(u.reason for u in draft.unknown_conditions if u.reason))
            return f"你提出的「{extra}」尚不能执行：{reasons}。请明确是否改为正式投产或已实现项目收入的正向证据提醒；其它要求会保留。"
        return f"你提到的「{extra}」本版还不支持，可以先只按「{draft.condition.label() if draft.condition else '已明确条件'}」建立关注吗？"
    if "project" in missing:
        names = " / ".join(c.project_name for c in draft.subject_candidates) or "该公司的具体项目"
        return f"请确认是哪个项目：{names}？"
    if "company" in missing:
        return "请确认是哪家公司？"
    return "请确认希望在什么变化时提醒你：正式投产，还是有项目收入证据？"


def accepted_draft_offer(draft: WatchDraft, answer: str, registry) -> str:
    """仅接受绑定创建草稿上已保存、仍与现状一致的具体降级提案。"""
    affirmations = {"可以", "可以的", "好", "好的", "好，就按这个来", "好的，就按这个来", "就按这个来"}
    if answer.strip().rstrip("。！!").strip() not in affirmations:
        return ""
    missing = ["unresolved_additional_condition"]
    if (draft.status != DraftStatus.NEEDS_CLARIFICATION or draft.missing_required_fields != missing
            or _missing_fields(draft) != missing or not draft.condition
            or draft.condition.mode not in (ConditionMode.PRODUCTION, ConditionMode.INCOME_EVIDENCE)
            or registry.subject_error(draft.resolved_company_id, draft.resolved_project_id)):
        return ""
    proposal = _clarify_question(draft, missing)
    return proposal if draft.next_question == proposal else ""


# --------------------------------------------------------------------------
# 关注事项
# --------------------------------------------------------------------------
class WatchService:
    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def create_from_draft(self, draft: WatchDraft, idempotency_key: str = "") -> tuple[Watch, list[Task]]:
        store: Store = self.ctx.store
        if idempotency_key:
            cached = store.get_idempotent(idempotency_key)
            if cached:
                w = store.get_watch(cached["watch_id"])
                if w.owner_id != draft.owner_id:
                    raise PermissionError("关注事项不属于当前用户")
                return w, store.list_tasks(cached["watch_id"])
        if draft.status != DraftStatus.READY:
            raise ValueError(f"草稿尚未就绪：{draft.missing_required_fields}")
        issue = self.ctx.registry.subject_error(draft.resolved_company_id, draft.resolved_project_id)
        if issue:
            raise ValueError(issue)

        watch = Watch(
            watch_id=new_id("watch"), owner_id=draft.owner_id,
            company_id=draft.resolved_company_id, company_name=draft.resolved_company_name,
            project_id=draft.resolved_project_id, project_name=draft.resolved_project_name,
            question=draft.question or _derived_question(draft),
            question_source=draft.question_source_span if draft.question else "derived_from_condition",
            reason_original=draft.reason, reason_current=draft.reason,
            reason_source=draft.reason_source_span,
            condition=draft.condition, condition_origin=draft.condition.raw_text if draft.condition else "",
            negated_conditions=draft.negated_conditions,
            unknown_conditions=draft.unknown_conditions,
            version=1, status=WatchStatus.ACTIVE,
            schedule=self.ctx.settings.default_cron,
        )
        tasks = [
            Task(task_id=new_id("task"), owner_id=watch.owner_id, watch_id=watch.watch_id,
                 kind=TaskKind.RETRIEVAL, dependency_fields=TASK_DEPENDENCIES["retrieval"],
                 plan_version=1, next_run_at=now_iso()),
            Task(task_id=new_id("task"), owner_id=watch.owner_id, watch_id=watch.watch_id,
                 kind=TaskKind.VERIFY, dependency_fields=TASK_DEPENDENCIES["verify"],
                 plan_version=1, next_run_at=now_iso()),
            Task(task_id=new_id("task"), owner_id=watch.owner_id, watch_id=watch.watch_id,
                 kind=TaskKind.NOTIFY, dependency_fields=TASK_DEPENDENCIES["notify"],
                 plan_version=1, next_run_at=now_iso()),
        ]
        events = [
            OutboxEvent(event_id=new_id("out"), owner_id=watch.owner_id, watch_id=watch.watch_id,
                        aggregate_type="watch", aggregate_id=watch.watch_id, version=1,
                        kind="watch.created", payload={"watch_id": watch.watch_id}),
            OutboxEvent(event_id=new_id("out"), owner_id=watch.owner_id, watch_id=watch.watch_id,
                        aggregate_type="watch", aggregate_id=watch.watch_id, version=1,
                        kind="check.requested",
                        payload={"watch_id": watch.watch_id, "reason": "initial"}),
        ]
        biz = BusinessEvent(event_id=new_id("biz"), owner_id=watch.owner_id, object_type="watch",
                            object_id=watch.watch_id, object_version=1, kind="create_watch",
                            original_user_text=draft.original_user_text,
                            confirmed_fields={"company": watch.company_id, "project": watch.project_id,
                                              "condition": watch.condition.mode.value,
                                              "reason": watch.reason_current,
                                              "question": watch.question,
                                              "clarification_answers": draft.clarification_answers})

        draft.status = DraftStatus.CREATED
        draft.created_watch_id = watch.watch_id
        draft.updated_at = now_iso()

        with store.tx() as c:  # 一次事务：关注 + 任务 + Outbox + 业务事件 + 草稿
            store.save_watch(watch)
            for t in tasks:
                store.save_task(t)
            for e in events:
                store.enqueue(e)
            store.save_business_event(biz)
            store.save_draft(draft)
        if idempotency_key:
            store.put_idempotent(idempotency_key, {"watch_id": watch.watch_id, "version": watch.version})
        return watch, tasks

    def get(self, watch_id: str) -> Watch:
        w = self.ctx.store.get_watch(watch_id)
        if w.owner_id != self.ctx.owner_id:
            raise PermissionError("关注事项不属于当前用户")
        return w

    def list_active(self) -> list[Watch]:
        return self.ctx.store.list_watches(self.ctx.owner_id, statuses=["active"])

    def context(self, watch_id: str) -> dict[str, Any]:
        store: Store = self.ctx.store
        w = self.get(watch_id)
        facts = store.list_facts(self.ctx.owner_id, watch_id=watch_id)
        return {
            "watch_id": w.watch_id,
            "company": w.company_name or w.company_id,
            "project": w.project_name or w.project_id,
            "question": w.question,
            "reason_current": w.reason_current,
            "reason_original": w.reason_original,
            "condition": w.condition.label(),
            "condition_mode": w.condition.mode.value,
            "version": w.version,
            "status": w.status.value,
            "schedule": w.schedule,
            "negated": [n.text for n in w.negated_conditions],
            "unknown": [u.text for u in w.unknown_conditions],
            "tasks": [{"task_id": t.task_id, "kind": t.kind.value, "status": t.status.value,
                       "next_run_at": t.next_run_at, "evaluated_version": t.evaluated_version,
                       "last_success_at": t.last_success_at, "last_error": t.last_error}
                      for t in store.list_tasks(watch_id)],
            "facts": [{"fact_id": f.fact_id, "status": f.verification_status.value,
                       "summary": _fact_summary(f), "source_span": f.source_span[:60]}
                      for f in facts],
            "evidence_count": len(store.list_evidence(self.ctx.owner_id, watch_id=watch_id)),
        }

    def stop(self, watch_id: str, expected_version: int | None = None) -> Watch:
        store: Store = self.ctx.store
        with store.tx():
            w = self.get(watch_id)
            if expected_version is not None and w.version != expected_version:
                raise ValueError(f"关注版本已变化：期望 {expected_version}，当前 {w.version}")
            if w.status == WatchStatus.STOPPED:
                return w
            w.status = WatchStatus.STOPPED
            w.version += 1
            w.updated_at = now_iso()
            store.save_watch(w)
            for t in store.list_tasks(watch_id):
                t.status = TaskStatus.STOPPED
                t.updated_at = now_iso()
                store.save_task(t)
            # 按事项取消：提醒投递事件的 aggregate_id 是 notification_id，
            # 只按 aggregate_id 取消会漏掉已在队列里的投递
            store.cancel_outbox_by_watch(watch_id, kinds=["check.requested", "notification.dispatch"])
            store.cancel_outbox(watch_id, kinds=["check.requested"])
            store.save_business_event(BusinessEvent(
                event_id=new_id("biz"), owner_id=w.owner_id, object_type="watch",
                object_id=watch_id, object_version=w.version, kind="stop_watch"))
        return w

    def resume(self, watch_id: str) -> Watch:
        store: Store = self.ctx.store
        with store.tx():
            w = self.get(watch_id)
            if w.status == WatchStatus.ACTIVE:
                return w
            w.status = WatchStatus.ACTIVE
            w.version += 1
            w.updated_at = now_iso()
            store.save_watch(w)
            for t in store.list_tasks(watch_id):
                t.status = TaskStatus.PENDING
                t.evaluated_version = 0
                t.next_run_at = now_iso()
                t.updated_at = now_iso()
                store.save_task(t)
            store.enqueue(OutboxEvent(
                event_id=new_id("out"), owner_id=w.owner_id, watch_id=watch_id,
                aggregate_type="watch", aggregate_id=watch_id, version=w.version,
                kind="check.requested",
                payload={"watch_id": watch_id, "reason": "rule_reevaluation"}))
        return w

    def select_unknown_removals(self, watch_ids: Sequence[str], selector: str) -> list[str]:
        """只选择用户指明的已保存要求；不清空其他类别，歧义不写入。"""
        return list(dict.fromkeys(text for wid in watch_ids for text in _select_unknown_texts(
            [u.text for u in self.get(wid).unknown_conditions], selector)))


def _select_unknown_condition_texts(items: Sequence[UnknownCondition], selector: str, *, source_turns: Sequence[str]) -> list[str]:
    from .understand import _unknown_group_representative, unknown_condition_groups

    groups = unknown_condition_groups(list(items), source_turns=source_turns)
    labels = [_unknown_group_representative(group).text for group in groups]
    # 任一已保存原话都可选择同组；只展开有出处证明的别名，不以子串扩大删除权。
    named = [label for group, label in zip(groups, labels) if any(item.text == selector for item in group)]
    selected = _select_unknown_texts(labels, named[0] if len(named) == 1 else selector)
    return list(dict.fromkeys(item.text for group, label in zip(groups, labels)
                             if label in selected for item in group))


def _select_unknown_texts(items: list[str], selector: str) -> list[str]:
    """草稿与已创建关注共用精确/分类删除，不让模型drop布尔值清空列表。"""
    selector = re.sub(r"^(?:刚保存的|刚记下的|刚添加的|已保存的|这条|那条)", "", selector).strip()
    if selector in ("全部附加条件", "所有附加条件", "全部未知条件", "所有未知条件",
                    "全部不支持的条件", "所有不支持的条件"):
        return list(dict.fromkeys(items))
    category = re.fullmatch(r"(?P<all>全部|所有)?(?P<kind>延期|延迟|股价|价格)(?:条件|要求)", selector)
    if category:
        terms = r"延期|延迟|推迟" if category.group("kind") in ("延期", "延迟") else r"股价|价格|涨|跌"
        matches = [text for text in items if re.search(terms, text)]
    elif selector in ("附加条件", "未知条件", "那个条件", "这个条件", "刚才的条件"):
        matches = items
    else:
        clean = lambda text: re.sub(r"(?:时|才|再)?提醒(?:我)?$", "", text).strip()
        matches = [text for text in items if clean(text) == clean(selector)]
    if len(matches) > 1 and not (category and category.group("all")):
        raise ValueError("有多个待支持要求，请指明要删除哪一项：" + "、".join(matches))
    return list(dict.fromkeys(matches))


def _derived_question(draft: WatchDraft) -> str:
    return _condition_question(draft.resolved_project_name, draft.condition.mode if draft.condition else None)


def _condition_question(project_name: str, mode: ConditionMode | str | None) -> str:
    if mode == ConditionMode.PRODUCTION:
        return f"{project_name}是否已正式投产"
    return f"{project_name}是否已产生可核实的收入证据"


def _fact_summary(f) -> str:
    from .rules import format_fact

    return format_fact(f)


# --------------------------------------------------------------------------
# 变更与撤销
# --------------------------------------------------------------------------
class ChangeService:
    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def propose(self, watch_id: str, patch: dict[str, Any], field_sources: dict[str, str],
                expected_version: int | None = None, target_watch_ids: Sequence[str] | None = None,
                idempotency_key: str = "", unknown_conditions: Sequence[str] | None = None,
                force_confirmation: bool = False,
                drop_unknown_texts: Sequence[str] | None = None) -> ChangeSet:
        """生成待应用变更：列出影响范围与逐字段前后值。

        多目标时逐目标记录预期版本；整批变更必须整体确认后才允许应用。
        带有未支持的附加条件时同样必须确认：原规则继续有效，
        用户明确同意"只按可支持部分生效"之后才允许应用。
        """
        store: Store = self.ctx.store
        if idempotency_key:
            cached = store.get_idempotent(idempotency_key)
            if cached:
                ch = store.get_change(cached["change_id"])
                if ch.owner_id != self.ctx.owner_id:
                    raise PermissionError("变更不属于当前用户")
                return ch

        targets: list[str] = list(dict.fromkeys([t for t in (target_watch_ids or []) if t]))
        if not targets:
            targets = [watch_id]
        before_by_watch: dict[str, dict[str, Any]] = {}
        field_states_by_watch: dict[str, dict[str, Any]] = {}
        expected_by_watch: dict[str, int] = {}
        affected: list[str] = []
        for wid in targets:
            w = store.get_watch(wid)
            if w.owner_id != self.ctx.owner_id:
                raise PermissionError("关注事项不属于当前用户")
            if expected_version is not None and len(targets) == 1 and w.version != expected_version:
                raise ValueError(f"关注版本已变化：期望 {expected_version}，当前 {w.version}")
            before_by_watch[wid] = {k: _field_value(w, k) for k in patch}
            states = _change_field_states(w, patch, field_sources)
            field_states_by_watch[wid] = states
            expected_by_watch[wid] = w.version
            changed_fields = set(_changed_fields(w, patch, states["after"]))
            affected.extend(t.task_id for t in store.list_tasks(wid)
                            if _task_affected(t, changed_fields))

        multi = len(targets) > 1
        unknown = [str(x) for x in (unknown_conditions or []) if str(x).strip()]
        scope = ("同事项纠正" if not multi
                 else "批量：" + ", ".join(f"{wid}@v{expected_by_watch[wid]}" for wid in targets))
        ch = ChangeSet(
            change_id=new_id("chg"), owner_id=self.ctx.owner_id, watch_id=targets[0],
            expected_version=expected_by_watch[targets[0]], scope=scope,
            target_watch_ids=targets, expected_versions_by_watch=expected_by_watch,
            before_by_watch=before_by_watch,
            field_states_by_watch=field_states_by_watch,
            before=before_by_watch[targets[0]], after=dict(patch),
            affected_task_ids=affected,
            confirmation_required=multi or bool(unknown) or force_confirmation,
            field_sources=field_sources, idempotency_key=idempotency_key,
            inverse_patch={k: before_by_watch[targets[0]].get(k) for k in patch},
            unknown_conditions=unknown,
            drop_unknown_texts=list(dict.fromkeys(drop_unknown_texts or [])),
        )
        ch.preview_hash = _preview_hash(before_by_watch,
                                       {"fields": dict(patch), "drop_unknown": ch.drop_unknown_texts,
                                        "field_states": field_states_by_watch}, scope)
        if unknown:
            ch.simplification_note = (
                "本次修改包含本版不支持的附加条件（"
                + "、".join(unknown) +
                "）；确认后只按上面可支持的字段生效，附加条件原样留存，不影响本次判定")
        if ch.confirmation_required:
            ch.confirmation_token = new_id("tok")
            ch.confirmation_expires_at = _expires_at(30)
        store.save_change(ch)
        if idempotency_key:
            store.put_idempotent(idempotency_key, {"change_id": ch.change_id})
        return ch

    def apply(self, change_id: str, expected_version: int | None = None,
              confirmation_token: str = "", idempotency_key: str = "") -> tuple[ChangeSet, Watch]:
        """应用变更：版本校验、写入、任务同步、撤下旧提醒与事件登记在同一事务里。

        拆成"先读校验、后开事务写"会让两个并发变更都基于同一个版本成功，
        其中一个被静默覆盖。这里所有校验都在事务内重新读取后完成。
        """
        store: Store = self.ctx.store
        if idempotency_key:
            cached = store.get_idempotent(idempotency_key)
            if cached:
                ch = store.get_change(cached["change_id"])
                if ch.owner_id != self.ctx.owner_id:
                    raise PermissionError("变更不属于当前用户")
                w = store.get_watch(ch.watch_id)
                if w.owner_id != self.ctx.owner_id:
                    raise PermissionError("关注事项不属于当前用户")
                return ch, w
        ch = store.get_change(change_id)
        if ch.owner_id != self.ctx.owner_id:
            raise PermissionError("变更不属于当前用户")

        with store.tx():
            ch = store.get_change(change_id)
            if ch.status == "applied":
                return ch, store.get_watch(ch.watch_id)
            if ch.status == "rejected":
                # 预览已取消：令牌同时失效，不能凭旧令牌应用
                raise ValueError("该预览已取消，确认令牌已失效；请重新提出修改")
            if ch.status == "undone":
                raise ValueError("该修改已撤销，不能重复应用；请重新提出修改")
            w = store.get_watch(ch.watch_id)
            if w.owner_id != self.ctx.owner_id:
                raise PermissionError("关注事项不属于当前用户")
            targets = ch.target_watch_ids or [ch.watch_id]
            for wid in targets:
                tw = store.get_watch(wid)
                if tw.owner_id != self.ctx.owner_id:
                    raise PermissionError("关注事项不属于当前用户")
                exp = ch.expected_versions_by_watch.get(wid, ch.expected_version)
                if tw.version != exp:
                    raise ValueError(
                        f"目标已变化：{wid} 变更基于版本 {exp}，当前 {tw.version}，"
                        f"{'整批未生效' if len(targets) > 1 else '请重新预览'}")
                states = ch.field_states_by_watch.get(wid, {})
                if not _state_matches(tw, states.get("before", {})):
                    raise ValueError(f"目标 {wid} 的字段或来源已变化，请重新预览")
            if ch.confirmation_required:
                if not confirmation_token or confirmation_token != ch.confirmation_token:
                    raise ValueError("批量变更需要确认令牌")
                if ch.confirmation_expires_at and ch.confirmation_expires_at < now_iso():
                    raise ValueError("确认令牌已过期，请重新预览")

            updated_tasks: list[str] = []
            ch.changed_watch_ids = []
            for wid in targets:
                tw = store.get_watch(wid)
                state = ch.field_states_by_watch.get(wid, {}).get("after", {})
                if "reason" in ch.after and "reason" not in state:
                    # 旧预览只有本次field_sources可用；缺失表示未知，不沿用另一理由的出处。
                    state = {**state, "reason": str(ch.after["reason"]),
                             "reason_source": ch.field_sources.get("reason", "")}
                changed = _changed_fields(tw, ch.after, state)
                removed = [item for item in tw.unknown_conditions if item.text in ch.drop_unknown_texts]
                if removed:
                    ch.removed_unknown_by_watch[wid] = removed
                    tw.unknown_conditions = [item for item in tw.unknown_conditions
                                             if item.text not in ch.drop_unknown_texts]
                _apply_change_fields(tw, changed, state)
                if changed:
                    tw.version += 1
                    ch.changed_watch_ids.append(wid)
                tw.updated_at = now_iso()
                if changed or removed:
                    store.save_watch(tw)
                for t in store.list_tasks(tw.watch_id):
                    if _task_affected(t, set(changed)):
                        t.evaluated_version = 0      # 新条件下重新评估已有证据
                        t.plan_version += 1
                        t.status = TaskStatus.PENDING if tw.status == WatchStatus.ACTIVE else TaskStatus.STOPPED
                        t.next_run_at = now_iso() if tw.status == WatchStatus.ACTIVE else ""
                        t.lease_generation = 0
                        t.updated_at = now_iso()
                        store.save_task(t)
                        updated_tasks.append(t.task_id)
                # 取消尚未开始投递的旧提醒，已开始投递的按实际记账
                if changed:
                    _withdraw_pending(store, tw)
                    if tw.status == WatchStatus.ACTIVE:
                        store.enqueue(OutboxEvent(
                            event_id=new_id("out"), owner_id=tw.owner_id, watch_id=tw.watch_id,
                            aggregate_type="watch", aggregate_id=tw.watch_id, version=tw.version,
                            kind="check.requested",
                            payload={"watch_id": tw.watch_id, "reason": "rule_reevaluation",
                                     "change_id": ch.change_id}))
                    else:
                        store.cancel_outbox_by_watch(wid, kinds=["check.requested", "notification.dispatch"])
                if changed or removed:
                    store.save_business_event(BusinessEvent(
                        event_id=new_id("biz"), owner_id=tw.owner_id, object_type="watch",
                        object_id=tw.watch_id, object_version=tw.version,
                        kind="correct_watch" if changed else "remove_pending_requirement",
                        confirmed_fields={"before": ch.before_by_watch.get(wid, ch.before),
                                          "after": changed, "removed_unknown": [u.text for u in removed]}))
                if wid == ch.watch_id:
                    w = tw

            ch.status = "applied"
            ch.applied_at = now_iso()
            ch.affected_task_ids = updated_tasks
            store.save_change(ch)
        if idempotency_key:
            store.put_idempotent(idempotency_key, {"change_id": ch.change_id, "version": w.version})
        return ch, w

    def reject(self, change_id: str, idempotency_key: str = "") -> tuple[ChangeSet, list[str]]:
        """取消待确认预览：只把预览标为 rejected，零副作用。

        不修改事项、任务、提醒，不触发重评，不改写任何现行状态；
        确认令牌随预览一起失效（apply 对 rejected 状态直接拒绝）。
        已应用的修改不能"取消预览"——那要走撤销。
        """
        store: Store = self.ctx.store
        ch = store.get_change(change_id)
        if ch.owner_id != self.ctx.owner_id:
            raise PermissionError("变更不属于当前用户")
        notes: list[str] = []
        with store.tx():
            ch = store.get_change(change_id)
            if ch.status == "rejected":
                return ch, notes
            if ch.status == "applied":
                raise ValueError("这次修改已经生效，不能取消预览；如需回退请撤销这次修改")
            if ch.status == "undone":
                raise ValueError("这次修改已撤销，无需再取消")
            ch.status = "rejected"
            ch.applied_at = ""
            store.save_change(ch)
            notes.append("预览已取消，未做任何修改")
        if idempotency_key:
            store.put_idempotent(idempotency_key, {"change_id": ch.change_id, "rejected": True})
        return ch, notes

    def undo(self, change_id: str, expected_current_versions: dict[str, int] | None = None,
             idempotency_key: str = "") -> tuple[ChangeSet, Watch, list[str]]:
        """撤销：归属与逐字段校验都必须在事务内完成，冲突不覆盖。

        多目标变更按 before_by_watch 逐目标恢复：任一目标的当前值已经
        不是这次改成的值（被后续修改覆盖），整批保持原样并给出冲突说明，
        不做"只恢复第一个"的部分撤销。撤销同时把尚未投递的旧规则提醒
        撤下，并按 undo 原因触发一次重评。
        """
        store: Store = self.ctx.store
        if idempotency_key:
            cached = store.get_idempotent(idempotency_key)
            if cached:
                ch = store.get_change(cached["change_id"])
                if ch.owner_id != self.ctx.owner_id:
                    raise PermissionError("变更不属于当前用户")
                w = store.get_watch(ch.watch_id)
                if w.owner_id != self.ctx.owner_id:
                    raise PermissionError("关注事项不属于当前用户")
                return ch, w, cached.get("conflicts", [])
        ch = store.get_change(change_id)
        if ch.owner_id != self.ctx.owner_id:
            raise PermissionError("变更不属于当前用户")
        if ch.status != "applied":
            raise ValueError("这次修改尚未生效，无需撤销；如需作废预览请取消")

        targets = list(ch.target_watch_ids or [ch.watch_id])
        with store.tx():
            ch = store.get_change(change_id)
            targets = list(ch.target_watch_ids or [ch.watch_id])
            watches: dict[str, Watch] = {}
            conflicts: list[str] = []
            for wid in targets:
                w = store.get_watch(wid)
                if w.owner_id != self.ctx.owner_id:
                    raise PermissionError("关注事项不属于当前用户")
                watches[wid] = w
                if expected_current_versions and \
                        expected_current_versions.get(wid, w.version) != w.version:
                    conflicts.append(f"{wid} 版本已变化，请重新确认后撤销")
                    continue
                if not _changed_rule_target(ch, wid):
                    continue  # 本次未写入的规则不参与回退；该目标移除的附加要求仍在下方恢复。
                before = ch.before_by_watch.get(wid, ch.before)
                for field, after_value in ch.after.items():
                    current = _field_value(w, field)
                    if str(current) != str(after_value):
                        conflicts.append(
                            f"{wid} 的 {field} 当前为「{current}」，"
                            f"与此前改为的「{after_value}」不同，未覆盖")
                state = ch.field_states_by_watch.get(wid, {}).get("after", {})
                if not _state_matches(w, state):
                    conflicts.append(f"{wid} 的字段或对应来源已变化，未覆盖")
            if conflicts:
                # 任一目标冲突：整批保持原样，不做部分恢复
                return ch, watches[ch.watch_id], conflicts

            for wid in targets:
                w = watches[wid]
                owns_rule = _changed_rule_target(ch, wid)
                before = ch.before_by_watch.get(wid, ch.before) if owns_rule else {}
                state = ch.field_states_by_watch.get(wid, {}).get("before", {}) if owns_rule else {}
                changed = _changed_fields(w, before, state)
                existing_unknown = {item.text for item in w.unknown_conditions}
                restored_unknown = [item for item in ch.removed_unknown_by_watch.get(wid, [])
                                    if item.text not in existing_unknown]
                w.unknown_conditions.extend(restored_unknown)
                _apply_change_fields(w, changed, state)
                if changed:
                    w.version += 1
                w.updated_at = now_iso()
                if changed or restored_unknown:
                    store.save_watch(w)
                for t in store.list_tasks(wid):
                    if _task_affected(t, set(changed)):
                        t.evaluated_version = 0
                        t.plan_version += 1
                        t.status = TaskStatus.PENDING if w.status == WatchStatus.ACTIVE else TaskStatus.STOPPED
                        t.next_run_at = now_iso() if w.status == WatchStatus.ACTIVE else ""
                        t.updated_at = now_iso()
                        store.save_task(t)
                # 撤销同步处理尚未投递的旧规则提醒
                if changed:
                    _withdraw_pending(store, w)
                    if w.status == WatchStatus.ACTIVE:
                        store.enqueue(OutboxEvent(
                            event_id=new_id("out"), owner_id=w.owner_id, watch_id=wid,
                            aggregate_type="watch", aggregate_id=wid, version=w.version,
                            kind="check.requested",
                            payload={"watch_id": wid, "reason": "rule_reevaluation",
                                     "change_id": ch.change_id, "undo": True}))
                if changed or restored_unknown:
                    store.save_business_event(BusinessEvent(
                        event_id=new_id("biz"), owner_id=w.owner_id, object_type="watch",
                        object_id=wid, object_version=w.version, kind="undo_change",
                        confirmed_fields={"restored": changed,
                                          "restored_unknown": [u.text for u in restored_unknown]}))

            ch.status = "undone"
            store.save_change(ch)
        if idempotency_key:
            store.put_idempotent(idempotency_key,
                                 {"change_id": ch.change_id, "conflicts": conflicts})
        return ch, watches[ch.watch_id], conflicts


def _expires_at(minutes: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.fromisoformat(now_iso()) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _preview_hash(before: dict, after: dict, scope: str) -> str:
    raw = json.dumps({"before": before, "after": after, "scope": scope}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _change_field_states(w: Watch, patch: dict[str, Any], sources: dict[str, str]) -> dict[str, dict]:
    """只保存本次涉及字段及其来源；独立字段不随另一字段回退。"""
    before, after = {}, {}
    if "condition" in patch:
        before["condition"] = w.condition.model_dump(mode="json")
        mode = ConditionMode(patch["condition"])
        after["condition"] = (before["condition"] if mode == w.condition.mode else
                              _current_condition(mode, sources.get("condition", "")).model_dump(mode="json"))
        if mode != w.condition.mode and w.question_source == "derived_from_condition" and "question" not in patch:
            before.update(question=w.question, question_source=w.question_source)
            after.update(question=_condition_question(w.project_name, mode), question_source="derived_from_condition")
    if "question" in patch:
        before.update(question=w.question, question_source=w.question_source)
        after.update(question=str(patch["question"]), question_source=sources.get("question", ""))
    if "reason" in patch:
        before.update(reason=w.reason_current, reason_source=w.reason_source)
        after.update(reason=str(patch["reason"]), reason_source=sources.get("reason", ""))
    return {"before": before, "after": after}


def _state_matches(w: Watch, state: dict[str, Any]) -> bool:
    current = {"condition": w.condition.model_dump(mode="json"),
               "question": w.question, "question_source": w.question_source,
               "reason": w.reason_current, "reason_source": w.reason_source}
    return all(current.get(key) == value for key, value in state.items())


def _changed_fields(w: Watch, values: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    changed = {field: value for field, value in values.items() if str(_field_value(w, field)) != str(value)}
    if "reason" in values and "reason" in state and (
            w.reason_current, w.reason_source) != (state["reason"], state["reason_source"]):
        changed["reason"] = state["reason"]
    if ("question" in values or "condition" in changed) and "question" in state:
        if (w.question, w.question_source) != (state["question"], state["question_source"]):
            changed["question"] = state["question"]
    elif "condition" in changed and "question" not in values and w.question_source == "derived_from_condition":
        # 旧ChangeSet没有来源快照：同步可确定的派生语义，不编造缺失的历史原文。
        question = _condition_question(w.project_name, values["condition"])
        if question != w.question:
            changed["question"] = question
    return changed


def _changed_rule_target(change: ChangeSet, watch_id: str) -> bool:
    # 旧记录按原字段值回退；新记录只回退实际写入的目标，移除要求的恢复另行处理。
    return not change.field_states_by_watch or watch_id in change.changed_watch_ids


def _apply_change_fields(w: Watch, changed: dict[str, Any], state: dict[str, Any]) -> None:
    """写入字段值及其来源快照；事务和版本仍由调用方处理。"""
    for field, value in changed.items():
        _apply_field(w, field, value)
    if "condition" in changed and "condition" in state:
        w.condition = WatchCondition(**state["condition"])
    if "question" in changed and "question" in state:
        w.question, w.question_source = state["question"], state["question_source"]
    if "reason" in changed:
        # 旧撤销没有before来源证明：恢复值但明确未知，不能借用当前或最初出处。
        w.reason_source = state.get("reason_source", "")


def _field_value(w: Watch, field: str) -> Any:
    if field == "condition":
        return w.condition.mode.value
    if field == "question":
        return w.question
    if field == "reason":
        return w.reason_current
    if field == "schedule":
        return w.schedule
    if field == "status":
        return w.status.value
    raise ValueError(f"不支持修改的字段：{field}")


def _apply_field(w: Watch, field: str, value: Any) -> None:
    if field == "condition":
        mode = ConditionMode(value) if not isinstance(value, ConditionMode) else value
        w.condition = _current_condition(mode)
    elif field == "question":
        w.question = str(value)
    elif field == "reason":
        # 只更新当前理由，原始理由保留
        w.reason_current = str(value)
        w.reason_original = w.reason_original or str(value)
    elif field == "schedule":
        w.schedule = str(value)
    elif field == "status":
        w.status = WatchStatus(value)
    else:
        raise ValueError(f"不支持修改的字段：{field}")


def _task_affected(t: Task, fields: set[str]) -> bool:
    return bool(set(t.dependency_fields) & fields)


def _withdraw_pending(store: Store, w: Watch) -> None:
    """纠正后取消尚未开始投递的旧提醒；已开始投递的保留记录。"""
    for n in store.list_notifications(w.owner_id, watch_id=w.watch_id):
        if n.delivery_state == "pending" and n.attention_state == "unread":
            n.attention_state = "withdrawn"
            n.delivery_state = "cancelled"
            store.save_notification(n)


# --------------------------------------------------------------------------
# 提醒处理
# --------------------------------------------------------------------------
class NotificationService:
    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def list_inbox(self, watch_id: str = "") -> list[Notification]:
        return self.ctx.store.list_notifications(self.ctx.owner_id, watch_id=watch_id or None)

    def handle(self, notification_id: str, action: str, expected_revision: int | None = None,
               snooze_minutes: int = 30) -> Notification:
        store: Store = self.ctx.store
        n = store.get_notification(notification_id)
        if n.owner_id != self.ctx.owner_id:
            raise PermissionError("提醒不属于当前用户")
        if expected_revision is not None and n.revision != expected_revision:
            raise ValueError(f"提醒已被更新：期望修订 {expected_revision}，当前 {n.revision}")
        with store.tx():
            # 事务内重读：确认提醒与事项当前状态后再写
            n = store.get_notification(notification_id)
            if expected_revision is not None and n.revision != expected_revision:
                raise ValueError(f"提醒已被更新：期望修订 {expected_revision}，当前 {n.revision}")
            if action == "read":
                n.attention_state = "read"
            elif action == "snooze":
                n.attention_state = "snoozed"
                n.snooze_until = (datetime.fromisoformat(now_iso())
                                  + timedelta(minutes=max(1, snooze_minutes))).isoformat(timespec="seconds")
            elif action == "stop":
                w = store.get_watch(n.watch_id)
                if w.owner_id != self.ctx.owner_id:
                    raise PermissionError("提醒对应的事项不属于当前用户")
                w.status = WatchStatus.STOPPED
                w.version += 1
                w.updated_at = now_iso()
                n.attention_state = "read"
                store.save_watch(w)
                for t in store.list_tasks(w.watch_id):
                    t.status = TaskStatus.STOPPED
                    t.updated_at = now_iso()
                    store.save_task(t)
                # 停止与关注服务同一条路径：尚未开始投递的事件一律取消
                store.cancel_outbox_by_watch(w.watch_id,
                                             kinds=["check.requested", "notification.dispatch"])
                store.cancel_outbox(w.watch_id, kinds=["check.requested"])
                store.save_business_event(BusinessEvent(
                    event_id=new_id("biz"), owner_id=w.owner_id, object_type="watch",
                    object_id=w.watch_id, object_version=w.version, kind="stop_watch"))
            else:
                raise ValueError(f"不支持的动作：{action}")
            n.revision += 1
            store.save_notification(n)
        return n
