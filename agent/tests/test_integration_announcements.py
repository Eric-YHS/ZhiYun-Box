"""集成验证：公开公告取证链路（离线复验已保存的真实披露）。

真实取样由 `python -m zhiyunbox.announcement_sample` 完成，结果落在
`agent/data/announcements`（原始 PDF、正文文本、index.jsonl、sample_result.json）。
本测试不联网，只对已保存的真实文件做复验：
- 原始 PDF 能被重新解析，页数/字符/哈希与索引一致（不是"下载了就算读过"）；
- 公司整体营业收入只能算公司口径，不能归属到项目，核验结论为 unresolved；
- 计划投产（"计划……开始陆续投产"）不产出"已正式投产"候选；
- 下载失败、空文本（扫描件）分别记账，不冒充读取成功。

没有样例数据时跳过（首次运行请先执行取样命令）。
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zhiyunbox.announcement_sample import SAMPLES, process_document  # noqa: E402
from zhiyunbox.announcements import (  # noqa: E402
    Announcement, AnnouncementFetcher, _extract_pdf_text,
)

SAMPLE_DIR = ROOT / "data" / "announcements"
INDEX = SAMPLE_DIR / "index.jsonl"


def _records() -> list[dict]:
    if not INDEX.exists():
        return []
    return [json.loads(line) for line in INDEX.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _text_for(code: str, title_part: str) -> str:
    for path in (SAMPLE_DIR / "text").glob("*.txt"):
        raw = path.read_text(encoding="utf-8")
        if code in raw[:400] and title_part in raw[:200]:
            return raw.split("\n", 4)[-1]
    return ""


@unittest.skipUnless(INDEX.exists(), "尚未取样：先运行 python -m zhiyunbox.announcement_sample")
class TestSavedDisclosures(unittest.TestCase):
    def test_saved_pdf_reparses_with_same_hash_and_pages(self):
        ok = [r for r in _records() if r.get("status") == "ok"]
        self.assertTrue(ok, "索引里没有成功取证的公告")
        for rec in ok:
            pdf = Path(rec["pdf_path"])
            self.assertTrue(pdf.exists(), f"原始文件缺失：{pdf}")
            data = pdf.read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), rec["sha256"],
                             "原始文件被改动或哈希记账不一致")
            self.assertIn("disc.static.szse.cn", rec["ann_pdf_url"],
                          "原文必须来自官方静态下载域")
            self.assertRegex(rec["ann_publish_time"], r"^\d{4}-\d{2}-\d{2}$")
            text, pages, err = _extract_pdf_text(data)
            self.assertEqual(err, "")
            self.assertEqual(pages, rec["pages"], "页数与索引不一致")
            self.assertGreaterEqual(len(text.replace("\n", "")), rec["chars"] - 5)
            self.assertIn("[[page 1]]", text, "抽取结果必须保留页码标记")

    def test_company_level_income_is_not_attributed_to_project(self):
        body = _text_for("300073", "质量回报双提升")
        if not body:
            self.skipTest("缺少当升科技样例正文")
        sample = SAMPLES[0]
        result = process_document(sample, body, doc_id="sample-300073",
                                  published_at="2026-08-26", title="质量回报双提升")
        self.assertEqual(result["candidates"], 1, "应抽出一条公司口径收入")
        fact = result["verified"][0]
        self.assertEqual(fact["event_type"], "project_income")
        self.assertEqual(fact["project_id"], "", "公司整体收入不得归属到项目")
        self.assertEqual(fact["verification"], "unresolved")
        self.assertIn("无法确定项目归属", fact["note"])
        self.assertEqual(result["accepted"], [], "未核验通过的事实不得进入提醒")
        self.assertGreater(fact["value"], 1_000_000, "金额应来自原文，不是占位")

    def test_planned_production_is_not_formal(self):
        body = _text_for("002129", "BC电池")
        if not body:
            self.skipTest("缺少 TCL 中环样例正文")
        self.assertIn("陆续投产", body)
        result = process_document(SAMPLES[1], body, doc_id="sample-002129",
                                  published_at="2026-07-03", title="BC电池项目")
        accepted = [v for v in result["verified"] if v["verification"] == "accepted"]
        self.assertEqual(accepted, [],
                         "计划投产不能产出通过核验的正式投产事实")


class TestFailureAccounting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.ann = Announcement(ann_id="t1", code="000000", name="测试",
                                title="测试公告", publish_time="2026-01-01",
                                attach_path="/x.pdf", pdf_url="https://example/x.pdf")

    def test_download_failure_is_classified(self):
        class Failing:
            def __call__(self, *a, **kw):
                raise OSError("网络不可达")

        # 永久失败替身只需短预算；生产下载仍在调用方预算内重试暂态网络错误。
        fetcher = AnnouncementFetcher(self.tmp, download=Failing(), timeout=0.03)
        result = fetcher.fetch(self.ann)
        self.assertEqual(result.status, "download_failed")
        self.assertIn("网络不可达", result.error)
        fetcher.append_index(result)
        lines = (self.tmp / "index.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["status"], "download_failed")

    def test_empty_pdf_is_not_success(self):
        try:
            from pypdf import PdfWriter
        except Exception:
            self.skipTest("pypdf 不可用")
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buf = self.tmp / "blank.pdf"
        with buf.open("wb") as fh:
            writer.write(fh)
        payload = buf.read_bytes()

        class Ok:
            def __call__(self, *a, **kw):
                class Resp:
                    content = payload

                    def raise_for_status(self):
                        return None

                return Resp()

        fetcher = AnnouncementFetcher(self.tmp, download=Ok())
        result = fetcher.fetch(self.ann)
        self.assertEqual(result.status, "empty_text", "扫描件/空白 PDF 不能算读取成功")
        fetcher.append_index(result)
        self.assertTrue(result.pdf_path, "原始文件仍要保留，便于人工复核")


if __name__ == "__main__":
    unittest.main(verbosity=2)
