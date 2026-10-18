"""对象注册表：公司与项目的规范名称、别名与解析。

需求理解阶段用自然语言中的称呼匹配到规范对象；
事实校验阶段用项目归属判断该事实是否属于当前关注事项。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from .models import SubjectCandidate

_BRACKET = re.compile(r"[（(]([^）)]+)[）)]")


def derive_aliases(name: str) -> list[str]:
    """从规范名派生常见简称，例如"（一期）"→"一期项目"。"""
    out = {name}
    m = _BRACKET.search(name)
    if m:
        inner = m.group(1)
        out.add(inner)
        out.add(f"{inner}项目")
        out.add(name.replace(m.group(0), ""))
    # 不生成删掉全部名称主干的别名；这种“简称”没有主体辨识信息。
    # 公司名去掉组织形式后缀，便于匹配口语称呼
    m2 = re.search(r"(股份有限公司|股份公司|有限公司|集团公司|公司)$", name)
    if m2 and m2.start() >= 2:
        out.add(name[: m2.start()])
    return sorted((a for a in out if len(a) >= 2), key=lambda alias: (-len(alias), alias))


def _match_score(text: str, alias: str) -> tuple[int, int]:
    """原文完整别名优先，其次比较实际共有片段，不能用候选名称长度抢胜。"""
    if not text or not alias:
        return (0, 0)
    if alias in text:
        return (2, len(alias))
    for size in (6, 5, 4):
        for i in range(len(text) - size + 1):
            if text[i:i + size] in alias:
                return (1, size)
    return (0, 0)


def _unique_match(text: str, subjects: Iterable[tuple[str, list[str]]]) -> str | None:
    scores = {ident: max((_match_score(text, alias) for alias in aliases), default=(0, 0))
              for ident, aliases in subjects}
    best = max(scores.values(), default=(0, 0))
    winners = [ident for ident, score in scores.items() if score == best]
    return winners[0] if best != (0, 0) and len(winners) == 1 else None


class SubjectRegistry:
    def __init__(self) -> None:
        self.companies: dict[str, dict] = {}
        self.projects: dict[str, dict] = {}

    @classmethod
    def from_corpus(cls, index_path: str | Path) -> "SubjectRegistry":
        reg = cls()
        data = json.loads(Path(index_path).read_text(encoding="utf-8"))
        for d in data.get("documents", []):
            cid = d.get("company_id", "")
            if cid and cid not in reg.companies:
                reg.companies[cid] = {
                    "id": cid,
                    "name": d.get("company_name", ""),
                    "aliases": derive_aliases(d.get("company_name", "")),
                }
            pid = d.get("project_id", "")
            if pid and pid not in reg.projects:
                reg.projects[pid] = {
                    "id": pid,
                    "company_id": cid,
                    "name": d.get("project_name", ""),
                    "aliases": derive_aliases(d.get("project_name", "")),
                }
        return reg

    def project_ids_for_company(self, company_id: str) -> list[str]:
        return [p["id"] for p in self.projects.values() if p["company_id"] == company_id]

    def match_company(self, text: str) -> str | None:
        return _unique_match(text, ((cid, c["aliases"]) for cid, c in self.companies.items()))

    def match_project(self, text: str, company_id: str = "") -> str | None:
        return _unique_match(text, ((pid, p["aliases"]) for pid, p in self.projects.items()
                                   if not company_id or p["company_id"] == company_id))

    def subject_error(self, company_id: str, project_id: str) -> str:
        """业务准入也必须核对规范ID，不能只相信模型或草稿非空。"""
        if company_id and company_id not in self.companies:
            return "公司未登记，请确认公司主体"
        if project_id:
            project = self.projects.get(project_id)
            if project is None:
                return "项目未登记，请确认项目主体"
            if company_id and project["company_id"] != company_id:
                return "公司与项目归属不一致，请确认公司和项目"
        return ""

    def candidates(self, text: str) -> list[SubjectCandidate]:
        """给出文本里可能指向的公司/项目候选，供澄清时选择。"""
        out: list[SubjectCandidate] = []
        cids = {self.match_company(text)} if self.match_company(text) else set(self.companies)
        for cid in cids:
            if not cid:
                continue
            company = self.companies.get(cid, {})
            pids = self.project_ids_for_company(cid)
            matched = self.match_project(text, cid)
            hit_pids = [matched] if matched else []
            for pid in (hit_pids or pids):
                p = self.projects[pid]
                out.append(SubjectCandidate(
                    company_id=cid, company_name=company.get("name", ""),
                    project_id=pid, project_name=p["name"],
                    source_span=p["name"], confidence=0.9 if pid in hit_pids else 0.4,
                ))
        return out

    def describe(self, company_id: str, project_id: str) -> tuple[str, str]:
        c = self.companies.get(company_id, {}).get("name", company_id)
        p = self.projects.get(project_id, {}).get("name", project_id)
        return c, p


def load_registry(path: str | Path) -> SubjectRegistry:
    p = Path(path)
    if p.exists():
        return SubjectRegistry.from_corpus(p)
    return SubjectRegistry()
