"""披露事实抽取：原文 -> 候选事实。

抽取结果一律是 candidate，必须经业务证据校验（原文可定位、项目归属、时间语义）
才能参与规则判断。模型不能把候选直接标成已核实。
"""
from __future__ import annotations

import difflib
import json
import math
import re
import time
from typing import Any

from .deadline import accepts_timeout
from .models import (
    Document,
    EventType,
    Fact,
    IncomeAssertion,
    StatementType,
    VerificationStatus,
)
from .ids import new_id
from .registry import SubjectRegistry
from .timeutil import (annual_period_tokens, normalize_date, normalize_period,
                       signed_status_date, unsupported_period_spans)

EXTRACT_SYSTEM = """你是披露事实抽取模块（智云盒 Agent 首版）。

从上市公司公告/定期报告正文中抽取与"项目投产"和"项目收入"有关的事实，供后续核对。

event_type 取值：
 formal_production 正式投产 | trial_production 试生产 | usable_state 达到可使用状态 |
 project_completed 项目结项 | construction_cancelled 取消或终止建设 |
 planned_production 计划或预计投产 | project_income 项目收入

statement_type：actual 已发生 | planned 计划中 | forecast 预测/预计数值

时间语义必须分开：
 event_date = 原文明示的事件发生日
 effective_at = 原文明示的状态截至日（如"截至2026年6月1日仍…"）
 effective_period = 收入等期间指标对应的报告期（全年 YYYY，如2025；半年度2026H1；季度2026Q1-Q3等）
 只有同一收入断言明确写2025年/2025年度/2025全年/FY2025等完整年度时，才填2025。
 YTD、年初至今、月份区间、截至某日和跨年合计不是完整年度，不要截取年份填全年；
 无法唯一归期时effective_period留空。多个期间的收入须分别绑定各自的金额，不能互借。
 不要用材料发布日期代替事实发生日；没有明说就留空。
 若有董事会落款日期，且正文明确说“已于近日/近期”“现已”达到某状态，
 可把落款日记录为effective_at（截至落款时已发生），event_date仍为空；
 time_source_span原样填写落款日期。不得从计划、历史回顾或网页发布日期这样推导。

收入事实 income_assertion：realized 原文明确已实现收入 | none 明确为零或未形成收入 | unknown 不明确。
金额 value 用数字，unit 用"万元"或"亿元"；原文只说已实现收入但没给金额时 value 留空，不要填 0。

抽取范围只限上述event_type。project_income只抽原文明示的营业收入、销售收入或收入事实。
净利润、扣非净利润、毛利/毛利率、预计效益及未明确为收入指标的实际效益，都不是收入；不得改写或映射成project_income。
没有支持上述事件或收入事实时输出{"facts":[]}；不要为利润、效益或增速描述补推收入事实。原文明示已实现收入但未披露金额的事实仍保留，value留空。
note只写必要口径（如金额未披露、期间不明），无必要则留空；不要写指标映射、归属推理、核验结论或长篇分析。

必须给出 source_span：原文中支持该事实的完整句子或片段（原样照抄，不要改写）。
project_ref 填该句所指的是哪个项目（用下面的 id）；整句没有提到任何项目则填 doc_project。

只输出 JSON：
{"facts":[{"event_type":"","statement_type":"","event_date":"","effective_at":"",
"effective_period":"","metric":"","income_assertion":"","value":0,"unit":"",
"source_span":"","time_source_span":"","project_ref":"","note":""}]}
"""

DOC_BEGIN = "<<<DOCUMENT>>>"
DOC_END = "<<<END DOCUMENT>>>"
MODEL_CHUNK_CHARS = 6000
MODEL_CHUNK_OVERLAP = 600
# 同时约束检查点结构与抽取语义；提示范围变化后不复用旧候选前缀。
CHECKPOINT_VERSION = 3


class ExtractionResult(list[Fact]):
    """候选列表及本次原文读取覆盖；完整性不代表模型语义零遗漏。"""

    def __init__(self, facts: list[Fact], coverage: dict[str, Any],
                 checkpoint: dict[str, Any]) -> None:
        super().__init__(facts)
        self.coverage = coverage
        self.checkpoint = checkpoint


def _chunk_spans(length: int, chunk_chars: int = MODEL_CHUNK_CHARS,
                 overlap: int = MODEL_CHUNK_OVERLAP) -> list[list[int]]:
    spans: list[list[int]] = []
    start = 0
    while start < length:
        end = min(length, start + chunk_chars)
        spans.append([start, end])
        if end == length:
            break
        start = end - overlap
    return spans


