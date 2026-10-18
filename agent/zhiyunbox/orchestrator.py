"""Agent 编排：固定业务路径 + 有界 ReAct 取证。

确定操作（新建、纠正、停止、确认、提交）走固定路径，
模型提出候选，业务服务决定是否可执行与需要哪些确认；
只有检索、阅读与补查使用有界循环。
"""
from __future__ import annotations

import re
import hashlib
import json
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any

from . import understand as U
from .checks import CheckService
from .ids import new_id
from .memory import MemoryAdapter
from .models import (
    DraftStatus,
    Intent,
    TaskKind,
    TaskStatus,
    UnknownCondition,
    UnderstandingResult,
    now_iso,
)
from .runtime import WatchExecutor
from .services import (ChangeService, DraftService, NotificationService, WatchService,
                       _changed_rule_target, accepted_draft_offer)
from .storage import NotFound

_ID_PATTERN = {
    "change": re.compile(r"chg_[0-9a-f]+"),
    "token": re.compile(r"tok_[0-9a-f]+"),
    "notification": re.compile(r"notif_[0-9a-f]+"),
    "watch": re.compile(r"watch_[0-9a-f]+"),
}

# 预览回复的语义必须分开：确认 / 取消 / 询问 / 只是引用。
# 令牌只绑定具体预览，不代表用户当次同意。授权执行只认"整条消息就是一条
# 命令"：解析必须从头到尾消费完整消息——有限礼貌前缀 + 一个已定义动作 +
# 可选绑定字段，中间只允许分隔符；任何未识别的说明、否定、引用或多余文本
# 都会让整条消息失去执行权（只读展示）。这样"不要执行下面的命令，确认…"
# "这里只是在引用，确认…"不需要靠黑名单：它们不是完整命令，拿不到写入权。
_CONFIRM_COMMANDS = frozenset({
    "确认", "确认生效", "确认修改", "确认应用", "确认执行",
    "应用", "同意", "就这么改", "就这么办", "按这个改", "照这样改",
})
_CANCEL_COMMANDS = frozenset({
    "取消", "取消预览", "取消修改", "取消这个修改", "作废", "撤回预览", "算了", "先不",
})
# 命令前的礼貌/请求前缀：有限集合，只允许出现在动作之前。
_LEADING_FILLERS = ("好的", "好", "行", "嗯", "那就", "那", "请", "麻烦", "帮我", "ok", "OK")
# 否定前缀：让紧随的动作失去授权（"不要确认"是被识别的否定动作，不是确认命令）。
_NEGATIONS = ("不要", "不用", "无需", "不能", "别", "不")
# 疑问与引用：询问怎么确认、确认的影响、引用确认文字，都是只读请求。
_QUESTION_PATTERNS = re.compile(
    r"(？|\?|吗|怎么|如何|什么|哪些|哪几|能否|可不可以|能不能|行不行|请问|意思|影响|请教)")
# 分句、换行、各种标点只是记号之间的分隔符，不改变"必须完整消费"的规则。
_SEPARATOR = re.compile(r"[\s\u3000，,；;。.、！!~～：:]+")
# 绑定字段：只认 chg/change 与 tok/token，值必须是本系统的标识格式。
_FIELD = re.compile(r"(?P<name>chg|change|tok|token)\s*=\s*(?P<value>[A-Za-z0-9_\-]+)",
                    re.IGNORECASE)
_PHRASES = sorted(
    [(p, "confirm") for p in _CONFIRM_COMMANDS] + [(p, "cancel") for p in _CANCEL_COMMANDS],
    key=lambda kv: -len(kv[0]))
_PREFIXES = sorted(_LEADING_FILLERS, key=len, reverse=True)
_NEGATIONS_SORTED = sorted(_NEGATIONS, key=len, reverse=True)


def _parse_command(user_text: str) -> tuple[list[tuple[str, bool]], dict[str, str]] | None:
    """把整条消息解析成（动作序列, 绑定字段）；有任何未消费文本就返回 None。

    "动作序列"里每项是 (confirm|cancel, 是否被否定)。解析是逐字符消费的：
    只有分隔符、有限礼貌前缀、已定义动作、已定义字段可以被吃掉，
    其余任何字符都让本次授权作废——不做"取最后一句"或"找子串"的宽松匹配。
    """
    text = user_text or ""
    i, n = 0, len(text)
    actions: list[tuple[str, bool]] = []
    fields: dict[str, str] = {}
    seen_action = False
    while i < n:
        m = _SEPARATOR.match(text, i)
        if m:
            i = m.end()
            continue
        m = _FIELD.match(text, i)
        if m:
            if not seen_action:
                return None            # 字段只能跟在动作后面，顺序不对即未识别
            name = "change" if m.group("name").lower() in ("chg", "change") else "token"
            value = m.group("value").strip()
            if name in fields:
                return None            # 重复或矛盾绑定：无法确定用哪个
            if not _ID_PATTERN[name].fullmatch(value):
                return None
            fields[name] = value
            i = m.end()
            continue
        kind, negated = "", False
        for neg in _NEGATIONS_SORTED:
            if not text.startswith(neg, i):
                continue
            j = i + len(neg)
            sep = _SEPARATOR.match(text, j)
            if sep:
                j = sep.end()
            for phrase, pkind in _PHRASES:
                if text.startswith(phrase, j):
                    kind, negated, i = pkind, True, j + len(phrase)
                    break
            if kind:
                break
        if not kind:
            for phrase, pkind in _PHRASES:
                if text.startswith(phrase, i):
                    kind, i = pkind, i + len(phrase)
                    break
        if kind:
            actions.append((kind, negated))
            seen_action = True
            continue
        if seen_action:
            return None                # 动作之后只允许字段与分隔符
        for filler in _PREFIXES:
            if text.startswith(filler, i):
                i += len(filler)
                break
        else:
            return None                # 未识别文本：整条消息不是命令
    if not actions:
        return None
    return actions, fields


