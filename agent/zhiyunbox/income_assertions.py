"""收入原文断言：在同一条表述内绑定指标、肯否、期间和数值单位。

只处理已限定的文本范围；项目归属、候选准入、最终决策和事件落库由 rules 负责。
本模块不导入 rules，不读取存储或调用模型。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

from .models import Fact
from .timeutil import annual_period_tokens, normalize_period, unsupported_period_spans


_NEG_INCOME = re.compile(
    r"(尚未|还未|未|没有|暂未|并未)\s*(正式)?\s*(实现|形成|产生|取得|录得|贡献)?\s*(?:营业)?收入")
_NEG_INCOME_ALT = re.compile(r"(尚未形成收入|未形成收入|尚未产生收入|未产生收入|收入为零|尚无收入)")

# 已实现收入的指标谓词：实现类动词 + （营业/总）+ 收入，或"收入由…更正为…"
# 的更正表述。投入/利润/成本/营收不含收入谓词，不能仅凭共同金额与
# 报告期冒充项目收入——项目、指标谓词、肯否、报告期、数值与单位
# 必须绑定同一断言。
_INCOME_REALIZED = re.compile(
    r"(实现|取得|录得|形成|确认|贡献|获得|赚取|产生|获取)\s*(?:营业|总)?\s*收入"
    r"|(?:营业|总)?收入[^。；，]{0,14}?(?:更正|修正|调整)\s*为")
# 指标词：收入类与其它财务指标。金额归属于它前面最近的指标词，
# 同句多个指标必须分别绑定——"实现收入1200万元及净利润300万元"里
# 300 属于净利润，不能因为同在一个从句里就拿来充当收入。
_METRIC_WORDS = re.compile(
    r"(?P<income>(?:营业|总)?收入|营收|营业额)"
    r"|(?P<other>(?:净)?利润|毛利|毛利率|投入|投资|成本|费用|资产|负债|现金流|产能|产量|销量|税收|亏损)")
# 收入为零的显式表述："实现收入0万元" 与否定表述都算明确为零
_ZERO_INCOME = re.compile(r"收入\s*(?:约|为|共计|合计)?\s*(?:[+\-−－﹣＋负]\s*)?0(?:\.0+)?\s*(?:万元|亿元|元)")

# 报告期表述：上半年/前三季度/第X季度（用于把收入报告期绑定到原文）。
# 年份可以与期间词分开出现（"2026年上半年"），也可以只写期间词
# （"上半年"，年份由披露年兜底）——两者都要能绑定。
_PERIOD_EXPR: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"上半年度"), "H1"),
    (re.compile(r"上半年"), "H1"),
    (re.compile(r"下半年"), "H2"),
    (re.compile(r"前三季度"), "Q1-Q3"),
    (re.compile(r"第?一季度"), "Q1"),
    (re.compile(r"第?二季度"), "Q2"),
    (re.compile(r"第?三季度"), "Q3"),
    (re.compile(r"第?四季度"), "Q4"),
    (re.compile(r"半年度"), "H1"),
]
_PERIOD_PART = re.compile(r"^(?:20\d{2}|(?:20\d{2})?(H[12]|Q[1-4](?:-Q[1-4])?))$")

def _periods_in_text(text: str) -> set[str]:
    """原文里出现的报告期：带年份的返回 2026H1，只写期间词的返回 H1。"""
    return {tok for _, tok in _period_tokens_in(text)}

def _income_segments_with_pos(clause: str) -> list[tuple[str, int]]:
    """从句里收入谓词直接管辖的片段，附带它在从句里的起始位置。

    数字只与"管辖它的指标词"绑定；找不到收入片段时不能回退到
    投入/利润等其他指标的数字。
    """
    text = clause or ""
    marks = [(m.start(), bool(m.group("income")))
             for m in _METRIC_WORDS.finditer(text)]
    out: list[tuple[str, int]] = []
    for i, (start, is_income) in enumerate(marks):
        if not is_income:
            continue
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        out.append((text[start:stop], start))
    return out


def _income_segments(clause: str) -> list[str]:
    return [seg for seg, _start in _income_segments_with_pos(clause)]


def _income_segment_probe(clause: str, seg_start: int, seg: str) -> str:
    """收入片段的判定窗口：上一条指标词结束 -> 本片段结束。

    否定/肯否标记紧贴指标词之前（"未实现收入"），"收入为零"在片段内部；
    窗口下界取上一条**指标词末尾**，既能覆盖谓语，又不会把上一个指标词的
    读数或另一期的否定表述带进来——"旧期为零，本期实现收入1200万元"
    里的否定只属于旧期那条断言。
    """
    lower = 0
    for m in _METRIC_WORDS.finditer(clause or ""):
        if m.end() <= seg_start:
            lower = m.end()
        else:
            break
    text = clause or ""
    return text[lower:seg_start + len(seg)]


# 金额必须与单位成对提取：只出现数字、或只出现单位，都不构成金额证据。
_AMOUNT_WITH_UNIT = re.compile(
    r"(?<![0-9.,+\-−－﹣＋负])([+\-−－﹣＋负]?\s*[0-9][0-9,]*(?:\.[0-9]+)?)\s*(亿元|万元|元)")
_AMOUNT_SIGNS = str.maketrans({"−": "-", "－": "-", "﹣": "-", "负": "-", "＋": "+"})
# 单位归一：一律折算成万元。换算只对"同一条断言里的(数值,单位)对"生效，
# 不能拿 A 处的数字配 B 处的单位——那会把 1200万元 放大成 1200亿元。
_UNIT_TO_WAN = {"亿元": 10000.0, "万元": 1.0, "元": 0.0001}
# 多报告期并列时的合计/累计表述：金额是几期之和，不能唯一归到某一期。
_AGGREGATE_MARK = re.compile(r"(合计|累计|共计|总计|分别|之和|平均)")
# 比较期间记号：其后（或紧邻其前）的金额属于对照期，不是本期金额。
# 括号只是标点，不决定归属——括号内外一视同仁，按记号位置判定。
# "年初"只在作基线时算对照（较年初/年初为…）；"年初至今/今年以来"是区间
# 表述，既不是对照金额也不是可唯一定位的报告期，不能当对照期排除。
_COMPARISON_ANCHOR = re.compile(
    r"(上一年同期|上年同期|去年同期|上一期|上年|去年|上期|同比|环比|同期"
    r"|年初(?!至今|以来|至|起|迄今))")


@dataclass
class _IncomeAssertion:
    """原文里的一条收入断言：报告期 + 该片段内成对的（数值,单位）。

    一条断言内部的字段可以互相印证（含括号里的等价换算），
    不同断言之间不能借字段——报告期、金额、单位必须来自同一条。
    """

    periods: tuple[str, ...]
    pairs: list[tuple[float, str, float]]
    text: str
    ambiguous: str = ""        # 非空 = 这条金额无法唯一归期，值是原因
    zero: bool = False         # 该断言自身明示为零（收入为零 / 未实现收入 / 收入0万元）


def _period_tokens_in(text: str) -> list[tuple[int, str]]:
    """带位置的报告期记号：一个记号开启一个报告期范围。"""
    text = text or ""
    found: list[tuple[int, int, str]] = []
    unsupported = unsupported_period_spans(text)
    for pat, part in _PERIOD_EXPR:
        for m in pat.finditer(text):
            if any(start < m.end() and m.start() < end for start, end, _ in unsupported):
                continue
            head = text[max(0, m.start() - 6):m.start()]
            ym = re.search(r"(20\d{2})\s*年?\s*$", head)
            found.append((m.start(), m.end(), f"{ym.group(1)}{part}" if ym else part))
    found.extend(annual_period_tokens(text))
    found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    out: list[tuple[int, str]] = []
    last_end = -1
    for start, end, tok in found:
        if start < last_end:
            continue              # "上半年度"与"上半年"重叠，只保留先出现的
        out.append((start, tok))
        last_end = end
    return out


def _anchor_at(pos: int, anchors: Sequence[tuple[int, str, str]]) -> tuple[str, str]:
    """金额归属：前面最近的期间/对照锚点；前面没有就取后面最近的。

    返回 (kind, token)，kind 为 period（本期）或 comparison（对照期）。
    对照期金额会被排除在本期断言之外——括号内外同样处理。
    """
    prev: tuple[str, str] = ("", "")
    for apos, kind, tok in anchors:
        if apos <= pos:
            prev = (kind, tok)
        elif not prev[0]:
            return kind, tok
        else:
            break
    return prev


def _income_period_anchors(
        clause: str, current: tuple[str, str], parents: list[tuple[str, str]],
) -> tuple[list[tuple[int, str, str]], tuple[str, str]]:
    """有类型的期间上下文：逗号承接，括号关闭恢复外层，句号/分号结束范围。

    unknown 是显式边界，禁止再借整句/报告期间兜底；comparison 同样要
    随后续分句保留，直到新期间、项目断点或范围结束。
    """
    events = [(p, "period", t) for p, t in _period_tokens_in(clause)]
    events += [(m.start(), "comparison", m.group(0))
               for m in _COMPARISON_ANCHOR.finditer(clause)]
    events += [(start, "unknown", text) for start, _end, text in unsupported_period_spans(clause)]
    events += [(i, "boundary", ch) for i, ch in enumerate(clause)
               if ch in "（(）)。！？!?；;"]
    events.sort(key=lambda e: e[0])
    anchors = [(-1, *current)]
    for pos, kind, tok in events:
        if kind != "boundary":
            current = (kind, tok)
        elif tok in "（(":
            parents.append(current)
            continue
        elif tok in "）)":
            current = parents.pop() if parents else ("unknown", "")
            # 恢复点位于右括号之后，不是括号内金额的“后置期间限定”。
            anchors.append((pos + 1, *current))
            continue
        else:
            current = ("unknown", "")
            parents.clear()
        anchors.append((pos, *current))
    return anchors, current


# 后置限定：金额与限定词之间只允许系动词（"1000万元为上年同期收入"）。
_COPULA_LINK = re.compile(r"^[\s\u3000]*(?:为|是|系|属于|即|乃|均为|则是)?[\s\u3000]*$")
# 并列金额共用同一个后置限定（"1000万元、1200万元为上年同期收入"）：
# 只允许顿号/和/与/及连接，逗号是分句边界，不能把后一个限定拉到前一个金额上。
_COORD_LINK = re.compile(
    r"^[\s\u3000、和与及]*(?:[0-9][0-9,]*(?:\.[0-9]+)?[\s\u3000]*(?:亿元|万元|元)"
    r"[\s\u3000、和与及]*)+(?:为|是|系)?[\s\u3000]*$")
# 限定词后面紧跟金额时，它修饰的是后面那个金额，不是前面的。
_LEADING_AMOUNT = re.compile(r"^[\s\u3000（(，,：:为是系约达共计合计分别]*[0-9]")


def _trailing_anchor(end: int, anchors: Sequence[tuple[int, str, str]],
                     clause: str) -> tuple[str, str] | None:
    """金额后面的期间限定：只有"紧贴这个金额、且不修饰别的金额"时才算数。

    "1000万元为上年同期收入"里的 上年同期 修饰前面的 1000万元；
    "1200万元（上年同期为1000万元）"里的 上年同期 修饰后面的 1000万元，
    对 1200 不成立——否则后置限定会把同一句里的本期金额一并吞掉。
    括号与逗号都是限定边界，只有系动词或并列顿号能把它接到前面的金额上。
    """
    text = clause or ""
    for apos, kind, tok in anchors:
        if apos < end or (kind == "unknown" and not tok):
            continue
        gap = text[end:apos]
        if "（" in gap or "(" in gap:
            return None                     # 括号开启新的限定组
        if not (_COPULA_LINK.match(gap) or _COORD_LINK.match(gap)):
            return None                     # 逗号/其他措辞隔开，不构成后置限定
        token_end = next((stop for start, stop, value in annual_period_tokens(text)
                          if start == apos and value == tok), apos + len(tok))
        tail = text[token_end:token_end + 10]
        if _LEADING_AMOUNT.match(tail):
            return None                     # 这个限定词修饰的是它后面的金额
        return kind, tok
    return None


def _anchor_for_amount(pos: int, end: int, anchors: Sequence[tuple[int, str, str]],
                       clause: str) -> tuple[str, str]:
    """金额的期间归属：后置限定优先，其次前面最近的锚点，再其次后面最近的。

    前置（"上年同期收入为1000万元"）与后置（"1000万元为上年同期收入"）是
    同义语序，必须得到同一个归属；无法确定时由调用方判为不可用。
    """
    return _trailing_anchor(end, anchors, clause) or _anchor_at(pos, anchors)


def _amount_pairs_with_pos(
        text: str, base: int = 0
) -> list[tuple[tuple[float, str, float], int, int]]:
    """把片段里的金额抽成（(原值, 原单位, 折算万元), 起点, 终点）。"""
    out: list[tuple[tuple[float, str, float], int, int]] = []
    for m in _AMOUNT_WITH_UNIT.finditer(text or ""):
        try:
            original = Decimal("".join(m.group(1).translate(_AMOUNT_SIGNS).split()).replace(",", ""))
            value = float(original)
        except ValueError:
            continue
        unit = m.group(2)
        out.append(((value, unit, float(original * Decimal(str(_UNIT_TO_WAN[unit])))),
                    base + m.start(), base + m.end()))
    return out


def _income_assertions(scope: Sequence[str], sentence: str,
                       want: str = "realized") -> list[_IncomeAssertion]:
    """把检查范围拆成一条条收入断言，供整条候选比对。

    want: realized（肯定且已实现的收入）| none（否定或为零）| any（任一收入表述）。
    有类型的期间上下文沿原文顺序承接；对照标记和范围断点不能退回报告期。
    同一句里出现两个报告期时，各自金额归属各自期间，不会互相借用。
    """
    sentence_periods = _periods_in_text(sentence)
    fallback = next(iter(sentence_periods)) if len(sentence_periods) == 1 else ""
    out: list[_IncomeAssertion] = []
    current = ("period", fallback) if fallback else ("unknown", "")
    parents: list[tuple[str, str]] = []
    for clause in scope:
        if not clause:
            current = ("unknown", "")
            parents.clear()
            continue
        tokens = _period_tokens_in(clause)
        distinct = {tok for _, tok in tokens}
        anchors, current = _income_period_anchors(clause, current, parents)
        segments = _income_segments_with_pos(clause)
        for seg, seg_start in segments:
            # 肯否必须逐条断言判定：同一个从句里可以有"旧期为零"和
            # "本期已实现"两条相反断言，从句级一刀切会让它们互相否定。
            probe = _income_segment_probe(clause, seg_start, seg)
            negated = bool(_NEG_INCOME.search(probe) or _NEG_INCOME_ALT.search(probe))
            zero = bool(_ZERO_INCOME.search(probe))
            if want == "realized":
                keep = (not negated) and bool(_INCOME_REALIZED.search(probe))
            elif want == "none":
                keep = negated or zero
            else:
                keep = True
            groups: dict[str, list[tuple[float, str, float]]] = {}
            ambiguous: dict[str, list[tuple[float, str, float]]] = {}
            unclear: dict[str, list[tuple[float, str, float]]] = {}
            for pair, pos, end in _amount_pairs_with_pos(seg, seg_start):
                # 锚点在整句范围内定位：后置限定即使被指标词切到片段之外
                # （"（1000万元为上年同期收入）"里的后一个"收入"），
                # 也仍能作用到它修饰的那个金额。
                kind, tok = _anchor_for_amount(pos, end, anchors, clause)
                if kind == "comparison":
                    # 对照期金额无论本条断言要匹配肯否，都不能成为本期证据；
                    # 保留它是为了在候选撞上这个数时给出准确原因。
                    ambiguous.setdefault(
                        f"该金额属于对照期间「{tok}」，不是本期金额，"
                        "不能作为本期收入证据", []).append(pair)
                    continue
                if not keep:
                    continue
                if kind != "period":
                    reason = (f"该收入表述限定为「{tok}」，不是可确定的全年/半年度/季度报告期"
                              if tok else "该收入断言缺少可确定的报告期，不能借用报告所属期间")
                    unclear.setdefault(reason, []).append(pair)
                    continue
                if len(distinct) > 1 and _AGGREGATE_MARK.search(clause[max(0, pos - 8):pos]):
                    unclear.setdefault(
                        "原文把该金额与多个报告期并列（合计/累计/分别表述），"
                        "无法唯一定位它属于哪一期", []).append(pair)
                    continue
                period = tok
                groups.setdefault(period, []).append(pair)
            if keep:
                for period, pairs in groups.items():
                    out.append(_IncomeAssertion(periods=(period,) if period else (),
                                                pairs=pairs, text=seg,
                                                zero=negated or all(c == 0 for _, _, c in pairs)))
                if (not groups and not unclear and len(distinct) > 1
                        and _AGGREGATE_MARK.search(probe)):
                    # 金额未披露也不能把多个期间合计成某一个完整报告期。
                    unclear["原文收入合计涉及多个报告期，无法唯一归期"] = []
                if not groups and not unclear:
                    # 本期没有金额，但本期的肯否依然是一条断言：对照期金额
                    # 被排除只是"不能用它的数"，不能顺手把"本期未实现收入"
                    # 这条事实一起删掉。合计/无法归期(unclear)仍算本期金额不明。
                    kind, tok = _anchor_at(seg_start, anchors)
                    if kind == "comparison":
                        # 这条收入断言本身就属于对照期（"…报告披露：上年同期未实现
                        # 收入"）：报告所属期间只是上下文，不能把对照期的断言回填
                        # 成本期事实——否定、肯定、金额空缺都不例外。
                        out.append(_IncomeAssertion(
                            periods=(), pairs=[], text=seg,
                            ambiguous=f"该收入表述属于对照期间「{tok}」，"
                                      "不能作为本期收入证据"))
                    elif kind == "period":
                        out.append(_IncomeAssertion(periods=(tok,),
                                                    pairs=[], text=seg,
                                                    zero=negated))
                    else:
                        out.append(_IncomeAssertion(
                            periods=(), pairs=[], text=seg,
                            ambiguous=(f"该收入表述限定为「{tok}」，不是可确定的全年/半年度/季度报告期"
                                       if tok else "该收入断言缺少可确定的报告期，不能借用报告所属期间")))
            for reason, pairs in list(ambiguous.items()) + list(unclear.items()):
                out.append(_IncomeAssertion(periods=(), pairs=pairs, text=seg,
                                            ambiguous=reason))
        # 片段外的对照数也保留不可用原因，包括没有收入指标词的从句，
        # 以及“1000万元为上年同期收入”中位于指标词之前的金额。
        for pair, pos, end in _amount_pairs_with_pos(clause):
            if any(start <= pos < start + len(seg) for seg, start in segments):
                continue
            kind, tok = _anchor_for_amount(pos, end, anchors, clause)
            if kind != "comparison":
                continue
            out.append(_IncomeAssertion(
                periods=(), pairs=[pair], text=clause,
                ambiguous=f"该金额属于对照期间「{tok}」，不是本期金额，"
                          "不能作为本期收入证据"))
    return out


def _periods_match(candidate: str, periods: tuple[str, ...]) -> bool:
    """候选报告期是否落在同一条断言的报告期里（年份未写明时按披露年兜底）。"""
    if not candidate:
        return True
    norm = normalize_period(candidate) or candidate
    m = _PERIOD_PART.match(norm)
    if m is None:
        return False
    part = m.group(1) or ""  # YYYY 是完整年度，不能与 H1/Q1 等子年度互换
    year = norm[:4] if norm[:4].isdigit() else ""
    for tok in periods:
        tok_year = tok[:4] if tok[:4].isdigit() else ""
        tok_part = tok[4:] if tok_year else tok
        if tok_part != part:
            continue
        if tok_year and year and tok_year != year:
            continue
        return True
    return False


def _canonical_wan(value: float, unit: str) -> float | None:
    factor = _UNIT_TO_WAN.get((unit or "").strip())
    if factor is None:
        return None
    return float(Decimal(str(value)) * Decimal(str(factor)))


def _same_amount(left: float, right: float) -> bool:
    """Compare 万元 amounts without a tolerance growing with their magnitude.

    Decimal unit conversion avoids binary multiplication error. A fixed 1e-9
    万元 (0.00001 yuan) allowance covers tiny float input noise, far below one
    cent; it is not a reporting precision or an amount-dependent rounding rule.
    """
    a, b = Decimal(str(left)), Decimal(str(right))
    return a.is_finite() and b.is_finite() and abs(a - b) <= Decimal("1e-9")


def _income_assertion_support(assertions: Sequence[_IncomeAssertion],
                              fact: Fact) -> tuple[list[_IncomeAssertion], str]:
    """返回实际支持候选的断言，供金额校验与零语义共用同一绑定。"""
    period = fact.effective_period or ""
    period_hit = False
    matched: list[_IncomeAssertion] = []
    for a in assertions:
        if a.ambiguous:
            continue
        if not _periods_match(period, a.periods):
            continue
        period_hit = True
        if fact.value is None:
            matched.append(a)
            continue
        canon = _canonical_wan(fact.value, fact.unit)
        if canon is None:
            return [], (f"金额单位缺失或无法识别：{fact.unit or '（空）'}，"
                           "不能与原文的数值单位对成对核对")
        # 原文明示为零时，也必须先换算单位再按共同精度核对；
        # raw 的 1e-10 亿元是 0.01 元，不能因为数字很小就当成零。
        # 有金额对时只用该期间自己的数字，不能借另一期间的 zero 标记。
        if ((a.zero and not a.pairs and _same_amount(canon, 0))
                or any(_same_amount(c, canon) for _, _, c in a.pairs)):
            matched.append(a)
    if matched:
        return matched, ""
    if fact.value is not None:
        canon = _canonical_wan(fact.value, fact.unit)
        if canon is not None:
            for a in assertions:
                if not a.ambiguous:
                    continue
                if any(_same_amount(c, canon) for _, _, c in a.pairs):
                    return [], a.ambiguous
    if not period_hit:
        if assertions and all(a.ambiguous for a in assertions):
            return [], assertions[0].ambiguous
        if not period:
            return [], "原文没有可唯一定位的收入断言"
        return [], (f"原文没有与报告期 {period} 同属一条收入断言的表述"
                       "（报告期、金额、单位不能分开匹配）")
    return [], (f"引文中该报告期的收入断言不含 {_fmt_value(fact.value)}{fact.unit or ''}"
                   "（金额与单位必须成对出自同一条断言，不能借用其他报告期"
                   "或其他指标的数字）")


def _match_income_assertion(assertions: Sequence[_IncomeAssertion],
                            fact: Fact) -> tuple[bool, str]:
    matched, why = _income_assertion_support(assertions, fact)
    return bool(matched), why


def _income_support_zero(assertions: Sequence[_IncomeAssertion],
                         fact: Fact) -> tuple[bool, str]:
    """确证零须来自已绑定的源断言；同期间零/非零混合不能任取一条。"""
    matched, why = _income_assertion_support(assertions, fact)
    if not matched:
        return False, ""  # 未证明零仍由通常一致性校验给出具体不可用原因。
    zero_states = set()
    for a in matched:
        # 源数字自身须为零，不把很小的非零数按候选比较容差变成零。
        zero_states.update(c == 0 for _, _, c in a.pairs)
        if not a.pairs:
            zero_states.add(a.zero)
    if len(zero_states) > 1:
        return False, "该报告期同时有零与非零收入断言，无法唯一确定该候选的收入语义"
    return zero_states == {True}, ""


def _fmt_value(v: float | None) -> str:
    if v is None:
        return ""
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:,.2f}"