def _deduplicate(facts: list[Fact]) -> list[Fact]:
    unique = {}
    for fact in facts:
        key = (fact.project_id, fact.event_type, fact.statement_type, fact.event_date,
               fact.effective_at, fact.effective_period, fact.income_assertion,
               fact.value, fact.unit, fact.source_span)
        unique.setdefault(key, fact)
    return list(unique.values())


def _parse_amount(raw: str) -> float | None:
    raw = raw.replace(",", "").strip()
    try:
        return float(raw)
    except ValueError:
        return None


class ExtractionService:
    def __init__(self, client, registry: SubjectRegistry, *,
                 chunk_chars: int = MODEL_CHUNK_CHARS,
                 overlap: int = MODEL_CHUNK_OVERLAP, min_chunk_chars: int = 1200) -> None:
        if not 0 <= overlap < chunk_chars:
            raise ValueError("原文分块长度必须大于重叠长度，重叠长度不能为负")
        self.client = client
        self.registry = registry
        self.chunk_chars = chunk_chars
        self.overlap = overlap
        self.min_chunk_chars = max(overlap + 1, min(min_chunk_chars, chunk_chars))

    def extract(self, doc: Document, watch_project_id: str = "", *,
                timeout: float | None = None,
                checkpoint: dict[str, Any] | None = None) -> ExtractionResult:
        started = time.monotonic()
        model = f"{self.client.name}:{getattr(self.client, 'model', '')}"
        identity = {"doc_hash": doc.document_hash,
                    "project_id": watch_project_id or doc.project_id, "model": model}
        offline = self.client.name == "heuristic"
        plan = ([[0, len(doc.content)]] if doc.content else []) if offline else _chunk_spans(
            len(doc.content), self.chunk_chars, self.overlap)
        facts, spans, plan, resume_valid = self._restore(checkpoint, identity, plan, offline=offline)
        completed_at_start = len(spans)
        initial_spans = [s[:] for s in spans]
        prior_failure = ""
        timing: dict[str, Any] = {}
        deadline: float | None = None

        def result(error: str = "", stop_reason: str = "") -> ExtractionResult:
            timing["elapsed_seconds"] = time.monotonic() - started
            if deadline is not None:
                timing["deadline_reached"] = time.monotonic() >= deadline
            complete = len(spans) == len(plan) and not error
            offset = spans[-1][1] if spans else 0
            coverage = {**identity, "complete": complete, "spans": [s[:] for s in spans],
                        "next_offset": offset, "completed_chunks": len(spans),
                        "total_chunks": len(plan), "error": error,
                        "semantic_completeness": "not_guaranteed",
                        "stop_reason": "complete" if complete else prior_failure or stop_reason or "unknown",
                        "resume_valid": resume_valid, "initial_spans": initial_spans,
                        "stop_timing": dict(timing)}
            saved = {**coverage, "version": CHECKPOINT_VERSION,
                     "chunk_chars": self.chunk_chars, "overlap": self.overlap,
                     "min_chunk_chars": self.min_chunk_chars,
                     "plan_spans": [s[:] for s in plan],
                     "offset": offset,
                     "facts": [f.model_dump(mode="json") for f in _deduplicate(facts)]}
            return ExtractionResult(_deduplicate(facts), coverage, saved)

        if len(spans) == len(plan):
            return result()
        limit = timeout
        if limit is None:
            settings = getattr(self.client, "settings", None)
            limit = getattr(settings, "request_timeout", 60.0)
        # 留下返回候选、主线程准入与保存检查点的时间；不会为每块重置时钟。
        if not math.isfinite(float(limit)):
            return result("文档抽取预算必须是有限秒数", "invalid_budget")
        deadline = started + max(0.0, float(limit)) * 0.9
        options = [
            {"id": p["id"], "name": p["name"], "company": self.registry.companies.get(p["company_id"], {}).get("name", "")}
            for p in self.registry.projects.values()
            if not doc.company_id or p["company_id"] == doc.company_id
        ]
        while len(spans) < len(plan):
            index = len(spans)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result("文档抽取预算不足，剩余原文范围尚未读取", "document_budget")
            timing = {"remaining_before_call": remaining,
                      "document_budget_seconds": max(0.0, float(limit)) * 0.9}
            start, end = plan[index]
            user = (
                f"doc_project: {doc.project_id}\n"
                f"doc_company: {doc.company_id}\n"
                f"published_at: {doc.published_at}\n"
                f"project_options: {json.dumps(options, ensure_ascii=False)}\n"
                f"document_range: [{start}, {end}) / {len(doc.content)} characters\n"
                "这是连续原文范围（相邻范围有重叠），不要假设未见部分没有事实。\n"
                "保留跨页项目称呼与正文关系；片段须连续原样照抄，不拼接远处句子。\n"
                f"{DOC_BEGIN}\n{doc.content[start:end]}\n{DOC_END}"
            )
            try:
                if offline:
                    payload = heuristic_extraction(doc, self.registry, options)
                else:
                    kwargs: dict[str, Any] = {"max_tokens": 2500}
                    if accepts_timeout(self.client.complete_json):
                        kwargs["timeout"] = remaining
                    payload = self.client.complete_json(EXTRACT_SYSTEM, user, **kwargs)
                if not isinstance(payload, dict) or not isinstance(payload.get("facts"), list):
                    raise ValueError("抽取回复必须包含 facts 列表")
                chunk_facts = self._to_facts(payload, doc, options)
            except Exception as exc:
                # ModelError 已由客户端脱敏；自定义模型只报告类型，避免回显原文或凭据。
                from .llm import ModelError, OpenAICompatClient

                middle = start + (end - start) // 2
                category = getattr(exc, "category", "")
                timing["deadline_reached"] = time.monotonic() >= deadline
                # 仅在客户端确实采用更小的剩余文档预算时，才能证明截止主导。
                request_limit = getattr(getattr(self.client, "settings", None), "request_timeout", None)
                deadline_limited = (isinstance(self.client, OpenAICompatClient)
                                    and isinstance(request_limit, (int, float))
                                    and math.isfinite(request_limit) and remaining < request_limit
                                    and accepts_timeout(self.client.complete_json))
                timing["deadline_limited"] = deadline_limited
                if (category == "request_timeout" and deadline_limited
                        and timing["deadline_reached"] and len(spans) > completed_at_start):
                    return result(f"原文范围 [{start}, {end}) 达到文档截止时间，剩余范围待续读",
                                  "document_budget")
                prior_failure = category or "extraction_error"
                stalled_timeout = category == "request_timeout" and len(spans) == completed_at_start
                if ((category == "response_truncated" or stalled_timeout)
                        and middle - start >= self.min_chunk_chars):
                    # 只拆当前失败范围；已成功前缀保留，两个新范围仍连续重叠。
                    plan[index:index + 1] = [[start, middle], [middle - self.overlap, end]]
                    if stalled_timeout:
                        # 请求已耗过一轮预算：保存更小计划，下一轮续读，不立即硬重试。
                        return result(f"原文范围 [{start}, {end}) 请求超时，已拆分连续范围待下轮读取")
                    continue
                detail = str(exc) if isinstance(exc, ModelError) else type(exc).__name__
                return result(f"原文范围 [{start}, {end}) 抽取未完成：{detail}")
            if time.monotonic() >= deadline:
                timing["deadline_reached"] = True
                return result(f"原文范围 [{start}, {end}) 返回时文档预算已用尽，结果未接收",
                              "document_budget")
            facts.extend(chunk_facts)
            spans.append([start, end])
        return result()

    def _restore(self, checkpoint: dict[str, Any] | None, identity: dict[str, str],
                 plan: list[list[int]], *, offline: bool
                 ) -> tuple[list[Fact], list[list[int]], list[list[int]], bool]:
        """只恢复同正文/项目/模型的合法前缀；损坏与旧配置从头读取。"""
        if not isinstance(checkpoint, dict):
            return [], [], plan, checkpoint is None
        try:
            if (checkpoint.get("version") != CHECKPOINT_VERSION
                    or checkpoint.get("chunk_chars") != self.chunk_chars
                    or checkpoint.get("overlap") != self.overlap
                    or checkpoint.get("min_chunk_chars") != self.min_chunk_chars
                    or any(checkpoint.get(k) != v for k, v in identity.items())):
                return [], [], plan, False
            saved_plan = checkpoint.get("plan_spans", plan)
            length = plan[-1][1] if plan else 0
            if offline:
                if saved_plan != plan:
                    return [], [], plan, False
            elif not self._valid_plan(saved_plan, length):
                return [], [], plan, False
            spans = checkpoint["spans"]
            if (not isinstance(spans, list) or spans != saved_plan[:len(spans)]
                    or len(spans) > len(saved_plan)):
                return [], [], plan, False
            offset = spans[-1][1] if spans else 0
            if checkpoint.get("next_offset") != offset:
                return [], [], plan, False
            restored = []
            for raw in checkpoint["facts"]:
                fact = Fact.model_validate(raw).model_copy(update={
                    "verification_status": VerificationStatus.CANDIDATE,
                    "evidence_id": "", "owner_id": ""})
                restored.append(fact)
            return restored, [span[:] for span in spans], [span[:] for span in saved_plan], True
        except (KeyError, TypeError, ValueError):
            return [], [], plan, False

    def _valid_plan(self, plan: Any, length: int) -> bool:
        if not isinstance(plan, list) or (not plan and length):
            return False
        previous_end = 0
        for index, span in enumerate(plan):
            if (not isinstance(span, list) or len(span) != 2
                    or any(type(value) is not int for value in span)):
                return False
            start, end = span
            expected_start = 0 if index == 0 else previous_end - self.overlap
            if (start != expected_start or not previous_end < end <= length
                    or not 0 < end - start <= self.chunk_chars):
                return False
            previous_end = end
        return previous_end == length

    def _to_facts(self, payload: dict[str, Any], doc: Document, options: list[dict]) -> list[Fact]:
        facts: list[Fact] = []
        id_to_company = {o["id"]: o.get("company", "") for o in options}
        for item in payload.get("facts") or []:
            if not isinstance(item, dict):
                continue
            try:
                event_type = EventType(item.get("event_type") or "")
            except ValueError:
                continue
            try:
                statement = StatementType(item.get("statement_type") or "actual")
            except ValueError:
                statement = StatementType.ACTUAL
            assertion = None
            raw_assertion = item.get("income_assertion") or ""
            if raw_assertion:
                try:
                    assertion = IncomeAssertion(raw_assertion)
                except ValueError:
                    assertion = IncomeAssertion.UNKNOWN
            value = item.get("value")
            value = _parse_amount(str(value)) if value not in (None, "", "null") else None
            raw_pid = item.get("project_ref")
            # project_ref 明确给空串表示"无法归属到任何项目"（如公司整体营收），
            # 不能默认回填文档主项目；未给出时才退回文档主项目。
            pid = (str(raw_pid) if raw_pid is not None and str(raw_pid) in self.registry.projects
                   else (doc.project_id if raw_pid is None else ""))
            span = str(item.get("source_span") or "")
            as_of, as_of_span = ("", "")
            if (statement == StatementType.ACTUAL and event_type != EventType.PROJECT_INCOME
                    and not item.get("event_date") and not item.get("effective_at")):
                as_of, as_of_span = signed_status_date(doc.content, span)
            facts.append(Fact(
                fact_id=new_id("fact"),
                evidence_id="",
                owner_id="",
                company_id=doc.company_id,
                project_id=pid,
                event_type=event_type,
                statement_type=statement,
                event_date=str(item.get("event_date") or ""),
                effective_at=str(item.get("effective_at") or as_of),
                effective_period=str(item.get("effective_period") or ""),
                time_source_span=str(item.get("time_source_span") or as_of_span),
                metric=str(item.get("metric") or ""),
                income_assertion=assertion,
                value=value,
                unit=str(item.get("unit") or ""),
                source_span=span,
                verification_status=VerificationStatus.CANDIDATE,
                note=str(item.get("note") or ""),
            ))
            _ = id_to_company
        return facts


