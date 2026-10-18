"""Providers sharing one public cache retain their own bounded recheck progress."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping
from zhiyunbox.announcements import Announcement, AnnouncementPage, FetchResult, PageState
from zhiyunbox.cninfo import CninfoAnnouncementSource


class ProviderRotationScope(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rotation-provider-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.subjects = [SubjectMapping("300069", "c", "金利华电", [
            {"project_id": "p1", "project_name": "一期项目"},
            {"project_id": "p2", "project_name": "二期项目"}])]
        self.calls = {"szse": [], "cninfo": []}
        self.revised = False

    def items(self, mode):
        result = []
        for n in range(1, 4):
            key = f"a{n}" if mode == "szse" else f"cninfo-300069-{1220000000+n}"
            url = f"https://disc.static.szse.cn/download/{key}.pdf" if mode == "szse" else \
                f"https://static.cninfo.com.cn/finalpage/2026-10-17/{1220000000+n}.PDF"
            result.append(Announcement(key, "300069", "金利华电", f"公告{n}", "2026-10-17", "/a.pdf", url, source=mode))
        return result

    def source(self, mode, subjects=None, items=None, window_days=2, clock=None):
        outer = self
        items = self.items(mode) if items is None else items
        class Fetcher:
            def fetch(self, ann, timeout=None):
                outer.calls[mode].append(ann.ann_id)
                version = "v2" if outer.revised and ann.ann_id == items[-1].ann_id else "v1"
                return FetchResult(ann, status="ok", sha256=version,
                                   page_states=[asdict(PageState(1, chars=80, text="受控项目公告正文。" * 10))])
            def append_index(self, result):
                pass
        cls = AnnouncementSource if mode == "szse" else CninfoAnnouncementSource
        return cls(self.subjects if subjects is None else subjects, self.directory, fetcher=Fetcher(),
                   list_fn=lambda *args, **kwargs: AnnouncementPage(list(reversed(items)), total=len(items), has_more=False),
                   clock=clock or (lambda: date(2026, 10, 18)), window_days=window_days)

    def known(self, mode):
        docs = self.source(mode).search("c", "p1", limit=3)
        self.calls[mode].clear()
        return {doc.doc_id: doc.document_hash for doc in docs}

    def search(self, mode, known, project="p1"):
        return self.source(mode).search("c", project, since="2026-10-17|read", known_hashes=known, limit=1)

    def test_alternating_providers_each_reaches_third_old_revision(self):
        known = {mode: self.known(mode) for mode in self.calls}
        self.revised = True
        returned = {mode: [] for mode in self.calls}
        for _ in range(3):
            for mode in self.calls:
                result = self.search(mode, known[mode])
                self.assertFalse(result.coverage_gap)
                returned[mode].extend(doc.doc_id for doc in result)
        for mode in self.calls:
            self.assertEqual(self.calls[mode], [a.ann_id for a in self.items(mode)])
            self.assertEqual(returned[mode], [self.items(mode)[-1].ann_id])

    def test_restart_same_provider_keeps_progress(self):
        known = self.known("szse")
        self.revised = True
        results = [self.search("szse", known) for _ in range(3)]
        self.assertEqual(self.calls["szse"], [a.ann_id for a in self.items("szse")])
        self.assertEqual([d.doc_id for rows in results for d in rows], [self.items("szse")[-1].ann_id])

    def test_legacy_unowned_cursor_is_preserved_without_borrowing(self):
        known = {mode: self.known(mode) for mode in self.calls}
        legacy_key = json.dumps(["c", "p1"])
        legacy = {"company_id": "c", "project_id": "p1", "after": ["2026-10-17", "zz-other-provider"]}
        path = self.directory / "recheck-state.json"
        path.write_text(json.dumps({"version": 1, "scopes": {legacy_key: legacy}}), encoding="utf-8")
        for mode in self.calls:
            self.search(mode, known[mode])
            self.search(mode, known[mode])
            self.assertEqual(self.calls[mode], [a.ann_id for a in self.items(mode)[:2]])
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["scopes"][legacy_key], legacy)
        self.assertEqual({v.get("source_id") for v in state["scopes"].values() if v.get("source_id")},
                         {"szse-announcements", "cninfo-announcements"})

    def test_project_mapping_does_not_borrow_sibling_progress(self):
        known = self.known("szse")
        for project in ("p1", "p1", "p2", "p1", "p2"):
            self.search("szse", known, project)
        items = self.items("szse")
        self.assertEqual(self.calls["szse"], [items[i].ann_id for i in (0, 1, 0, 2, 1)])

    def test_company_mapping_does_not_borrow_previous_company_progress(self):
        known = self.known("szse")
        self.search("szse", known)
        self.search("szse", known)
        # Separate explicit business registration; the cache directory is unchanged.
        other = SubjectMapping("300069", "other-company", "金利华电", [
            {"project_id": "other-project", "project_name": "另一登记项目"}])
        source = self.source("szse", subjects=[other])
        source.search("other-company", "other-project", known_hashes=known, limit=1)
        self.assertEqual(self.calls["szse"], [a.ann_id for a in self.items("szse")[:2]] + [self.items("szse")[0].ann_id])

    def test_concurrent_provider_reservations_preserve_both_scopes(self):
        known = {mode: self.known(mode) for mode in self.calls}
        self.revised = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            for _ in range(3):
                jobs = [pool.submit(self.search, mode, known[mode]) for mode in self.calls]
                for job in jobs:
                    self.assertFalse(job.result(timeout=5).coverage_gap)
        for mode in self.calls:
            self.assertEqual(self.calls[mode], [a.ann_id for a in self.items(mode)])

    def test_smaller_known_subset_cannot_reset_full_callers_progress(self):
        known = self.known("szse")
        subset = {self.items("szse")[0].ann_id: next(iter(known.values()))}
        self.revised = True
        full = []
        for _ in range(3):
            full.extend(self.search("szse", known))
            self.search("szse", subset)
        self.assertEqual([d.doc_id for d in full], [self.items("szse")[-1].ann_id])

    def test_known_growth_does_not_restart_already_reserved_material(self):
        known = self.known("szse")
        self.search("szse", known)
        items = self.items("szse")
        added = replace(items[-1], ann_id="a4")
        known[added.ann_id] = next(iter(known.values()))
        for _ in range(3):
            self.source("szse", items=items + [added]).search("c", "p1", known_hashes=known, limit=1)
        self.assertEqual(self.calls["szse"], [a.ann_id for a in items] + [added.ann_id])

    def test_complete_removed_tail_is_pruned_and_survivors_keep_rotating(self):
        known = self.known("szse")
        for _ in range(3):
            self.search("szse", known)
        self.calls["szse"].clear()
        items = self.items("szse")[:2]
        for _ in range(2):
            self.source("szse", items=items).search("c", "p1", known_hashes=known, limit=1)
        self.assertEqual(self.calls["szse"], [a.ann_id for a in items])
        state = json.loads((self.directory / "recheck-state.json").read_text(encoding="utf-8"))
        entry = next(iter(state["scopes"].values()))
        self.assertEqual(set(entry["last_reserved"]), {a.ann_id for a in items})

    def test_incomplete_list_never_prunes_other_active_known_material(self):
        known = self.known("szse")
        for _ in range(3):
            self.search("szse", known)
        source = self.source("szse")
        source.page_size = source.max_pages = 1
        source._list = lambda *a, **kw: AnnouncementPage(self.items("szse")[:1], total=3, has_more=True)
        result = source.search("c", "p1", known_hashes=known, limit=1)
        self.assertTrue(result.coverage_gap)
        state = json.loads((self.directory / "recheck-state.json").read_text(encoding="utf-8"))
        self.assertEqual(set(next(iter(state["scopes"].values()))["last_reserved"]), set(known))

    def test_provider_owned_legacy_cursor_is_retained_but_not_used_as_age(self):
        known = self.known("szse")
        scope = json.dumps(["szse-announcements", "c", "p1"])
        old = {"source_id": "szse-announcements", "company_id": "c", "project_id": "p1",
               "after": ["2026-10-17", "a3"]}
        path = self.directory / "recheck-state.json"
        path.write_text(json.dumps({"version": 1, "scopes": {scope: old}}), encoding="utf-8")
        self.search("szse", known)
        self.search("szse", known)
        entry = json.loads(path.read_text(encoding="utf-8"))["scopes"][scope]
        self.assertEqual(entry["after"], old["after"])
        self.assertEqual(self.calls["szse"], ["a1", "a2"])

    def test_failed_state_write_reports_gap_and_only_rotates_within_instance(self):
        known = self.known("szse")
        source = self.source("szse")
        with patch("zhiyunbox.announcement_source._atomic_write", side_effect=PermissionError("read-only")):
            results = [source.search("c", "p1", known_hashes=known, limit=1) for _ in range(3)]
        self.assertEqual(self.calls["szse"], [a.ann_id for a in self.items("szse")])
        self.assertTrue(all(r.coverage_gap and r.report["recheck_state_status"] == "degraded" for r in results))
        self.assertFalse((self.directory / "recheck-state.json").exists())

    def test_degraded_writer_still_respects_another_processes_persisted_reservation(self):
        """写失败只能退化为实例内轮转，但不能重复别人已经落盘预留的材料。"""
        known = self.known("szse")
        items = self.items("szse")
        active = {a.ann_id for a in items}
        first = self.source("szse")._reserve_rechecks("c", "p1", items, 1, active_ids=active)
        self.assertEqual([a.ann_id for a in first[0]], ["a1"])
        self.assertEqual(first[1], "")
        with patch("zhiyunbox.announcement_source._atomic_write", side_effect=PermissionError("read-only")):
            selected, gap = self.source("szse")._reserve_rechecks("c", "p1", items, 1, active_ids=active)
        self.assertEqual([a.ann_id for a in selected], ["a2"],
                         f"降级写者重复了已落盘的预留：{selected} {gap}")
        self.assertIn("未能持久化", gap)
        state = json.loads((self.directory / "recheck-state.json").read_text(encoding="utf-8"))
        self.assertEqual(set(next(iter(state["scopes"].values()))["last_reserved"]), {"a1"})

    def test_separate_process_writers_reserve_distinct_docs_then_next_process_reaches_third(self):
        known = self.known("szse")
        child = """