def _intent_of(parsed: tuple[list[tuple[str, bool]], dict[str, str]]) -> str:
    """动作序列的净语义：只有单一、未被否定、无矛盾的动作为可执行命令。"""
    actions, _fields = parsed
    pos_confirm = sum(1 for k, neg in actions if k == "confirm" and not neg)
    neg_confirm = sum(1 for k, neg in actions if k == "confirm" and neg)
    pos_cancel = sum(1 for k, neg in actions if k == "cancel" and not neg)
    neg_cancel = sum(1 for k, neg in actions if k == "cancel" and neg)
    if pos_confirm and (neg_confirm or pos_cancel):
        return "reference"             # 又要确认又被否定/又要取消：无法确定
    if pos_cancel and neg_cancel:
        return "reference"
    if pos_confirm:
        return "confirm"
    if pos_cancel:
        return "cancel"
    return "reference"                 # 只有否定动作：不授权


def _preview_reply_intent(user_text: str) -> str:
    """带变更号的消息属于哪一类：cancel / confirm / question / reference。

    授权执行采用"完整消息命令"语义，而不是自由文本关键词搜索：
    1. chg/tok 只用于定位与绑定预览，不代表当次同意；
    2. 整条消息必须被完整消费：礼貌前缀 + 单个动作 + 可选字段；
    3. 疑问、否定/未确认、引用/解释、任何多余文本 → reference（只读展示）。
    """
    if _QUESTION_PATTERNS.search(user_text or ""):
        return "question"
    parsed = _parse_command(user_text)
    if parsed is None:
        return "reference"
    return _intent_of(parsed)


@dataclass
class AgentReply:
    text: str
    data: dict[str, Any] = field(default_factory=dict)


def format_change_lines(change, watch, *, undo: bool = False) -> list[str]:
    """只呈现该事项真实改动和问题/理由；内部快照与字段枚举留在结构化数据中。"""
    names = {"condition":"提醒条件", "question":"待验证问题", "reason":"关注理由",
             "schedule":"检查计划", "status":"关注状态"}
    values = {"production":"正式投产时提醒", "income_evidence":"有项目收入证据时提醒",
              "active":"关注中", "stopped":"已停止"}
    before = change.before_by_watch.get(watch.watch_id, change.before)
    after = change.after
    if undo:
        before, after = after, before
        if not _changed_rule_target(change, watch.watch_id):
            before, after = {}, {}
    def display(key, value):
        raw = getattr(value, "value", value)
        if key in ("condition", "status"):
            return values.get(str(raw), str(raw))
        return str(raw) if raw not in (None, "") else "未填写"

    lines = [f"  {watch.company_name or watch.company_id} / {watch.project_name or watch.project_id}（{watch.watch_id}）"]
    for key, value in after.items():
        previous, proposed = display(key, before.get(key, "")), display(key, value)
        detail = f"{previous} → {proposed}" if previous != proposed else f"{proposed}（保持不变）"
        lines.append(f"  {names.get(key, key)}：{detail}")
    if "condition" not in after:
        lines.append(f"  提醒条件：{watch.condition.label()}")
    state = change.field_states_by_watch.get(watch.watch_id, {}).get("before" if undo else "after", {})
    question = state.get("question", watch.question) if change.status == "preview" else watch.question
    if "question" not in after and question:
        lines.append(f"  待验证问题：{question}")
    reason = after.get("reason", watch.reason_current) if change.status == "preview" else watch.reason_current
    if "reason" not in after and reason:
        lines.append(f"  关注理由：{reason}")
    if undo:
        restored = [item.text for item in change.removed_unknown_by_watch.get(watch.watch_id, [])
                    if item.text in {current.text for current in watch.unknown_conditions}]
        if restored:
            lines.append("  已恢复待支持要求：" + "、".join(restored))
    return lines