# --------------------------------------------------------------------------
# 离线解析型抽取
# --------------------------------------------------------------------------
_SENT_SPLIT = re.compile(r"(?<=[。！？；\n])")
# 中文逗号总是分句；英文逗号仅在两侧都是数字时作为金额分组符保留。
_CLAUSE_SPLIT = re.compile(r"[，；;]|(?<![0-9]),|,(?![0-9])|(?<=[。！？])")
_DATE_PHRASE = re.compile(r"(?:截至\s*)?(20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|20\d{2}-\d{2}-\d{2})")
_YEAR_IN_SENT = re.compile(r"(20\d{2})\s*年")
_PERIOD_IN_SENT = [
    (re.compile(r"上半年|半年度"), "H1"),
    (re.compile(r"下半年"), "H2"),
    (re.compile(r"前三季度"), "Q1-Q3"),
    (re.compile(r"第一季度|一季度"), "Q1"),
    (re.compile(r"第二季度|二季度"), "Q2"),
    (re.compile(r"第三季度|三季度"), "Q3"),
    (re.compile(r"第四季度|四季度"), "Q4"),
]
_INCOME_AMOUNT = re.compile(
    r"(实现|取得|贡献|形成|录得)\s*(?:营业\s*)?收入\s*(?:约)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|亿元)")
