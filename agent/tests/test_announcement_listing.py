"""Actual public-list checkpoint behavior; isolated files and zero network API."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_integration_announcement_source import _ann, _StubFetcher
from zhiyunbox.announcement_listing import ListingCheckpoint
from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping
from zhiyunbox.announcements import AnnouncementPage


def announcements(count, code="300073"):
    return [_ann(code, "2026-10-18", "公开列表受控资料", f"{i:04}") for i in reversed(range(count))]


class Server:
    def __init__(self, items, *, metadata=True):
        self.items, self.metadata = items, metadata
        self.calls = []
        self.failed_pages = set()
        self.delay = {}

    def __call__(self, code, since, until, *, limit=20, page_num=1, timeout=None):
        self.calls.append((code, page_num, timeout))
        if page_num in self.failed_pages:
            raise ConnectionError("controlled unavailable list page")
        if page_num in self.delay:
            time.sleep(self.delay[page_num])
        items = self.items[(page_num - 1)*limit:page_num*limit]
        return (AnnouncementPage(items, total=len(self.items), has_more=page_num*limit<len(self.items))
                if self.metadata else items)


def source(directory, server, *, page_size=2, max_pages=1, code="300073", cls=AnnouncementSource):
    directory = Path(directory)
    return cls([SubjectMapping(code, "company", "registered issuer")], directory,
        list_fn=server, fetcher=_StubFetcher(directory / "material"), page_size=page_size,
        max_pages=max_pages, clock=lambda: date(2026, 10, 18))


def child_search(directory):
    result = source(directory, Server(announcements(7))).search("company", limit=1)
    return {"complete": result.report["window_complete"],
            "progress": result.report["listing_progress"][0]}


def cas_worker(directory, scope, barrier, queue, rotation):
    cache = ListingCheckpoint(Path(directory), scope)
    state, token, error = cache.load(None)
    if error:
        queue.put(("error", error))
        return
    barrier.wait(timeout=5)
    state["revision"] += 1
    state["rotation_page"] = rotation
    try:
        cache.save(state, token, None)
        queue.put(("saved", rotation))
    except ValueError:
        queue.put(("rejected", rotation))


class AnnouncementListing(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-listing-checkpoint-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def state(self):
        files = list((self.directory / "listing-cache").glob("*.json"))
        self.assertEqual(len(files), 1)
        return files[0], json.loads(files[0].read_text(encoding="utf-8"))

    def test_130_same_day_restarts_reach_end_then_select_oldest(self):
        items = announcements(130)
        server = Server(items)
        first_source = source(self.directory, server, page_size=20, max_pages=5)
        first = first_source.search("company", limit=20, known_hashes={})
        self.assertEqual(first, [], "A prefix cannot establish the globally oldest batch")
        self.assertEqual(first_source.fetcher.calls, [])
        self.assertTrue(first.report["truncated"])
        self.assertEqual(first.report["listing_progress"][0]["next_page"], 6)
        server.calls.clear()
        second = source(self.directory, server, page_size=20, max_pages=5).search(
            "company", limit=20, known_hashes={})
        self.assertEqual([call[1] for call in server.calls], [1, 5, 6, 7])
        self.assertEqual([doc.doc_id for doc in second], sorted(a.ann_id for a in items)[:20])
        self.assertTrue(second.report["window_complete"])
        self.assertEqual(second.coverage_gap, "")
        self.assertEqual((second.report["new_page_requests"], second.report["listing_validation_requests"]), (2, 2))

    def test_new_processes_with_one_page_budget_make_real_progress(self):
        results = []
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        test_directory = Path(__file__).resolve().parent
        env["PYTHONPATH"] = os.pathsep.join((str(test_directory), str(test_directory.parent)))
        code = "import json,sys;from test_announcement_listing import child_search;print(json.dumps(child_search(sys.argv[1])))"
        for _ in range(4):
            child = subprocess.run([sys.executable, "-c", code, str(self.directory)],
                env=env, capture_output=True, text=True, encoding="utf-8", check=False, timeout=10)
            self.assertEqual(child.returncode, 0, child.stderr)
            results.append(json.loads(child.stdout))
        self.assertEqual([r["progress"]["saved_pages"] for r in results], [1, 2, 3, 4])
        self.assertEqual([r["complete"] for r in results], [False, False, False, True])
        self.assertTrue(all(r["progress"]["new_page_requests"] <= 1
                            and r["progress"]["validation_requests"] <= 2 for r in results))

    def test_new_head_resets_generation_before_continuing(self):
        server = Server(announcements(7))
        first = source(self.directory, server).search("company", limit=1)
        generation = first.report["listing_progress"][0]["generation"]
        server.items.insert(0, _ann("300073", "2026-10-18", "新增首屏资料", "9999"))
        server.calls.clear()
        changed = source(self.directory, server).search("company", limit=1)
        progress = changed.report["listing_progress"][0]
        self.assertNotEqual(progress["generation"], generation)
        self.assertIn("首屏", progress["reset_reason"])
        self.assertEqual([call[1] for call in server.calls], [1, 2])
        self.assertFalse(changed.report["window_complete"])
        self.assertEqual(self.state()[1]["pages"][0]["items"][0]["ann_id"], server.items[0].ann_id)

    def test_changed_continuation_boundary_refreshes_from_head(self):
        server = Server(announcements(9))
        first = source(self.directory, server, max_pages=2).search("company", limit=1)
        old = first.report["listing_progress"][0]["generation"]
        server.items[2] = _ann("300073", "2026-10-18", "边界等量修订", "changed-boundary")
        changed = source(self.directory, server, max_pages=1).search("company", limit=1)
        progress = changed.report["listing_progress"][0]
        self.assertNotEqual(progress["generation"], old)
        self.assertIn("边界", progress["reset_reason"])
        self.assertFalse(changed.report["window_complete"])

    def test_complete_cache_rotates_middle_and_finds_equal_count_replacement(self):
        server = Server(announcements(10))
        source(self.directory, server, max_pages=5).search("company", limit=1)
        stale = server.items[4].ann_id
        server.items[4] = _ann("300073", "2026-10-18", "中间页等量替换", "middle-new")
        first = source(self.directory, server, max_pages=5).search("company", limit=20)
        self.assertEqual(first.report["listing_progress"][0]["rotation_page"], 2)
        second = source(self.directory, server, max_pages=5).search("company", limit=20)
        progress = second.report["listing_progress"][0]
        self.assertEqual(progress["rotation_page"], 3)
        self.assertIn("中间页", progress["reset_reason"])
        self.assertTrue(second.report["window_complete"])
        self.assertNotIn(stale, [doc.doc_id for doc in second])
        self.assertIn(server.items[4].ann_id, [doc.doc_id for doc in second])
        self.assertLessEqual(progress["validation_requests"], 2)
        self.assertLessEqual(progress["new_page_requests"], 5)

    def test_corrupt_cache_is_not_trusted_and_can_recover(self):
        server = Server(announcements(3))
        source(self.directory, server, max_pages=5).search("company", limit=1)
        path, _state = self.state()
        path.write_text('{"version":', encoding="utf-8")
        failed = source(self.directory, server, max_pages=5).search("company", limit=1)
        self.assertFalse(failed.report["window_complete"])
        self.assertIn("检查点不可用", failed.coverage_gap)
        recovered = source(self.directory, server, max_pages=5).search("company", limit=1)
        self.assertTrue(recovered.report["window_complete"])

    def test_failure_on_next_page_keeps_prefix_and_next_attempt_really_resumes(self):
        server = Server(announcements(7))
        server.failed_pages.add(3)
        first = source(self.directory, server, max_pages=5).search("company", limit=1)
        self.assertFalse(first.report["window_complete"])
        self.assertEqual(first.report["listing_progress"][0]["saved_pages"], 2)
        self.assertEqual(self.state()[1]["next_page"], 3)
        server.failed_pages.clear()
        server.calls.clear()
        recovered = source(self.directory, server, max_pages=5).search("company", limit=1)
        self.assertEqual([call[1] for call in server.calls], [1, 2, 3, 4])
        self.assertTrue(recovered.report["window_complete"])

    def test_late_validation_cannot_write_or_download(self):
        server = Server(announcements(5))
        source(self.directory, server).search("company", limit=1)
        path, _ = self.state()
        before = path.read_bytes()
        server.delay[1] = 0.03
        instance = source(self.directory, server)
        result = instance.search("company", limit=1, timeout=0.01)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(result.report["window_complete"])
        self.assertEqual(instance.fetcher.calls, [])

    def test_public_scope_includes_provider_code_window_and_page_size(self):
        source(self.directory, Server(announcements(3))).search("company", limit=0)
        class Alternate(AnnouncementSource):
            source_id = "other-controlled-provider"
        other = source(self.directory, Server(announcements(3)), cls=Alternate).search("company", limit=0)
        window = source(self.directory, Server(announcements(3))).search("company", since="2026-09-01", limit=0)
        page = source(self.directory, Server(announcements(3)), page_size=3).search("company", limit=0)
        code = source(self.directory, Server(announcements(3, "000001")), code="000001").search("company", limit=0)
        self.assertTrue(all(r.report["listing_progress"][0]["cached_pages_before"] == 0
                            for r in (other, window, page, code)))
        self.assertEqual(len(list((self.directory / "listing-cache").glob("*.json"))), 5)

    def test_two_instances_racing_do_not_rollback_checkpoint(self):
        barrier = threading.Barrier(2)
        server = Server(announcements(4))
        def listing(*args, **kwargs):
            if kwargs.get("page_num") == 1:
                barrier.wait(timeout=3)
            return server(*args, **kwargs)
        sources = [source(self.directory, listing, max_pages=2) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda instance: instance.search("company", limit=1), sources))
        self.assertEqual(sum(r.report["window_complete"] for r in results), 1)
        self.assertTrue(self.state()[1]["complete"])
        self.assertEqual(len(self.state()[1]["pages"]), 2)
        self.assertTrue(any("其他执行" in r.coverage_gap for r in results))

    def test_stale_cas_writer_cannot_replace_new_generation(self):
        server = Server(announcements(5))
        source(self.directory, server).search("company", limit=0)
        path, original = self.state()
        cache = ListingCheckpoint(self.directory, original["scope"])
        old, token, _ = cache.load(None)
        server.items.insert(0, _ann("300073", "2026-10-18", "新首屏", "9999"))
        source(self.directory, server).search("company", limit=0)
        newer = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "其他执行"):
            cache.save(old, token, None)
        self.assertEqual(path.read_bytes(), newer)
        with self.assertRaisesRegex(ValueError, "其他执行"):
            cache.confirm(token, None)

    def test_cross_process_cas_allows_only_one_writer_of_same_revision(self):
        source(self.directory, Server(announcements(5))).search("company", limit=0)
        _path, original = self.state()
        multiprocessing_context = multiprocessing.get_context("spawn")
        barrier = multiprocessing_context.Barrier(2)
        queue = multiprocessing_context.Queue()
        processes = [multiprocessing_context.Process(target=cas_worker,
            args=(str(self.directory), original["scope"], barrier, queue, value)) for value in (2, 3)]
        try:
            for process in processes:
                process.start()
            outcomes = [queue.get(timeout=10) for _ in processes]
            for process in processes:
                process.join(timeout=10)
                self.assertEqual(process.exitcode, 0)
            self.assertEqual(sorted(row[0] for row in outcomes), ["rejected", "saved"])
            winner = next(value for status, value in outcomes if status == "saved")
            self.assertEqual(self.state()[1]["rotation_page"], winner)
            self.assertEqual(self.state()[1]["revision"], original["revision"] + 1)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
            queue.close()
            queue.join_thread()

    def test_plain_lists_continue_but_repeated_whole_page_has_gap(self):
        server = Server(announcements(5), metadata=False)
        results = [source(self.directory, server).search("company", limit=1) for _ in range(3)]
        self.assertEqual([r.report["window_complete"] for r in results], [False, False, True])
        # A different query scope, not a forged checkpoint, exercises a server
        # ignoring page_num. Identical full pages cannot create endless state.
        items = announcements(2)
        repeated = source(self.directory / "repeat", lambda *a, **kw: items, max_pages=5)
        result = repeated.search("company", limit=1)
        self.assertFalse(result.report["window_complete"])
        self.assertIn("重复整页", result.coverage_gap)

    def test_outside_query_window_is_filtered_with_gap_not_fake_empty_success(self):
        old = _ann("300073", "2026-05-01", "窗外资料", "old")
        current = _ann("300073", "2026-07-01", "窗内资料", "current")
        for items in ([old], [old, current]):
            with self.subTest(mixed=len(items)>1):
                instance = source(self.directory / str(len(items)), Server(items), max_pages=5)
                result = instance.search("company", since="2026-06-01", limit=20)
                self.assertEqual([doc.doc_id for doc in result], [current.ann_id] if len(items)>1 else [])
                self.assertNotIn(old.ann_id, instance.fetcher.calls)
                self.assertFalse(result.report["window_complete"])
                self.assertIn("查询窗口外", result.coverage_gap)

    def test_real_check_service_does_not_commit_prefix_or_reuse_incomplete_request(self):
        from test_business_rules import fresh_ctx, seed_watch
        from test_source_revision import RevisionExtractor
        from zhiyunbox.checks import CheckService

        ctx = fresh_ctx(str(self.directory / "business"), model_profile="", framework_mode="builtin",
                        max_react_rounds=8)
        try:
            watch = seed_watch(ctx)
            request = ctx.store.find_initial_request(ctx.owner_id, watch.watch_id, watch.version)
            items = [_ann("300073", "2026-10-18", "一期项目已于2026年6月30日正式投产", str(i))
                     for i in reversed(range(3))]
            registry = [SubjectMapping("300073", watch.company_id, "registered issuer",
                [{"project_id": watch.project_id, "project_name": watch.project_name}])]
            ctx.source = AnnouncementSource(registry, self.directory / "business-source",
                list_fn=Server(items), fetcher=_StubFetcher(self.directory / "business-source"),
                page_size=2, max_pages=1, clock=lambda: date(2026, 10, 18))
            ctx.extractor = RevisionExtractor()
            first = CheckService(ctx).run(watch.watch_id, "initial", request_event_id=request.event_id)
            self.assertEqual((first.status, first.source_status), ("failed", "incomplete"))
            retrieval = next(t for t in ctx.store.list_tasks(watch.watch_id) if t.kind.value == "retrieval")
            self.assertFalse(retrieval.last_success_at)
            self.assertEqual(retrieval.source_cursors_by_provider, {})
            self.assertIsNone(ctx.store.find_completed_request(ctx.owner_id, watch.watch_id,
                                                             request.event_id, watch.version))
            self.assertEqual(ctx.store.list_evidence(ctx.owner_id, watch.watch_id), [])
            recovered = CheckService(ctx).run(watch.watch_id, "initial", request_event_id=request.event_id)
            self.assertFalse(recovered._request_reused)
            self.assertEqual((recovered.status, recovered.decision.value, recovered.unread_documents),
                             ("committed", "matched", 0))
            self.assertEqual(len(ctx.store.list_notifications(ctx.owner_id, watch.watch_id)), 1)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
