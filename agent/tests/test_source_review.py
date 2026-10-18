"""来源自检：分页不能越过旧披露，预算/主体/正文缺失必须如实记账。"""
from __future__ import annotations

import tempfile
import time
import unittest
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping
from zhiyunbox.announcements import (
    Announcement, AnnouncementFetcher, FetchResult, PageState, _extract_pdf_pages,
)
from zhiyunbox.sources import SourceUnavailable


def ann(n, code="300069"):
    return Announcement(f"{code}-{n:03}", code, "样例", f"公告{n}",
                        (date(2026, 1, 1) + timedelta(days=n)).isoformat(),
                        f"/{n}.pdf", f"https://disc.static.szse.cn/download/{n}.pdf")


class Fetcher:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.calls = []

    def fetch(self, item, timeout=None):
        self.calls.append((item.ann_id, timeout))
        path = self.directory / f"{item.ann_id}.txt"
        path.write_text("[[page 1]]\n项目已正式投产。", encoding="utf-8")
        return FetchResult(item, status="ok", text_path=str(path))

    def append_index(self, result):
        pass


class SnapshotFetcher(Fetcher):
    """同ID可修订的取证替身，不依赖共享磁盘正文。"""

    def __init__(self, directory):
        super().__init__(directory)
        self.revisions = {}
        self.partial = set()

    def fetch(self, item, timeout=None):
        self.calls.append((item.ann_id, timeout))
        revision = self.revisions.get(item.ann_id, "v1")
        return FetchResult(item, status="partial" if item.ann_id in self.partial else "ok",
                           sha256=revision, error="第2页缺页" if item.ann_id in self.partial else "",
                           page_states=[asdict(PageState(1, chars=80, text="项目已投产。" * 16))])