_INCOME_ZERO = re.compile(r"(尚未形成收入|未形成收入|尚未产生收入|未产生收入|收入为零|没有收入|尚无收入|未实现收入|尚未实现收入)")
# 明确的否定："未实现收入1200万元" 不能抽成已实现
_NEG_INCOME = re.compile(
    r"(尚未|还未|未|没有|暂未|并未)\s*(正式)?\s*(实现|形成|产生|取得|录得|贡献)?\s*(?:营业)?收入")
_FORECAST_INCOME = re.compile(
    r"(预计|有望|达产后|全部达产后).{0,14}?(?:营业)?收入\s*(?:约|可达|将达)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|亿元)")
_FORECAST_WORDS = re.compile(r"(预计|预测|有望|估计|达产后|全部达产后|将达|可达|届时|未来)")
_PLANNED_HINT = re.compile(r"(预计|计划|拟|将|有望|将于)")
# "尚未正式投产" 不能判成已投产；"尚未投产" 同样是否定
_NEG_FORMAL = re.compile(r"(尚未|还未|未|没有|暂未|并未)\s*(正式)?\s*(投产|投入生产)")
# 明确更正：收入由 X 万元更正为 Y 万元
_CORRECTION_INCOME = re.compile(
    r"(?:营业)?收入\s*由\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|亿元)\s*"
    r"(?:更正|修正|调整)\s*为\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|亿元)")
