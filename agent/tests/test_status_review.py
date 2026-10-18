"""Status and trace output over isolated SQLite, no model or network.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox.config import Settings
from zhiyunbox.models import CheckRun, Evidence, Fact, Notification, Watch, WatchCondition
from zhiyunbox.status import _announcements_status, collect_status, collect_trace
from zhiyunbox.storage import Store


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="status-review-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "isolated.db")
        self.addCleanup(self.store.close)
        self.settings = Settings(root=self.root, db_path=self.root / "isolated.db",
                                 announcement_dir=self.root / "configured-announcements",
                                 corpus_dir=self.root / "corpus", source_mode="corpus")
        self.ctx = SimpleNamespace(owner_id="owner-a", settings=self.settings, store=self.store,
                                   source=SimpleNamespace(source_id="local-corpus"),
                                   describe_model=lambda: "mock-only", model_ready=lambda: False)
        for wid, owner in (("quiet", "owner-a"), ("busy", "owner-a"), ("foreign", "owner-b")):
            self.store.save_watch(Watch(watch_id=wid, owner_id=owner, condition=WatchCondition(mode="production")))

    def run_record(self, run_id, watch="quiet", owner="owner-a", started="2025-01-01T00:00:00+08:00", **kwargs):
        run = CheckRun(run_id=run_id, task_id="t", owner_id=owner, watch_id=watch, started_at=started, **kwargs)
        self.store.save_run(run)
        return run

    def status(self):
        with patch("zhiyunbox.memory.MemoryAdapter") as memory:
            memory.return_value.describe.return_value = {"status": "disabled"}
            return collect_status(self.ctx)


class TraceLookup(Base):
    def test_same_second_latest_run_uses_creation_order_instead_of_random_id(self):
        old = self.run_record("z-created-first")
        self.run_record("a-created-last")
        self.assertEqual(collect_trace(self.ctx, "quiet")["run_id"], "a-created-last")
        self.assertEqual(collect_trace(self.ctx)["run_id"], "a-created-last")
        self.assertEqual(self.store.list_runs("quiet", limit=1)[0].run_id, "a-created-last")
        self.store.save_run(old)
        self.assertEqual(self.store.list_runs("quiet", limit=1)[0].run_id, "a-created-last")

    def test_old_run_and_watch_are_not_hidden_by_other_active_watches(self):
        self.run_record("old-run")
        for i in range(70):
            self.run_record(f"busy-{i}", watch="busy", started=(datetime(2026, 1, 1) + timedelta(minutes=i)).isoformat())
        self.assertEqual(collect_trace(self.ctx, "old-run")["run_id"], "old-run")
        self.assertEqual(collect_trace(self.ctx, "quiet")["run_id"], "old-run")
        self.assertEqual(collect_trace(self.ctx)["run_id"], "busy-69")

    def test_old_run_in_same_watch_is_not_limited_to_latest_fifty(self):
        self.run_record("first")
        for i in range(60):
            self.run_record(f"new-{i}", started=(datetime(2026, 1, 1) + timedelta(minutes=i)).isoformat())
        self.assertEqual(collect_trace(self.ctx, "first")["run_id"], "first")
        self.assertEqual(collect_trace(self.ctx, "quiet")["run_id"], "new-59")

    def test_foreign_run_and_watch_never_read_through_unscoped_getters(self):
        self.run_record("foreign-run", watch="foreign", owner="owner-b")
        with patch.object(self.store, "get_run", side_effect=AssertionError("unscoped read")), \
                patch.object(self.store, "get_watch", side_effect=AssertionError("unscoped read")):
            self.assertFalse(collect_trace(self.ctx, "foreign-run")["found"])
            self.assertFalse(collect_trace(self.ctx, "foreign")["found"])
            self.assertFalse(collect_trace(self.ctx, "unknown")["found"])

    def test_recent_status_counts_only_current_owner_runs(self):
        self.run_record("own-run")
        self.run_record("foreign-run", watch="foreign", owner="owner-b", started="2029-01-01")
        # Even an inconsistent foreign-owned row attached to our watch stays hidden.
        self.run_record("wrong-owner-row", watch="quiet", owner="owner-b", started="2030-01-01")
        self.assertEqual([r["run_id"] for r in self.status()["recent_runs"]], ["own-run"])


class LinkedEvidence(Base):
    def test_cross_user_and_cross_watch_fact_notification_links_are_hidden(self):
        for suffix, owner, watch in (("own", "owner-a", "quiet"),
                                     ("foreign", "owner-b", "foreign"),
                                     ("another-watch", "owner-a", "busy")):
            self.store.save_evidence(Evidence(evidence_id=suffix, owner_id=owner, watch_id=watch))
            self.store.save_fact(Fact(fact_id=suffix, owner_id=owner, watch_id=watch, evidence_id=suffix,
                                     event_type="formal_production", source_span=suffix))
        self.store.save_notification(Notification(notification_id="private", owner_id="owner-b", watch_id="foreign",
                                                 title="foreign private content"))
        self.run_record("linked", fact_ids=["own", "foreign", "another-watch"],
                        evidence_ids=["own", "foreign", "another-watch"], notification_id="private")
        with patch.object(self.store, "get_fact", side_effect=AssertionError("unscoped read")), \
                patch.object(self.store, "get_evidence", side_effect=AssertionError("unscoped read")), \
                patch.object(self.store, "get_notification", side_effect=AssertionError("unscoped read")):
            result = collect_trace(self.ctx, "linked")
        self.assertEqual([f["fact_id"] for f in result["facts"]], ["own"])
        self.assertEqual(result["evidence_ids"], ["own"])
        self.assertNotIn("foreign private content", json.dumps(result))
        self.assertFalse(result.get("notification"))

    def test_full_span_has_source_hash_url_and_cross_page_offsets(self):
        span = "一期项目" + "设备安装说明" * 30 + "\n[[page 2]]\n已于2026年6月30日正式投产。"
        content = "[[page 1]]\n开头\n" + span + "\n尾部"
        self.store.save_evidence(Evidence(evidence_id="e", owner_id="owner-a", watch_id="quiet", content=content,
                                          source_url="https://example.invalid/disclosure.pdf", document_hash="fixture-hash"))
        self.store.save_fact(Fact(fact_id="f", owner_id="owner-a", watch_id="quiet", evidence_id="e",
                                 event_type="formal_production", source_span=span, event_date="2026-06-30"))
        self.run_record("trace", fact_ids=["f"], evidence_ids=["e"])
        fact = collect_trace(self.ctx, "trace")["facts"][0]
        location = fact["source_location"]
        self.assertEqual(fact["span"], span)
        self.assertGreater(len(fact["span"]), 120)
        self.assertEqual(content[location["start"]:location["end"]], span)
        self.assertEqual((location["page_start"], location["page_end"]), (1, 2))
        self.assertEqual(fact["document_hash"], "fixture-hash")
        self.assertEqual(fact["source_url"], "https://example.invalid/disclosure.pdf")
        self.assertEqual(fact["event_date"], "2026-06-30")

    def test_whitespace_normalized_quote_reports_its_actual_original_range(self):
        original = "一期项目已于2026年6月30日\n  正式投产。"
        span = "一期项目已于2026年6月30日正式投产。"
        self.store.save_evidence(Evidence(evidence_id="e", owner_id="owner-a", watch_id="quiet", content=original))
        self.store.save_fact(Fact(fact_id="f", owner_id="owner-a", watch_id="quiet", evidence_id="e",
                                 event_type="formal_production", source_span=span))
        self.run_record("normalized", fact_ids=["f"])
        fact = collect_trace(self.ctx, "normalized")["facts"][0]
        location = fact["source_location"]
        self.assertEqual(location["match"], "whitespace_normalized")
        self.assertEqual(original[location["start"]:location["end"]], original)

    def test_missing_evidence_does_not_invent_a_source_location(self):
        self.store.save_fact(Fact(fact_id="f", owner_id="owner-a", watch_id="quiet", evidence_id="missing",
                                 event_type="formal_production", source_span="原文未定位"))
        self.run_record("missing-evidence", fact_ids=["f"], evidence_ids=["missing"])
        result = collect_trace(self.ctx, "missing-evidence")
        self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(result["facts"][0]["source_location"], {"found": False})
        self.assertEqual(result["facts"][0]["evidence_id"], "")

    def test_repeated_quote_does_not_claim_unique_location(self):
        span = "一期项目现已正式投产。"
        self.store.save_evidence(Evidence(evidence_id="e", owner_id="owner-a", watch_id="quiet",
                                          content="[[page 1]]\n" + span + "\n[[page 3]]\n" + span))
        self.store.save_fact(Fact(fact_id="f", owner_id="owner-a", watch_id="quiet", evidence_id="e",
                                 event_type="formal_production", source_span=span))
        self.run_record("repeated", fact_ids=["f"])
        location = collect_trace(self.ctx, "repeated")["facts"][0]["source_location"]
        self.assertTrue(location["found"])
        self.assertFalse(location["unique"])
        self.assertEqual(location["page_start"], 1)

    def test_owned_notification_stays_visible(self):
        self.store.save_evidence(Evidence(evidence_id="own-e", owner_id="owner-a", watch_id="quiet"))
        self.store.save_evidence(Evidence(evidence_id="foreign-e", owner_id="owner-b", watch_id="foreign"))
        self.store.save_notification(Notification(notification_id="n", owner_id="owner-a", watch_id="quiet", title="own",
                                                 evidence_ids=["own-e", "foreign-e"]))
        self.run_record("own-notification", notification_id="n")
        notification = collect_trace(self.ctx, "own-notification")["notification"]
        self.assertEqual(notification["title"], "own")
        self.assertEqual(notification["evidence_ids"], ["own-e"])


class SourceStatus(Base):
    def index(self, directory, title="selected"):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "index.jsonl").write_text(json.dumps({"status": "ok", "ann_title": title}) + "\n", encoding="utf-8")

    def test_configured_announcement_directory_overrides_legacy_root(self):
        self.index(self.root / "data" / "announcements", "legacy")
        self.index(self.settings.announcement_dir, "configured")
        result = _announcements_status(self.ctx)
        self.assertEqual(Path(result["dir"]), self.settings.announcement_dir)
        self.assertEqual(result["last"]["title"], "configured")

    def test_source_directory_and_actual_fetcher_index_have_priority(self):
        active = self.root / "active"
        fetched = self.root / "fetched"
        self.index(active, "source")
        self.index(fetched, "fetcher")
        self.ctx.source.out_dir = active
        self.assertEqual(_announcements_status(self.ctx)["last"]["title"], "source")
        self.ctx.source.fetcher = SimpleNamespace(index_path=fetched / "index.jsonl", out_dir=fetched)
        self.assertEqual(Path(_announcements_status(self.ctx)["dir"]), fetched)
        self.assertEqual(_announcements_status(self.ctx)["last"]["title"], "fetcher")

    def test_source_notes_and_fields_match_real_mode(self):
        for mode in ("announcements", "http", "corpus"):
            with self.subTest(mode=mode):
                self.settings.source_mode = mode
                source = self.status()["source"]
                if mode == "corpus":
                    self.assertIn("受控", source["note"])
                    self.assertIn("corpus_dir", source)
                else:
                    self.assertNotIn("受控", source["note"])
                    self.assertNotIn("corpus_dir", source)

    def test_invalid_index_lines_are_reported_without_losing_valid_records(self):
        self.index(self.settings.announcement_dir)
        with (self.settings.announcement_dir / "index.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("not-json\n[]\n" + json.dumps({"status": "partial", "ann_title": "partial"}) + "\n")
        result = _announcements_status(self.ctx)
        self.assertEqual(result["samples"], 2)
        self.assertEqual(result["invalid_lines"], 2)
        self.assertEqual(result["by_status"], {"ok": 1, "partial": 1})

    def test_unreadable_index_is_reported_as_unavailable(self):
        self.settings.announcement_dir.mkdir()
        (self.settings.announcement_dir / "index.jsonl").write_bytes(b"\xff")
        result = _announcements_status(self.ctx)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["error"], "UnicodeDecodeError")


if __name__ == "__main__":
    unittest.main(verbosity=2)