class Orchestrator:
    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.drafts = DraftService(ctx)
        self.watches = WatchService(ctx)
        self.changes = ChangeService(ctx)
        self.notifications = NotificationService(ctx)
        self.checks = CheckService(ctx)
        self.executor = WatchExecutor(ctx)
        self.memory = MemoryAdapter(ctx)

    # ------------------------------------------------------------------
    def handle(self, user_text: str, *, draft_id: str = "", clarification_answer: str = "",
               active_watch_id: str = "", idempotency_key: str = "") -> AgentReply:
        # 带变更号的消息：确认、取消、拒绝、引用预览必须分开，
        # 取消的话一个字都不能写进业务状态。
        # 页面生成的取消命令不带令牌（"取消 chg=…"），也必须能取消；
        # 疑问与引用只读；明确确认才执行，且必须带令牌——
        # 令牌只绑定预览，不代表句子里出现"确认"就是当次同意。
        m_chg = _ID_PATTERN["change"].search(user_text or "")
        if m_chg:
            intent = _preview_reply_intent(user_text)
            parsed = _parse_command(user_text)
            fields = parsed[1] if parsed is not None else {}
            # 执行时只用"被完整解析出来的绑定字段"，不回头从整条消息里再 search 一次：
            # 否则引用文本里的变更号也可能被当成操作目标。
            change_id = fields.get("change") or m_chg.group(0)
            if intent == "cancel":
                return self._cancel_preview(change_id)
            if intent == "confirm" and fields.get("token"):
                return self._confirm_and_apply(change_id, fields["token"])
            # question / reference / 无令牌的确认：只展示预览
            return self._show_preview(change_id, intent=intent)

        command = U.watch_action_command(user_text) if not draft_id else None
        if command:
            action, kind, binding = command
            if kind == "notification":
                return self._handle_notification(UnderstandingResult(), user_text, active_watch_id)
            return self._handle_watch_action(action, binding, active_watch_id)
        if not draft_id and re.search(r"停止|恢复(?:关注|这个|这条|事项|跟踪)|取消关注|不用盯|别盯", user_text):
            return AgentReply(text="未执行事项操作。请用完整明确命令“停止这个事项”或“恢复这个关注”，并指定事项。")

        ctx = self.ctx
        watch_summaries = [
            {"watch_id": w.watch_id, "project": w.project_name or w.project_id,
             "company": w.company_name or w.company_id, "reason": w.reason_current,
             "question": w.question, "condition": w.condition.label(), "version": w.version}
            for w in self.watches.list_active()
        ]
        # 补充回答要接续旧草稿：原话与待确认问题一起进模型上下文
        pending = ""
        if draft_id:
            d = self.ctx.store.get_draft(draft_id)
            if d.owner_id != self.ctx.owner_id:
                raise PermissionError("草稿不属于当前用户")
            if d.status == DraftStatus.CREATED and d.created_watch_id:
                return self._created_draft_reply(d)
            pending = {
                    "original_user_text": d.original_user_text,
                    "company": d.resolved_company_name,
                    "project": d.resolved_project_name,
                    "reason": d.reason,
                    "next_question": d.next_question,
            }
            proposal = accepted_draft_offer(d, user_text, ctx.registry)
            if proposal and (not clarification_answer or clarification_answer == user_text):
                try:
                    return self._create(UnderstandingResult(intent=Intent.CREATE_WATCH), user_text,
                                        draft_id, clarification_answer, idempotency_key,
                                        expected_draft_version=d.version, accepted_proposal=proposal)
                except ValueError as exc:
                    return AgentReply(text=f"草稿提案未接受：{exc}；请查看当前草稿后再回答。",
                                      data={"draft_id": draft_id, "proposal_rejected": True})
        # 记忆回读要进入模型上下文，不能只是检索出来就丢掉
        history = self.memory.search(user_text, watch_id=active_watch_id, limit=4)
        understanding_text = user_text
        if draft_id and clarification_answer and clarification_answer != user_text:
            understanding_text += "\n补充回答：" + clarification_answer
        u = U.understand(ctx.model, understanding_text, ctx.registry, watch_summaries,
                         memory_snippets=history, pending_clarification=pending or None)
        u.explanation = "\n".join(h["text"][:120] for h in history) if history else ""

        if active_watch_id and U.unknown_removal_command(user_text) and not u.target_watch_ids:
            # “全部附加条件”是该事项内的要求范围，不代表“所有关注事项”。
            u.multi_target = False
        if active_watch_id and not draft_id and re.search(r"删除|删掉|去掉|移除", user_text) \
                and re.search(r"条件|要求", user_text):
            u.drop_unknown_conditions = True
        if not draft_id and (u.drop_unknown_conditions or U.unknown_removal_command(user_text)) \
                and (active_watch_id or u.intent == Intent.CORRECT_WATCH
                     or U.unknown_removal_command(user_text)):
            u.drop_unknown_conditions = True
            return self._correct(u, user_text, active_watch_id, idempotency_key)

        if u.intent == Intent.CREATE_WATCH:
            return self._create(u, user_text, draft_id, clarification_answer, idempotency_key)
        if u.intent == Intent.CORRECT_WATCH:
            return self._correct(u, user_text, active_watch_id, idempotency_key)
        if u.intent == Intent.HANDLE_NOTIFICATION:
            return self._handle_notification(u, user_text, active_watch_id)
        if u.intent == Intent.QUERY_CONTEXT:
            return self._query(active_watch_id)
        return self._clarify(u, user_text)

    def _cancel_preview(self, change_id: str) -> AgentReply:
        """取消待确认预览：零写入——不改事项/任务/提醒，不触发重评。"""
        try:
            ch, _notes = self.changes.reject(change_id)
        except (NotFound, PermissionError, ValueError) as exc:
            return AgentReply(text=f"取消预览未生效：{exc}", data={"change_id": change_id})
        return AgentReply(
            text=(f"已取消这次修改（{change_id}），没有修改任何关注事项，原确认命令已失效。"),
            data={"change_id": change_id, "cancelled": True,
                  "targets": ch.target_watch_ids or [ch.watch_id]},
        )

    def _show_preview(self, change_id: str, intent: str = "reference") -> AgentReply:
        """只是引用或询问预览：只展示，不应用也不取消。"""
        try:
            ch = self.ctx.store.get_change(change_id)
        except NotFound:
            return AgentReply(text=f"没有找到变更 {change_id}。", data={})
        if ch.owner_id != self.ctx.owner_id:
            return AgentReply(text="该变更不属于当前用户，未展示。", data={})
        if ch.status != "preview":
            return AgentReply(
                text=f"这次修改{ {'applied':'已生效', 'rejected':'已取消', 'undone':'已撤销'}.get(ch.status, '已结束')}，不再需要确认。",
                data={"change_id": change_id, "status": ch.status})
        lines = [
            "这次修改还没有生效，当前预览如下（只读展示，未应用也未取消）："
            if intent == "question" else "这次修改还没有生效，当前预览如下：",
        ]
        for wid in ch.target_watch_ids or [ch.watch_id]:
            lines.extend(format_change_lines(ch, self.watches.get(wid)))
        if ch.unknown_conditions:
            lines.append(f"  附加条件：{'、'.join(ch.unknown_conditions)}（本版不支持，需先澄清）")
        lines += [
            "",
            f"确认生效：确认 chg={ch.change_id} tok={ch.confirmation_token}",
            f"取消预览：取消 chg={ch.change_id}",
        ]
        return AgentReply(text="\n".join(lines),
            data={"change_id": change_id, "status": ch.status,
                                "pending": True, "confirmation_token": ch.confirmation_token,
                                "targets": ch.target_watch_ids,
                                "unknown": ch.unknown_conditions})

    def _confirm_and_apply(self, change_id: str, token: str) -> AgentReply:
        # 同一令牌重复执行是幂等的：apply 本身不会重复改版本；这里额外保证
        # 已经应用过的变更不再触发一次重评（重复命令不该造成重复业务动作）。
        try:
            already_applied = self.ctx.store.get_change(change_id).status == "applied"
        except NotFound:
            already_applied = False
        try:
            change, watch = self.changes.apply(change_id, confirmation_token=token)
        except (NotFound, PermissionError, ValueError) as exc:
            return AgentReply(text=f"批量确认未生效：{exc}", data={"change_id": change_id})
        results = []
        if not already_applied:
            for wid in change.changed_watch_ids:
                self.memory.project_change(change, self.watches.get(wid))
                if self.watches.get(wid).status.value == "active":
                    results.append(self._reevaluate(change, self.watches.get(wid)))
        # 确认"只按可支持部分生效"后，未支持的附加条件原样留存到各目标事项
        kept = self._attach_unknown_conditions(change)
        lines = [
            f"已确认更新（{len(change.target_watch_ids or [watch.watch_id])} 个事项）：",
        ]
        for wid in change.target_watch_ids or [watch.watch_id]:
            lines.extend(format_change_lines(change, self.watches.get(wid)))
        if results:
            lines += ["", "检查结果："]
        for r in results:
            # 重评可能因事项已停止等原因失败：如实写出，不伪造判定
            if r.get("watch_id"):
                target = self.watches.get(r["watch_id"])
                lines.append(f"  {target.company_name} / {target.project_name}")
            lines.extend(self._check_result_lines(r))
        lines += self._kept_unknown_lines(kept)
        if change.drop_unknown_texts:
            lines.append("已移除待支持要求：" + "、".join(change.drop_unknown_texts))
        return AgentReply(
            text="\n".join(lines),
            data={"change_id": change.change_id, "targets": change.target_watch_ids,
                  "reevaluations": results, "kept_unknown": kept},
        )

    def _attach_unknown_conditions(self, change) -> list[str]:
        """把预览里携带的未支持条件原样写到各目标事项，供后续澄清。"""
        if not change.unknown_conditions:
            return []
        items = [UnknownCondition(text=text, reason="本版不支持该条件")
                 for text in change.unknown_conditions]
        kept = [text for wid in change.target_watch_ids or [change.watch_id]
                for text in self._append_unknown_conditions(wid, items)]
        return list(dict.fromkeys(kept))

    def _is_my_watch(self, watch_id: str) -> bool:
        if not watch_id:
            return False
        try:
            self.watches.get(watch_id)
            return True
        except (NotFound, PermissionError):
            return False

    # ------------------------------------------------------------------
    def _created_draft_reply(self, draft) -> AgentReply:
        watch = self.watches.get(draft.created_watch_id)
        return AgentReply(text=f"该草稿已建立关注 {watch.watch_id}，未重复创建。若要新增关注，请另起需求。",
                          data={"draft_id": draft.draft_id, "watch_id": watch.watch_id,
                                "version": watch.version, "already_created": True})

    def _create(self, u, user_text: str, draft_id: str, answer: str, idem: str, *,
                expected_draft_version: int | None = None, accepted_proposal: str = "") -> AgentReply:
        proposal_options = ({"expected_version": expected_draft_version, "accepted_proposal": accepted_proposal}
                            if accepted_proposal else {})
        # 模型已在外部完成；READY保存与创建同一短事务，不暴露可重复消费的窗口。
        with self.ctx.store.tx():
            try:
                draft = self.drafts.save(
                    self.ctx.owner_id, user_text, u, draft_id=draft_id,
                    clarification_answer=answer, idempotency_key=idem or new_id("idem"),
                    **proposal_options,
                )
            except ValueError:
                current = self.ctx.store.get_draft(draft_id) if accepted_proposal else None
                if current is not None and current.owner_id == self.ctx.owner_id and current.status == DraftStatus.CREATED:
                    return self._created_draft_reply(current)
                raise
            if draft.status == DraftStatus.CREATED:
                return self._created_draft_reply(draft)
            if draft.status != DraftStatus.READY:
                return AgentReply(
                    text=(f"还差一点就能建立关注。\n待确认：{draft.next_question}\n"
                          f"（草稿 {draft.draft_id} 已保存，原话与已明确内容都留着，"
                          "可以继续补充回答。）"),
                    data={"draft_id": draft.draft_id, "status": draft.status.value,
                          "missing": draft.missing_required_fields,
                          "unknown": [x.text for x in draft.unknown_conditions]},
                )
            watch, tasks = self.watches.create_from_draft(draft)
        # 主体与关注理由（kind=reason）和现行规则（kind=rule）分开写入：
        # 条件被纠正后理由仍有效，规则随版本更替失效——生命周期不同，
        # 不能因为新版规则出现就把"为什么关注"一起删掉。
        if watch.reason_current:
            self.memory.record_verified(
                f"关注理由：{watch.reason_current}；公司={watch.company_name} 项目={watch.project_name}",
                watch_id=watch.watch_id, scope="watch", business_version=watch.version, kind="reason")
        self.memory.record_verified(
            f"关注规则（v{watch.version}）：{watch.condition.label()}",
            watch_id=watch.watch_id, scope="watch", business_version=watch.version,
            kind="rule",
        )
        initial_request = self.ctx.store.find_initial_request(
            self.ctx.owner_id, watch.watch_id, watch.version)
        result = self.executor.initial_check(
            watch.watch_id, request_event_id=initial_request.event_id if initial_request else "")
        return AgentReply(
            text=self._compose_created(watch, tasks, result),
            data={"watch_id": watch.watch_id, "version": watch.version,
                  "draft_id": draft.draft_id, "first_check": result},
        )

    def _compose_created(self, watch, tasks, result: dict[str, Any]) -> str:
        lines = [
            f"已建立关注：{watch.company_name} / {watch.project_name}",
            f"待验证问题：{watch.question}",
            *([f"关注理由：{watch.reason_current}"] if watch.reason_current else []),
            f"提醒条件：{watch.condition.label()}（v{watch.version}）",
            f"检查计划：{watch.schedule}（{self.ctx.settings.timezone}）",
            "",
            "首次检查结果：",
            *self._check_result_lines(result),
        ]
        n = result.get("notification")
        if n:
            lines.append(f"  提醒：{n['title']}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    def _correct(self, u, user_text: str, active_watch_id: str, idem: str) -> AgentReply:
        targets = self._resolve_targets(u, active_watch_id)
        if not targets:
            return self._ask_target(u)
        if not idem:
            return self._correct_fields(u, user_text, targets)
        # 请求级幂等覆盖预览、记忆投影和重评，不能只让底层apply不重复加版本。
        store = self.ctx.store
        key = f"agent-correction:{self.ctx.owner_id}:{idem}"
        fingerprint = hashlib.sha256(json.dumps(
            [targets, user_text], ensure_ascii=False).encode("utf-8")).hexdigest()
        request_id = new_id("request")
        with store.tx():
            cached = store.get_idempotent(key)
            if cached:
                if cached.get("fingerprint") != fingerprint:
                    return AgentReply(text="这次请求号已经用于另一项修改，请使用新的请求号。")
                if cached.get("reply"):
                    return AgentReply(**cached["reply"])
                age = (datetime.fromisoformat(now_iso()) - datetime.fromisoformat(cached["started"])).total_seconds()
                if age < max(300, self.ctx.settings.max_round_seconds * 2):
                    return AgentReply(text="这次修改正在处理，没有重复执行。",
                                      data={"status": "coalesced", "targets": targets})
            store.put_idempotent(key, {"fingerprint": fingerprint, "started": now_iso(),
                                       "request_id": request_id})
        try:
            reply = self._correct_fields(u, user_text, targets)
        except BaseException:
            with store.tx() as conn:
                if (store.get_idempotent(key) or {}).get("request_id") == request_id:
                    conn.execute("DELETE FROM idempotency WHERE key=?", (key,))
            raise
        with store.tx():
            if (store.get_idempotent(key) or {}).get("request_id") == request_id:
                store.put_idempotent(key, {"fingerprint": fingerprint,
                                           "reply": {"text": reply.text, "data": reply.data}})
        return reply

    def _correct_fields(self, u, user_text: str, targets: list[str]) -> AgentReply:
        watch_id = targets[0]
        patch: dict[str, Any] = {}
        sources: dict[str, str] = {}
        for p in u.explicit_patch:
            if p.field == "condition":
                # 模型的after常为中文标签；仅结构化的受支持条件决定枚举值。
                if u.condition and u.condition.mode:
                    patch["condition"] = u.condition.mode.value
                elif p.after in ("production", "income_evidence"):
                    patch["condition"] = p.after
                else:
                    if u.unknown_conditions:
                        continue
                    return AgentReply(text="请明确是正式投产时提醒，还是有项目收入证据时提醒。",
                                      data={"watch_id": watch_id})
                sources["condition"] = p.source_span
            elif p.field == "question":
                patch["question"] = p.after
                sources["question"] = p.source_span
            elif p.field == "reason":
                patch["reason"] = p.after
                sources["reason"] = p.source_span
            elif p.field == "status":
                return AgentReply(text="请用完整明确命令“停止这个事项”或“恢复这个关注”操作当前事项。",
                                  data={"watch_id": watch_id})
        if not patch and u.condition and u.condition.mode:
            patch["condition"] = u.condition.mode.value
            sources["condition"] = u.condition.source_span
        drop_texts = []
        if u.drop_unknown_conditions:
            selector = U.unknown_removal_command(user_text, patch, sources)
            if selector is None:
                return AgentReply(text="请明确要删除哪项附加条件，例如“删除延期条件”；未删除任何要求。",
                                  data={"watch_id": watch_id, "needs_clarification": True})
            try:
                drop_texts = self.watches.select_unknown_removals(targets, selector)
            except ValueError as exc:
                return AgentReply(text=str(exc), data={"watch_id": watch_id, "needs_clarification": True})
            if not drop_texts and not patch:
                return AgentReply(text=f"没有找到与「{selector}」对应的待支持要求；现行提醒规则保持不变。",
                                  data={"watch_id": watch_id, "unchanged": True,
                                        "version": self.watches.get(watch_id).version})
        if not patch and not u.drop_unknown_conditions:
            if u.unknown_conditions:
                kept = list(dict.fromkeys(text for wid in targets
                                          for text in self._keep_unknown_conditions(wid, u)))
                current = self.watches.get(watch_id)
                return AgentReply(
                    text=f"暂时还不支持「{'、'.join(kept)}」，要求已记下。"
                         f"现有提醒继续按「{current.condition.label()}」运行。",
                    data={"watch_id": watch_id, "targets": targets, "kept_unknown": kept,
                          "pending_requirement": True, "version": current.version})
            return AgentReply(text="没听出要改哪个字段，请说明是改提醒条件、问题还是理由。",
                              data={"watch_id": watch_id})

        watch = self.watches.get(watch_id)
        # 未支持的附加条件：先澄清再生效。确认前原规则继续有效，
        # 不改条件、不动任务、不触发重评、不生成新规则提醒。
        unknown_texts = ([] if u.drop_unknown_conditions
                         else [x.text for x in u.unknown_conditions])
        def current_value(w, field):
            return {"condition": w.condition.mode.value, "question": w.question,
                    "reason": w.reason_current}.get(field)
        unchanged = all(str(current_value(self.watches.get(wid), field)) == str(value)
                        for wid in targets for field, value in patch.items())
        new_unknown = any(text not in {x.text for x in self.watches.get(wid).unknown_conditions}
                          for wid in targets for text in unknown_texts)
        if unchanged and not drop_texts and not new_unknown:
            return AgentReply(text="当前设置已符合这次要求，无需修改，也没有重新检查。",
                              data={"watch_id": watch_id, "targets": targets,
                                    "version": watch.version, "unchanged": True})
        try:
            change = self.changes.propose(watch_id, patch, sources,
                                          expected_version=watch.version,
                                          target_watch_ids=targets,
                                          unknown_conditions=unknown_texts,
                                          drop_unknown_texts=drop_texts)
        except (ValueError, PermissionError) as exc:
            return AgentReply(text=f"这次修改没有生成预览：{exc}", data={"watch_id": watch_id})
        if change.confirmation_required:
            return self._preview_required_reply(change, watch, unknown_texts)

        try:
            change, watch = self.changes.apply(change.change_id,
                                               expected_version=change.expected_version)
        except (ValueError, PermissionError) as exc:
            return AgentReply(text=f"这次修改没有生效：{exc}", data={"change_id": change.change_id})
        result = {}
        if watch_id in change.changed_watch_ids:
            self.memory.project_change(change, watch)
            if watch.status.value == "active":
                result = self._reevaluate(change, watch)
        kept = [] if u.drop_unknown_conditions else self._keep_unknown_conditions(watch_id, u)
        if not change.changed_watch_ids:
            return AgentReply(text="已移除待支持要求：" + "、".join(drop_texts)
                              + "。现行提醒规则、版本与检查计划保持不变。",
                              data={"change_id": change.change_id, "watch_id": watch_id,
                                    "version": watch.version, "removed_unknown": drop_texts})
        lines = [
            f"已按你的要求更新（v{watch.version}）：",
            *format_change_lines(change, watch),
        ]
        if watch.status.value != "active":
            lines.append("  事项仍已停止；恢复关注后继续检查。")
        if result:
            lines += ["", "重评结果：", *self._check_result_lines(result)]
        n = result.get("notification")
        if n:
            lines.append(f"  提醒：{n['title']}")
        lines += self._kept_unknown_lines(kept)
        if drop_texts:
            lines.append("已移除待支持要求：" + "、".join(drop_texts))
        lines.append(f"变更编号：{change.change_id}")
        return AgentReply(text="\n".join(lines),
                          data={"change_id": change.change_id, "watch_id": watch_id,
                                "version": watch.version, "reevaluation": result,
                                "kept_unknown": kept})

    def _reevaluate(self, change, watch) -> dict:
        """同步体验与事务中已排队的同次变更共用请求，不另造因果。"""
        request = self.ctx.store.find_reevaluation_request(
            self.ctx.owner_id, watch.watch_id, watch.version, change.change_id)
        if request is not None:
            return self.executor.wake(watch.watch_id, "rule_reevaluation",
                                      request_event_id=request.event_id)
        return {"watch_id": watch.watch_id, "status": "error",
                "error": "本次变更已保存；重评请求无法唯一定位，请查看状态或手动复核。"}

    @staticmethod
    def _kept_unknown_lines(kept: list[str]) -> list[str]:
        """确认与直接更正都明确说明仍保留的未支持要求。"""
        return (["", f"另外，你提到的「{'、'.join(kept)}」本版还不支持，已原样保留在事项里；"
                 "本次只按上面可支持的部分生效。"] if kept else [])

    def _keep_unknown_conditions(self, watch_id: str, u) -> list[str]:
        """不支持的附加条件原样留存，供后续澄清，不静默丢弃。"""
        return self._append_unknown_conditions(watch_id, u.unknown_conditions)

    def _append_unknown_conditions(self, watch_id: str, conditions) -> list[str]:
        if not conditions:
            return []
        # 原话元数据也须读写同一事务，不能用旧快照覆盖并发提交的新条件。
        with self.ctx.store.tx():
            w = self.watches.get(watch_id)
            existing = {x.text for x in w.unknown_conditions}
            for item in conditions:
                if item.text and item.text not in existing:
                    w.unknown_conditions.append(item)
                    existing.add(item.text)
            self.ctx.store.save_watch(w)
            return [x.text for x in w.unknown_conditions]

    @staticmethod
    def _check_result_lines(result: dict[str, Any]) -> list[str]:
        status = result.get("status", "")
        if status == "coalesced":
            return ["  正在检查，完成后可在收件箱查看结果。"]
        if result.get("source_status") == "incomplete":
            return ["  资料尚未完整读取，进度已保存，后续继续检查。"]
        if status != "committed":
            reason = (result.get("stale_reason") or result.get("error")
                      or result.get("decision_reason") or result.get("message"))
            return [f"  检查尚未完成：{reason or '等待执行结果'}"]
        decision = {"matched":"提醒条件已满足", "not_matched":"提醒条件尚未满足",
                    "unresolved":"暂时无法判断"}.get(result.get("decision"), "检查已完成")
        lines = [f"  {decision}：{result.get('decision_reason') or '可查看事项中的证据详情'}"]
        if result.get("documents", 0):
            lines.append(f"  本次核对材料：{result['documents']} 份")
        return lines

    def _preview_required_reply(self, change, watch, unknown_texts: list[str]) -> AgentReply:
        """需要确认的预览：多目标整批确认，或含未支持附加条件需先澄清。

        两种情况的共同点：确认前什么都不生效——原规则继续有效，
        不改条件、不动任务、不触发重评、不生成新规则提醒。
        """
        lines: list[str] = ["这次修改需要先确认："]
        if unknown_texts:
            lines += [
                f"你提到的「{'、'.join(unknown_texts)}」本版尚不支持。",
                "若确认，将先按下列可支持的规则生效，其余要求会保留；未确认前原规则不变。",
            ]
        if len(change.target_watch_ids or []) > 1:
            lines += [
                f"将同时修改 {len(change.target_watch_ids)} 个关注事项，请核对每一项：",
            ]
        for wid in change.target_watch_ids or [watch.watch_id]:
            lines.extend(format_change_lines(change, self.watches.get(wid)))
        if change.drop_unknown_texts:
            lines.append("  确认后移除待支持要求：" + "、".join(change.drop_unknown_texts))
        lines += [
            "",
            f"确认生效：确认 chg={change.change_id} tok={change.confirmation_token}",
            f"取消预览：取消 chg={change.change_id}",
        ]
        return AgentReply(
            text="\n".join(lines),
            data={"change_id": change.change_id,
                  "confirmation_token": change.confirmation_token,
                  "targets": change.target_watch_ids,
                  "expected_versions_by_watch": change.expected_versions_by_watch,
                  "unknown": unknown_texts,
                  "pending": True},
        )

    def _ask_target(self, u) -> AgentReply:
        rows = [{"watch_id": w.watch_id, "company": w.company_name, "project": w.project_name,
                 "condition": w.condition.label(), "version": w.version}
                for w in self.watches.list_active()]
        if u.multi_target:
            text = ("听出来你想一次改多个关注事项，但没有指名具体哪几个。"
                    "为避免改错对象，请说出或指定目标：\n"
                    + "\n".join(f"  - {r['watch_id']}：{r['company']} / {r['project']}（{r['condition']}）"
                                for r in rows))
        else:
            text = ("请明确要修改哪一个关注事项（事项编号，或公司/项目名称）：\n"
                    + "\n".join(f"  - {r['watch_id']}：{r['company']} / {r['project']}（{r['condition']}）"
                                for r in rows))
        return AgentReply(text=text, data={"watches": rows})

    def _resolve_targets(self, u, active_watch_id: str) -> list[str]:
        """先识别作用域：能确定就返回具体目标，不能确定就返回空让上层追问。"""
        ids = [wid for wid in (u.target_watch_ids or []) if self._is_my_watch(wid)]
        if ids:
            return ids
        if u.multi_target:
            # 明确说了"多个"但没指名：不替用户挑
            return []
        if active_watch_id and self._is_my_watch(active_watch_id):
            return [active_watch_id]
        # 按对象匹配：同公司同项目才算关联，不能只因同一家公司就一起改
        if u.subject_candidates:
            top = u.subject_candidates[0]
            for w in self.watches.list_active():
                if top.project_id and w.project_id == top.project_id:
                    return [w.watch_id]
                if top.company_id and not top.project_id and w.company_id == top.company_id:
                    return [w.watch_id]
        active = self.watches.list_active()
        return [active[0].watch_id] if len(active) == 1 else []

    # ------------------------------------------------------------------
    def _handle_watch_action(self, action: str, binding: str, active_watch_id: str) -> AgentReply:
        if binding and active_watch_id and binding != active_watch_id:
            return AgentReply(text="命令中的事项与当前选中事项不同，请明确要操作哪一个；未执行。")
        target = binding or active_watch_id
        if not self._is_my_watch(target):
            return AgentReply(text="请明确要停止或恢复哪一条关注（事项编号或公司/项目名称），未执行。")
        try:
            before = self.watches.get(target)
            watch = self.watches.stop(target) if action == "stop" else self.watches.resume(target)
        except (NotFound, PermissionError, ValueError) as exc:
            return AgentReply(text=f"事项操作未生效：{exc}")
        unchanged = before.version == watch.version
        verb = "已停止关注，不再检查或投递新提醒。" if action == "stop" else "已恢复关注，将按当前规则继续检查。"
        return AgentReply(text=verb if not unchanged else "事项已经是该状态，没有重复执行。",
                          data={"watch_id": target, "action": action, "status": watch.status.value,
                                "version": watch.version, "unchanged": unchanged})

    def _handle_notification(self, u, user_text: str, active_watch_id: str = "") -> AgentReply:
        """提醒操作必须绑定到明确的提醒与事项：说 A 就不能操作 B。"""
        if re.search(r"停止|不用盯|取消关注|别盯", user_text or ""):
            command = U.watch_action_command(user_text)
            if command is None or command[0] != "stop":
                return AgentReply(text="这条消息不是完整明确的停止命令，未修改关注或提醒。")
        store = self.ctx.store
        target = ""
        for wid in (u.target_watch_ids or []):
            if self._is_my_watch(wid):
                target = wid
                break
        if not target and self._is_my_watch(active_watch_id):
            target = active_watch_id

        m = _ID_PATTERN["notification"].search(user_text or "")
        if m:
            try:
                chosen = store.get_notification(m.group(0))
            except NotFound:
                return AgentReply(text=f"没有找到提醒 {m.group(0)}。", data={})
            if chosen.owner_id != self.ctx.owner_id:
                return AgentReply(text="提醒不属于当前用户，未执行。", data={})
            if target and chosen.watch_id != target:
                return AgentReply(
                    text=(f"这条提醒属于事项 {chosen.watch_id}，与你要操作的 {target} "
                          "不是同一个事项，未执行。"),
                    data={"notification_id": chosen.notification_id, "watch_id": chosen.watch_id,
                          "requested_watch": target, "action": "blocked"},
                )
        else:
            pool = [n for n in self.notifications.list_inbox(target)
                    if n.attention_state != "withdrawn" and n.delivery_state != "cancelled"]
            if not pool:
                return AgentReply(text="当前没有待处理的提醒。")
            if len(pool) > 1:
                listed = "\n".join(
                    f"  - {n.notification_id}：{n.title}（事项 {n.watch_id}）" for n in pool)
                return AgentReply(
                    text=(f"有 {len(pool)} 条待处理提醒，请指名要处理哪一条，未替你选：\n{listed}"),
                    data={"candidates": [n.notification_id for n in pool], "action": "need_target"},
                )
            chosen = pool[-1]

        if "延后" in user_text or "稍后" in user_text:
            action = "snooze"
        elif "停止" in user_text or "不用盯" in user_text:
            action = "stop"
        else:
            action = "read"
        try:
            updated = self.notifications.handle(chosen.notification_id, action,
                                                expected_revision=chosen.revision,
                                                snooze_minutes=30)
        except (ValueError, PermissionError, NotFound) as exc:
            return AgentReply(text=f"提醒处理未生效：{exc}",
                              data={"notification_id": chosen.notification_id})
        detail = f"延后至 {updated.snooze_until}" if action == "snooze" and updated.snooze_until else action
        return AgentReply(
            text=(f"已处理提醒 {updated.notification_id}（事项 {updated.watch_id}）："
                  f"{detail}（状态 {updated.attention_state}）"),
            data={"notification_id": updated.notification_id, "watch_id": updated.watch_id,
                  "action": action},
        )

    # ------------------------------------------------------------------
    def _query(self, watch_id: str) -> AgentReply:
        if watch_id:
            w = self.watches.get(watch_id)
        else:
            watches = self.watches.list_active()
            if not watches:
                return AgentReply(text="当前没有进行中的关注事项。")
            w = watches[0]
        ctx = self.watches.context(w.watch_id)
        lines = [
            f"{ctx['company']} / {ctx['project']}（v{ctx['version']}，{ctx['status']}）",
            f"问题：{ctx['question']}",
            f"理由：{ctx['reason_current'] or '（未填写）'}（原始：{ctx['reason_original'] or '无'}）",
            f"条件：{ctx['condition']}",
            "任务：",
        ]
        for t in ctx["tasks"]:
            lines.append(f"  - {t['kind']}: {t['status']}，已评估版本 {t['evaluated_version']}，"
                         f"下次 {t['next_run_at'] or '—'}")
        latest = next((r for r in self.ctx.store.list_runs(w.watch_id)
                       if (r.owner_id, r.watch_id) == (self.ctx.owner_id, w.watch_id)), None)
        if latest:
            lines.append(f"最近保存的查证（{latest.finished_at or latest.started_at}，规则v{latest.rule_version}）："
                         f"{latest.status}/{latest.source_status}，记录判定 {latest.decision.value}")
            if latest.decision_reason:
                lines.append(f"  {latest.decision_reason}")
        lines.append(f"历史入库记录：{len(ctx['facts'])} 条，材料 {ctx['evidence_count']} 份"
                     "（标签为入库时核验状态，不代表当前查证可用）")
        for f in ctx["facts"][:6]:
            lines.append(f"  - [入库时 {f['status']}] {f['summary']}")
        return AgentReply(text="\n".join(lines), data=ctx)

    def _clarify(self, u, user_text: str) -> AgentReply:
        q = u.clarification_question or (
            "我可以帮你盯住某个公司项目的投产或收入证据，并在有可核实变化时提醒你。"
            "请告诉我：哪家公司、哪个项目、什么变化时提醒你。")
        return AgentReply(text=q, data={"missing": u.missing_required_fields})
