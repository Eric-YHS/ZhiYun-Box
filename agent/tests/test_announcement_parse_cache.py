"""Pure page cache keeps real download/revision/provenance and incomplete retries intact."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from zhiyunbox import announcements as module


def announcement(**kwargs):
    values = dict(ann_id="same-id", code="300069", name="测试公司", title="测试公告",
        publish_time="2025-01-17", attach_path="/test.pdf", pdf_url="https://official.invalid/test.pdf")
    return module.Announcement(**{**values, **kwargs})


def pages(text="实际已正式投入生产。" * 10):
    return [module._check_page_quality(module.PageState(1, text=text))], ""


class AnnouncementParseCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zyb-parse-cache-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.cache = module._PageParseCache()
        self.cache_patch = patch.object(module, "_PAGE_PARSE_CACHE", self.cache)
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)
        self.data = b"controlled-pdf-version-one"
        self.downloads = []

    def download(self, url, **kwargs):
        self.downloads.append((url, kwargs))
        return SimpleNamespace(content=self.data, raise_for_status=lambda: None)

    def fetcher(self, name="cache", clock=lambda: "first-time"):
        return module.AnnouncementFetcher(self.directory / name, download=self.download, clock=clock)

    def test_repeat_and_new_fetcher_download_every_time_but_parse_once(self):
        first_fetcher = self.fetcher()
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()) as parse:
            first = first_fetcher.fetch(announcement())
            second = first_fetcher.fetch(announcement())
            third = self.fetcher().fetch(announcement())
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(len(self.downloads), 3)
        self.assertEqual([r.meta["parse_cache_hit"] for r in (first, second, third)], [False, True, True])
        self.assertEqual(first.extracted_text(), second.extracted_text())
        self.assertEqual(first.extracted_text(), third.extracted_text())
        self.assertEqual(first.downloaded_bytes, len(self.data))
        self.assertEqual(Path(third.pdf_path).read_bytes(), self.data)
        first_fetcher.append_index(third)
        self.assertTrue(json.loads(first_fetcher.index_path.read_text(encoding="utf-8"))["meta"]["parse_cache_hit"])

    def test_same_url_revision_is_miss_and_old_original_is_preserved(self):
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages(data.decode() * 5)) as parse:
            first = self.fetcher().fetch(announcement())
            self.data = b"controlled-pdf-version-two"
            revised = self.fetcher().fetch(announcement())
        self.assertEqual(parse.call_count, 2)
        self.assertFalse(revised.meta["parse_cache_hit"])
        self.assertNotEqual(first.sha256, revised.sha256)
        self.assertNotEqual(first.extracted_text(), revised.extracted_text())
        self.assertEqual(Path(first.pdf_path).read_bytes(), b"controlled-pdf-version-one")
        self.assertEqual(Path(revised.pdf_path).read_bytes(), self.data)

    def test_same_bytes_across_providers_keep_current_provenance(self):
        ann = announcement()
        other = replace(ann, ann_id="cninfo-id", code="600000", name="另一公司", source="cninfo",
            pdf_url="https://static.cninfo.com.cn/finalpage/2025-01-17/1.PDF", referer="cninfo-referer")
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()) as parse:
            first = self.fetcher(clock=lambda: "time-one").fetch(ann)
            second = self.fetcher("other", clock=lambda: "time-two").fetch(other)
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(second.record()["source"], "cninfo")
        self.assertEqual(second.announcement.code, "600000")
        self.assertEqual((first.fetched_at, second.fetched_at), ("time-one", "time-two"))
        self.assertEqual(self.downloads[-1][0], other.pdf_url)
        self.assertEqual(self.downloads[-1][1]["headers"]["Referer"], "cninfo-referer")
        self.assertEqual(first.extracted_text(), second.extracted_text())
        self.assertIn(other.pdf_url, Path(second.text_path).read_text(encoding="utf-8"))
        self.assertNotEqual(first.pdf_path, second.pdf_path)

    def test_returned_page_and_quality_mutations_do_not_pollute_cache(self):
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()):
            first = self.fetcher().fetch(announcement())
            expected = first.extracted_text()
            first.page_states[0]["text"] = "mutated"
            first.page_states[0]["quality"]["reasons"].append("mutated")
            second = self.fetcher().fetch(announcement())
            second.page_states[0]["quality"]["reasons"].append("another mutation")
            third = self.fetcher().fetch(announcement())
        self.assertEqual(third.extracted_text(), expected)
        self.assertEqual(third.page_states[0]["quality"]["reasons"], [])

    def test_partial_empty_failed_quality_and_parse_error_are_retried(self):
        good = pages()[0][0]
        for bad, expected_status in (
            (([], "controlled reader failure"), "parse_failed"),
            (([module.PageState(1, status="failed", error="failed")], ""), "parse_failed"),
            (([module.PageState(1, status="empty")], ""), "empty_text"),
            (([module._check_page_quality(module.PageState(1, text="short"))], ""), "empty_text"),
            (([good, module.PageState(2, status="empty")], ""), "partial"),
            (([module._check_page_quality(module.PageState(1, text="\x01" * 30 + "bad"))], ""), "text_unusable"),
            (([good], "parse warning"), "ok"),
        ):
            with self.subTest(status=expected_status, error=bad[1]):
                self.cache = module._PageParseCache()
                with patch.object(module, "_PAGE_PARSE_CACHE", self.cache), patch.object(
                        module, "_extract_pdf_pages", side_effect=[bad, pages(), pages()]) as parse:
                    first = self.fetcher().fetch(announcement())
                    retry = self.fetcher().fetch(announcement())
                    reused = self.fetcher().fetch(announcement())
                self.assertEqual(first.status, expected_status)
                self.assertEqual(parse.call_count, 2)
                self.assertFalse(retry.meta["parse_cache_hit"])
                self.assertTrue(reused.meta["parse_cache_hit"])

    def test_failed_download_does_not_fall_back_to_parsed_cache(self):
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()) as parse:
            self.fetcher().fetch(announcement())
            failed = module.AnnouncementFetcher(self.directory, download=lambda *a, **k: (_ for _ in ()).throw(
                ValueError("controlled download failure"))).fetch(announcement())
        self.assertEqual(failed.status, "download_failed")
        self.assertFalse(failed.meta["parse_cache_hit"])
        self.assertEqual(parse.call_count, 1)
        self.assertFalse(failed.pdf_path)

    def test_lru_count_limit_preserves_recently_used_entry(self):
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()) as parse:
            for number in range(4):
                self.data = str(number).encode()
                self.fetcher().fetch(announcement())
            self.data = b"0"
            self.assertTrue(self.fetcher().fetch(announcement()).meta["parse_cache_hit"])
            self.data = b"4"
            self.fetcher().fetch(announcement())
            self.data = b"1"
            self.assertFalse(self.fetcher().fetch(announcement()).meta["parse_cache_hit"])
        self.assertEqual(parse.call_count, 6)
        self.assertEqual(len(self.cache._entries), 4)

    def test_payload_limit_evicts_old_entries_and_skips_oversize(self):
        two_mib = module.PageState(1, text="x" * (2 * 1024 * 1024), chars=2 * 1024 * 1024)
        self.cache.remember(("first",1,1), [two_mib])
        self.cache.remember(("second",1,1), [two_mib])
        self.assertIsNone(self.cache.get(("first",1,1)))
        self.assertIsNotNone(self.cache.get(("second",1,1)))
        self.assertLessEqual(self.cache._bytes, 4 * 1024 * 1024)
        self.cache.remember(("oversize",1,1), [replace(two_mib,text="x" * (4 * 1024 * 1024))])
        self.assertIsNone(self.cache.get(("oversize",1,1)))
        self.assertEqual(len(self.cache._entries), 1)

    def test_parser_and_quality_version_changes_force_miss(self):
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()) as parse:
            self.fetcher().fetch(announcement())
            with patch.object(module, "PDF_PARSE_VERSION", 999):
                self.assertFalse(self.fetcher().fetch(announcement()).meta["parse_cache_hit"])
            with patch.object(module, "TEXT_QUALITY_VERSION", 999):
                self.assertFalse(self.fetcher().fetch(announcement()).meta["parse_cache_hit"])
        self.assertEqual(parse.call_count, 3)

    def test_concurrent_cold_miss_can_parse_twice_without_sharing_mutable_pages(self):
        barrier = Barrier(2)
        def parse(data):
            barrier.wait(timeout=3)
            return pages()
        with patch.object(module, "_extract_pdf_pages", side_effect=parse) as parser, ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda n: self.fetcher(str(n)).fetch(announcement()), range(2)))
        self.assertEqual(parser.call_count, 2)
        self.assertTrue(all(r.status == "ok" for r in results))
        results[0].page_states[0]["quality"]["reasons"].append("mutation")
        self.assertEqual(results[1].page_states[0]["quality"]["reasons"], [])
        key = (hashlib.sha256(self.data).hexdigest(), module.PDF_PARSE_VERSION, module.TEXT_QUALITY_VERSION)
        self.assertEqual(self.cache.get(key)[0].quality["reasons"], [])
        self.assertEqual(self.cache._bytes, sum(map(len, self.cache._entries.values())))

    def test_new_process_has_empty_cache_and_legacy_record_needs_no_new_field(self):
        with patch.object(module, "_extract_pdf_pages", side_effect=lambda data: pages()):
            self.fetcher().fetch(announcement())
        agent_path = str(Path(module.__file__).resolve().parents[1])
        script = "import sys; sys.path.insert(0, sys.argv[1]); from zhiyunbox.announcements import _PAGE_PARSE_CACHE; print(len(_PAGE_PARSE_CACHE._entries))"
        result = subprocess.run([sys.executable, "-c", script, agent_path], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "0")
        legacy = module.FetchResult(announcement())
        self.assertEqual(legacy.meta, {})
        self.assertEqual(legacy.record()["meta"], {})


if __name__ == "__main__":
    unittest.main()
