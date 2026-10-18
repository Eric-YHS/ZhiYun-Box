"""客观坏编码不能冒充读完；离线临时文件，保留正常语言/数字及原证据。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from dataclasses import asdict
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping
from zhiyunbox.announcements import (Announcement, AnnouncementFetcher, FetchResult, PageState,
                                    _check_page_quality, _extract_pdf_pages, recheck_text_quality)
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document
from zhiyunbox.sources import SourceUnavailable

BAD = "\x03\x14\x15\x13" * 30 + "ᡁԜᐢሩ৖䰘ᕈؑ⭥ᆀ、ᢰ䳶ഒ㛑ԭᴹ䲀ޜਨ"
GOOD = "一期项目已于2026年6月30日正式投产。" + "生产线状态已经正式披露。" * 8
ANN = Announcement("quality-doc", "300069", "华曦新材料", "项目状态公告", "2026-07-01",
                   "/quality.pdf", "https://disc.static.szse.cn/download/quality.pdf")


class CachedFetcher:
    def __init__(self, result):
        self.result = result
        self.records = []

    def fetch(self, ann, timeout=None):
        return self.result

    def append_index(self, result):
        self.records.append(result.record())


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="zyb-pdf-quality-")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def source(self, result):
        fetcher = CachedFetcher(result)
        return AnnouncementSource(
            [SubjectMapping("300069", "huaxi", "华曦新材料",
                            [{"project_id": "huaxi-p1", "project_name": "一期项目"}])],
            self.directory / "source", fetcher=fetcher,
            list_fn=lambda *args, **kwargs: [ANN], clock=lambda: date(2026, 10, 18))

    def result(self, texts):
        # Simulates an old index that called every nonempty page ok, without metrics.
        return FetchResult(ANN, status="ok", sha256="old-raw-hash", pages=len(texts),
                           page_states=[asdict(PageState(i, chars=len(text), text=text))
                                        for i, text in enumerate(texts, 1)])

    def test_excess_controls_are_unusable_but_original_text_is_preserved(self):
        page = _check_page_quality(PageState(3, text=BAD))
        self.assertEqual(page.status, "quality_failed")
        self.assertEqual(page.text, BAD)
        self.assertEqual(page.chars, 0)
        self.assertEqual(page.quality["non_whitespace_controls"], 120)
        self.assertIn("120/", page.error)

    def test_heavy_replacement_characters_are_a_gap(self):
        self.assertEqual(_check_page_quality(PageState(1, text="\ufffd" * 20 + "report" * 5)).status,
                         "quality_failed")

    def test_english_numbers_and_formatting_whitespace_remain_usable(self):
        for text in ["Project revenue USD 12,345.67 in 2025." * 8,
                     "2025\t2024\n35,026.18\t-37.89%\n" * 8,
                     "Next\tLine\nThen\rAgain\vPage\fBreak\x85Line" * 8]:
            with self.subTest(text=text[:20]):
                page = _check_page_quality(PageState(1, text=text))
                self.assertEqual(page.status, "ok")
                self.assertEqual(page.quality["non_whitespace_controls"], 0)

    def test_threshold_requires_both_count_and_ratio(self):
        for text in ["\x03" * 7, "\x03" * 8 + "x" * 1000]:
            self.assertEqual(_check_page_quality(PageState(1, text=text)).status, "ok")

    def test_valid_unicode_garble_is_an_explicit_blind_spot(self):
        text = "ᡁԜᐢሩ৖䰘ᕈؑ⭥ᆀ、ᢰ䳶ഒ㛑ԭᴹ䲀ޜਨ" * 8
        self.assertEqual(_check_page_quality(PageState(1, text=text)).status, "ok",
                         "客观编码门槛不冒充语义检测")

    def test_ok_empty_exception_and_quality_pages_stay_distinct(self):
        class Page:
            def __init__(self, text): self.text = text
            def extract_text(self):
                if isinstance(self.text, Exception): raise self.text
                return self.text
        with patch("pypdf.PdfReader", return_value=SimpleNamespace(
                pages=[Page(GOOD), Page(""), Page(ValueError("broken page")), Page(BAD)])):
            pages, error = _extract_pdf_pages(b"isolated")
        self.assertEqual(error, "")
        self.assertEqual([p.status for p in pages], ["ok", "empty", "failed", "quality_failed"])

    def test_fetch_saves_raw_bad_text_but_model_view_excludes_it(self):
        fetcher = AnnouncementFetcher(self.directory, download=lambda *a, **kw:
                                      SimpleNamespace(content=b"original pdf", raise_for_status=lambda: None))
        pages = [_check_page_quality(PageState(1, text=GOOD)), _check_page_quality(PageState(2, text=BAD))]
        with patch("zhiyunbox.announcements._extract_pdf_pages", return_value=(pages, "")):
            result = fetcher.fetch(ANN)
        self.assertEqual(result.status, "partial")
        self.assertEqual(Path(result.pdf_path).read_bytes(), b"original pdf")
        self.assertIn(BAD, Path(result.text_path).read_text(encoding="utf-8"))
        self.assertNotIn(BAD, result.extracted_text())
        self.assertIn(GOOD, result.extracted_text())
        self.assertEqual(result.meta["review_pages"][0]["pdf_url"], ANN.pdf_url + "#page=2")

    def test_old_ok_page_states_cannot_become_read_document_or_unchanged(self):
        old = self.result([BAD])
        before = json.dumps(old.record(), ensure_ascii=False)
        source = self.source(old)
        found = source.search("huaxi", "huaxi-p1", known_hashes={ANN.ann_id: "old-hash"})
        self.assertEqual(found, [])
        self.assertIn("编码", found.coverage_gap)
        self.assertEqual(found.report["unchanged"], 0)
        self.assertEqual(found.report["by_status"], {"text_unusable": 1})
        self.assertEqual(found.report["gaps"][0]["review_pages"][0]["page"], 1)
        self.assertEqual(json.dumps(old.record(), ensure_ascii=False), before)

    def test_legacy_text_path_without_page_states_is_rechecked_without_rewrite(self):
        path = self.directory / "old-ok.txt"
        text = "# historical header\n[[page 7]]\n" + BAD
        path.write_text(text, encoding="utf-8")
        source = self.source(FetchResult(ANN, status="ok", text_path=str(path)))
        found = source.search("huaxi", "huaxi-p1")
        self.assertEqual(found, [])
        self.assertEqual(found.report["gaps"][0]["review_pages"][0]["page"], 7)
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_partial_pages_keep_good_body_and_disable_complete_coverage(self):
        found = self.source(self.result([GOOD, BAD])).search("huaxi", "huaxi-p1")
        self.assertEqual(len(found), 1)
        self.assertFalse(found[0].coverage_complete)
        self.assertIn(GOOD, found[0].content)
        self.assertNotIn(BAD, found[0].content)
        self.assertTrue(found.coverage_gap)

    def test_existing_in_memory_ok_document_cannot_bypass_quality_check(self):
        source = self.source(self.result([GOOD]))
        source._docs[ANN.ann_id] = Document(doc_id=ANN.ann_id, source_id=source.source_id,
                                          company_id="huaxi", content=BAD, url=ANN.pdf_url)
        with self.assertRaisesRegex(SourceUnavailable, "编码质量不可用"):
            source.get(ANN.ann_id)

    def context(self, source):
        ctx = fresh_ctx(str(self.directory / "business"), framework_mode="builtin")
        self.addCleanup(ctx.close)
        ctx.source = source
        return ctx

    def test_all_bad_is_incomplete_without_evidence_watermark_and_can_retry(self):
        source = self.source(self.result([BAD]))
        ctx = self.context(source)
        watch = seed_watch(ctx)
        first = CheckService(ctx).run(watch.watch_id, "initial")
        self.assertEqual((first.status, first.source_status), ("failed", "incomplete"))
        task = next(t for t in ctx.store.list_tasks(watch.watch_id) if t.kind.value == "retrieval")
        self.assertEqual(task.last_success_at, "")
        self.assertFalse(task.source_cursors_by_provider)
        self.assertTrue(task.next_run_at)
        self.assertEqual(ctx.store.list_evidence(ctx.owner_id, watch.watch_id), [])
        source.fetcher.result = self.result([GOOD])
        retry = CheckService(ctx).run(watch.watch_id, "scheduled_review")
        self.assertEqual((retry.status, retry.source_status), ("committed", "ok"))
        self.assertEqual(len(ctx.store.list_evidence(ctx.owner_id, watch.watch_id)), 1)

    def test_partial_revision_does_not_replace_old_complete_evidence(self):
        source = self.source(self.result([GOOD]))
        ctx = self.context(source)
        watch = seed_watch(ctx)
        self.assertEqual(CheckService(ctx).run(watch.watch_id, "initial").status, "committed")
        original = ctx.store.list_evidence(ctx.owner_id, watch.watch_id)[0]
        task = next(t for t in ctx.store.list_tasks(watch.watch_id) if t.kind.value == "retrieval")
        old_cursor = dict(task.source_cursors_by_provider)
        old_success = task.last_success_at
        source.fetcher.result = self.result([GOOD, BAD])
        source.fetcher.result.sha256 = "new-partial-revision"
        second = CheckService(ctx).run(watch.watch_id, "source_update")
        self.assertEqual((second.status, second.source_status), ("failed", "incomplete"))
        evidence = ctx.store.list_evidence(ctx.owner_id, watch.watch_id)
        self.assertEqual([e.evidence_id for e in evidence], [original.evidence_id])
        after = ctx.store.get_task(task.task_id)
        self.assertEqual(after.source_cursors_by_provider, old_cursor)
        self.assertEqual(after.last_success_at, old_success)
        self.assertTrue(after.next_run_at)


if __name__ == "__main__":
    unittest.main(verbosity=2)