class TestSourceReview(unittest.TestCase):
    def setUp(self):
        # 各用例为相同假PDF字节注入不同页结果，隔离进程内解析缓存。
        from zhiyunbox import announcements
        cache = patch.object(announcements, "_PAGE_PARSE_CACHE", announcements._PageParseCache())
        cache.start()
        self.addCleanup(cache.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.subjects = [SubjectMapping("300069", "company", "样例", [
            {"project_id": "p1", "project_name": "项目一"}])]

    def source(self, items, **kwargs):
        def listing(code, since, until, limit, page_num=1, timeout=None):
            return items[(page_num - 1) * limit:page_num * limit]
        fetcher = kwargs.pop("fetcher", Fetcher(self.directory))
        kwargs.setdefault("page_size", 50)
        kwargs.setdefault("clock", lambda: date(2026, 10, 18))
        return AnnouncementSource(self.subjects, self.directory, list_fn=listing,
                                  fetcher=fetcher, **kwargs)

    def test_descending_api_reads_older_page_before_advancing_cursor(self):
        """101份倒序披露分批取3份，第一批必须是全窗口最旧3份。"""
        items = [ann(n) for n in reversed(range(101))]
        source = self.source(items)
        docs = source.search("company", "p1", limit=3)
        self.assertEqual([doc.doc_id for doc in docs], [ann(n).ann_id for n in range(3)])
        self.assertTrue(source.last_report["window_complete"])
        self.assertEqual(source.last_report["pages_used"], 3)

    def test_full_page_at_cap_is_gap_even_if_limit_is_satisfied(self):
        source = self.source([ann(n) for n in reversed(range(51))], max_pages=1)
        source.search("company", "p1", limit=2)
        self.assertTrue(source.last_report["truncated"])
        self.assertTrue(source.coverage_gap())

    def test_wrong_security_code_is_not_assigned_to_requested_company(self):
        source = self.source([ann(1, code="000001")])
        self.assertEqual(source.search("company", "p1"), [])
        self.assertTrue(source.coverage_gap())

    def test_company_query_does_not_choose_first_registered_project(self):
        source = self.source([ann(1)])
        self.assertEqual(source.search("company")[0].project_id, "")

    def test_timeout_reaches_listing_and_download_with_remaining_budget(self):
        limits = []
        source = self.source([ann(1)])
        def listing(code, since, until, limit, page_num=1, timeout=None):
            limits.append(timeout)
            time.sleep(0.01)
            return [ann(1)]
        source._list = listing
        source.search("company", "p1", timeout=0.5)
        self.assertIsNotNone(limits[0])
        self.assertGreater(limits[0], 0)
        self.assertLessEqual(limits[0], 0.5)
        remaining = source.fetcher.calls[0][1]
        self.assertIsNotNone(remaining)
        self.assertLess(remaining, limits[0])

    def test_missing_saved_text_is_not_an_empty_successful_document(self):
        fetcher = Fetcher(self.directory)
        fetcher.fetch = lambda item: FetchResult(item, status="ok", text_path="missing-file")
        source = self.source([ann(1)], fetcher=fetcher)
        self.assertEqual(source.search("company", "p1"), [])
        self.assertTrue(source.coverage_gap())

    def test_list_failure_replaces_previous_success_report(self):
        source = self.source([])
        source.search("company", "p1")
        def broken(*args, **kwargs):
            raise OSError("网络断开")
        source._list = broken
        with self.assertRaises(SourceUnavailable):
            source.search("company", "p1")
        self.assertTrue(source.coverage_gap())

    def test_fetch_summary_counts_every_record_and_empty_list(self):
        fetcher = AnnouncementFetcher(self.directory)
        fetcher.fetch = lambda item: FetchResult(item, status="ok")
        with patch("zhiyunbox.announcements.list_announcements", return_value=[ann(1), ann(2)]):
            report = fetcher.run("300069", "2026-01-01", "2026-10-18")
        self.assertEqual(report["ok"], 2)
        self.assertEqual(len(report["records"]), 2)
        with patch("zhiyunbox.announcements.list_announcements", return_value=[]):
            self.assertEqual(fetcher.run("300069", "2026-01-01", "2026-10-18")["records"], [])

    def test_empty_page_between_text_pages_is_a_coverage_gap(self):
        response = SimpleNamespace(content=b"pdf", raise_for_status=lambda: None)
        fetcher = AnnouncementFetcher(self.directory, download=lambda *a, **kw: response)
        states = [PageState(1, chars=60, text="文" * 60), PageState(2, status="empty")]
        with patch("zhiyunbox.announcements._extract_pdf_pages", return_value=(states, "")):
            result = fetcher.fetch(ann(1))
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.chars, 60)
        self.assertIn("2", result.error)

    def test_text_header_agrees_with_completed_fetch_status(self):
        response = SimpleNamespace(content=b"pdf", raise_for_status=lambda: None)
        fetcher = AnnouncementFetcher(self.directory, download=lambda *a, **kw: response)
        with patch("zhiyunbox.announcements._extract_pdf_pages",
                   return_value=([PageState(1, chars=60, text="文" * 60)], "")):
            result = fetcher.fetch(ann(1))
        self.assertEqual(result.status, "ok")
        self.assertIn("status=ok", Path(result.text_path).read_text(encoding="utf-8"))

    def test_download_transient_failure_recovers_within_budget(self):
        attempts = []
        def download(*args, **kwargs):
            attempts.append(kwargs["timeout"])
            if len(attempts) < 3:
                raise ConnectionResetError("暂态连接重置")
            return SimpleNamespace(content=b"pdf", raise_for_status=lambda: None)
        fetcher = AnnouncementFetcher(self.directory, download=download, timeout=1)
        with patch("zhiyunbox.announcements._extract_pdf_pages",
                   return_value=([PageState(1, chars=60, text="文" * 60)], "")):
            result = fetcher.fetch(ann(1))
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.attempts, 3)
        self.assertGreater(attempts[0], attempts[-1])
        self.assertEqual(result.record()["downloaded_bytes"], 3)

    def test_download_deterministic_http_failure_is_not_retried(self):
        import httpx
        attempts = []
        def download(*args, **kwargs):
            attempts.append(1)
            response = httpx.Response(404, request=httpx.Request("GET", ann(1).pdf_url))
            response.raise_for_status()
        result = AnnouncementFetcher(self.directory, download=download).fetch(ann(1))
        self.assertEqual(result.status, "download_failed")
        self.assertEqual(len(attempts), 1)

    def test_list_internal_type_error_is_not_executed_twice(self):
        source = self.source([])
        attempts = []
        def broken(*args, **kwargs):
            attempts.append(1)
            raise TypeError("列表实现内部错误")
        source._list = broken
        with self.assertRaises(SourceUnavailable):
            source.search("company", "p1")
        self.assertEqual(len(attempts), 1)

    def test_exhausted_search_budget_does_not_start_download(self):
        source = self.source([ann(1)])
        def listing(*args, **kwargs):
            time.sleep(0.02)
            return [ann(1)]
        source._list = listing
        self.assertEqual(source.search("company", "p1", timeout=0.01), [])
        self.assertEqual(source.fetcher.calls, [])
        self.assertIn("预算", source.coverage_gap())

    def test_page_object_failure_keeps_other_page_and_its_real_number(self):
        class Pages:
            def __len__(self):
                return 2

            def __getitem__(self, index):
                if index == 0:
                    raise ValueError("页面对象损坏")
                return SimpleNamespace(extract_text=lambda: "真实第二页")
        with patch("pypdf.PdfReader", return_value=SimpleNamespace(pages=Pages())):
            states, error = _extract_pdf_pages(b"pdf")
        self.assertEqual(error, "")
        self.assertEqual([(page.page, page.status) for page in states], [(1, "failed"), (2, "ok")])

    def test_all_page_errors_are_parse_failure_not_a_blank_scan(self):
        response = SimpleNamespace(content=b"pdf", raise_for_status=lambda: None)
        fetcher = AnnouncementFetcher(self.directory, download=lambda *a, **kw: response)
        with patch("zhiyunbox.announcements._extract_pdf_pages",
                   return_value=([PageState(1, status="failed", error="损坏")], "")):
            result = fetcher.fetch(ann(1))
        self.assertEqual(result.status, "parse_failed")
        self.assertTrue(Path(result.pdf_path).exists())
        self.assertTrue(Path(result.text_path).exists())

    def test_configured_page_size_is_used_by_api(self):
        source = self.source([ann(n) for n in range(3)], page_size=2)
        self.assertEqual(len(source.search("company", "p1")), 3)
        self.assertEqual(source.last_report["api_page_size"], 2)
        self.assertEqual(source.last_report["pages_used"], 2)

    def test_descending_batches_eventually_visit_every_announcement(self):
        source = self.source([ann(n) for n in reversed(range(101))],
                             fetcher=SnapshotFetcher(self.directory))
        known, visited, cursor = {}, [], ""
        for _ in range(35):
            result = source.search("company", "p1", since=cursor, limit=3, known_hashes=known)
            visited.extend(doc.doc_id for doc in result)
            known.update({doc.doc_id: doc.document_hash for doc in result})
            if result:
                cursor = max(cursor, source.cursor_of(result[-1]))
        self.assertEqual(visited, [ann(n).ann_id for n in range(101)])
        self.assertEqual(len(known), 101)

    def test_new_same_day_lower_id_is_not_hidden_by_cursor(self):
        older_id = replace(ann(1), ann_id="aaa")
        known_id = replace(ann(1), ann_id="zzz")
        source = self.source([known_id, older_id], fetcher=SnapshotFetcher(self.directory))
        baseline = source.search("company", "p1", limit=2)
        hashes = {doc.doc_id: doc.document_hash for doc in baseline if doc.doc_id == "zzz"}
        result = source.search("company", "p1", since=source.cursor_of(baseline[-1]),
                               limit=1, known_hashes=hashes)
        self.assertEqual([doc.doc_id for doc in result], ["aaa"])
        self.assertEqual(result.report["unchanged"], 1)

    def test_unchanged_material_does_not_spend_new_document_limit(self):
        source = self.source([ann(1), ann(2)], fetcher=SnapshotFetcher(self.directory))
        baseline = source.search("company", "p1", limit=1)
        result = source.search("company", "p1", since=source.cursor_of(baseline[0]),
                               limit=1, known_hashes={baseline[0].doc_id: baseline[0].document_hash})
        self.assertEqual([doc.doc_id for doc in result], [ann(2).ann_id])
        self.assertEqual(result.report["unchanged"], 1)

    def test_old_date_revision_eventually_reached_by_bounded_rechecks(self):
        fetcher = SnapshotFetcher(self.directory)
        source = self.source([ann(n) for n in range(1, 6)], fetcher=fetcher)
        baseline = source.search("company", "p1", limit=5)
        known = {doc.doc_id: doc.document_hash for doc in baseline}
        cursor = source.cursor_of(baseline[-1])
        fetcher.revisions[ann(3).ann_id] = "v2"
        found = []
        fetcher.calls.clear()
        for _ in range(5):
            result = source.search("company", "p1", since=cursor, limit=1, known_hashes=known)
            self.assertLessEqual(result.report.get("rechecked", 0), 1)
            found.extend(result)
            known.update({doc.doc_id: doc.document_hash for doc in result})
        self.assertEqual([doc.doc_id for doc in found], [ann(3).ann_id])
        self.assertEqual(len(fetcher.calls), 5, "每轮只复核一份已知资料")
        self.assertNotEqual(found[0].document_hash, baseline[2].document_hash)

    def test_raw_hash_revision_changes_document_hash_without_body_change(self):
        fetcher = SnapshotFetcher(self.directory)
        source = self.source([ann(1)], fetcher=fetcher)
        baseline = source.search("company", "p1")[0]
        fetcher.revisions[ann(1).ann_id] = "new-pdf-same-extracted-body"
        result = source.search("company", "p1", since=source.cursor_of(baseline),
                               known_hashes={baseline.doc_id: baseline.document_hash})
        self.assertEqual(len(result), 1)
        self.assertNotEqual(result[0].document_hash, baseline.document_hash)

    def test_partial_matching_known_hash_still_has_coverage_gap(self):
        fetcher = SnapshotFetcher(self.directory)
        source = self.source([ann(1)], fetcher=fetcher)
        baseline = source.search("company", "p1")[0]
        fetcher.partial.add(ann(1).ann_id)
        result = source.search("company", "p1", since=source.cursor_of(baseline),
                               known_hashes={baseline.doc_id: baseline.document_hash})
        self.assertEqual(len(result), 1)
        self.assertEqual(result.report["by_status"], {"partial": 1})
        self.assertIn("缺页", result.coverage_gap)

    def test_concurrent_search_results_keep_their_own_report_and_gap(self):
        barrier = Barrier(2)
        fetcher = SnapshotFetcher(self.directory)
        fetcher.partial.add(ann(1).ann_id)
        subjects = self.subjects + [SubjectMapping("000001", "other", "另一公司")]
        def listing(code, *args, **kwargs):
            barrier.wait(timeout=2)
            return [ann(1, code=code)]
        source = AnnouncementSource(subjects, self.directory, list_fn=listing, fetcher=fetcher,
                                    clock=lambda: date(2026, 10, 18))
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(source.search, "company", "p1")
            right = pool.submit(source.search, "other")
            first, second = left.result(timeout=3), right.result(timeout=3)
        self.assertTrue(first.coverage_gap)
        self.assertFalse(second.coverage_gap)
        self.assertEqual(first.report["codes"], ["300069"])
        self.assertEqual(second.report["codes"], ["000001"])
        source.last_report["codes"].append("mutation")
        self.assertEqual(first.report["codes"], ["300069"])
        self.assertEqual(second.report["codes"], ["000001"])

    def test_cache_does_not_bind_document_to_previous_project(self):
        source = self.source([ann(1)], fetcher=SnapshotFetcher(self.directory))
        source.registry[0].projects.append({"project_id": "p2", "project_name": "项目二"})
        first = source.search("company", "p1")[0]
        second = source.search("company", "p2")[0]
        cached = source.get(first.doc_id)
        self.assertEqual((first.project_id, first.project_name), ("p1", "项目一"))
        self.assertEqual((second.project_id, second.project_name), ("p2", "项目二"))
        self.assertEqual((cached.project_id, cached.project_name), ("", ""))
        cached.content = "caller mutation"
        self.assertNotEqual(source.get(first.doc_id).content, cached.content)

    def test_revision_preserves_previous_raw_and_text_artifacts(self):
        bodies = iter([b"pdf-original", b"pdf-revised"])
        fetcher = AnnouncementFetcher(self.directory, download=lambda *a, **kw: SimpleNamespace(
            content=next(bodies), raise_for_status=lambda: None))
        with patch("zhiyunbox.announcements._extract_pdf_pages",
                   side_effect=[([PageState(1, chars=80, text="原文" * 40)], ""),
                                ([PageState(1, chars=80, text="修订" * 40)], "")]):
            original = fetcher.fetch(ann(1))
            revised = fetcher.fetch(ann(1))
        self.assertNotEqual(original.pdf_path, revised.pdf_path)
        self.assertNotEqual(original.text_path, revised.text_path)
        self.assertEqual(Path(original.pdf_path).read_bytes(), b"pdf-original")
        self.assertEqual(Path(revised.pdf_path).read_bytes(), b"pdf-revised")
        self.assertIn("原文", Path(original.text_path).read_text(encoding="utf-8"))
        self.assertIn("修订", Path(revised.text_path).read_text(encoding="utf-8"))
        self.assertEqual(list(self.directory.rglob(".fetch-*")), [])

    def test_recheck_rotation_is_isolated_between_registered_projects(self):
        source = self.source([ann(n) for n in range(1, 4)],
                             fetcher=SnapshotFetcher(self.directory))
        source.registry[0].projects.append({"project_id": "p2", "project_name": "项目二"})
        baseline = source.search("company", "p1", limit=3)
        known = {doc.doc_id: doc.document_hash for doc in baseline}
        source.fetcher.calls.clear()
        for project in ["p1", "p1", "p2"]:
            source.search("company", project, since=source.cursor_of(baseline[-1]),
                          limit=1, known_hashes=known)
        self.assertEqual([key for key, _ in source.fetcher.calls],
                         [ann(1).ann_id, ann(2).ann_id, ann(1).ann_id])

    def test_failed_download_counts_as_attempt_not_download(self):
        fetcher = SnapshotFetcher(self.directory)
        fetcher.fetch = lambda item: FetchResult(item, status="download_failed", error="连接重置")
        result = self.source([ann(1)], fetcher=fetcher).search("company", "p1")
        self.assertEqual(result.report["attempted"], 1)
        self.assertEqual(result.report["downloaded"], 0)
        self.assertEqual(result.report["by_status"], {"download_failed": 1})
        self.assertTrue(result.coverage_gap)

    def test_budget_exhaustion_does_not_count_unstarted_recheck(self):
        source = self.source([ann(1)], fetcher=SnapshotFetcher(self.directory))
        baseline = source.search("company", "p1")[0]
        source.fetcher.calls.clear()
        def listing(*args, **kwargs):
            time.sleep(0.02)
            return [ann(1)]
        source._list = listing
        result = source.search("company", "p1", timeout=0.01,
                               known_hashes={baseline.doc_id: baseline.document_hash})
        self.assertEqual(source.fetcher.calls, [])
        self.assertEqual(result.report["rechecked"], 0)
        self.assertEqual(result.report["revalidation_deferred"], 1)
        self.assertEqual(result.report["attempted"], 0)
        self.assertTrue(result.coverage_gap)

    def test_new_instances_resume_rechecks_and_find_old_revision(self):
        fetcher = SnapshotFetcher(self.directory)
        items = [ann(n) for n in range(1, 5)]
        baseline = self.source(items, fetcher=fetcher).search("company", "p1", limit=4)
        known = {doc.doc_id: doc.document_hash for doc in baseline}
        fetcher.revisions[ann(3).ann_id] = "v2"
        fetcher.calls.clear()
        found = []
        for _ in range(4):
            result = self.source(items, fetcher=fetcher).search(
                "company", "p1", since=AnnouncementSource.cursor_of(baseline[-1]),
                limit=1, known_hashes=known)
            found.extend(result)
            known.update({doc.doc_id: doc.document_hash for doc in result})
        self.assertEqual([doc.doc_id for doc in found], [ann(3).ann_id])
        self.assertEqual([key for key, _ in fetcher.calls], [ann(n).ann_id for n in range(1, 5)])
        self.assertEqual(result.report["recheck_state_status"], "persisted")

    def test_new_processes_resume_rechecks_and_find_third_revision(self):
        items = [ann(n) for n in range(1, 5)]
        baseline = self.source(items, fetcher=SnapshotFetcher(self.directory)).search(
            "company", "p1", limit=4)
        known = {doc.doc_id: doc.document_hash for doc in baseline}
        child = """
import json, sys
from datetime import date
from test_source_review import SnapshotFetcher, ann
from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping
fetcher = SnapshotFetcher(sys.argv[1])
fetcher.revisions[ann(3).ann_id] = 'v2'
source = AnnouncementSource([SubjectMapping('300069', 'company', '样例')], sys.argv[1],
    list_fn=lambda *a, **k: [ann(n) for n in range(1, 5)], fetcher=fetcher,
    clock=lambda: date(2026, 10, 18))
docs = source.search('company', since='2026-01-05|300069-004', limit=1,
    known_hashes=json.loads(sys.argv[2]))
print(json.dumps({'calls': [key for key, _ in fetcher.calls],
    'docs': {doc.doc_id: doc.document_hash for doc in docs}}))
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[1]),
                                            str(Path(__file__).resolve().parent)])
        calls, found = [], []
        for _ in range(4):
            completed = subprocess.run([sys.executable, "-c", child, str(self.directory),
                                        json.dumps(known)], env=env, capture_output=True,
                                       text=True, encoding="utf-8", check=True, timeout=10)
            result = json.loads(completed.stdout)
            calls.extend(result["calls"])
            found.extend(result["docs"])
            known.update(result["docs"])
        self.assertEqual(calls, [ann(n).ann_id for n in range(1, 5)])
        self.assertEqual(found, [ann(3).ann_id])

    def test_persistent_position_handles_removed_material_without_index_skip(self):
        fetcher = SnapshotFetcher(self.directory)
        items = [ann(n) for n in range(1, 4)]
        baseline = self.source(items, fetcher=fetcher).search("company", "p1", limit=3)
        known = {doc.doc_id: doc.document_hash for doc in baseline}
        self.source(items, fetcher=fetcher).search("company", "p1", known_hashes=known)
        fetcher.calls.clear()
        self.source(items[1:], fetcher=fetcher).search("company", "p1", known_hashes=known)
        self.assertEqual([key for key, _ in fetcher.calls], [ann(2).ann_id])

    def test_concurrent_instances_share_persistent_reservation_lock(self):
        fetcher = SnapshotFetcher(self.directory)
        items = [ann(n) for n in range(1, 4)]
        baseline = self.source(items, fetcher=fetcher).search("company", "p1", limit=3)
        known = {doc.doc_id: doc.document_hash for doc in baseline}
        fetcher.calls.clear()
        barrier = Barrier(2)
        def listing(*args, **kwargs):
            barrier.wait(timeout=2)
            return items
        sources = [self.source(items, fetcher=fetcher) for _ in range(2)]
        for source in sources:
            source._list = listing
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(source.search, "company", "p1", known_hashes=known)
                       for source in sources]
            results = [future.result(timeout=3) for future in futures]
        self.assertEqual({key for key, _ in fetcher.calls}, {ann(1).ann_id, ann(2).ann_id})
        self.assertTrue(all(result.report["recheck_state_status"] == "persisted" for result in results))

    def test_persistent_state_write_failure_is_a_coverage_gap(self):
        source = self.source([ann(1)], fetcher=SnapshotFetcher(self.directory))
        baseline = source.search("company", "p1")[0]
        with patch("zhiyunbox.announcement_source._atomic_write", create=True,
                   side_effect=PermissionError("缓存目录只读")):
            result = source.search("company", "p1", known_hashes={baseline.doc_id: baseline.document_hash})
        self.assertIn("轮转", result.coverage_gap)
        self.assertEqual(result.report["recheck_state_status"], "degraded")

    def test_corrupt_persistent_state_is_not_silently_reset(self):
        source = self.source([ann(1)], fetcher=SnapshotFetcher(self.directory))
        baseline = source.search("company", "p1")[0]
        path = self.directory / "recheck-state.json"
        path.write_text("{broken-json", encoding="utf-8")
        result = source.search("company", "p1", known_hashes={baseline.doc_id: baseline.document_hash})
        self.assertTrue(result.coverage_gap)
        self.assertEqual(result.report["recheck_state_status"], "degraded")
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken-json")


if __name__ == "__main__":
    unittest.main()
