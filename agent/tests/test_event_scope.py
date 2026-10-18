"""A public disclosure never shares mutable user/watch business instances."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox.ids import event_id, scoped_event_id
from zhiyunbox.models import CheckRun, DisclosureEvent, Evidence, Fact, Notification, Watch
from zhiyunbox.rules import (build_fingerprint, decide, is_correction, materialize_event,
                            reconcile_income_facts, verify_candidate_fact)
from zhiyunbox.storage import Store
from zhiyunbox.status import collect_trace


class EventScope(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-event-scope-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "isolated.db")
        self.addCleanup(self.store.close)
        self.a = self.watch("owner-a", "a")
        self.b = self.watch("owner-b", "b")

    def watch(self, owner, wid):
        watch = Watch(watch_id=wid, owner_id=owner, company_id="c", project_id="p",
                      project_name="一期项目", condition={"mode": "income_evidence"})
        self.store.save_watch(watch)
        return watch

    def add(self, watch, fid, value=1200, *, old_value=None, date="2026-08-20", materialize=True):
        text = (f"一期项目2026年上半年收入由{old_value}万元更正为{value}万元。"
                if old_value is not None else f"一期项目2026年上半年已实现收入{value}万元。")
        evidence = Evidence(evidence_id=fid, owner_id=watch.owner_id, watch_id=watch.watch_id,
                            doc_id=fid, content=text, published_at=date)
        fact = Fact(fact_id=fid, evidence_id=fid, owner_id=watch.owner_id, watch_id=watch.watch_id,
                    company_id="c", project_id="p", event_type="project_income", effective_period="2026H1",
                    value=value, unit="万元", income_assertion="realized", source_span=text)
        verify_candidate_fact(fact, evidence, watch)
        self.assertEqual(fact.verification_status.value, "accepted", fact.note)
        self.store.save_evidence(evidence)
        self.store.save_fact(fact)
        if materialize:
            materialize_event(self.store, fact, evidence)
        return fact, evidence

    def event(self, watch, fact):
        return self.store.find_event(build_fingerprint(fact), owner_id=watch.owner_id, watch_id=watch.watch_id)

    def test_actual_two_owner_fixture_does_not_adopt_other_users_old_fact(self):
        old, _ = self.add(self.a, "a-old")
        new, _ = self.add(self.a, "a-new", 900, old_value=1200, date="2026-09-15")
        event = self.event(self.a, new)
        self.assertEqual((event.event_revision, event.supersedes_revision), (2, 1))
        before = event.model_dump()
        note = Notification(notification_id="note-a", owner_id=self.a.owner_id, watch_id=self.a.watch_id,
                            event_id=event.event_id, event_fingerprint=event.fingerprint, event_revision=2,
                            delivery_state="sent")
        self.store.save_notification(note)
        bnew, _ = self.add(self.b, "b-new", 900, old_value=1200, date="2026-09-15")
        reconcile_income_facts(self.store, self.b)
        self.assertEqual(self.store.get_fact("b-new").contradicts_fact_ids, [])
        self.assertEqual(self.event(self.a, new).model_dump(), before)
        self.assertEqual(self.store.get_notification(note.notification_id).model_dump(), note.model_dump())
        self.assertNotEqual(self.event(self.a, new).event_id, self.event(self.b, bnew).event_id)
        self.assertEqual(self.event(self.a, new).fingerprint, self.event(self.b, bnew).fingerprint)
        self.assertEqual(self.event(self.b, bnew).event_revision, 1)
        self.assertEqual(decide(self.a, self.store.list_current_facts(self.a.owner_id, self.a.watch_id)).matched_fact_ids, [new.fact_id])
        self.assertEqual(decide(self.b, self.store.list_current_facts(self.b.owner_id, self.b.watch_id)).matched_fact_ids, [bnew.fact_id])
        self.assertEqual(self.store.get_fact(old.fact_id).contradicts_fact_ids, [])

    def test_same_owner_two_watches_are_independent_in_both_arrival_orders(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                left = self.watch("same-owner", f"left-{reverse}")
                right = self.watch("same-owner", f"right-{reverse}")
                for watch in (left, right):
                    old_id, new_id = f"{watch.watch_id}-old", f"{watch.watch_id}-new"
                    entries = [(old_id, 1200, None, "2026-08-20"), (new_id, 900, 1200, "2026-09-15")]
                    for fid, value, old_value, date in entries[::-1] if reverse else entries:
                        self.add(watch, fid, value, old_value=old_value, date=date)
                    reconcile_income_facts(self.store, watch)
                    new = self.store.get_fact(new_id)
                    self.assertEqual(new.contradicts_fact_ids, [old_id])
                    event = self.event(watch, new)
                    self.assertEqual(set(event.fact_ids), {old_id, new_id})
                    self.assertEqual((event.event_revision, event.supersedes_revision), (2, 1))

    def test_cross_owner_reverse_arrival_and_replay_keep_each_revision(self):
        for watch in (self.b, self.a):
            self.add(watch, watch.watch_id + "-new", 900, old_value=1200, date="2026-09-15")
        for watch in (self.a, self.b):
            self.add(watch, watch.watch_id + "-old")
            reconcile_income_facts(self.store, watch)
        snapshots = {w.watch_id: self.event(w, self.store.get_fact(w.watch_id + "-new")).model_dump()
                     for w in (self.a, self.b)}
        for watch in (self.a, self.b):
            self.assertEqual(reconcile_income_facts(self.store, watch), [])
            fact = self.store.get_fact(watch.watch_id + "-new")
            materialize_event(self.store, fact, self.store.get_evidence(fact.evidence_id))
            self.assertEqual(self.event(watch, fact).model_dump(), snapshots[watch.watch_id])
            self.assertEqual(fact.contradicts_fact_ids, [watch.watch_id + "-old"])

    def test_scope_is_checked_on_direct_helper_evidence_and_store_writes(self):
        old, _ = self.add(self.a, "old")
        new, evidence = self.add(self.b, "new", 900, old_value=1200, date="2026-09-15")
        self.assertIsNone(is_correction(new, [old], evidence, self.b))
        altered = evidence.model_copy(update={"owner_id": self.a.owner_id})
        with self.assertRaises(PermissionError):
            materialize_event(self.store, new, altered)
        contaminated = self.event(self.b, new).model_copy(update={"fact_ids": [new.fact_id, old.fact_id]})
        with self.assertRaises(PermissionError):
            self.store.save_event(contaminated)
        with self.assertRaises(ValueError):
            self.store.find_event(build_fingerprint(new), owner_id=self.b.owner_id)

    def test_legacy_unscoped_mixed_history_is_not_adopted_or_rewritten(self):
        old, _ = self.add(self.a, "old", materialize=False)
        foreign, _ = self.add(self.b, "foreign", materialize=False)
        fp = build_fingerprint(old)
        legacy_id = event_id("c", "p", "project_income", "2026H1")
        legacy = DisclosureEvent(event_id=legacy_id, fingerprint=fp, event_revision=99,
                                 fact_ids=[old.fact_id, foreign.fact_id], evidence_ids=["old", "foreign"])
        self.store.save_event(legacy)
        payload = legacy.model_dump()
        payload.pop("owner_id")
        payload.pop("watch_id")
        raw = json.dumps(payload)
        self.store.conn.execute("UPDATE disclosure_event SET data=? WHERE event_id=?", (raw, legacy_id))
        self.store.conn.commit()
        self.assertIsNone(self.store.find_event(fp, owner_id=self.a.owner_id, watch_id=self.a.watch_id))
        new, _ = self.add(self.a, "new", 900, old_value=1200, date="2026-09-15")
        self.assertEqual(self.event(self.a, new).event_revision, 1)
        self.assertEqual(new.contradicts_fact_ids, [])
        reconcile_income_facts(self.store, self.a)
        self.assertEqual(self.store.get_fact("new").contradicts_fact_ids, ["old"])
        self.assertEqual(self.event(self.a, new).event_revision, 2)
        self.assertEqual(self.store.conn.execute("SELECT data FROM disclosure_event WHERE event_id=?", (legacy_id,)).fetchone()[0], raw)
        self.assertEqual(self.store.find_event(fp).event_id, legacy_id)

    def test_scope_encoding_cannot_collide_on_separator_characters(self):
        self.assertNotEqual(scoped_event_id("a|b", "c", "fp"), scoped_event_id("a", "b|c", "fp"))
        self.assertEqual(scoped_event_id("owner", "watch", "fp"), scoped_event_id("owner", "watch", "fp"))
        with self.assertRaises(ValueError):
            scoped_event_id("", "watch", "fp")

    def test_legacy_foreign_edge_stays_in_history_but_not_current_projection_or_trace(self):
        old, old_ev = self.add(self.a, "foreign-old", materialize=False)
        new, new_ev = self.add(self.b, "owned-new", 900, old_value=1200,
                               date="2026-09-15", materialize=False)
        new.contradicts_fact_ids = [old.fact_id]
        self.store.save_fact(new)  # Reproduce an already persisted legacy defect.
        raw_before = self.store.get_fact(new.fact_id).model_dump()
        current = self.store.list_current_facts(self.b.owner_id, self.b.watch_id)
        self.assertEqual(current[0].contradicts_fact_ids, [])
        self.assertEqual(self.store.get_fact(new.fact_id).model_dump(), raw_before)
        event = materialize_event(self.store, current[0], new_ev)
        self.assertEqual(event.fact_ids, [new.fact_id])
        self.assertEqual((event.event_revision, event.supersedes_revision), (1, 0))
        self.store.save_run(CheckRun(run_id="legacy-run", task_id="", owner_id=self.b.owner_id,
                                    watch_id=self.b.watch_id, rule_version=1,
                                    fact_ids=[new.fact_id, old.fact_id], evidence_ids=[new_ev.evidence_id, old_ev.evidence_id]))
        trace = collect_trace(SimpleNamespace(store=self.store, owner_id=self.b.owner_id), "legacy-run")
        self.assertEqual([fact["fact_id"] for fact in trace["facts"]], [new.fact_id])
        self.assertNotIn(old.fact_id, json.dumps(trace))
        self.assertNotIn(old_ev.evidence_id, trace["evidence_ids"])

    def test_existing_ids_cannot_change_scope_but_same_scope_updates_work(self):
        fact, evidence = self.add(self.a, "owned")
        event = self.event(self.a, fact)
        for save, original, altered, read in (
                (self.store.save_fact, fact, fact.model_copy(update={"owner_id": self.b.owner_id, "watch_id": self.b.watch_id}), lambda: self.store.get_fact(fact.fact_id)),
                (self.store.save_evidence, evidence, evidence.model_copy(update={"owner_id": self.b.owner_id, "watch_id": self.b.watch_id}), lambda: self.store.get_evidence(evidence.evidence_id)),
                (self.store.save_event, event, event.model_copy(update={"owner_id": "", "watch_id": ""}), lambda: self.store.get_event(event.event_id))):
            with self.subTest(identifier=original.model_dump()):
                with self.assertRaises(PermissionError):
                    save(altered)
                self.assertEqual(read().model_dump(), original.model_dump())
        fact.note = "Same-scope verification remains updateable"
        self.store.save_fact(fact)
        evidence.read_coverage = {"complete": True}
        self.store.save_evidence(evidence)
        self.assertEqual(self.store.get_fact(fact.fact_id).note, fact.note)
        self.assertEqual(self.store.get_evidence(evidence.evidence_id).read_coverage, evidence.read_coverage)
        self.store.save_event(event)

    def test_legacy_sql_json_scope_mismatch_is_not_a_current_projection(self):
        fact, evidence = self.add(self.a, "legacy-mismatch")
        bad_fact = fact.model_copy(update={"owner_id": self.b.owner_id, "watch_id": self.b.watch_id})
        bad_evidence = evidence.model_copy(update={"owner_id": self.b.owner_id, "watch_id": self.b.watch_id})
        self.store.conn.execute("UPDATE fact SET data=? WHERE fact_id=?", (bad_fact.model_dump_json(), fact.fact_id))
        self.store.conn.execute("UPDATE evidence SET data=? WHERE evidence_id=?", (bad_evidence.model_dump_json(), evidence.evidence_id))
        self.store.conn.commit()
        self.assertEqual(self.store.list_current_evidence(self.a.owner_id, self.a.watch_id), [])
        self.assertEqual(self.store.list_current_facts(self.a.owner_id, self.a.watch_id), [])
        self.assertEqual(self.store.get_fact(fact.fact_id).model_dump(), bad_fact.model_dump())
        self.assertEqual(self.store.get_evidence(evidence.evidence_id).model_dump(), bad_evidence.model_dump())
        with self.assertRaises(PermissionError):
            self.store.save_fact(fact)
        fp = build_fingerprint(bad_fact)
        attempted = DisclosureEvent(event_id=scoped_event_id(self.b.owner_id, self.b.watch_id, fp),
                                    fingerprint=fp, owner_id=self.b.owner_id, watch_id=self.b.watch_id,
                                    fact_ids=[fact.fact_id], evidence_ids=[evidence.evidence_id])
        with self.assertRaises(PermissionError):
            self.store.save_event(attempted)

    def test_empty_scope_cannot_materialize_or_adopt_legacy_history(self):
        fact, evidence = self.add(self.a, "blank-source", materialize=False)
        fact = fact.model_copy(update={"owner_id": "", "watch_id": ""})
        evidence = evidence.model_copy(update={"owner_id": "", "watch_id": ""})
        with self.assertRaises(PermissionError):
            materialize_event(self.store, fact, evidence)
        self.assertIsNone(self.store.find_event(build_fingerprint(fact)))


if __name__ == "__main__":
    unittest.main()
