"""需求理解：自然语言 -> 结构化候选。

模型只提出候选并定位用户原话；能否执行由业务层按 draft_contract 校验。
理由、待验证问题与提醒条件分别解析；只改条件时不重写投资理由。
"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any, Sequence

from .models import (
    ConditionMode,
    ConditionProposal,
    FieldPatch,
    Intent,
    NegatedCondition,
    SubjectCandidate,
    UnderstandingResult,
    UnknownCondition,
)
from .registry import SubjectRegistry

UNDERSTAND_SYSTEM = """你是需求理解模块（智云盒 Agent 首版）。

任务：把用户的自然语言请求解析成结构化候选，供业务层校验。

必须分别输出：
- 对象：公司称呼 company_ref、项目称呼 project_ref（用原文里的说法，不要自行编号）
- 待验证问题 question：用户想持续弄清的具体问题，例如"这条产线是否已经贡献收入"
- 关注理由 reason：用户为什么在意，例如"看好新增产能"。选填，没有就留空，绝对不要编造
- 提醒条件 condition：决定什么变化值得提示。首版仅支持两类：
  production = 正式投产时提醒（需要原文明示已正式投产；试生产、结项、达到可使用状态、计划投产都不算）
  income_evidence = 有项目收入证据时提醒（需要原文明示该项目在某报告期已实现收入；公司整体营收、另一项目收入、预测收入都不算）
  其它条件（如延期几个月、泛化里程碑）填 unknown
- negated：用户明确否定的内容，例如"不是投产就提醒"
- unknown：用户提到但本版不支持的附加条件
 - explicit_patch：纠正场景下用户明确改变的字段及原话出处

规则：
1. 只输出 JSON。无法从原话得到的内容留空字符串，不要推测。
2. 不明确影响执行的缺项不要追问；理由为空不阻塞。
3. 不要把关注理由当成提醒条件，也不要把待验证问题改成阈值。
4. 用户否定某个条件时，必须同时给出否定对象与新条件（如果有）。
5. 用户明确要删掉不支持的附加条件（如"删除延期条件"）时，drop_unknown_conditions 置 true。
6. 用户要求同时改多个关注事项时，target_watch_ids 列出全部目标并把 multi_target 置 true；
   不确定目标就不要猜，留空让业务层追问。
7. unknown 里的附加条件必须原样保留，不得因为其中一部分可执行就丢弃。
8. explicit_patch的condition.after使用production或income_evidence枚举，不填中文标签。

输出字段：
{"intent":"create_watch|correct_watch|handle_notification|query_context|unknown",
 "company_ref":"", "project_ref":"",
 "question":"", "question_source_span":"",
 "reason":"", "reason_source_span":"",
 "condition":{"mode":"production|income_evidence|null","raw_text":"","source_span":""},
 "negated":[{"text":"","source_span":""}],
 "unknown":[{"text":"","source_span":"","reason":""}],
 "explicit_patch":[{"field":"question|reason|condition|schedule|status","before":"","after":"","source_span":""}],
 "target_watch_hint":"",
 "target_watch_ids":[],
 "multi_target":false,
 "drop_unknown_conditions":false,
 "clarification_question":""}