# 公司整体口径，不能冒充项目收入
_COMPANY_LEVEL = re.compile(r"(公司\s*(实现|取得)|归属于上市公司股东|公司前三季度|公司上半年|公司实现)")


def _sentences(text: str) -> list[str]:
    parts, pending = [], ""
    for raw in _SENT_SPLIT.split(text):
        raw = pending + raw
        stripped = raw.strip()
        annual = annual_period_tokens(stripped)
        period_only = (len(annual) == 1 and annual[0][:2] == (0, len(stripped)))
        # PDF换行可分开明确年度、收入谓词和金额；保留原换行，只合并未完的表述。
        unfinished_income = re.search(r"(?:实现|取得|贡献|形成|录得)\s*(?:营业\s*)?收入\s*$", stripped)
        if raw.endswith("\n") and (period_only or unfinished_income):
            pending = raw
            continue
        pending = ""
        if len(stripped) >= 6:
            parts.append(stripped)
    if len(pending.strip()) >= 6:
        parts.append(pending.strip())
    return parts


def match_project_in_sentence(sentence: str, registry: SubjectRegistry,
                              company_id: str = "") -> tuple[str, str]:
    """返回 (project_id, 命中别名)。用最长别名优先，其次模糊匹配。"""
    best: tuple[int, str, str] | None = None
    compact = re.sub(r"\s+", "", sentence)
    for pid, p in registry.projects.items():
        if company_id and p["company_id"] != company_id:
            continue
        for alias in p["aliases"]:
            if alias and re.sub(r"\s+", "", alias) in compact:
                if best is None or len(alias) > best[0]:
                    best = (len(alias), pid, alias)
    if best:
        return best[1], best[2]
    # 模糊：句末的"XX项目 / XX产线 / XX线"
    for m in re.finditer(r"[\u4e00-\u9fa5A-Za-z0-9]{2,12}(?:项目|产线|生产线|线)", sentence):
        frag = m.group(0)
        for pid, p in registry.projects.items():
            if company_id and p["company_id"] != company_id:
                continue
            ratio = difflib.SequenceMatcher(None, frag, p["name"]).ratio()
            if ratio >= 0.6:
                return pid, frag
    return "", ""


