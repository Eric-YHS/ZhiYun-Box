"""公开公告取证样例：真实披露 → 原文 → 候选事实 → 业务核验。

用法（原生 PowerShell）：
    $env:PYTHONPATH='agent'
    ..\\.venv-agent\\Scripts\\python.exe -m zhiyunbox.announcement_sample --out agent/data/announcements

处理两条真实披露（公开、免登录、免费；深交所官方接口）：
1. 当升科技（300073）"质量回报双提升"行动方案的进展公告
   —— 正文含"报告期内，公司实现营业收入 1,047,528.98 万元"，是公司整体口径；
2. TCL中环（002129）关于 BC 电池及组件基地产能升级改造项目的公告
   —— 正文含"计划……至 2026 年三季度末开始陆续投产"，是计划而非已投产。

结果如实分成"已抽取并核验"、"无可核验候选"两类，不把
"没有候选"写成"没有投产"，也不把公司整体收入当成项目收入。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .announcements import AnnouncementFetcher, list_announcements
from .config import Settings
from .extraction import ExtractionService
from .llm import build_model
from .models import Document, Evidence, Watch, WatchCondition, now_iso
from .registry import SubjectRegistry
from .rules import verify_candidate_fact

SAMPLES = [
    {
        "code": "300073",
        "title_contains": "质量回报双提升",
        "company": {"id": "sz300073", "name": "当升科技",
                    "aliases": ["当升科技", "当升材料"]},
        "project": {"id": "sz300073-lfp", "name": "磷酸铁锂一体化项目",
                    "aliases": ["磷酸铁锂一体化项目", "磷酸铁锂", "一体化项目"]},
        "condition": "production",
    },
    {
        "code": "002129",
        "title_contains": "关于BC电池及组件基地产能升级改造项目的公告",
        "company": {"id": "sz002129", "name": "TCL中环", "aliases": ["TCL中环", "中环"]},
        "project": {"id": "sz002129-bc", "name": "BC电池及组件基地产能升级改造项目",
                    "aliases": ["BC电池", "高效晶硅电池", "技改项目"]},
        "condition": "production",
    },
]


def _registry(sample: dict[str, Any]) -> SubjectRegistry:
    reg = SubjectRegistry()
    company = dict(sample["company"])
    project = dict(sample["project"])
    project["company_id"] = company["id"]
    reg.companies[company["id"]] = company
    reg.projects[project["id"]] = project
    return reg


def _watch(sample: dict[str, Any]) -> Watch:
    project = sample["project"]
    company = sample["company"]
    return Watch(
        watch_id=f"watch-{project['id']}", owner_id="sample-owner",
        company_id=company["id"], company_name=company["name"],
        project_id=project["id"], project_name=project["name"],
        question=f"{project['name']}是否已正式投产", reason="公开公告取证样例",
        condition=WatchCondition(mode=sample["condition"]),
    )


def process_document(sample: dict[str, Any], body: str, *, doc_id: str,
                     published_at: str, title: str) -> dict[str, Any]:
    """对真实公告正文跑候选抽取 + 业务核验，返回结论与依据。"""
    reg = _registry(sample)
    doc = Document(doc_id=doc_id, company_id=sample["company"]["id"],
                   project_id=sample["project"]["id"], published_at=published_at,
                   title=title, content=body)
    service = ExtractionService(build_model(Settings.load(model_provider="heuristic")), reg)
    candidates = service.extract(doc)
    watch = _watch(sample)
    evidence = Evidence(
        evidence_id=f"ev-{doc_id}", owner_id=watch.owner_id, doc_id=doc_id,
        title=title, published_at=published_at, content=body,
        fetched_at=now_iso(),
    )
    verified: list[dict[str, Any]] = []
    for fact in candidates:
        fact.evidence_id = evidence.evidence_id
        fact.owner_id = watch.owner_id
        checked = verify_candidate_fact(fact, evidence, watch)
        verified.append({
            "event_type": checked.event_type.value,
            "statement_type": checked.statement_type.value,
            "project_id": checked.project_id,
            "value": checked.value, "unit": checked.unit,
            "income_assertion": checked.income_assertion.value,
            "verification": checked.verification_status.value,
            "note": checked.note,
            "source_span": checked.source_span,
        })
    return {
        "watch": {"project_id": watch.project_id, "condition": watch.condition.mode.value},
        "candidates": len(candidates),
        "verified": verified,
        "accepted": [v for v in verified if v["verification"] == "accepted"],
        "conclusion": _conclude(verified),
    }


def _conclude(verified: list[dict[str, Any]]) -> str:
    if not verified:
        return "未发现可核验的候选事实（不等于没有投产）"
    if any(v["verification"] == "accepted" for v in verified):
        return "存在通过业务核验的事实，可按规则复算三态"
    return "候选事实未通过业务核验，不能据此提醒"


def run(out_dir: Path, *, since: str, until: str, limit: int = 50,
        log=print) -> dict[str, Any]:
    fetcher = AnnouncementFetcher(out_dir)
    report: dict[str, Any] = {
        "generated_at": now_iso(), "out_dir": str(out_dir),
        "window": {"since": since, "until": until},
        "samples": [],
        "disclaimer": "公开披露、免登录、免费入口取得的少量样例；"
                      "不代表获得全市场商业数据授权；历史公告保留披露日期",
    }
    for sample in SAMPLES:
        entry: dict[str, Any] = {"code": sample["code"],
                                 "title_contains": sample["title_contains"]}
        try:
            items = [a for a in list_announcements(sample["code"], since, until, limit=limit)
                     if sample["title_contains"] in a.title]
        except Exception as exc:
            entry.update({"status": "list_failed",
                          "error": f"{type(exc).__name__}: {exc}"})
            report["samples"].append(entry)
            continue
        if not items:
            entry.update({"status": "not_found"})
            report["samples"].append(entry)
            continue
        ann = items[0]
        result = fetcher.fetch(ann)
        fetcher.append_index(result)
        entry.update({
            "status": result.status,
            "title": ann.title, "publish_time": ann.publish_time,
            "url": ann.pdf_url, "sha256": result.sha256,
            "pages": result.pages, "chars": result.chars,
            "pdf_path": result.pdf_path, "text_path": result.text_path,
            "error": result.error,
        })
        if result.status == "ok" and result.text_path:
            body = Path(result.text_path).read_text(encoding="utf-8").split("\n", 4)[-1]
            entry["business"] = process_document(
                sample, body, doc_id=ann.ann_id, published_at=ann.publish_time,
                title=ann.title)
            log(f"[{ann.code}] {ann.title[:40]} … 候选 "
                f"{entry['business']['candidates']} 条 → {entry['business']['conclusion']}")
        else:
            log(f"[{ann.code}] 取证未成功：{result.status} {result.error}")
        report["samples"].append(entry)
    report["by_status"] = {}
    for s in report["samples"]:
        report["by_status"][s.get("status", "")] = \
            report["by_status"].get(s.get("status", ""), 0) + 1
    (out_dir / "sample_result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zhiyunbox.announcement_sample")
    parser.add_argument("--out", default="agent/data/announcements")
    parser.add_argument("--since", default="2026-01-01")
    parser.add_argument("--until", default="2026-10-17")
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args(argv)
    # 相对路径按当前工作目录解析（PowerShell 里就是项目根），不做二次拼接
    out = Path(args.out).resolve()
    report = run(out, since=args.since, until=args.until, limit=args.limit)
    print(json.dumps({"by_status": report["by_status"],
                      "out": str(out)}, ensure_ascii=False))
    return 0 if report["by_status"].get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