"""


def build_understand_prompt(user_text: str, registry: SubjectRegistry,
                            watch_summaries: list[dict[str, str]] | None = None,
                            memory_snippets: list[dict[str, Any]] | None = None,
                            pending_clarification: dict[str, str] | None = None) -> str:
    companies = [{"name": c["name"], "aliases": c["aliases"][:3]} for c in registry.companies.values()]
    projects = [{"id": p["id"], "company": registry.companies.get(p["company_id"], {}).get("name", ""),
                 "name": p["name"], "aliases": p["aliases"][:3]} for p in registry.projects.values()]
    ctx = {
        "known_companies": companies,
        "known_projects": projects,
        "current_watches": watch_summaries or [],
    }
    parts = [
        "已知对象候选（用于把称呼对应到规范对象，不能直接改业务状态）：\n"
        + json.dumps(ctx, ensure_ascii=False, indent=1)
    ]
    if pending_clarification:
        # 补充回答必须接续旧草稿：原话与上一条待确认问题都要进上下文，
        # 否则单独一句"正式投产"对模型来说没有可继承的语境
        parts.append(
            "\n你正在补充之前保存的关注草稿：\n"
            f"- 用户原话：{pending_clarification.get('original_user_text', '')}\n"
            f"- 已明确：公司={pending_clarification.get('company', '')}，"
            f"项目={pending_clarification.get('project', '')}，"
            f"理由={pending_clarification.get('reason', '')}\n"
            f"- 上一条待确认问题：{pending_clarification.get('next_question', '')}\n"
            "本次回答只针对该待确认问题，不要推翻已明确的内容。"
        )
    if memory_snippets:
        # 回读到的记忆必须真正进入模型上下文，否则"检索过"等于没用上
        parts.append(
            "\n历史记忆片段（只作背景，不能覆盖业务库里的现行状态）：\n"
            + "\n".join(f"- [{s.get('source', '?')} / {s.get('kind', '背景')} "
                        f"v{s.get('business_version', 0)} / "
                        f"{'历史记录，不是当前要求' if s.get('historical') else '来源已核对'}] "
                        f"{s.get('text', '')[:200]}"
                        for s in memory_snippets))
    parts.append("\n用户原话：\n" + user_text)
    return "\n".join(parts)


def parse_understanding(payload: dict[str, Any], registry: SubjectRegistry,
                        original_text: str) -> UnderstandingResult:
    """把模型输出归一为 UnderstandingResult，并把称呼解析成规范对象 ID。"""
    res = UnderstandingResult()
    try:
        res.intent = Intent(payload.get("intent") or "unknown")
    except ValueError:
        res.intent = Intent.UNKNOWN

    company_ref = str(payload.get("company_ref") or "")
    project_ref = str(payload.get("project_ref") or "")
    cid = registry.match_company(company_ref) or registry.match_company(original_text)
    pid = ""
    if project_ref:
        pid = registry.match_project(project_ref, cid or "") or registry.match_project(project_ref) or ""
    if not pid and cid:
        pid = registry.match_project(original_text, cid) or ""
    if not pid:
        pid = registry.match_project(original_text) or ""
    if cid or pid:
        res.subject_candidates = [SubjectCandidate(
            company_id=cid or "", company_name=registry.companies.get(cid, {}).get("name", ""),
            project_id=pid or "", project_name=registry.projects.get(pid, {}).get("name", ""),
            source_span=project_ref or company_ref, confidence=0.8 if pid else 0.5,
        )]
        if not pid:
            for c in registry.candidates(original_text):
                res.subject_candidates.append(c)

    res.question = str(payload.get("question") or "")
    res.question_source_span = str(payload.get("question_source_span") or "")
    res.reason = str(payload.get("reason") or "")
    res.reason_source_span = str(payload.get("reason_source_span") or "")

    cond = payload.get("condition") or {}
    mode_raw = cond.get("mode")
    mode = None
    if mode_raw in ("production", "income_evidence"):
        mode = ConditionMode(mode_raw)
    raw = str(cond.get("raw_text") or cond.get("source_span") or "")
    res.condition = ConditionProposal(
        mode=mode, raw_text=raw, source_span=str(cond.get("source_span") or ""),
        supported=mode is not None,
        unsupported_reason="" if mode else "本版仅支持正式投产与项目收入证据两类条件",
    )

    for n in payload.get("negated") or []:
        if isinstance(n, dict) and n.get("text"):
            res.negated_conditions.append(
                NegatedCondition(text=str(n["text"]), source_span=str(n.get("source_span") or "")))
        elif isinstance(n, str) and n:
            res.negated_conditions.append(NegatedCondition(text=n))

    for u in payload.get("unknown") or []:
        if isinstance(u, dict) and u.get("text"):
            res.unknown_conditions.append(UnknownCondition(
                text=str(u["text"]), source_span=str(u.get("source_span") or ""),
                reason=str(u.get("reason") or "本版不支持该条件")))
        elif isinstance(u, str) and u:
            res.unknown_conditions.append(UnknownCondition(text=u, reason="本版不支持该条件"))

    for p in payload.get("explicit_patch") or []:
        if isinstance(p, dict) and p.get("field"):
            try:
                res.explicit_patch.append(FieldPatch(
                    field=p["field"], before=str(p.get("before") or ""),
                    after=str(p.get("after") or ""), source_span=str(p.get("source_span") or "")))
            except Exception:
                continue

    res.clarification_question = str(payload.get("clarification_question") or "")
    res.drop_unknown_conditions = bool(payload.get("drop_unknown_conditions"))
    res.multi_target = bool(payload.get("multi_target"))
    hint = str(payload.get("target_watch_hint") or "")
    if hint.startswith("watch_"):
        res.target_watch_ids = [hint]
    for wid in payload.get("target_watch_ids") or []:
        wid = str(wid)
        if wid.startswith("watch_") and wid not in res.target_watch_ids:
            res.target_watch_ids.append(wid)
    return res


# --------------------------------------------------------------------------
# 离线解析型理解（无模型凭据或回归测试使用）
# --------------------------------------------------------------------------
_COND_PATTERNS: list[tuple[re.Pattern[str], ConditionMode]] = [
    (re.compile(r"(有|出现|拿到).{0,8}(收入(证据|贡献)?|营收).{0,6}(提醒|通知|告诉我)"), ConditionMode.INCOME_EVIDENCE),
    (re.compile(r"(收入|营收).{0,10}(证据|贡献|实现).{0,8}(提醒|通知)"), ConditionMode.INCOME_EVIDENCE),
    (re.compile(r"(能否|是否|有没有).{0,8}(贡献|产生|实现).{0,4}收入"), ConditionMode.INCOME_EVIDENCE),
    (re.compile(r"(正式投产|投产).{0,8}(时|就|的时候)?\s*(提醒|通知|告诉我)"), ConditionMode.PRODUCTION),
    (re.compile(r"(提醒|通知)我?.{0,8}(正式)?投产"), ConditionMode.PRODUCTION),
    (re.compile(r"(盯|跟踪|关注|留意).{0,10}投产"), ConditionMode.PRODUCTION),
]

_NEG_PATTERNS = [
    re.compile(r"(不是|不再是|不要|别|不用).{0,12}?(投产|收入|提醒|通知)"),
    re.compile(r"(不是|不再是).{0,16}?(而是|是)"),
]

_REASON_PATTERNS = [
    re.compile(r"(因为|(?:关注)?理由(?:是|为|[:：]|改成|改为|换为)|原因是|看好|担心|觉得|考虑到)\s*([^，。；！？\n]+)"),
]

_UNKNOWN_PATTERNS = [
    (re.compile(r"延期.{0,6}\d+\s*(个月|月)"), "延期阈值条件尚未定义，本版不支持"),
    (re.compile(r"(跌|涨).{0,4}\d+\s*%"), "价格阈值条件不在本版范围"),
    (re.compile(r"(里程碑|进度.{0,4}\d+\s*%)"), "泛化里程碑条件尚未定义"),
]

_CORRECT_HINT = re.compile(r"(改成|改为|纠正|修正|变更|换为|不是.{0,12}而是|我关心的是|应该是)")
_CREATE_REQUEST = re.compile(r"^(?:(?:请|麻烦|帮我|请帮我|我想|我想要|另外|再)[，,\s]*)*(?:盯住|盯|跟踪|关注(?!理由|条件|问题)|(?:建立|新增|新建)关注)")
_REASON_EDIT = re.compile(r"(?:关注)?理由\s*(?:改成|改为|换为|纠正为|修正为|变更为|不是|并非)")

# 明确动作：本版不能把"已看/延后/停止/查看"都理解成新建关注
_ACTION_INTENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(已看|看过了|知道了|收到|处理一下)$|已看|看过了"), "handle_notification"),
    (re.compile(r"(延后|稍后|等一下|半小时|30\s*分钟|30分钟)"), "handle_notification"),
    (re.compile(r"(停止|不用盯了|不用跟了|取消关注|别盯了|暂停这个)"), "handle_notification"),
    (re.compile(r"(查看|看看|什么情况|进展如何|现在怎样|我关注的项目|我关注的)"), "query_context"),
]

# 澄清问答：单独一句"正式投产"/"收入证据"就是在回答上一条澄清问题
_ANSWER_PATTERNS: list[tuple[re.Pattern[str], ConditionMode]] = [
    (re.compile(r"(正式投产|投产)"), ConditionMode.PRODUCTION),
    (re.compile(r"(收入|营收|贡献)"), ConditionMode.INCOME_EVIDENCE),
]

_REMINDER = re.compile(r"提醒|通知|告诉我|告知|叫我|提示我|跟我说")
_MODE_WORDS = {ConditionMode.PRODUCTION: re.compile(r"投产"),
               ConditionMode.INCOME_EVIDENCE: re.compile(r"收入|营收")}
_QUOTED_TEXT = re.compile(r'''“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"|'[^']*' ''', re.X)
_SELECTION = re.compile(r"(?:条件(?:是|选|设为|改为|改成)|改成|改为|换为|而是)(.+)")
_REMINDER_DENIAL = re.compile(r"(?:不(?:要|再|用|必|需|想)?|别|无需|不能|并非)(?:再|先|提前|马上|立即|随便|就|也)?\s*$")
_EVENT_REJECTION = re.compile(r"(?:不是|并非|不要|别|不用|无需|不想|不再|不在)(?:(?:在|等|当|一|有|了|出现|拿到|该项目|项目|这条产线|产线|已经|已|正式|营业|明确|实现|的)\s*){0,8}$")
_EVENT_ABSENCE = re.compile(r"(?:没有|没|尚未|并未|未|尚无|无|不(?!是|要|用|再|必|想|需)|非)(?:(?!投产|收入|营收).){0,8}$")
_EVENT_MISSING = re.compile(r"^(?:证据|数据|金额|数额|额)?(?:(?:为|是|等于|仅为|仅有|只有|实现(?:了)?)?\s*(?:零|0(?:\.0+)?)(?![\d.])|.{0,3}(?:缺失|缺乏|不存在|尚无|没有|未实现|未产生))")
_EVIDENCE_SCOPE = re.compile(r"公司(?:整体)?(?:营业)?(?:收入|营收)|(?:预测|预计|计划).{0,4}(?:收入|投产)|试生产|结项|可使用状态")
_EVIDENCE_EXCLUSION = re.compile(r"(?:不要|别|不用|不能|不应|不得).{0,3}(?:拿|用|把|依据|采用|算|当)|不是(?:公司|预测|预计|计划|试生产)")
_CLAUSE_BREAK = re.compile(r"[，,。；;！？!?\n]|(?:但是|但|不过)|(?=而是)|(?=(?:不要|别|不用|不能|不应|不得).{0,3}(?:拿|用|把|依据|采用|算|当))")
_ATTENTION = re.compile(r"^(?:请|也|一定|记得|千万)?(?:别忘(?:了)?|不要忘(?:了|记)?|别忽略|不要忽略)\s*")
_AMOUNT_THRESHOLD = re.compile(r"(?:收入|营收)(?:金额|数额|额)?\s*(?:超过|超出|达到|高于|大于|至少|不少于|不低于|低于|小于|不足|增长|下降)\s*\d+(?:[.,]\d+)*")
_QUESTION_CUE = re.compile(r"能否|是否|有没有|何时|什么时候|想知道|想了解|想弄清|想搞清|关心的是|问题(?:是|为|改成|改为|换为|[:：])|[?？]")
_REASON_DENIAL = re.compile(r"(?:不是|并非|没有|没|未曾|未|不|别|不要|不用|无需|不再)(?:把|将)?\s*$")
_REPORTED_REASON = re.compile(r"引用|转述|(?:有人|有(?:一)?位用户)(?:说|表示|认为)|(?:他|她|他们|对方)(?:说|表示|认为)|写的是")
_SELF_REASON_RETURN = re.compile(r"^(?:(?:而|至于)(?:我们|我)|(?:我们|我)自己)")
_PERSONAL_ATTENTION = re.compile(
    r"((?:我们|我)(?:自己)?(?:更|尤其|主要|特别|一直|持续)?(?:关心|在意)(?:的是)?)\s*([^，。；！？\n]+)")
_MULTIPLE_ATTENTION_SUBJECTS = re.compile(
    r"(?:两个|两条|多个|所有|全部)(?:项目|产线)|(?:项目|产线).{0,30}(?:和|与|及|以及).{0,30}(?:项目|产线)|"
    r"[一二三四五六七八九十\d]+期.{0,8}(?:和|与|及|以及).{0,8}[一二三四五六七八九十\d]+期")
UNSUPPORTED_REMINDER_REASON = "本版只支持已正式投产或已实现项目收入的正向证据，不支持负向、缺失或零值提醒"


def _brief_condition(text: str) -> ConditionMode | None:
    text = re.sub(r"^(?:(?:我关心的是|我要的是|只按|就按|按|选择|选|就是)\s*)+", "", text.strip())
    if re.fullmatch(r"(?:正式)?投产(?:时|后|之后|以后|的时候)?", text):
        return ConditionMode.PRODUCTION
    if re.fullmatch(r"(?:有了?|出现|拿到)?(?:项目|该项目|这条产线|产线)?(?:营业)?(?:收入(?:证据|贡献)?|营收)(?:证据)?", text):
        return ConditionMode.INCOME_EVIDENCE
    return None


def _reason_in_clause(clause: str) -> tuple[bool, tuple[str, str] | None]:
    """是否处于原因表述，以及其中获用户肯定的原话；原因内部负面内容不等于否定原因关系。"""
    match = next((match for pattern in _REASON_PATTERNS if (match := pattern.search(clause))), None)
    personal = _PERSONAL_ATTENTION.search(clause)
    if personal and (not match or personal.start() < match.start()):
        obj = personal.group(2).strip()
        brief = re.sub(r"^(?:它的|该项目的?|这个项目的?|这条产线的?)", "", obj)
        if (_QUESTION_CUE.search(obj) or _REMINDER.search(obj) or _AMOUNT_THRESHOLD.search(obj)
                or _brief_condition(brief) or re.match(r"(?:它们|这些项目|各项目)", obj)):
            return False, None  # 问题、提醒和阈值仍交给各自入口，不能借理由吞掉。
        match = personal
    if not match:
        return False, None
    prefix = clause[:match.start()].strip()
    scope = re.sub(r"(?:我们|我)$", "", prefix).strip()
    if _QUESTION_CUE.search(prefix):
        return False, None  # “你想知道是否因为…”是在提问，没有声明当前理由。
    if _REASON_DENIAL.search(scope) or _REPORTED_REASON.search(prefix):
        return True, None
    introduced = match.group(1).startswith(("因为", "理由", "关注理由", "原因"))
    if not (not prefix or prefix.endswith("我") or scope in ("而是", "只是", "也", "还", "主要是")
            or introduced or match is personal and prefix in ("而", "至于")):
        return False, None
    if _REMINDER.search(match.group(0)):
        return True, None  # 原因与提醒尚未分开，不把整段猜成理由。
    value = match.group(2) if "理由" in match.group(1) else match.group(0)
    return True, (value, match.group(0))


def _reason_candidates(text: str) -> list[tuple[str, str, int]]:
    """发现有限原因关系，保留原文位置；发现词表不决定模型候选的写权。"""
    reasons = []
    quoted = [(match.start(), match.end()) for match in _QUOTED_TEXT.finditer(text)]
    start = 0
    reported_scope = False
    after_contrast = False
    for stop in [match.start() for match in _CLAUSE_BREAK.finditer(text)] + [len(text)]:
        raw = text[start:stop]
        clause = raw.strip()
        offset = start + len(raw) - len(raw.lstrip())
        if _SELF_REASON_RETURN.match(clause):
            reported_scope = False
        _, found = _reason_in_clause(clause)
        if after_contrast and found:
            own = re.match(r"(?:我们|我)(?:自己)?", clause)
            if own and clause.find(found[1]) <= own.end():
                reported_scope = False
        if found and _PERSONAL_ATTENTION.fullmatch(found[1]) and _MULTIPLE_ATTENTION_SUBJECTS.search(text):
            found = None
        reporter = next((m for m in _REPORTED_REASON.finditer(clause)
                         if not any(left <= offset + m.start() < right for left, right in quoted)), None)
        if (reporter and reporter.start() < (clause.find(found[1]) if found else len(clause))
                and not _REASON_DENIAL.search(clause[:reporter.start()])):
            reported_scope = True
        cause = re.search(r"(?:由于|出于)\s*(.+)", clause)
        if cause and not (found and _PERSONAL_ATTENTION.fullmatch(found[1])
                          and clause.find(found[1]) < cause.start()):
            found = None  # 外层原因关系支配其中“看好/担心”等内容，不能绕过否定。
            prefix = clause[:cause.start()].strip()
            tail = text[stop:]
            # 原因补语必须明确连接用户关注动作，不能把公司事实或任意出处当理由。
            focus = r"(?:我|我们)(?:想|要|需要|会|希望)?(?:持续|继续|长期)?(?:关注|跟踪|盯住|留意)"
            linked = (re.match(r"^[，,\s]*(?:(?:所以|因此)[，,\s]*)?" + focus, tail)
                      or re.fullmatch(focus + r"(?:它|这个项目|该项目)?", prefix)
                      or re.fullmatch(r"(?:关注)?理由(?:是|为|改成|改为|换为|[:：])", prefix))
            if (linked and not _REASON_DENIAL.search(prefix)
                    and not _REPORTED_REASON.search(prefix) and not _QUESTION_CUE.search(prefix)
                    and not _REMINDER.search(cause.group(0))):
                found = (cause.group(1), cause.group(0))
        if found and not reported_scope:
            value, span = found
            at = offset + clause.find(span)
            if (not any(left < at + len(span) and at < right for left, right in quoted)
                    and text[stop:stop + 1] not in ("?", "？")):
                reasons.append((value, span, at))
        boundary = _CLAUSE_BREAK.match(text, stop)
        after_contrast = bool(boundary and re.fullmatch(r"但是|但|不过", boundary.group()))
        if boundary and re.fullmatch(r"[。！？!?\n]", boundary.group()):
            reported_scope = False  # 逗号/分号承接转述；转折还需本人自述，不作全局否定。
        start = boundary.end() if boundary else stop
    return reasons


def _ground_reason(value: str, span: str, text: str,
                   candidates: list[tuple[str, str, int]]) -> tuple[str, str] | None:
    """完整补语及唯一原文出处才准入；出现过的任意子串不能充当关注原因。"""
    if not value:
        return None
    source = span or value
    if text.count(source) != 1 or source.count(value) != 1:
        return None
    value_at = text.index(source) + source.index(value)
    for complete, original, at in candidates:
        forms = {complete, re.sub(r"^(?:因为|由于|出于)\s*", "", complete)}
        if original.startswith(("因为", "由于", "出于")):
            forms.add(original)
        personal = _PERSONAL_ATTENTION.fullmatch(original)
        if personal:
            forms.update((re.sub(r"^(?:我们|我)", "", original), personal.group(2).strip()))
        if value in forms and value_at == at + original.index(value):
            return value, source
    return None


_UNKNOWN_AMOUNT = re.compile(r"(?P<op>超过|超出|高于|大于|达到|至少|不少于|不低于|低于|小于|不足)\s*"
                             r"(?P<number>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>亿元|万元|元)")
_UNKNOWN_REVENUE = re.compile(r"(?:项目)?(?:(?:营业)?收入|营收)(?:金额|数额|额)?\s*" + _UNKNOWN_AMOUNT.pattern)


def _unknown_amount_key(item: UnknownCondition) -> tuple[tuple, str] | None:
    """仅识别单一、无其它作用域的明确收入金额阈值；其它未知要求不猜等义。"""
    source = (item.source_span or item.text).strip()
    matches = list(_UNKNOWN_REVENUE.finditer(source))
    if len(matches) != 1:
        return None
    match = matches[0]
    # 期间/另一项目/其它指标/并列要求/OR都不能被同span或同金额吞并。
    if (not re.fullmatch(r"(?:有|当|如果|该项目|项目|这条产线|产线)*", source[:match.start()].strip())
            or not re.fullmatch(r"(?:(?:时|就|才|再|后)*(?:提醒|通知|告诉)我?)?[。！!]?", source[match.end():].strip())):
        return None
    if item.text.strip() != source:
        partial = _UNKNOWN_AMOUNT.fullmatch(item.text.strip())
        whole = _UNKNOWN_REVENUE.fullmatch(item.text.strip())
        if not partial and not whole:
            return None
        candidate = partial or whole
        if candidate.groupdict() != match.groupdict():
            return None
    operator = {"超过": ">", "超出": ">", "高于": ">", "大于": ">",
                "达到": ">=", "至少": ">=", "不少于": ">=", "不低于": ">=",
                "低于": "<", "小于": "<", "不足": "<"}[match.group("op")]
    amount = Decimal(match.group("number").replace(",", "")) * {
        "亿元": Decimal(10000), "万元": Decimal(1), "元": Decimal("0.0001")}[match.group("unit")]
    return ("project_income_amount", operator, amount, "CNY"), match.group(0)


def unknown_condition_groups(items: list[UnknownCondition], *, source_text: str = "",
                             source_turns: Sequence[str] = ()) -> list[list[UnknownCondition]]:
    """每轮出处独立核对；相同绑定草稿的复述不是同轮多主体歧义。"""
    parsed = [_unknown_amount_key(item) for item in items]
    turns = []
    for text in source_turns or [source_text]:
        # 删除询问/命令是对旧要求的引用，不增加一个新金额约束。
        clauses = [part.strip() for part in _CLAUSE_BREAK.split(text)
                   if part.strip() and not re.search(r"删除|删掉|去掉|移除", part)]
        turns.append((text, "\n".join(clauses), [(clause, _unknown_amount_key(
            UnknownCondition(text=clause, source_span=clause))) for clause in clauses]))
    keys = []
    for index, item in enumerate(items):
        source = item.source_span or item.text
        remainder = source.replace(item.text, "", 1) if source.count(item.text) == 1 else source
        wrapper = re.fullmatch(r"(?:有|当|如果|时|就|才|再|后|也|提醒|通知|告诉|我|[。！!，,\s])*", remainder)
        key = (("amount", parsed[index][0]) if parsed[index] else
               ("text", item.text, "" if wrapper else source))
        if parsed[index] and any(text for _, text, _ in turns):
            origins = [[(clause, value) for clause, value in clauses if source in clause]
                       for _, _, clauses in turns]
            found = [origin for origin in origins if origin]
            # 逐轮必须唯一且同义；不同项目/期间或同轮多处不能借窄span合并。
            if not found or any(len(origin) != 1 or not origin[0][1]
                                or origin[0][1][0] != parsed[index][0] for origin in found):
                key += (tuple(tuple(clause for clause, _ in origin) for origin in found), index)
        keys.append(key)
    for index, item in enumerate(items):
        short = item.text.strip()
        source = (item.source_span or short).strip()
        if (parsed[index] or not (_UNKNOWN_AMOUNT.fullmatch(short) or _UNKNOWN_REVENUE.fullmatch(short))
                or source.count(short) != 1 or len(list(_UNKNOWN_AMOUNT.finditer(source))) != 1):
            continue
        candidates = []
        for original, text, clauses in turns:
            if short not in text or source not in original:
                continue
            turn_candidates = []
            # 宽片段可含公司/项目原话，但必须真实且唯一，不能借另一位置的同额。
            if text.count(short) == 1 and original.count(source) == 1:
                at = original.index(source) + source.index(short)
                for other, full in enumerate(items):
                    full_source = full.source_span or full.text
                    if (not parsed[other] or full_source.count(short) != 1
                            or text.count(full_source) != 1 or original.count(full_source) != 1):
                        continue
                    origin = next((value for clause, value in clauses if full_source in clause), None)
                    if (original.index(full_source) + full_source.index(short) == at and origin
                            and origin[0] == parsed[other][0]):
                        turn_candidates.append(keys[other])
            # 任何出现轮次无法绑定时都保留要求，不能借旧收入出处吞新利润要求。
            if not turn_candidates:
                candidates = []
                break
            candidates.extend(turn_candidates)
        if candidates and all(key == candidates[0] for key in candidates):
            keys[index] = candidates[0]
    groups: dict[tuple, list[UnknownCondition]] = {}
    for key, item in zip(keys, items):
        groups.setdefault(key, []).append(item)
    return list(groups.values())


def merge_unknown_conditions(items: list[UnknownCondition], *, source_text: str = "",
                             source_turns: Sequence[str] = ()) -> list[UnknownCondition]:
    """理解及草稿续接共用；只合并可证明的同约束，保留完整原文出处。"""
    return [_unknown_group_representative(group) for group in unknown_condition_groups(
        items, source_text=source_text, source_turns=source_turns)]


def _unknown_group_representative(group: Sequence[UnknownCondition]) -> UnknownCondition:
    """已证明同组后统一展示及删除标签，不重新按无上下文规则拆组。"""
    for item in group:
        parsed = _unknown_amount_key(item)
        if parsed:
            return item.model_copy(update={"text": parsed[1]})
    return group[0]


def _condition_requests(text: str, *, answer_context: bool = False) -> tuple[set[ConditionMode], set[ConditionMode], list[UnknownCondition]]:
    """有限语法：标点/转折/证据使用命令分句；各句绑定事件、提醒及否定对象。

    支持明确提醒、关注动作、问题、条件选择及绑定短答；其它表达不猜测模式。
    """
    supported: set[ConditionMode] = set()
    negated: set[ConditionMode] = set()
    unsupported: list[UnknownCondition] = []
    reasons = _reason_candidates(text)
    for raw in _CLAUSE_BREAK.split(text):
        clause = _QUOTED_TEXT.sub("", raw).strip().removeprefix("补充回答：")
        if re.search(r"删除|删掉|去掉|移除", clause):
            continue  # 删除对象里的“收入/阈值”不是新增提醒；这里只排除误抽，不授删除权。
        if (_reason_in_clause(clause)[0] or any(span in clause for _, span, _ in reasons)) and not _REMINDER.search(clause):
            continue
        if _EVIDENCE_EXCLUSION.search(clause) and _EVIDENCE_SCOPE.search(clause):
            continue
        attention = bool(_ATTENTION.match(clause))
        clause = _ATTENTION.sub("", clause)
        reminder = _REMINDER.search(clause)
        selection = _SELECTION.search(clause)
        brief = _brief_condition((selection.group(1) if selection else clause).strip().rstrip("。！! "))
        words = {mode: list(pattern.finditer(clause)) for mode, pattern in _MODE_WORDS.items()}
        rejected = bool(reminder and _REMINDER_DENIAL.search(clause[:reminder.start()]))
        requested = bool(reminder or attention or selection or answer_context
                         or _AMOUNT_THRESHOLD.search(clause) and supported
                         or any(pattern.search(clause) for pattern, _ in _COND_PATTERNS))
        if not any(words.values()):
            if rejected:
                supported.clear()
                negated.update(_MODE_WORDS)
            continue
        for mode, mentions in words.items():
            if not mentions:
                continue
            relation_denial = any(_EVENT_REJECTION.search(clause[:match.start()]) for match in mentions)
            absent = any(_EVENT_ABSENCE.search(clause[:match.start()])
                         or _EVENT_MISSING.search(clause[match.end():]) for match in mentions)
            if absent:
                # “没收入先不用提醒”没有提出负向提醒，也不否定随后正向收入条件。
                if requested and not rejected and not relation_denial:
                    unsupported.append(UnknownCondition(text=raw.strip(), source_span=raw.strip(), reason=UNSUPPORTED_REMINDER_REASON))
                continue
            if rejected or relation_denial:
                supported.discard(mode)
                negated.add(mode)
                continue
            if requested and _EVIDENCE_SCOPE.search(clause):
                unsupported.append(UnknownCondition(text=raw.strip(), source_span=raw.strip(),
                                                     reason="本版条件需要项目已实现收入或正式投产，不能改用公司整体口径、预测或试生产"))
                continue
            if requested and _AMOUNT_THRESHOLD.search(clause):
                unsupported.append(UnknownCondition(text=raw.strip(), source_span=raw.strip(),
                                                     reason="本版不支持收入金额或增长阈值，不能把阈值要求改成有任意项目收入即提醒"))
            if reminder or attention or brief == mode and (answer_context or selection) or any(
                    pattern.search(clause) for pattern, candidate in _COND_PATTERNS if candidate == mode):
                supported.add(mode)
    return supported, negated, unsupported


def explicit_condition_modes(text: str, *, answer_context: bool = False) -> tuple[set[ConditionMode], set[ConditionMode]]:
    supported, negated, _ = _condition_requests(text, answer_context=answer_context)
    return supported, negated


def validate_user_condition(u: UnderstandingResult, text: str, *, answer_context: bool = False) -> UnderstandingResult:
    """理解入口和草稿业务入口共用，直接伪造模型候选也不能绕过。"""
    checked = u.model_copy(deep=True)
    if _pure_unknown_removal(text):
        checked.drop_unknown_conditions = True
        checked.condition = None
        checked.reason = checked.reason_source_span = ""
        checked.question = checked.question_source_span = ""
        checked.negated_conditions = []
        checked.unknown_conditions = []
        checked.explicit_patch = []
        return checked
    supported, _, unsupported = _condition_requests(text, answer_context=answer_context)
    # 本轮新附加条件也须有用户出处；旧合法要求由草稿持久合并，不靠模型重复。
    clauses = [clause.strip() for clause in _CLAUSE_BREAK.split(_QUOTED_TEXT.sub("", text)) if clause.strip()]
    reason_spans = _reason_candidates(text)
    # 明确原话能定位才保存；短答重复旧理由不授权写入，既有理由由草稿自身保留。
    grounded_reason = _ground_reason(checked.reason, checked.reason_source_span, text, reason_spans)
    if (not grounded_reason and len(reason_spans) == 1
            and (not checked.reason or _PERSONAL_ATTENTION.fullmatch(reason_spans[0][1]))):
        grounded_reason = _ground_reason(*reason_spans[0][:2], text, reason_spans)
    checked.reason, checked.reason_source_span = grounded_reason or ("", "")
    grounded_unknown = []
    for item in checked.unknown_conditions:
        spans = [span for span in (item.source_span, item.text) if span and span in text]
        matching = [clause for clause in clauses if any(span in clause for span in spans)]
        if matching and not all(re.search(r"删除|删掉|去掉|移除", clause)
                                or ((_reason_in_clause(clause)[0] or any(span in clause for _, span, _ in reason_spans))
                                 and not _REMINDER.search(clause))
                                or (_EVIDENCE_EXCLUSION.search(clause) and _EVIDENCE_SCOPE.search(clause))
                                for clause in matching):
            grounded_unknown.append(item)
    checked.unknown_conditions = merge_unknown_conditions(grounded_unknown + unsupported, source_text=text)
    if checked.condition and checked.condition.mode and supported != {checked.condition.mode}:
        checked.condition = ConditionProposal(mode=None, raw_text=checked.condition.raw_text,
                                             source_span=checked.condition.source_span, supported=False,
                                             unsupported_reason=unsupported[0].reason if unsupported else "本轮原话未明确支持唯一提醒条件，请确认正式投产或项目收入证据")
    checked.explicit_patch = [patch for patch in checked.explicit_patch
                              if patch.field != "condition" or supported == {patch.after}
                              or checked.condition and checked.condition.mode in supported]
    def grounded_question(value: str, span: str) -> bool:
        for clause in clauses:
            if (not _QUESTION_CUE.search(clause) or _reason_in_clause(clause)[0]
                    or any(span in clause for _, span, _ in reason_spans)):
                continue
            aligned = all(not pattern.search(value) or pattern.search(clause) for pattern in _MODE_WORDS.values())
            if aligned and (value in clause or span and span in clause and _QUESTION_CUE.search(span)):
                return True
        return False
    if checked.question and not grounded_question(checked.question, checked.question_source_span):
        checked.question = ""
        checked.question_source_span = ""
    checked.explicit_patch = [patch for patch in checked.explicit_patch
                              if (patch.field != "question" or grounded_question(patch.after, patch.source_span))
                              and (patch.field != "reason" or _ground_reason(patch.after, patch.source_span, text, reason_spans))]
    for patch in checked.explicit_patch:
        if patch.field == "reason":
            patch.after, patch.source_span = _ground_reason(patch.after, patch.source_span, text, reason_spans)
    return checked

# 明确要求删掉不支持的附加条件
_DROP_UNKNOWN = re.compile(r"(删除|去掉|移除|不要|不用|先不).{0,10}(延期条件|附加条件|那个条件|条件)")


def watch_action_command(text: str) -> tuple[str, str, str] | None:
    """完整明确的事项命令；疑问、引用、否定或额外说明不能取得执行权。"""
    commands = {
        "stop": ("停止这个事项", "停止这条关注", "停止这个关注", "停止关注", "停止跟踪",
                 "取消关注", "暂停这个事项", "暂停这个", "不用盯了", "不用跟了", "别盯了", "停止"),
        "resume": ("恢复这个事项", "恢复这条关注", "恢复这个关注", "恢复关注", "恢复跟踪", "恢复"),
    }
    text = (text or "").strip()
    leading = r"(?:(?:好的|好|请|帮我|麻烦)[，,\s]*)*"
    binding = r"(?:\s+(?P<binding>(?:watch=)?watch_[0-9a-f]+|notif_[0-9a-f]+))?"
    for action, phrases in commands.items():
        match = re.fullmatch(leading + "(?:" + "|".join(map(re.escape, phrases)) + ")"
                             + binding + r"[。！!\s]*", text)
        if match:
            value = (match.group("binding") or "").removeprefix("watch=")
            kind = "notification" if value.startswith("notif_") else "watch"
            if action == "resume" and kind == "notification":
                return None
            return action, kind, value
    return None


def unknown_removal_command(text: str, patch: dict[str, str] | None = None,
                            sources: dict[str, str] | None = None) -> str | None:
    """消费完整删除请求，或明确字段修改 + 删除请求，返回用户指明的对象。

    对象仍由业务层与真实保存的要求匹配；模型的drop布尔值本身不授予删除权。
    """
    text = (text or "").strip().rstrip("。！! ")
    parts = [part.strip() for part in re.split(
        r"[，,；;]|(?:并且|并|同时)(?=删除|删掉|去掉|移除)", text) if part.strip()]
    if not parts:
        return None
    patch, sources = patch or {}, sources or {}
    selected = None
    for part in parts:
        remove = re.fullmatch(r"(?:(?:好的|好|请|帮我|麻烦|并|同时|只|仅|仅仅)\s*)*"
                              r"(?:删除|删掉|去掉|移除|不要|不用)(?P<object>[^？?\"'“”‘’]+)", part)
        if remove:
            if selected is not None:
                return None
            selected = remove.group("object").strip()
            if re.search(r"[吗么]|怎么|如何|是否|能否|能不能|可不可以", selected) or \
                    re.match(r"(?:删除|删掉|去掉|移除|执行|引用|确认|不|别)", selected):
                return None
            continue
        if selected is not None and re.fullmatch(r"(?:保留|保持).+条件(?:不变)?", part):
            if any(word in selected for word in ("全部", "所有")):
                return None  # 又要求全部删除又要求保留：澄清，不能猜测。
            continue
        change = re.fullmatch(r"(?:把)?(?P<field>理由|问题|条件|提醒条件)?"
                              r"(?:改成|改为|换为)(?P<value>.+)", part)
        if change and selected is None:
            field = {"理由": "reason", "问题": "question"}.get(change.group("field"), "condition")
            value = change.group("value").strip()
            if field in patch and value in (str(patch[field]), sources.get(field, "")):
                continue
        return None
    return selected


def _pure_unknown_removal(text: str) -> str | None:
    """完整删除动作；“不要投产就提醒/不用盯了”仍走条件否定或停止语义。"""
    selector = unknown_removal_command(text)
    if selector and (re.match(r"(?:(?:好的|好|请|帮我|麻烦|只|仅|仅仅)\s*)*(?:删除|删掉|去掉|移除)", text.strip())
                     or selector.endswith(("条件", "要求"))):
        return selector
    return None

# 多目标范围
_MULTI_TARGET = re.compile(r"(两个|两个都|都改成|都改为|全部|所有|批量|两)")


def heuristic_understanding(user_text: str) -> dict[str, Any]:
    """离线解析：对任意输入重新解析，不返回预制答案。"""
    text = user_text
    # 只解析最后一段"用户原话"：补充草稿的提示词里会先引用旧草稿的原话，
    # 必须用最后一次出现的位置，否则旧原话会被当成本次输入
    marker = "用户原话："
    if marker in text:
        text = text.rsplit(marker, 1)[1].strip()
    out: dict[str, Any] = {
        "intent": "create_watch", "company_ref": "", "project_ref": "",
        "question": "", "question_source_span": "", "reason": "", "reason_source_span": "",
        "condition": {"mode": None, "raw_text": "", "source_span": ""},
        "negated": [], "unknown": [], "explicit_patch": [],
        "target_watch_hint": "", "clarification_question": "",
    }

    if _pure_unknown_removal(text):
        out["drop_unknown_conditions"] = True
        return out

    if _MULTI_TARGET.search(text) and unknown_removal_command(text) is None:
        out["multi_target"] = True
    if _DROP_UNKNOWN.search(text):
        out["drop_unknown_conditions"] = True

    intent_text = text
    if _CREATE_REQUEST.match(text):
        # 明确新建请求中的原因转折不是修改已有关注；显式字段修改仍参与意图判断。
        intent_text = "，".join(clause for clause in _CLAUSE_BREAK.split(text)
                               if not _reason_in_clause(_QUOTED_TEXT.sub("", clause).strip())[0]
                               or _REASON_EDIT.search(clause))
    if _CORRECT_HINT.search(intent_text):
        out["intent"] = "correct_watch"
    else:
        # 动作类意图优先于新建：否则"停止这个事项"会被当成新建关注
        for pat, intent in _ACTION_INTENTS:
            if pat.search(intent_text):
                out["intent"] = intent
                break

    # 否定：优先识别"不是X（而是Y）"
    for pat in _NEG_PATTERNS:
        m = pat.search(text)
        if m:
            out["negated"].append({"text": m.group(0), "source_span": m.group(0)})
            break

    # 条件：取最后一个命中的模式（后出现的通常是纠正后的新条件）
    for pat, mode in _COND_PATTERNS:
        m = pat.search(text)
        if m:
            out["condition"] = {"mode": mode.value, "raw_text": m.group(0), "source_span": m.group(0)}
            break

    # 澄清回答：单独一句"正式投产"/"有收入证据"是在回答上一条待确认问题
    if not out["condition"]["mode"]:
        for pat, mode in _ANSWER_PATTERNS:
            m = pat.search(text)
            if m:
                out["condition"] = {"mode": mode.value, "raw_text": m.group(0), "source_span": m.group(0)}
                break

    # 若否定里含"投产"而条件仍是 production，则改判收入
    if out["negated"] and "投产" in out["negated"][0]["text"]:
        if re.search(r"收入|营收|贡献", text):
            out["condition"] = {"mode": "income_evidence",
                                "raw_text": out["negated"][0]["text"], "source_span": out["negated"][0]["text"]}

    reasons = _reason_candidates(text)
    if len(reasons) == 1:
        out["reason"], out["reason_source_span"] = reasons[0][:2]

    for pat, why in _UNKNOWN_PATTERNS:
        m = pat.search(text)
        if m:
            out["unknown"].append({"text": m.group(0), "source_span": m.group(0), "reason": why})

    if out["intent"] == "correct_watch":
        if out["condition"]["mode"]:
            out["explicit_patch"].append({
                "field": "condition", "before": "", "after": out["condition"]["mode"],
                "source_span": out["condition"]["source_span"]})
        if re.search(r"(我关心的是|想弄清楚|想搞清)", text):
            m = re.search(r"(我关心的是|想弄清楚|想搞清)\s*([^，。；！？]{2,40})", text)
            if m:
                out["explicit_patch"].append({
                    "field": "question", "before": "", "after": m.group(2), "source_span": m.group(0)})
        if _REASON_EDIT.search(text):
            if len(reasons) == 1:
                value, span = reasons[0][:2]
                out["explicit_patch"].append({"field":"reason", "before":"", "after":value, "source_span":span})
    return out


def understand(client, user_text: str, registry: SubjectRegistry,
               watch_summaries: list[dict[str, str]] | None = None,
               memory_snippets: list[dict[str, Any]] | None = None,
               pending_clarification: dict[str, str] | None = None) -> UnderstandingResult:
    payload = client.complete_json(
        UNDERSTAND_SYSTEM,
        build_understand_prompt(user_text, registry, watch_summaries, memory_snippets,
                                pending_clarification),
    )
    result = validate_user_condition(parse_understanding(payload, registry, user_text), user_text,
                                     answer_context=bool(pending_clarification))
    if pending_clarification and result.intent == Intent.CORRECT_WATCH:
        # --draft把本轮绑定到待补充草稿。“我关心的是收入”等自然回答不应
        # 绕到已有关注的纠正入口；主体能否改变仍由草稿业务准入核对。
        result.intent = Intent.CREATE_WATCH
    return result