def heuristic_extraction(doc: Document | str, registry: SubjectRegistry | None = None,
                         options: list[dict] | None = None) -> dict[str, Any]:
    """离线解析型抽取：对任意正文重新解析，不返回预制答案。"""
    if isinstance(doc, str):
        doc, registry = _prompt_document(doc, registry)
    facts: list[dict[str, Any]] = []
    for sentence in _sentences(doc.content):
        facts.extend(_parse_sentence(sentence, doc, registry))
    # 仅承接紧邻的明确项目标题；页码和换行保留在连续原文片段中。
    # 不把公司整体页、远处标题或多个项目标题的主体借给“该项目”。
    if registry is not None:
        pattern = re.compile(
            r"(?m)^[ \t]*(?P<head>[^\n。！？；]{2,120})[ \t]*\n"
            r"(?:[ \t]*\[\[page \d+\]\][ \t]*\n)?"
            r"[ \t]*(?:该项目|该产线|该生产线)[^\n。！？；]{2,2000}[。！？；]?")
        for match in pattern.finditer(doc.content):
            heading = match.group("head").strip()
            named = {pid for pid, project in registry.projects.items()
                     if (not doc.company_id or project["company_id"] == doc.company_id)
                     and any(heading == alias for alias in project["aliases"])}
            if len(named) == 1:
                facts.extend(_parse_sentence(match.group(0).strip(), doc, registry))
    return {"facts": facts}


def _prompt_document(prompt: str, registry: SubjectRegistry | None) -> tuple[Document, SubjectRegistry | None]:
    """只从文档标记之前读取调用方元数据，正文里的同名字段没有解析权。"""
    header, marker, content = prompt.partition(DOC_BEGIN)
    fields = {}
    if marker:
        content, ending, _tail = content.partition(DOC_END)
        if not ending:
            raise ValueError("抽取提示缺少文档结束标记")
        for line in header.splitlines():
            key, separator, value = line.partition(":")
            key = key.strip()
            if separator and key in ("doc_project", "doc_company", "project_options"):
                if key in fields:
                    raise ValueError("抽取提示包含重复元数据字段")
                fields[key] = value.strip()
    else:
        content = prompt
    pid, cid = (fields.get(key, "") for key in ("doc_project", "doc_company"))
    pid, cid = ("" if value == "None" else value for value in (pid, cid))
    if registry is None and fields.get("project_options"):
        supplied = json.loads(fields["project_options"])
        if not isinstance(supplied, list):
            raise ValueError("抽取提示project_options必须是列表")
        registry = SubjectRegistry()
        registry.companies, registry.projects = {}, {}
        for option in supplied:
            if not isinstance(option, dict):
                continue
            ident, name = option.get("id"), option.get("name")
            company = option.get("company_id", cid)
            if (not isinstance(ident, str) or not ident or not isinstance(name, str) or not name
                    or not isinstance(company, str) or (cid and company != cid)):
                continue
            registry.projects[ident] = {"id": ident, "name": name, "company_id": company, "aliases": [name]}
    return Document(doc_id="inline", content=content, project_id=pid, company_id=cid), registry


# --------------------------------------------------------------------------
# 逐从句解析：一句里出现多个项目时，归属与肯定/否定必须落到具体从句
# --------------------------------------------------------------------------
def _date_info(text: str) -> tuple[str, str, bool]:
    m = _DATE_PHRASE.search(text)
    phrase = m.group(0) if m else ""
    return phrase, normalize_date(phrase), phrase.startswith("截至")


def _period_of(text: str, year: str) -> str:
    # 明确未知范围不能被其中的年份或邻近报告年度降格成全年。
    unknown = unsupported_period_spans(text)
    found = annual_period_tokens(text)
    occupied = []
    for pat, tag in _PERIOD_IN_SENT:
        for match in pat.finditer(text):
            if any(start < match.end() and match.start() < end for start, end in occupied):
                continue
            occupied.append((match.start(), match.end()))
            explicit = re.search(r"(20\d{2})\s*年?\s*$", text[:match.start()])
            period_year = explicit.group(1) if explicit else year
            found.append((match.start(), match.end(), normalize_period(f"{period_year}{tag}")))
    # 后来的明确期间可以重新开启范围，如“6月30日投产，并于2025年上半年实现收入”。
    boundary = max((start for start, _end, _raw in unknown), default=-1)
    periods = {period for start, end, period in found if start > boundary
               and not any(left < end and start < right for left, right, _raw in unknown)}
    return next(iter(periods)) if len(periods) == 1 else ""


def _year_of(text: str, doc: Document) -> str:
    m = _YEAR_IN_SENT.search(text)
    if m:
        return m.group(1)
    m = _DATE_PHRASE.search(text)
    if m:
        y = re.search(r"20\d{2}", m.group(0))
        if y:
            return y.group(0)
    return (doc.published_at or "")[:4] or ""


