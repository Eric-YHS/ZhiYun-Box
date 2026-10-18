"""时间归一：把中文/ISO 日期与报告期统一成可比较的时间语义。

披露时间（published_at）、事实发生日（event_date）、状态截至日（effective_at）、
报告期（effective_period）互不等价，排序只能在同一语义内进行。
"""
from __future__ import annotations

import re
from datetime import date

_CN_DATE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_CN_MONTH = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月(?!\s*\d{1,2}\s*日)")
_ISO_DATE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")

_PERIOD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(20\d{2})\s*年?\s*半年度"), "{y}H1"),
    (re.compile(r"(20\d{2})\s*年?\s*上半年"), "{y}H1"),
    (re.compile(r"(20\d{2})\s*年?\s*下半年"), "{y}H2"),
    (re.compile(r"(20\d{2})\s*年?\s*第?\s*一?\s*季度"), "{y}Q1"),
    (re.compile(r"(20\d{2})\s*年?\s*一?\s*季度"), "{y}Q1"),
    (re.compile(r"(20\d{2})\s*年?\s*第?\s*二?\s*季度"), "{y}Q2"),
    (re.compile(r"(20\d{2})\s*年?\s*二?\s*季度"), "{y}Q2"),
    (re.compile(r"(20\d{2})\s*年?\s*第?\s*三?\s*季度"), "{y}Q3"),
    (re.compile(r"(20\d{2})\s*年?\s*三?\s*季度"), "{y}Q3"),
    (re.compile(r"(20\d{2})\s*年?\s*第?\s*四?\s*季度"), "{y}Q4"),
    (re.compile(r"(20\d{2})\s*年?\s*四?\s*季度"), "{y}Q4"),
    (re.compile(r"(20\d{2})\s*年?\s*前三季度"), "{y}Q1-Q3"),
    (re.compile(r"(20\d{2})\s*年?\s*上半年"), "{y}H1"),
]

_PERIOD_SPANS = {
    "H1": ("-01-01", "-06-30"),
    "H2": ("-07-01", "-12-31"),
    "Q1": ("-01-01", "-03-31"),
    "Q2": ("-04-01", "-06-30"),
    "Q3": ("-07-01", "-09-30"),
    "Q4": ("-10-01", "-12-31"),
}

# 明确的年度原文；裸年份只作为候选规范形式接受，不从任意正文数字推全年。
_ANNUAL_TEXT = re.compile(
    r"(?<![A-Za-z0-9])(?:FY\s*(?P<fy>20\d{2})|(?P<year>20\d{2})\s*"
    r"(?:FY|年(?:度|全年)?|年度|全年))(?![A-Za-z0-9])", re.I)
_SUBYEAR_TEXT = r"(?:上半年度|上半年|下半年|半年度|前三季度|第?[一二三四]季度)"
_SUBYEAR_SUFFIX = re.compile(r"\s*" + _SUBYEAR_TEXT)
_MONTH_NUMBER = r"(?:\d{1,2}|[一二三四五六七八九十]+)"

# 这些范围不是已支持的完整年度/半年度/季度。它们形成显式 unknown 锚点，
# 不能承接前面的报告年度。这里只识别阻断范围，不尝试做月份/日期区间 NLP。
_UNSUPPORTED_PERIOD = re.compile("|".join((
    rf"(?:截至|截止)(?:到)?\s*(?:20\d{{2}}\s*(?:年(?:\s*(?:{_SUBYEAR_TEXT}|"
    rf"{_MONTH_NUMBER}\s*月(?:\s*\d{{1,2}}\s*日)?))?|-\d{{1,2}}-\d{{1,2}})|{_MONTH_NUMBER}\s*月(?:\s*\d{{1,2}}\s*日)?)",
    r"(?:截至|截止)(?:到)?(?:目前|现在|今日|当日|本日|报告日)",
    r"20\d{2}\s*年\s*(?:初(?:至今|以来|至|起|迄今)|至今|以来|末|底)",
    r"(?:年初|今年|本年)(?:至今|以来|迄今)|(?<![A-Za-z])YTD(?![A-Za-z])",
    rf"20\d{{2}}\s*年\s*{_MONTH_NUMBER}\s*(?:[-—–~～至到]\s*{_MONTH_NUMBER})?\s*月(?:\s*\d{{1,2}}\s*日)?",
    r"20\d{2}\s*[-/]\s*\d{1,2}\s*[-/]\s*\d{1,2}",
    rf"20\d{{2}}\s*(?:年(?:度|全年)?|年度|全年)?\s*[-—–~～至到与和、及]\s*"
    rf"20\d{{2}}\s*(?:年(?:度|全年)?|年度|全年)?\s*(?:{_SUBYEAR_TEXT})?",
    r"(?:累计\s*)?(?:近|最近|过去|累计)\s*(?:\d{1,2}|[一二两三四五六七八九十]+)\s*年",
    rf"{_MONTH_NUMBER}\s*[-—–~～至到]\s*{_MONTH_NUMBER}\s*月",
    rf"(?:前\s*{_MONTH_NUMBER}\s*个?月|{_MONTH_NUMBER}\s*月(?:\s*\d{{1,2}}\s*日)?)",
)), re.I)


