"""受限规则引擎：事实校验、时间归一、三态判定与事件身份。

这里不接受模型指定的最终判定：模型只产出候选事实与解释候选，
三态结果由本模块依据已核实事实与当前版本条件复算。
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .models import (
    DecisionState,
    DisclosureEvent,
    Evidence,
    EventType,
    Fact,
    IncomeAssertion,
    StatementType,
    VerificationStatus,
    Watch,
)
from .ids import event_fingerprint, scoped_event_id, new_id
from .quote_location import locate_quote, locate_quotes
from .timeutil import date_ordinal, normalize_date, normalize_period, period_bounds, periods_overlap
# 收入文本绑定独立维护；保留原有辅助符号访问路径。
from .income_assertions import (
    _NEG_INCOME,
    _NEG_INCOME_ALT,
    _INCOME_REALIZED,
    _METRIC_WORDS,
    _ZERO_INCOME,
    _PERIOD_EXPR,
    _PERIOD_PART,
    _periods_in_text,
    _income_segments_with_pos,
    _income_segments,
    _income_segment_probe,
    _AMOUNT_WITH_UNIT,
    _UNIT_TO_WAN,
    _AGGREGATE_MARK,
    _COMPARISON_ANCHOR,
    _IncomeAssertion,
    _period_tokens_in,
    _anchor_at,
    _income_period_anchors,
    _COPULA_LINK,
    _COORD_LINK,
    _LEADING_AMOUNT,
    _trailing_anchor,
    _anchor_for_amount,
    _amount_pairs_with_pos,
    _income_assertions,
    _periods_match,
    _canonical_wan,
    _same_amount,
    _match_income_assertion,
    _income_support_zero,
    _fmt_value,
)

STAGE_TYPES = {
    EventType.TRIAL_PRODUCTION,
    EventType.FORMAL_PRODUCTION,
    EventType.USABLE_STATE,
    EventType.PROJECT_COMPLETED,
    EventType.CONSTRUCTION_CANCELLED,
    EventType.PLANNED_PRODUCTION,
}

# 结项 / 达到可使用状态 / 试生产都不能替代正式投产
NOT_FORMAL = {
    EventType.TRIAL_PRODUCTION: "原文为试生产，尚未正式投产",
    EventType.USABLE_STATE: "原文为达到可使用状态，不等同于正式投产",
    EventType.PROJECT_COMPLETED: "原文为项目结项，不等同于正式投产",
    EventType.CONSTRUCTION_CANCELLED: "原文为取消或终止建设，尚未正式投产",
    EventType.PLANNED_PRODUCTION: "原文为计划或预计投产，尚未发生",
}


@dataclass
class Decision:
    state: DecisionState
    reason: str
    matched_fact_ids: list[str] = field(default_factory=list)
    conflict_fact_ids: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# 事实校验：候选 -> 已核实 / 待核实 / 驳回
# --------------------------------------------------------------------------
def _norm_ws(text: str) -> str:
    return "".join(text.split())


# --------------------------------------------------------------------------
# 原文片段定位与语义一致性
# --------------------------------------------------------------------------
# 从句切分：一句里出现多个项目时，归属与肯定/否定必须逐从句判断
# 数字里的千分位逗号（1,200）不是从句分隔
_CLAUSE_SPLIT = re.compile(r"(?<![0-9])[，,；;](?![0-9])|(?<=。)|(?<=！)|(?<=？)")
_PROJECT_FRAGMENT = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]{2,14}(?:项目|产线|生产线|线)")
# 否定：与 event_type 对应的"尚未/未/没有"表述
_NEG_STAGE = re.compile(r"(尚未|还未|未能|未曾|未|没有|暂未|并未|不能)\s*(能够|得以)?\s*(正式)?\s*(投产|达产|建成投产|投入生产)")
_PLANNED_STAGE = re.compile(r"(?:计划|预计|拟|将于|将|即将)[^。；，,]{0,24}(?:投产|投入生产|达产)")
# 预测/预计表述不能当已发生事实
_FORECAST_WORDS = re.compile(r"(预计|预测|有望|估计|达产后|全部达产后|将达|可达|未来|届时)")
_YEAR_IN_TEXT = re.compile(r"(20\d{2})\s*年")
_NUM_IN_TEXT = re.compile(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万元|亿元|元)")

# 完整日期：2026年6月30日 / 2026-06-30（用于把事实日期绑定到原文）
_FULL_DATE_IN_TEXT = re.compile(
    r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日|(20\d{2})-(\d{1,2})-(\d{1,2})")
# 阶段类型必须在原文里有对应表述：候选说"正式投产"，原文就不能只写"试生产"
_STAGE_MARKERS: dict[EventType, list[re.Pattern[str]]] = {
    EventType.FORMAL_PRODUCTION: [re.compile(r"正式投产"), re.compile(r"建成投产"),
                                  re.compile(r"投入生产"), re.compile(r"达产")],
    EventType.TRIAL_PRODUCTION: [re.compile(r"试生产"), re.compile(r"试运营")],
    EventType.USABLE_STATE: [re.compile(r"可使用状态")],
    EventType.PROJECT_COMPLETED: [re.compile(r"结项"), re.compile(r"竣工")],
    EventType.CONSTRUCTION_CANCELLED: [re.compile(r"取消.{0,6}(建设|项目|产业化)"),
                                       re.compile(r"终止.{0,6}(建设|项目|产业化)")],
    EventType.PLANNED_PRODUCTION: [re.compile(r"(计划|预计|拟).{0,6}投产")],
}
# "投产"前面挂的是试生产/计划等修饰时不算正式投产
_BARE_PRODUCTION = re.compile(r"投产")
_BARE_PRODUCTION_PREFIX = re.compile(r"(试|预计|计划|拟|未|尚未|推迟|延期|力争)$")


def _dates_in_text(text: str) -> set[str]:
    out: set[str] = set()
    for m in _FULL_DATE_IN_TEXT.finditer(text or ""):
        if m.group(1):
            out.add(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")
        else:
            out.add(f"{m.group(4)}-{int(m.group(5)):02d}-{int(m.group(6)):02d}")
    return out


def _stage_supported(event_type: EventType, target: str) -> bool:
    """候选阶段必须能在原文里找到对应表述。"""
    markers = _STAGE_MARKERS.get(event_type)
    if markers is None:
        return True
    if any(p.search(target) for p in markers):
        return True
    if event_type == EventType.FORMAL_PRODUCTION:
        # 裸"投产"也算，但"试生产/预计投产/尚未投产"里的投产不算
        for m in _BARE_PRODUCTION.finditer(target):
            head = target[max(0, m.start() - 4):m.start()]
            if _BARE_PRODUCTION_PREFIX.search(head):
                continue
            return True
    return False


def split_clauses(text: str) -> list[str]:
    parts = [p.strip() for p in _CLAUSE_SPLIT.split(text or "")]
    out = [p for p in parts if len(p) >= 4]
    return out or ([text.strip()] if text and text.strip() else [])


def _watch_names(watch: Watch) -> list[str]:
    return [n for n in (watch.project_name, watch.project_id) if n]


_SUFFIX_NOISE = re.compile(r"[（(）)\s\u3000]+")
_TAIL_KIND = re.compile(r"(项目|产线|生产线|线)$")


def _core_of(name: str) -> str:
    """去掉括号与空白；再去掉尾部的项目/产线等通名，便于"一期项目"对上"（一期）"。"""
    n = _SUFFIX_NOISE.sub("", name or "")
    stripped = _TAIL_KIND.sub("", n)
    return stripped or n


# 项目称呼里的区分标记：期号/标段/编号中的数字与中文序数。
# "一期项目"与"二期项目"字面相似度高达 0.75，但它们是两个不同项目；
# 主体判定必须让区分标记优先于相似度，否则同句两个项目的金额会互相串用。
_ID_MARKER = re.compile(r"[0-9]+|[一二三四五六七八九十]")
_CN_NUMBER = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
              "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}


def _markers_of(text: str) -> set[str]:
    return {_CN_NUMBER.get(tok, tok) for tok in _ID_MARKER.findall(_core_of(text))}


def _fragment_belongs(fragment: str, watch: Watch) -> bool:
    """判断从句里的项目称呼是否指当前事项的项目。"""
    names = _watch_names(watch)
    if not names:
        return False
    fc = _core_of(fragment)
    fm = _markers_of(fragment)
    for name in names:
        nc = _core_of(name)
        if fragment == name or fragment in name or name in fragment:
            return True
        if fc and nc and (fc in nc or nc in fc):
            return True
        nm = _markers_of(name)
        if fm and nm and fm != nm:
            # 期号/编号不同就是不同项目，不许用字面相似度混同
            continue
        if difflib.SequenceMatcher(None, fc, nc).ratio() >= 0.6:
            return True
        if difflib.SequenceMatcher(None, fragment, name).ratio() >= 0.6:
            return True
    return False


def _clauses_for_watch(text: str, watch: Watch) -> tuple[list[str], list[str], bool]:
    """返回 (提到当前项目的从句, 未提任何项目的从句, 是否存在提到其他项目的从句)。

    未提任何项目的从句按同句承接处理：只要这句里没有指向别的项目，
    它们与提到本项目的从句共享主语与时间（"一期项目上半年累计投入
    1200万元，已实现收入800万元"里的第二个从句仍指一期项目）。
    """
    mine: list[str] = []
    plain: list[str] = []
    other = False
    for clause in split_clauses(text):
        # PDF 项目名可能被排版空格/换行分开；只在归属识别时归一空白，
        # source_span 与原始 Evidence 均保留，不能借此扩张项目或来源范围。
        frags = _PROJECT_FRAGMENT.findall(_norm_ws(clause))
        if not frags:
            plain.append(clause)
            continue
        if any(_fragment_belongs(f, watch) for f in frags):
            mine.append(clause)
        else:
            other = True
    return mine, plain, other


def _income_scope_for_watch(text: str, watch: Watch) -> list[str]:
    """收入按原文顺序读取；逗号保留承接，换项目留下显式的范围断点。

    不使用 mine + plain 分组：重排会把时间状语移到它约束的事实之后。
    两字的“上期”也必须保留；数字内部的英文千分位逗号不切分。
    """
    separators = re.compile(r"[，；;。！？!?]|(?<![0-9]),|,(?![0-9])")
    clauses: list[str] = []
    start = 0
    for match in separators.finditer(text):
        clauses.append(text[start:match.end()].strip())
        start = match.end()
    if text[start:].strip():
        clauses.append(text[start:].strip())
    out: list[str] = []
    foreign = False
    for clause in clauses:
        fragments = _PROJECT_FRAGMENT.findall(_norm_ws(clause))
        if fragments:
            belongs = any(_fragment_belongs(f, watch) for f in fragments)
            if not belongs:
                out.append("")  # 不让另一项目的期间成为本事项的承接上下文
                foreign = True
                continue
            if foreign:
                out.append("")
            foreign = False
        if not foreign:
            out.append(clause)
    return out


def verify_fact_span(fact: Fact, evidence: Evidence) -> tuple[bool, str]:
    """原文片段必须能在材料正文里定位到，否则不能作为已核实事实。

    只接受整段精确匹配：前缀相同但后半段是编造的片段（例如把"尚未正式投产"
    改成"已经正式投产"）绝不能通过，否则"可定位"就失去了意义。
    """
    if not fact.source_span:
        return False, "缺少原文片段"
    if _norm_ws(fact.source_span) in _norm_ws(evidence.content):
        return True, ""
    return False, "原文片段在材料中无法定位（不接受前缀相同但内容不一致的片段）"


def _numbers_in(text: str) -> list[float]:
    out: list[float] = []
    for raw in _NUM_IN_TEXT.findall(text or ""):
        try:
            out.append(float(raw[0].replace(",", "")))
        except ValueError:
            continue
    return out


def check_fact_consistency(fact: Fact, watch: Watch, evidence: Evidence | None = None) -> str:
    """候选事实与它自己引的那段原文是否自洽。

    返回空串表示自洽；否则返回具体原因（业务侧据此置为待核实或驳回）。
    检查项：项目归属从句、肯定/否定、阶段表述、预测与已发生、
    完整日期/报告期绑定、金额与单位。

    归属策略与抽取层一致：片段自身提到项目时按片段判断；
    片段没提项目时按所在整句归属，但整句也不能指向别的项目，
    更不能整句都没提项目——没有归属依据的事实不能算已核实。
    """
    span = fact.source_span or ""
    mine, plain, other = _clauses_for_watch(span, watch)
    sentence = sentence_containing(evidence.content, span) if evidence is not None else ""
    if not mine:
        if other:
            return "原文该句未指向当前项目，不能作为本项目事实"
        if not sentence:
            return "原文片段未指明项目，且所在句子也无法确认归属"
        s_mine, _s_plain, s_other = _clauses_for_watch(sentence, watch)
        if s_mine:
            pass                    # 整句归属成立：语义检查仍以片段自身为准
        elif s_other:
            return "原文该句未指向当前项目，不能作为本项目事实"
        else:
            return "原文片段未指明项目，且所在句子也无法确认归属"

    is_income = fact.event_type == EventType.PROJECT_INCOME
    # 语义检查范围：提到本项目的从句，加上同句未提任何项目的从句
    # （没有指向别的项目时按承接归属）；片段没提项目时检查整段片段
    if is_income:
        scope = _income_scope_for_watch(span, watch)
    elif mine:
        scope = mine + (plain if not other else [])
    else:
        scope = [span]
    if is_income:
        # 肯否按**收入片段**判定：一个从句里可以并存"旧期未实现"与
        # "本期已实现"两条相反断言，从句级判定会让它们互相否定，
        # 把本期的正确金额判成否定证据。
        probes = [_income_segment_probe(c, st, seg)
                  for c in scope for seg, st in _income_segments_with_pos(c)]
        neg = [(p, bool(_NEG_INCOME.search(p) or _NEG_INCOME_ALT.search(p)))
               for p in probes]
        if fact.income_assertion != IncomeAssertion.NONE and neg and all(n for _, n in neg):
            return "原文对当前项目的表述为否定，不能支持该事实"
    else:
        neg = [(c, bool(_NEG_STAGE.search(c))) for c in scope]
        if all(n for _, n in neg) and neg:
            return "原文对当前项目的表述为否定，不能支持该事实"

    # 只检查提到本项目（或整段片段）的表述，避免被同句其他项目的说法带偏。
    # 否定的候选只允许由否定分句支持：不能拿另一句的期间或金额来凑。
    want_negated = is_income and fact.income_assertion == IncomeAssertion.NONE
    target = " ".join(c for c, n in neg if n) if want_negated \
        else " ".join(c for c, n in neg if not n)
    target = target or " ".join(scope)

    # 2) 预测/预计不能当已发生
    if fact.statement_type == StatementType.ACTUAL and _FORECAST_WORDS.search(target):
        return "原文为预计或预测表述，与已发生不一致"
    if not is_income and fact.statement_type == StatementType.ACTUAL and _PLANNED_STAGE.search(target):
        return "原文为计划或将来阶段，与已发生不一致"

    # 3) 阶段事实：候选阶段必须在原文里有对应表述（试生产不能当正式投产）
    if not is_income and not _stage_supported(fact.event_type, target):
        return f"原文未明示{_stage_label(fact)}，与候选阶段「{fact.event_type.value}」不一致"

    # 4) 时间绑定：日期/报告期必须来自原文，不能另填一个
    if is_income:
        # 报告期本身只校验格式；"是否与原文同一条断言一致"由下面的断言匹配负责，
        # 否则会先拿另一句的期间做池子匹配，把否定/对照金额拼到本期。
        period = fact.effective_period or ""
        if period and _PERIOD_PART.match(normalize_period(period) or period) is None:
            return f"无法解析的报告期：{period}"
    else:
        fact_time = fact.event_date or fact.effective_at or ""
        if fact_time:
            pool = _dates_in_text(target) or _dates_in_text(sentence)
            if not pool and not fact.event_date and evidence is not None:
                from .timeutil import signed_status_date

                as_of, original = signed_status_date(evidence.content, fact.source_span)
                if (as_of == fact.effective_at and original
                        and (not evidence.published_at or as_of <= evidence.published_at[:10])
                        and _norm_ws(original) in _norm_ws(fact.time_source_span)):
                    pool = {as_of}
            if not pool:
                return "原文未给出与事实时间对应的日期"
            if fact_time not in pool:
                return f"原文日期为{'、'.join(sorted(pool))}，与事实时间 {fact_time} 不一致"
        years = set(_YEAR_IN_TEXT.findall(target))
        if years:
            m = re.match(r"(20\d{2})", fact.effective_period or fact_time)
            if m and m.group(1) not in years:
                return f"原文年份为{'、'.join(sorted(years))}，与事实时间 {fact_time} 不一致"

    if not is_income:
        return ""

    # 5) 指标谓词绑定：收入断言必须与原文里的收入表述绑定。
    #    "累计投入1200万元""实现净利润1200万元"都不含已实现收入谓词，
    #    不能仅凭共同金额与报告期当成项目收入——缺证据就待核实。
    #    进一步要求：报告期、数额、单位必须出自**同一条断言**，
    #    不能在整句里分别找"出现过"再拼成原文没说过的事实。
    if fact.income_assertion == IncomeAssertion.REALIZED:
        # 收入谓词必须肯定且非否定：否定句（"尚未实现收入"）不能提供
        # 正向收入谓词；金额只在该谓词直接管辖的片段里找。
        assertions = _income_assertions(scope, sentence, "realized")
        if not assertions:
            return ("原文未明示已实现收入（该片段只有投入/利润/成本等其他指标，"
                    "或收入表述为否定/无收入谓词），不能作为已实现收入证据")
        ok, why = _match_income_assertion(assertions, fact)
        return "" if ok else why
    if fact.income_assertion == IncomeAssertion.NONE:
        # 肯否对称：声称"收入为零/未实现"也必须由同一条否定断言支持。
        # value=None 只表示金额未披露，不免除项目、期间、指标与肯否绑定。
        assertions = _income_assertions(scope, sentence, "none")
        if not any(not a.ambiguous for a in assertions):
            # 只有"不可用"的断言时，直接说明它为什么不可用（属于对照期间 /
            # 合计无法归期），不要笼统地说"原文未明示"——原文可能明示了，
            # 只是明示的期间不是本期。
            reasons = [a.ambiguous for a in assertions if a.ambiguous]
            return reasons[0] if reasons else "原文未明示收入为零或未实现，不能作为收入为零的证据"
        # "否决却给出非零金额"只在**候选报告期命中的那条断言**里算矛盾：
        # 另一期有 1200 万元，不能拿来阻断本期"收入为零"的核实。
        period = fact.effective_period or ""
        same = [a for a in assertions
                if not a.ambiguous and _periods_match(period, a.periods)]
        if same and all(a.pairs and all(not _same_amount(c, 0) for _, _, c in a.pairs) for a in same):
            return "原文否定收入的同时给出非零金额，无法确认该报告期收入为零"
        ok, why = _match_income_assertion(assertions, fact)
        return "" if ok else why

    # 6) 其他收入断言（不明确）：仍需由同一条断言支持，不能跨片段拼字段。
    #    即使金额未披露，只要候选给了报告期，也要能落到同一条断言上。
    if fact.value is not None or fact.effective_period:
        ok, why = _match_income_assertion(_income_assertions(scope, sentence, "any"), fact)
        return "" if ok else why
    return ""


def normalize_fact_time(fact: Fact) -> None:
    """把模型填的日期/报告期归一到标准形式；不做推测补造。"""
    if fact.event_date:
        fact.event_date = normalize_date(fact.event_date) or fact.event_date
    if fact.effective_at:
        fact.effective_at = normalize_date(fact.effective_at) or fact.effective_at
    if fact.effective_period:
        fact.effective_period = normalize_period(fact.effective_period) or fact.effective_period


def verify_candidate_fact(fact: Fact, evidence: Evidence, watch: Watch) -> Fact:
    """业务侧证据校验：原文可定位、归属当前项目、时间语义完整。"""
    ok_span, why = verify_fact_span(fact, evidence)
    if not ok_span:
        fact.verification_status = VerificationStatus.REJECTED
        fact.note = why
        return fact

    if fact.project_id and watch.project_id and fact.project_id != watch.project_id:
        fact.verification_status = VerificationStatus.REJECTED
        fact.note = "该事实属于另一项目，不能用于当前事项"
        return fact
    if not fact.project_id:
        fact.verification_status = VerificationStatus.UNRESOLVED
        fact.note = "无法确定项目归属"
        return fact
    if fact.company_id and watch.company_id and fact.company_id != watch.company_id:
        fact.verification_status = VerificationStatus.REJECTED
        fact.note = "该事实属于另一公司"
        return fact
    fact.company_id = fact.company_id or watch.company_id

    normalize_fact_time(fact)

    zero_income = False
    if (fact.event_type == EventType.PROJECT_INCOME and fact.statement_type == StatementType.ACTUAL
            and fact.income_assertion == IncomeAssertion.REALIZED):
        # 先由同项目/期间/数值单位的源断言证明零，再统一模型标签；
        # 不让 candidate0 或对照期零取得本期的零语义。
        scope = _income_scope_for_watch(fact.source_span, watch)
        sentence = sentence_containing(evidence.content, fact.source_span)
        zero_income, why = _income_support_zero(_income_assertions(scope, sentence, "any"), fact)
        if why:
            fact.verification_status = VerificationStatus.UNRESOLVED
            fact.note = why
            return fact
    # 语义自洽：否定、预测、项目归属、阶段表述、期间、金额单位都要与引文对应
    checked = fact.model_copy(update={"income_assertion": IncomeAssertion.NONE}) if zero_income else fact
    why = check_fact_consistency(checked, watch, evidence)
    if why:
        fact.verification_status = VerificationStatus.UNRESOLVED
        fact.note = why
        return fact

    if fact.event_type == EventType.PROJECT_INCOME:
        if not fact.effective_period:
            fact.verification_status = VerificationStatus.UNRESOLVED
            fact.note = "收入事实缺少报告期"
            return fact
        if fact.statement_type == StatementType.ACTUAL and fact.income_assertion is None:
            fact.verification_status = VerificationStatus.UNRESOLVED
            fact.note = "原文未明确是否已实现收入"
            return fact
    else:
        # 阶段事实必须有发生日或截至日；只有发布日期不能当事实时间
        if not fact.event_date and not fact.effective_at:
            fact.verification_status = VerificationStatus.UNRESOLVED
            fact.note = "阶段事实缺少发生日或截至日"
            return fact
        # 同时填了两个不同时间且未说明拆分语义，先待核实
        if fact.event_date and fact.effective_at and fact.event_date != fact.effective_at:
            if fact.statement_type == StatementType.ACTUAL and "回顾" not in (fact.time_source_span or ""):
                fact.verification_status = VerificationStatus.UNRESOLVED
                fact.note = "同一事实同时给出发生日与截至日，未归一"
                return fact

    if zero_income:
        fact.income_assertion = IncomeAssertion.NONE
    fact.verification_status = VerificationStatus.ACCEPTED
    fact.note = fact.note or "原文可定位且归属当前项目"
    return fact


# --------------------------------------------------------------------------
# 阶段时间线
# --------------------------------------------------------------------------
def stage_time_key(fact: Fact) -> float:
    """阶段事实排序键：优先发生日，其次截至日。"""
    if fact.event_date:
        return date_ordinal(fact.event_date)
    return date_ordinal(fact.effective_at)


def _stage_label(fact: Fact) -> str:
    return {
        EventType.TRIAL_PRODUCTION: "试生产",
        EventType.FORMAL_PRODUCTION: "正式投产",
        EventType.USABLE_STATE: "达到可使用状态",
        EventType.PROJECT_COMPLETED: "项目结项",
        EventType.CONSTRUCTION_CANCELLED: "取消/终止建设",
        EventType.PLANNED_PRODUCTION: "计划投产",
    }.get(fact.event_type, fact.event_type.value)


def resolve_production(watch: Watch, facts: Sequence[Fact]) -> Decision:
    stages = [
        f for f in facts
        if f.event_type in STAGE_TYPES
        and f.verification_status == VerificationStatus.ACCEPTED
        and f.project_id == watch.project_id
        and f.statement_type != StatementType.FORECAST
    ]
    if not stages:
        return Decision(DecisionState.UNRESOLVED, "尚未找到可核实的阶段披露，不能判定为已投产或未投产")

    actual = [f for f in stages if f.statement_type == StatementType.ACTUAL]
    planned_only = [f for f in stages if f.statement_type != StatementType.ACTUAL]
    if not actual:
        return Decision(
            DecisionState.UNRESOLVED,
            "只找到计划或预计投产的表述，尚无已发生的正式投产事实",
            conflict_fact_ids=[f.fact_id for f in planned_only],
        )

    # 同一时间点的互斥阶段 -> 待核实
    by_time: dict[float, list[Fact]] = {}
    for f in actual:
        by_time.setdefault(stage_time_key(f), []).append(f)
    for t, group in by_time.items():
        kinds = {f.event_type for f in group}
        if len(kinds) > 1:
            return Decision(
                DecisionState.UNRESOLVED,
                f"同一适用时间存在互斥阶段（{'、'.join(sorted(_stage_label(f) for f in group))}），需先归一",
                conflict_fact_ids=[f.fact_id for f in group],
            )

    latest = max(actual, key=stage_time_key)
    latest_time = stage_time_key(latest)
    if latest.event_type == EventType.FORMAL_PRODUCTION:
        earlier_trial = [
            f for f in actual
            if f.event_type == EventType.TRIAL_PRODUCTION and stage_time_key(f) < latest_time
        ]
        reason = (f"原文明示{latest.event_date}正式投产" if latest.event_date
                  else f"截至{latest.effective_at}已确认正式投产，具体投产日未披露")
        if earlier_trial:
            reason += f"；早于该日的{_stage_label(earlier_trial[0])}表述不覆盖此事实"
        return Decision(
            DecisionState.MATCHED, reason, [latest.fact_id],
            detail={"event_date": latest.event_date, "effective_at": latest.effective_at,
                    "source_span": latest.source_span},
        )

    if latest.event_type == EventType.CONSTRUCTION_CANCELLED:
        return Decision(DecisionState.NOT_MATCHED, NOT_FORMAL[latest.event_type], [latest.fact_id],
                        detail={"event_date": latest.event_date or latest.effective_at})
    if latest.event_type == EventType.PLANNED_PRODUCTION:
        return Decision(DecisionState.UNRESOLVED, NOT_FORMAL[latest.event_type], [latest.fact_id])
    if latest.event_type == EventType.TRIAL_PRODUCTION:
        at = latest.effective_at or latest.event_date
        return Decision(
            DecisionState.NOT_MATCHED,
            f"截至{at}原文仍为试生产，尚未正式投产",
            [latest.fact_id],
            detail={"effective_at": at, "source_span": latest.source_span},
        )
    return Decision(DecisionState.NOT_MATCHED, NOT_FORMAL.get(latest.event_type, "尚未正式投产"),
                    [latest.fact_id])


def _unit_to_wan(value: float | None, unit: str) -> float | None:
    """金额归一到万元，避免"1200万元"与"0.12亿元"被当成两个冲突值。"""
    if value is None:
        return None
    u = (unit or "").strip()
    if u == "亿元":
        return float(value) * 10000.0
    if u == "元":
        return float(value) / 10000.0
    return float(value)          # 万元或未标注单位都按万元处理


def _wan_of(fact: Fact) -> float | None:
    if fact.value is None:
        return None
    amount = _canonical_wan(fact.value, fact.unit)
    return amount if amount is not None else _unit_to_wan(fact.value, fact.unit)


def _period_state(group: Sequence[Fact]) -> tuple[Fact | None, bool]:
    """同一报告期内确定"现行值"。

    返回 (现行事实, 是否冲突)。冲突判定包含两类：
    1. 未被更正关系化解的不同金额；
    2. 同一报告期既说"已实现收入"又说"为零/未实现收入"的断言冲突——
       同项目同指标同完整报告期里，明确 0 元与 1200 万元之间没有更正关系时
       就是冲突，不能只把 realized 那一半拿出来当结论。

    被别的事实明确更正过（出现在对方的 contradicts_fact_ids 里）退出现行判断，
    旧值继续保留在回看里。
    """
    if not group:
        return None, False
    ids = {f.fact_id for f in group}
    superseded = {fid for f in group for fid in f.contradicts_fact_ids if fid in ids}
    alive = [f for f in group if f.fact_id not in superseded] or list(group)

    alive_realized = [f for f in alive if f.income_assertion == IncomeAssertion.REALIZED]
    values: list[float] = []
    for fact in alive_realized:
        amount = _wan_of(fact)
        if amount is not None and not any(_same_amount(amount, value) for value in values):
            values.append(amount)
    if len(values) > 1:
        return None, True
    assertions = {f.income_assertion for f in alive if f.income_assertion is not None}
    if IncomeAssertion.REALIZED in assertions and IncomeAssertion.NONE in assertions:
        return None, True

    # 优先取"已实现"里披露更晚的一条；没有已实现表述时取该期最后一条
    pool = alive_realized or alive
    ordered = sorted(pool, key=lambda f: (f.created_at, f.fact_id))
    return ordered[-1], False


def resolve_income(watch: Watch, facts: Sequence[Fact]) -> Decision:
    inc = [
        f for f in facts
        if f.event_type == EventType.PROJECT_INCOME
        and f.verification_status == VerificationStatus.ACCEPTED
        and f.project_id == watch.project_id
    ]
    if not inc:
        # 公司整体营收或另一项目收入不能冒充本项目收入
        other = [
            f for f in facts
            if f.event_type == EventType.PROJECT_INCOME and f.project_id != watch.project_id
        ]
        if other:
            return Decision(DecisionState.UNRESOLVED,
                            "材料中只有其他项目的收入披露，不能作为本项目收入证据",
                            conflict_fact_ids=[f.fact_id for f in other])
        return Decision(DecisionState.UNRESOLVED, "尚未找到本项目收入披露，缺少披露不等于没有收入")

    actual = [f for f in inc if f.statement_type == StatementType.ACTUAL]
    explicit_zero = [
        f for f in actual
        if f.income_assertion == IncomeAssertion.NONE
    ]
    forecast_only = [f for f in inc if f.statement_type != StatementType.ACTUAL]

    if not actual:
        if forecast_only:
            return Decision(DecisionState.UNRESOLVED,
                            "只有预计或预测收入，不能作为已实现收入证据",
                            conflict_fact_ids=[f.fact_id for f in forecast_only])
        return Decision(DecisionState.UNRESOLVED, "收入披露未明确是否已实现",
                        conflict_fact_ids=[f.fact_id for f in inc])

    # 按报告期分组：已实现、为零、不明确的已发生表述都进同一组，
    # 不同报告期互不否定，某一期的冲突不阻塞另一期已核实的证据
    by_period: dict[str, list[Fact]] = {}
    for f in actual:
        by_period.setdefault(f.effective_period, []).append(f)

    clean: dict[str, Fact] = {}
    conflicted: dict[str, list[Fact]] = {}
    for period, group in by_period.items():
        current, conflict = _period_state(group)
        if conflict:
            conflicted[period] = group
        elif current is not None and current.income_assertion == IncomeAssertion.REALIZED:
            clean[period] = current

    if clean:
        # 取结束最晚的无冲突报告期；同日结束优先覆盖更长的完整期间，
        # 例如全年与下半年都到 12-31 时选全年，不依赖事实输入顺序。
        best_period = max(clean.keys(), key=lambda p: (period_bounds(p)[1], -period_bounds(p)[0], p))
        current = clean[best_period]
        amount = _fmt_amount(current)
        detail = {"period": best_period, "value": current.value, "unit": current.unit,
                  "value_wan": _wan_of(current), "source_span": current.source_span,
                  "income_realized": True}
        superseded_ids = [fid for fid in current.contradicts_fact_ids]
        prev = None
        for fid in superseded_ids:
            for f in by_period.get(best_period, []):
                if f.fact_id == fid:
                    prev = f
                    break
            if prev is not None:
                break
        if prev is not None:
            detail["before"] = _fmt_amount(prev)
            detail["after"] = amount
        label = watch.project_name or current.project_id
        reason = f"原文明示{label}在{best_period}已实现收入（{amount}）"
        if conflicted:
            others = "、".join(sorted(conflicted))
            reason += f"；{others}另有未核实的金额冲突，单独保留，不影响本报告期结论"
        return Decision(DecisionState.MATCHED, reason, [current.fact_id], detail=detail,
                        conflict_fact_ids=[f.fact_id for g in conflicted.values() for f in g])

    # 没有可下结论的报告期：有冲突先报冲突，零收入次之，都不能下结论
    if conflicted:
        worst = max(conflicted.keys(), key=lambda p: period_bounds(p)[1])
        return Decision(DecisionState.UNRESOLVED,
                        f"{worst}存在相互冲突的收入表述，需先核实",
                        conflict_fact_ids=[f.fact_id for f in conflicted[worst]])
    if explicit_zero:
        return Decision(DecisionState.NOT_MATCHED, "原文明示该项目该报告期收入为零",
                        [explicit_zero[0].fact_id])
    return Decision(DecisionState.UNRESOLVED, "收入披露未明确是否已实现",
                    conflict_fact_ids=[f.fact_id for f in actual])


def _fmt_amount(fact: Fact) -> str:
    if fact.income_assertion == IncomeAssertion.NONE:
        return "收入为零"
    return f"{_fmt_value(fact.value)}{fact.unit}" if fact.value is not None else "金额尚未核定"


def decide(watch: Watch, facts: Sequence[Fact]) -> Decision:
    if watch.condition.mode.value == "production":
        return resolve_production(watch, facts)
    return resolve_income(watch, facts)


def format_fact(fact: Fact) -> str:
    if fact.event_type == EventType.PROJECT_INCOME:
        amount = "" if fact.income_assertion == IncomeAssertion.NONE else _fmt_amount(fact)
        kind = {"realized": "已实现收入", "none": "收入为零", "unknown": "是否实现收入不明确"}.get(
            fact.income_assertion.value if fact.income_assertion else "", "收入"
        )
        planned = {"actual": "", "planned": "计划", "forecast": "预计"}.get(fact.statement_type.value, "")
        return f"{fact.effective_period or '报告期未明'} {planned}{kind} {amount}".strip()
    at = fact.event_date or fact.effective_at or "时间未明"
    prefix = "截至" if fact.effective_at and not fact.event_date else ""
    return f"{prefix}{at} {_stage_label(fact)}"


# --------------------------------------------------------------------------
# 事件身份与更正
# --------------------------------------------------------------------------
def fact_date_or_period(fact: Fact) -> str:
    if fact.event_type == EventType.PROJECT_INCOME:
        return fact.effective_period
    return fact.event_date or fact.effective_at


def build_fingerprint(fact: Fact) -> str:
    return event_fingerprint(fact.company_id, fact.project_id, fact.event_type.value,
                             fact_date_or_period(fact))


def sentence_containing(content: str, span: str) -> str:
    """用原始 offset 定位整句；PDF 单换行是排版，不是句号。"""
    text = content or ""
    location = locate_quote(text, span)
    if location is None or not location.unique:
        return ""
    return _sentence_at(text, location.start, location.end)


def _sentence_at(text: str, idx: int, end_span: int) -> str:
    # 句子边界只能由片段之外的文本决定：片段自身若以句号结尾，
    # 不能把它自己的句号当成句子起点（否则整句为空，回退绑定全部失效）。
    boundaries = re.compile(r"[。！？]|\n[ \t\r]*\n|\[\[page \d+\]\]")
    previous = list(boundaries.finditer(text[:idx]))
    start = previous[-1].end() if previous else 0
    if text[idx:end_span].rstrip()[-1] in "。！？":
        end = end_span                    # 片段自带句尾标点：句子就在片段处收尾
    else:
        following = boundaries.search(text, end_span)
        end = following.end() if following else len(text)
    return text[start:end]


def _correction_watch(fact: Fact, watch: Watch | None) -> Watch | None:
    if watch is not None:
        return watch if ((watch.company_id, watch.project_id) == (fact.company_id, fact.project_id)
                         and (not fact.owner_id or watch.owner_id == fact.owner_id)
                         and (not fact.watch_id or watch.watch_id == fact.watch_id)) else None
    # Legacy callers have no Watch. Only a uniquely named subject in the quote
    # can supply the missing textual scope; project_id is not a project name.
    names = set(_PROJECT_FRAGMENT.findall(_norm_ws(fact.source_span)))
    if len(names) != 1:
        return None
    return Watch(watch_id=fact.watch_id or "correction", owner_id=fact.owner_id,
                 company_id=fact.company_id, project_id=fact.project_id,
                 project_name=next(iter(names)), condition={"mode": "income_evidence"})


def _income_correction_pairs(fact: Fact, evidence: Evidence,
                             watch: Watch) -> set[tuple[float, float]]:
    """Explicit directed old→new amounts within one project/metric/period.

    Parsing uses existing typed period anchors and amount/unit pairs, with
    explicit old-value roles (由/从/原为/原披露) and a 更正/修正为 new-value
    role. Keywords or unordered numbers never establish a correction.
    """
    locations = locate_quotes(evidence.content, fact.source_span)
    if not locations:
        return set()
    # Repeated complete quotations are usable when every possible context
    # proves the same relation. A short quote in different scopes is ambiguous.
    relations = [_income_pairs_in_sentence(
        _norm_ws(_sentence_at(evidence.content, location.start, location.end)), fact, watch)
        for location in locations]
    return relations[0] if all(pairs == relations[0] for pairs in relations) else set()


def _income_pairs_in_sentence(sentence: str, fact: Fact,
                              watch: Watch) -> set[tuple[float, float]]:
    mine, _plain, _other = _clauses_for_watch(sentence, watch)
    if not mine:
        return set()
    # Project switches also end a scope when the PDF omitted punctuation.
    marks = list(_PROJECT_FRAGMENT.finditer(sentence))
    if len(marks) > 1:
        for mark in reversed(marks[1:]):
            sentence = sentence[:mark.start()] + "；" + sentence[mark.start():]
    scope = _income_scope_for_watch(sentence, watch)
    joined: list[str] = []
    for clause in scope:
        # An explicit continuation retains the income subject and report period;
        # a new subject/metric/period cannot pass this bounded continuation form.
        continuation = re.fullmatch(r"现(?:更正|修正)为(.+?)[。；，,]?", clause)
        if (joined and joined[-1] and continuation
                and _AMOUNT_WITH_UNIT.fullmatch(continuation.group(1))):
            joined[-1] += clause
        else:
            joined.append(clause)
    current = ("unknown", "")
    parents: list[tuple[str, str]] = []
    pairs: set[tuple[float, float]] = set()
    for clause in joined:
        if not clause:
            current = ("unknown", "")
            parents.clear()
            continue
        anchors, current = _income_period_anchors(clause, current, parents)
        for segment, start in _income_segments_with_pos(clause):
            amounts = _amount_pairs_with_pos(segment, start)
            for (old_pair, old_start, old_end), (new_pair, new_start, new_end) in zip(amounts, amounts[1:]):
                before = clause[start:old_start]
                between = clause[old_end:new_start]
                old_role = bool(re.fullmatch(
                    r"(?:营业|总)?收入(?:(?:由|从)(?:原披露的)?|原为)", before))
                if not old_role and re.fullmatch(r"(?:营业|总)?收入", before):
                    old_role = clause[:start].endswith("原披露")
                if not old_role:
                    continue
                if not re.fullmatch(r"[，,]?(?:现)?(?:更正|修正)为", between):
                    continue
                periods = [_anchor_for_amount(pos, end, anchors, clause)
                           for pos, end in ((old_start, old_end), (new_start, new_end))]
                if not all(kind == "period" and _periods_match(fact.effective_period, (period,))
                           for kind, period in periods):
                    continue
                if not _same_amount(old_pair[2], new_pair[2]):
                    pairs.add((old_pair[2], new_pair[2]))
    return pairs


def is_correction(new_fact: Fact, existing_facts: Sequence[Fact], evidence: Evidence,
                  watch: Watch | None = None) -> Fact | None:
    """A same-scope directed correction; caller separately proves chronology."""
    watch = _correction_watch(new_fact, watch)
    if (watch is None or new_fact.event_type != EventType.PROJECT_INCOME
            or not new_fact.effective_period or new_fact.value is None
            or _norm_ws(new_fact.metric) not in {"", "收入", "营业收入", "总收入"}):
        return None
    new_amount = _canonical_wan(new_fact.value, new_fact.unit)
    if new_amount is None:
        return None
    pairs = _income_correction_pairs(new_fact, evidence, watch)
    for old in existing_facts:
        if (old.fact_id == new_fact.fact_id
                or (old.owner_id, old.watch_id) != (new_fact.owner_id, new_fact.watch_id)
                or (old.company_id, old.project_id, old.event_type, old.effective_period)
                != (new_fact.company_id, new_fact.project_id, new_fact.event_type, new_fact.effective_period)
                or _norm_ws(old.metric) not in {"", "收入", "营业收入", "总收入"}
                or old.value is None):
            continue
        old_amount = _canonical_wan(old.value, old.unit)
        if old_amount is not None and any(_same_amount(a, old_amount) and _same_amount(b, new_amount)
                                          for a, b in pairs):
            return old
    return None


def _earlier_evidence(store, old: Fact, new_evidence: Evidence) -> bool:
    try:
        old_evidence = store.get_evidence(old.evidence_id)
    except Exception:
        return False
    # Distinct publications with unknown/equal dates cannot be ordered by IDs or
    # arrival time. Same-document revisions have their separate explicit path.
    old_date = date_ordinal(old_evidence.published_at)
    new_date = date_ordinal(new_evidence.published_at)
    return bool(old_date and new_date and old_date < new_date)


def materialize_event(store, fact: Fact, evidence: Evidence) -> DisclosureEvent:
    if (not fact.owner_id or not fact.watch_id
            or (fact.owner_id, fact.watch_id) != (evidence.owner_id, evidence.watch_id)
            or fact.evidence_id != evidence.evidence_id):
        raise PermissionError("事实与原件必须绑定同一 owner/watch")
    watch = store.get_watch(fact.watch_id)
    if watch.owner_id != fact.owner_id:
        raise PermissionError("事项不属于事实的 owner")
    fp = build_fingerprint(fact)
    eid = scoped_event_id(fact.owner_id, fact.watch_id, fp)
    existing = store.find_event(fp, owner_id=fact.owner_id, watch_id=fact.watch_id)
    prior_facts = []
    if existing:
        prior_facts = [store.get_fact(fid) for fid in existing.fact_ids if _fact_exists(store, fid)]
        prior_facts = [old for old in prior_facts
                       if (old.owner_id, old.watch_id) == (fact.owner_id, fact.watch_id)]

    if existing:
        corrected = [old for old in prior_facts
                     if fact.verification_status == VerificationStatus.ACCEPTED
                     and old.verification_status == VerificationStatus.ACCEPTED
                     and _earlier_evidence(store, old, evidence)
                     and is_correction(fact, [old], evidence, watch) is not None]
        if not corrected and evidence.supersedes_evidence_id:
            # 同一原件的内容修订证明版本替换；不同公告仍须明确更正语义。
            previous = store.get_evidence(evidence.supersedes_evidence_id)
            if ((previous.owner_id, previous.watch_id) == (fact.owner_id, fact.watch_id)
                    and previous.doc_id == evidence.doc_id and previous.source_id == evidence.source_id):
                corrected = [old for old in prior_facts
                             if old.fact_id != fact.fact_id
                             and old.evidence_id == previous.evidence_id
                             and (old.value, old.unit, old.income_assertion, old.statement_type)
                             != (fact.value, fact.unit, fact.income_assertion, fact.statement_type)]
        ev = existing
        ev.fact_ids = list(dict.fromkeys(existing.fact_ids + [fact.fact_id]))
        ev.evidence_ids = list(dict.fromkeys(existing.evidence_ids + [evidence.evidence_id]))
        additions = [old.fact_id for old in corrected if old.fact_id not in fact.contradicts_fact_ids]
        if additions:
            if not fact.contradicts_fact_ids:
                previous_revision = existing.event_revision
                ev.event_revision = previous_revision + 1
                ev.supersedes_revision = previous_revision
            fact.contradicts_fact_ids = list(dict.fromkeys(fact.contradicts_fact_ids + additions))
            store.save_fact(fact)
            # Cross-document correction is a fact-level relationship. Replacing
            # an entire Evidence would hide its unrelated periods/metrics.
        store.save_event(ev)
        return ev

    ev = DisclosureEvent(
        event_id=eid, fingerprint=fp, owner_id=fact.owner_id, watch_id=fact.watch_id,
        company_id=fact.company_id, project_id=fact.project_id,
        event_type=fact.event_type.value, event_date_or_period=fact_date_or_period(fact),
        event_revision=1, fact_ids=[fact.fact_id], evidence_ids=[evidence.evidence_id],
    )
    store.save_event(ev)
    return ev


def reconcile_income_facts(store, watch) -> list[str]:
    """同一项目同一报告期出现不同金额时，先判断是否存在明确更正关系。

    并行抽取可能让更正材料先于原披露入库，这里按披露时间重新排序后补齐更正关系，
    旧金额继续可回看，只退出现行判断。
    """
    facts = [
        f for f in store.list_current_facts(watch.owner_id, watch.watch_id)
        if f.event_type == EventType.PROJECT_INCOME
        and f.verification_status == VerificationStatus.ACCEPTED
    ]
    groups: dict[tuple[str, str, str], list[Fact]] = {}
    for f in facts:
        groups.setdefault((f.company_id, f.project_id, f.effective_period), []).append(f)
    changed: list[str] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        def published(f: Fact) -> str:
            try:
                return store.get_evidence(f.evidence_id).published_at
            except Exception:
                return ""

        for later in sorted(group, key=published):
            try:
                ev = store.get_evidence(later.evidence_id)
            except Exception:
                continue
            before = set(later.contradicts_fact_ids)
            # The same per-old predicate and chronology used on initial arrival
            # also handles arbitrary arrival order and multi-step corrections.
            materialize_event(store, later, ev)
            if set(later.contradicts_fact_ids) != before:
                later.note = "已核实更正关系，旧金额保留可回看"
                store.save_fact(later)
                changed.append(later.fact_id)
    return changed


def _fact_exists(store, fact_id: str) -> bool:
    try:
        store.get_fact(fact_id)
        return True
    except Exception:
        return False
