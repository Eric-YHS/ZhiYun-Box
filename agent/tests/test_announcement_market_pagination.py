"""Market admission precedes I/O; metadata can prove a full final page."""
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from test_integration_announcement_source import _ann, _StubFetcher
from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping, build_announcement_source
from zhiyunbox.sources import SourceUnavailable


class Page(list):
    def __init__(self, items, *, total=None, has_more=None):
        super().__init__(items)
        self.total, self.has_more = total, has_more


class CrossMarket(AnnouncementSource):
    source_id = "controlled-cross-market"
    policy_id = "controlled-public-v1"
    supported_code_prefixes = ()


class AnnouncementMarketPagination(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-market-page-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)

    def registry(self, code="300073"):
        return [SubjectMapping(code, "company", "registered company")]

    def source(self, listing, *, max_pages=5, source_class=AnnouncementSource, code="300073"):
        fetcher = _StubFetcher(self.path / "material")
        return source_class(self.registry(code), self.path / "source", list_fn=listing,
            fetcher=fetcher, page_size=20, max_pages=max_pages,
            clock=lambda: date(2026, 10, 18)), fetcher

    def items(self, count, code="300073"):
        return [_ann(code, "2026-10-18", "受控完整公告", str(i).zfill(4)) for i in range(count)]

    def test_szse_supported_prefixes_are_admitted_without_network(self):
        for code in ("000001", "002129", "200001", "300073"):
            with self.subTest(code=code), patch("zhiyunbox.announcement_source.AnnouncementFetcher") as fetcher:
                source = AnnouncementSource(self.registry(code), self.path / code)
                self.assertEqual(source.resolve(company_id="company")["codes"], [code])
                fetcher.assert_called_once()
                self.assertEqual(source.policy_id, "szse-public-v1")

    def test_foreign_market_is_rejected_before_fetcher_or_directory(self):
        for code in ("600000", "688001", "920001", "430001"):
            with self.subTest(code=code), patch("zhiyunbox.announcement_source.AnnouncementFetcher") as fetcher:
                with self.assertRaisesRegex(SourceUnavailable, "不支持证券代码"):
                    AnnouncementSource(self.registry(code), self.path / code)
                fetcher.assert_not_called()
                self.assertFalse((self.path / code).exists())

    def test_every_provider_requires_ascii_six_digits(self):
        for code in ("30007", "3000730", "300073.SH", " 300073", "１２３４５６", "abcdef", 300073):
            for source_class in (AnnouncementSource, CrossMarket):
                with self.subTest(code=code, provider=source_class.source_id):
                    with self.assertRaisesRegex(SourceUnavailable, "6位ASCII数字"):
                        source_class(self.registry(code), self.path / "invalid")

    def test_mixed_registry_is_rejected_as_a_whole_without_io(self):
        with patch("zhiyunbox.announcement_source.AnnouncementFetcher") as fetcher:
            with self.assertRaises(SourceUnavailable):
                AnnouncementSource(self.registry() + self.registry("600000"), self.path / "mixed")
            fetcher.assert_not_called()

    def test_override_inherits_policy_and_document_provenance(self):
        items = self.items(1, "600000")
        source, fetcher = self.source(lambda *a, **kw: items, source_class=CrossMarket, code="600000")
        result = source.search(company_id="company")
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0].source_id, result[0].policy_id),
                         (CrossMarket.source_id, CrossMarket.policy_id))
        self.assertEqual(result[0].url, items[0].pdf_url)
        self.assertEqual(fetcher.calls, [items[0].ann_id])

    def test_shared_factory_accepts_source_class_and_preserves_settings(self):
        registry = self.path / "registry.json"
        registry.write_text(json.dumps({"subjects": [{"code": "600000", "company_id": "company"}]}), encoding="utf-8")
        settings = SimpleNamespace(root=self.path, announcement_registry=registry,
            announcement_dir=self.path / "factory", announcement_window_days=123,
            announcement_page_size=11, announcement_recheck_limit=3)
        with patch("zhiyunbox.announcement_source.AnnouncementFetcher"):
            source = build_announcement_source(settings, source_class=CrossMarket)
            self.assertIsInstance(source, CrossMarket)
            self.assertEqual((source.window_days, source.page_size, source.recheck_limit), (123, 11, 3))
            self.assertEqual(source.policy_id, CrossMarket.policy_id)
            with self.assertRaises(SourceUnavailable):
                build_announcement_source(settings)

    def test_explicit_policy_argument_remains_supported(self):
        with patch("zhiyunbox.announcement_source.AnnouncementFetcher"):
            source = CrossMarket(self.registry("600000"), self.path / "policy", policy_id="explicit-policy")
        self.assertEqual(source.policy_id, "explicit-policy")

    def test_full_last_page_at_cap_is_complete_when_metadata_proves_end(self):
        items = self.items(100)
        calls = []
        def listing(code, since, until, limit=20, page_num=1):
            calls.append(page_num)
            return Page(items[(page_num-1)*limit:page_num*limit], total=100, has_more=page_num<5)
        source, _ = self.source(listing)
        result = source.search(company_id="company", limit=1)
        self.assertEqual(calls, [1, 2, 3, 4, 5])
        self.assertEqual(result.report["listed"], 100)
        self.assertTrue(result.report["window_complete"])
        self.assertFalse(result.report["truncated"])
        self.assertEqual(result.coverage_gap, "")

    def test_total_only_proves_full_last_page_without_extra_request(self):
        items = self.items(20)
        calls = []
        def listing(*args, page_num=1, **kwargs):
            calls.append(page_num)
            return Page(items, total=20)
        source, _ = self.source(listing, max_pages=1)
        result = source.search(company_id="company", limit=1)
        self.assertEqual(calls, [1])
        self.assertTrue(result.report["window_complete"])
        self.assertEqual(result.coverage_gap, "")

    def test_short_page_with_has_more_does_not_falsely_end_window(self):
        items = self.items(20)
        calls = []
        def listing(*args, page_num=1, **kwargs):
            calls.append(page_num)
            return Page(items[(page_num-1)*10:page_num*10], total=20, has_more=page_num==1)
        source, _ = self.source(listing)
        result = source.search(company_id="company", limit=1)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(result.report["listed"], 20)
        self.assertTrue(result.report["window_complete"])

    def test_plain_lists_keep_conservative_truncation_at_full_cap(self):
        items = self.items(20)
        source, _ = self.source(lambda *args, **kwargs: items, max_pages=1)
        result = source.search(company_id="company", limit=1)
        self.assertTrue(result.report["truncated"])
        self.assertFalse(result.report["window_complete"])
        self.assertTrue(result.coverage_gap)

    def test_total_changed_during_pagination_is_not_complete(self):
        items = self.items(40)
        def listing(*args, page_num=1, **kwargs):
            return Page(items[(page_num-1)*20:page_num*20],
                        total=60 if page_num == 1 else 40, has_more=page_num == 1)
        source, _ = self.source(listing)
        result = source.search(company_id="company", limit=1)
        self.assertFalse(result.report["window_complete"])
        self.assertIn("总数在分页期间变化", result.coverage_gap)

    def test_cross_page_duplicate_cannot_satisfy_declared_total(self):
        items = self.items(1)
        def listing(*args, page_num=1, **kwargs):
            return Page(items, total=2, has_more=page_num == 1)
        source, _ = self.source(listing)
        result = source.search(company_id="company", limit=2)
        self.assertEqual(len(result), 1)
        self.assertFalse(result.report["window_complete"])
        self.assertTrue(result.coverage_gap)

    def test_partial_page_overlap_leaves_distinct_total_gap(self):
        items = self.items(3)
        def listing(*args, page_num=1, **kwargs):
            return Page(items[:2] if page_num == 1 else items[1:],
                        total=4, has_more=page_num == 1)
        source, fetcher = self.source(listing)
        result = source.search(company_id="company", limit=3)
        self.assertEqual(len(result), 2, "The invalid overlapping page is rejected as a whole")
        self.assertNotIn(items[2].ann_id, fetcher.calls)
        self.assertFalse(result.report["window_complete"])
        self.assertIn("唯一公告数", result.coverage_gap)

    def test_explicit_empty_page_is_complete_without_download(self):
        source, fetcher = self.source(lambda *args, **kwargs: Page([], total=0, has_more=False))
        result = source.search(company_id="company", limit=1)
        self.assertEqual(result, [])
        self.assertEqual(fetcher.calls, [])
        self.assertTrue(result.report["window_complete"])
        self.assertEqual(result.coverage_gap, "")

    def test_inconsistent_or_invalid_metadata_is_a_coverage_gap(self):
        items = self.items(20)
        for page in (Page(items, total=21, has_more=False), Page(items, total=20, has_more=True),
                     Page(items, total=-1), Page(items, total=0), Page(items, total=True),
                     Page(items, has_more="false")):
            with self.subTest(total=page.total, has_more=page.has_more):
                source, _ = self.source(lambda *args, **kwargs: page, max_pages=1)
                result = source.search(company_id="company", limit=1)
                self.assertFalse(result.report["window_complete"])
                self.assertTrue(result.report["errors"])
                self.assertTrue(result.coverage_gap)


if __name__ == "__main__":
    unittest.main()