import json,sys,time
from pathlib import Path
from test_source_rotation_scope import ProviderRotationScope
import zhiyunbox.announcement_source as core
c=ProviderRotationScope();c.setUp();c.directory=Path(sys.argv[1])
real_write=core._atomic_write
def slow_write(*args,**kwargs):
    time.sleep(.05)
    return real_write(*args,**kwargs)
core._atomic_write=slow_write
try:
    items=c.items('szse')
    selected,gap=c.source('szse')._reserve_rechecks('c','p1',items,1,active_ids={a.ann_id for a in items})
    print(json.dumps({'selected':[a.ann_id for a in selected],'gap':gap}))
finally:c.doCleanups()
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)])
        processes = [subprocess.Popen([sys.executable, "-c", child, str(self.directory)],
                                      env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
                     for _ in range(2)]
        rows = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            rows.append(json.loads(stdout))
        # 先看有没有明确的持久化降级：降级时两个写者各自从实例内轮转，
        # 会重复同一份材料；这样断言失败时能区分"降级"和"互斥失效"。
        self.assertTrue(all(not row["gap"] for row in rows),
                        f"轮转状态未能持久化，写者退化为实例内轮转：{rows}")
        self.assertEqual({row["selected"][0] for row in rows}, {"a1", "a2"},
                         f"跨进程预留重复，未覆盖预期的两份材料：{rows}")
        self.revised = True
        self.assertEqual([d.doc_id for d in self.search("szse", known)], ["a3"])

    def test_complete_narrow_window_does_not_prune_wider_window_progress(self):
        known = self.known("szse")
        self.revised = True
        wide = []
        for _ in range(3):
            wide.extend(self.source("szse", window_days=7).search("c", "p1", known_hashes=known, limit=1))
            self.source("szse", items=self.items("szse")[-1:]).search("c", "p1", known_hashes=known, limit=1)
        self.assertEqual([d.doc_id for d in wide], ["a3"])

    def test_same_static_window_continues_when_query_dates_roll_forward(self):
        known = self.known("szse")
        self.revised = True
        found = []
        for day in (18, 19, 20):
            source = self.source("szse", window_days=7, clock=lambda day=day: date(2026, 10, day))
            found.extend(source.search("c", "p1", known_hashes=known, limit=1))
        self.assertEqual(self.calls["szse"], ["a1", "a2", "a3"])
        self.assertEqual([d.doc_id for d in found], ["a3"])

    def test_policy_identity_does_not_borrow_another_authorizations_progress(self):
        known = self.known("szse")
        self.search("szse", known)
        self.search("szse", known)
        other = self.source("szse")
        other.policy_id = "explicit-other-public-policy"
        other.search("c", "p1", known_hashes=known, limit=1)
        self.search("szse", known)
        self.assertEqual(self.calls["szse"], ["a1", "a2", "a1", "a3"])


if __name__ == "__main__":
    unittest.main()