def _parse_sentence(sentence: str, doc: Document,
                    registry: SubjectRegistry | None) -> list[dict[str, Any]]:
    """返回该句逐从句解析出的候选事实（可能 0..n 条）。"""
    whole = sentence.strip()
    if whole.startswith("#"):          # 标题行不是事实陈述
        return []

    date_phrase, iso_date, is_deadline = _date_info(whole)
    base_year = _year_of(whole, doc) or "2026"

    clauses = [part.strip() for part in _CLAUSE_SPLIT.split(whole) if part.strip()]
    # 归属策略：整句只提到一个项目时按整句归属（"前三季度实现收入1800万元"
    # 这类从句没写项目名，但整句里写了）；整句出现多个不同项目时才逐从句归属。
    sentence_pid = ""
    clause_pids: list[str] = []
    if registry is not None:
        sentence_pid, _ = match_project_in_sentence(whole, registry, doc.company_id)
    for clause in clauses:
        pid = ""
        if registry is not None:
            pid, _ = match_project_in_sentence(clause, registry, doc.company_id)
        clause_pids.append(pid)
    per_clause = len({p for p in clause_pids if p}) > 1

    out: list[dict[str, Any]] = []
    period_context, context_start, previous_pid, cursor = "", 0, "", 0
    for clause, pid in zip(clauses, clause_pids):
        effective = pid if per_clause else (pid or sentence_pid)
        start = whole.find(clause, cursor)
        cursor = start + len(clause)
        year_match = _YEAR_IN_SENT.search(clause)
        local_period = _period_of(clause, year_match.group(1) if year_match else base_year)
        has_period = (annual_period_tokens(clause) or unsupported_period_spans(clause)
                      or any(pat.search(clause) for pat, _tag in _PERIOD_IN_SENT))
        if has_period:
            period_context, context_start = local_period, start
        elif effective and previous_pid and effective != previous_pid:
            period_context = ""
        item = _parse_clause(clause, doc, registry, date_phrase, iso_date, is_deadline,
                             base_year, fallback_pid=effective, income_period=period_context)
        if item:
            if item["event_type"] == EventType.PROJECT_INCOME.value and period_context and context_start < start:
                # 期间在逗号前时，引用包含该期间的连续原文，不拼接或改写句子。
                item["source_span"] = whole[context_start:cursor]
            out.append(item)
            if item["event_type"] == EventType.PROJECT_INCOME.value:
                stage = _parse_clause(clause, doc, registry, date_phrase, iso_date,
                                      is_deadline, base_year, fallback_pid=effective,
                                      skip_income=True)
                if stage:
                    out.append(stage)
        previous_pid = effective or previous_pid
    return out