def unsupported_period_spans(text: str) -> list[tuple[int, int, str]]:
    """显式不支持的区间范围，用于阻断期间借用，而非归一成某个年份。"""
    return [(m.start(), m.end(), m.group(0)) for m in _UNSUPPORTED_PERIOD.finditer(text or "")]


def annual_period_tokens(text: str) -> list[tuple[int, int, str]]:
    """正文明确年度的 (start, end, YYYY)，排除日期、子年度和跨年区间。"""
    text = text or ""
    unsupported = unsupported_period_spans(text)
    out = []
    for m in _ANNUAL_TEXT.finditer(text):
        if _SUBYEAR_SUFFIX.match(text[m.end():]):
            continue
        if any(start < m.end() and m.start() < end for start, end, _ in unsupported):
            continue
        out.append((m.start(), m.end(), m.group("fy") or m.group("year")))
    return out


def normalize_date(text: str) -> str:
    """从任意文本里抽出第一个可识别日期，返回 YYYY-MM-DD，无则空串。"""
    if not text:
        return ""
    m = _ISO_DATE.search(text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = _CN_DATE.search(text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = _CN_MONTH.search(text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-01"
    return ""


def normalize_period(text: str) -> str:
    """精确报告期归一：全年 YYYY、半年度 YYYYH1、季度 YYYYQ1 等。

    未知范围返回空串，不从任意文本兜底年份；年初至今/月份区间不是全年。
    """
    if not text:
        return ""
    t = text.strip()
    m = re.match(r"^(20\d{2})\s*[Hh]([12])$", t)
    if m:
        return f"{m.group(1)}H{m.group(2)}"
    m = re.match(r"^(20\d{2})\s*[Qq]([1-4])$", t)
    if m:
        return f"{m.group(1)}Q{m.group(2)}"
    m = re.match(r"^(20\d{2})\s*[Qq]([1-4])\s*[-~]\s*[Qq]([1-4])$", t)
    if m:
        return f"{m.group(1)}Q{m.group(2)}-Q{m.group(3)}"
    for pat, tpl in _PERIOD_PATTERNS:
        m = pat.fullmatch(t)
        if m:
            return tpl.format(y=m.group(1))
    if re.fullmatch(r"20\d{2}", t):
        return t
    annual = annual_period_tokens(t)
    if len(annual) == 1 and annual[0][:2] == (0, len(t)):
        return annual[0][2]
    return ""


def period_end(period: str) -> float:
    """报告期结束时间排序键；无法识别返回 0。"""
    return period_bounds(period)[1]


def period_bounds(period: str) -> tuple[float, float]:
    """返回 (start_ordinal, end_ordinal)；无法识别返回 (0, 0)。"""
    if not period:
        return (0.0, 0.0)
    p = normalize_period(period) or period
    if re.fullmatch(r"20\d{2}", p):
        return (float(date(int(p), 1, 1).toordinal()), float(date(int(p), 12, 31).toordinal()))
    m = re.match(r"^(20\d{2})(H[12]|Q[1-4])(?:-(H[12]|Q[1-4]))?$", p)
    if not m:
        return (0.0, 0.0)
    year = m.group(1)
    first, last = m.group(2), (m.group(3) or m.group(2))
    s_suffix = _PERIOD_SPANS[first[0] + first[1]][0]
    e_suffix = _PERIOD_SPANS[last[0] + last[1]][1]
    try:
        start = date.fromisoformat(f"{year}{s_suffix}").toordinal()
        end = date.fromisoformat(f"{year}{e_suffix}").toordinal()
    except ValueError:
        return (0.0, 0.0)
    return (float(start), float(end))


def date_ordinal(iso: str) -> float:
    """日期排序键；空返回 0。"""
    d = normalize_date(iso)
    if not d:
        return 0.0
    try:
        return float(date.fromisoformat(d).toordinal())
    except ValueError:
        return 0.0


def signed_status_date(content: str, status_span: str) -> tuple[str, str]:
    """公告明确报告近期已发生状态时，用落款日作截至日，不推造发生日。

    只接受有明确当前状态词、无自身完整日期、且公告尾部有唯一董事会落款日
    的表述。网页发布日期、正文任意日期、计划和历史回顾不能提供这个锚点。
    返回（截至日，原文日期片段），不足以核实时返回两个空串。
    """
    span = "".join((status_span or "").split())
    if not re.search(r"已于(?:近日|近期)|(?:近日|近期)已|现已|目前已", span):
        return "", ""
    if _CN_DATE.search(span) or _ISO_DATE.search(span):
        return "", ""
    if re.search(r"尚未|还未|并未|没有|暂未|预计|计划|拟于|将于|曾经|回顾", span):
        return "", ""
    footer = (content or "")[-600:]
    matches = list(re.finditer(
        r"董事会\s*(?P<date>20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|20\d{2}-\d{2}-\d{2})",
        footer))
    if len(matches) != 1:
        return "", ""
    original = matches[0].group("date")
    iso = normalize_date(original)
    return (iso, original) if date_ordinal(iso) else ("", "")


def periods_overlap(a: str, b: str) -> bool:
    sa, ea = period_bounds(a)
    sb, eb = period_bounds(b)
    if not ea or not eb:
        return False
    return not (ea < sb or eb < sa)