def _parse_clause(s: str, doc: Document, registry: SubjectRegistry | None,
                  date_phrase: str, iso_date: str, is_deadline: bool,
                  base_year: str, fallback_pid: str = "", *,
                  skip_income: bool = False, income_period: str | None = None) -> dict[str, Any] | None:
    s = s.strip()
    if s.startswith("#") or len(s) < 4:
        return None
    pid = ""
    if registry is not None:
        pid, _ = match_project_in_sentence(s, registry, doc.company_id)
    pid = pid or fallback_pid
    if not pid:
        # 从句指不到具体项目就先不产出事实：公司整体口径会另行处理
        if not _COMPANY_LEVEL.search(s):
            return None

    time_scope = s
    if skip_income:
        # 同从句新增的阶段候选不能借用另一收入断言的日期或预测词。
        markers = ([r"正式投产|正式投入生产"] if not _NEG_FORMAL.search(s) else [])
        markers += [r"试生产", r"可使用状态", r"结项", r"终止|取消", r"投产"]
        stage_marker = next((match for pattern in markers
                             if (match := re.search(pattern, s)) is not None), None)
        if stage_marker:
            boundaries = list(re.finditer(r"并且|并|且|同时|随后|继而|而", s))
            left = max((m.end() for m in boundaries if m.end() <= stage_marker.start()), default=0)
            right = min((m.start() for m in boundaries if m.start() > stage_marker.end()), default=len(s))
            time_scope = s[left:right]
        date_phrase, iso_date, is_deadline = "", "", False
    # 从句自带日期时以从句为准；否则沿用整句的日期
    m = _DATE_PHRASE.search(time_scope)
    if m:
        date_phrase = m.group(0)
        iso_date = normalize_date(date_phrase)
        is_deadline = date_phrase.startswith("截至")
    # 报告期年份取从句原文里的年份，不能用材料发布年顶替
    year = _year_of(s, doc) or base_year
    period = _period_of(s, year) if income_period is None else income_period
    planned = bool(_PLANNED_HINT.search(time_scope))
    neg_formal = _NEG_FORMAL.search(s)

    # ---- 收入 ----
    m_corr = _CORRECTION_INCOME.search(s)
    m_inc = _INCOME_AMOUNT.search(s)
    m_zero = _INCOME_ZERO.search(s)
    m_fc = _FORECAST_INCOME.search(s)
    neg_income = _NEG_INCOME.search(s) or m_zero
    if not skip_income and (m_corr or m_inc or neg_income or m_fc):
        if m_corr:
            value, unit = _parse_amount(m_corr.group(3)), m_corr.group(4)
            assertion, statement = "realized", "actual"
            note = f"更正：原 {m_corr.group(1)}{m_corr.group(2)} 调整为 {m_corr.group(3)}{m_corr.group(4)}"
        elif neg_income:
            value, unit = 0.0, (m_inc.group(3) if m_inc else "万元")
            assertion, statement, note = "none", "actual", "原文明确未实现/未形成收入"
        elif m_fc:
            value, unit = _parse_amount(m_fc.group(2)), m_fc.group(3)
            assertion, statement = "unknown", "forecast"
            note = "预测收入，不是已实现收入"
        else:
            value, unit = _parse_amount(m_inc.group(2)), m_inc.group(3)
            statement = "actual"
            # 金额前出现"预计/有望/达产后"等表述，即使动词是"实现"也只能算预测
            if m_inc is not None and _FORECAST_WORDS.search(s[: m_inc.start()]):
                assertion, statement = "unknown", "forecast"
                note = "预测收入，不是已实现收入"
            else:
                assertion = "none" if value == 0 else "realized"
                note = "" if value != 0 else "原文明示收入为零"
        # 收入必须能归属到具体项目；公司整体营收不带项目归属
        if not pid and _COMPANY_LEVEL.search(s):
            pid = ""
        return {
            "event_type": EventType.PROJECT_INCOME.value,
            "statement_type": statement,
            "event_date": "", "effective_at": "",
            "effective_period": period,
            "metric": "project_income",
            "income_assertion": assertion,
            "value": value, "unit": unit,
            "source_span": s,
            "time_source_span": period,
            "project_ref": pid,
            "note": note,
        }

    # ---- 阶段 ----
    event_type: EventType | None = None
    statement = StatementType.PLANNED if planned else StatementType.ACTUAL
    if ("正式投产" in s or "正式投入生产" in s) and not neg_formal:
        event_type = EventType.FORMAL_PRODUCTION
        head = s[max(0, s.find("正式投产") - 10): s.find("正式投产")]
        if re.search(r"(已于|已经|已正式|完成|实现|进入)", head):
            statement = StatementType.ACTUAL
        elif planned:
            statement = StatementType.PLANNED
    elif "试生产" in s:
        event_type = EventType.TRIAL_PRODUCTION
        if planned and re.search(r"(预计|计划|拟)", s[: s.find("试生产") + 4]):
            statement = StatementType.PLANNED
        else:
            statement = StatementType.ACTUAL
    elif "可使用状态" in s:
        event_type = EventType.USABLE_STATE
    elif "结项" in s:
        event_type = EventType.PROJECT_COMPLETED
    elif re.search(r"(终止|取消).{0,8}(建设|项目|产业化项目)", s):
        event_type = EventType.CONSTRUCTION_CANCELLED
    elif neg_formal:
        # 明确说尚未正式投产，但没有具体阶段信息，不生成阶段事实
        return None
    elif re.search(r"(开工|建设|预计).{0,12}投产", s) and planned:
        event_type = EventType.PLANNED_PRODUCTION

    if event_type is None:
        return None

    return {
        "event_type": event_type.value,
        "statement_type": statement.value,
        "event_date": "" if is_deadline else iso_date,
        "effective_at": iso_date if is_deadline else "",
        "effective_period": "",
        "metric": "",
        "income_assertion": "",
        "value": None, "unit": "",
        "source_span": s,
        "time_source_span": date_phrase,
        "project_ref": pid,
        "note": "回顾" if "回顾" in s else "",
    }


def _mentions_project(sentence: str) -> bool:
    return bool(re.search(r"(项目|产线|生产线|一期|二期|中试线)", sentence))
