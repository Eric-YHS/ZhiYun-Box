"""A timed-out batch releases exactly its own reservation once.

With cap=3, real batch A still running occupies 1 and B occupies 2. Two B
callbacks completing together must retain A's slot, so a later C starts only 2.
The trace only pauses a reachable callback instruction; gates/futures are real.
"""
import linecache
import tempfile
import threading
import time
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.checks import Budget
from zhiyunbox.models import Document
from zhiyunbox.react import CheckToolkit


class CapacityCallback(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-capacity-callback-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode="builtin", max_tool_concurrency=3,
                             max_tool_seconds=.03, max_round_seconds=1)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)

    def docs(self, prefix, count):
        return [Document(doc_id=f"{prefix}-{i}", company_id=self.watch.company_id,
            project_id=self.watch.project_id, source_id="controlled-callback", title="capacity fixture",
            published_at="2026-10-18", content="一期项目已正式投产。") for i in range(count)]

    def batch(self, docs):
        state = {"pending_documents": list(docs)}
        toolkit = CheckToolkit(self.ctx, self.watch, budget=Budget(8,12,1,.03,3))
        return toolkit._extract_batch([(doc,None) for doc in docs], self.watch.project_id, state)

    def wait_until(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(.005)
        return bool(predicate())

    def test_two_late_callbacks_preserve_other_batch_and_next_actual_batch_cap(self):
        gates = {prefix: threading.Event() for prefix in ("a","b","c")}
        lock = threading.Lock()
        counts = {"active":0,"peak":0,"c_started":0}

        class Extractor:
            def extract(self, doc, project_id="", *, timeout=None, checkpoint=None):
                prefix = doc.doc_id.split("-")[0]
                with lock:
                    counts["active"] += 1
                    counts["peak"] = max(counts["peak"], counts["active"])
                    counts["c_started"] += int(prefix == "c")
                try:
                    if not gates[prefix].wait(3):
                        raise RuntimeError("controlled extractor was not released")
                    return []
                finally:
                    with lock:
                        counts["active"] -= 1

        self.ctx.extractor = Extractor()
        target = [None]
        both_done = threading.Barrier(2)
        trace_errors = []

        def trace(frame, event, arg):
            if (event == "line" and frame.f_code.co_name == "_release"
                    and frame.f_locals.get("pool") is target[0] and target[0] is not None):
                line = linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip()
                if line.startswith("if not all(f.done()"):
                    try:
                        both_done.wait(timeout=2)
                    except threading.BrokenBarrierError:
                        trace_errors.append("both real callbacks did not reach the controlled interleaving")
                elif line == 'released["done"] = True':
                    # Before the fix both callbacks pass the False check while
                    # this line pauses. A locked claimant excludes the second.
                    time.sleep(.05)
            return trace

        previous = threading.gettrace()
        try:
            threading.settrace(trace)
            self.assertEqual(len(self.batch(self.docs("a",1))[1]), 1)
            self.assertEqual(len(self.batch(self.docs("b",2))[1]), 2)
            target[0] = self.ctx.inflight_pools[-1]
            self.assertEqual(self.ctx.capacity_gate.in_use, 3)
            gates["b"].set()
            self.assertTrue(self.wait_until(lambda: target[0] not in self.ctx.inflight_pools
                                            and self.ctx.capacity_gate.in_use <= 1))
            self.assertEqual(trace_errors, [])
            self.assertEqual(self.ctx.capacity_gate.in_use, 1, "B must not release A's reservation")
            self.batch(self.docs("c",3))
            self.assertEqual(counts["c_started"], 2, "C can start only the two slots B released")
            self.assertLessEqual(counts["peak"], 3)
            self.assertEqual(self.ctx.capacity_gate.in_use, 3)
            self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id,watch_id=self.watch.watch_id), [])
        finally:
            threading.settrace(previous)
            for gate in gates.values():
                gate.set()
            self.assertTrue(self.wait_until(lambda: not self.ctx.inflight_pools and self.ctx.capacity_gate.in_use == 0))

    def test_fast_completion_releases_capacity_for_next_batch(self):
        class Extractor:
            def extract(self, doc, project_id="", *, timeout=None, checkpoint=None):
                return []
        self.ctx.extractor = Extractor()
        for prefix in ("first","next"):
            accepted, unfinished, failed = self.batch(self.docs(prefix,2))
            self.assertEqual((len(accepted),len(unfinished),len(failed)), (2,0,0))
            self.assertEqual(self.ctx.capacity_gate.in_use, 0)
            self.assertEqual(self.ctx.inflight_pools, [])

    def test_single_late_worker_keeps_slot_and_cannot_write_then_reclaims(self):
        self.ctx.settings.max_tool_concurrency = 1
        gate = threading.Event()
        calls = []
        class Extractor:
            def extract(self, doc, project_id="", *, timeout=None, checkpoint=None):
                calls.append(doc.doc_id)
                if not gate.wait(3):
                    raise RuntimeError("controlled extractor was not released")
                return []
        self.ctx.extractor = Extractor()
        try:
            self.batch(self.docs("late",1))
            self.assertEqual(self.ctx.capacity_gate.in_use, 1)
            self.batch(self.docs("blocked",1))
            self.assertEqual(calls, ["late-0"])
            gate.set()
            self.assertTrue(self.wait_until(lambda: self.ctx.capacity_gate.in_use == 0 and not self.ctx.inflight_pools))
            self.assertEqual(self.ctx.store.list_current_evidence(self.ctx.owner_id,self.watch.watch_id), [])
            accepted, unfinished, failed = self.batch(self.docs("recovered",1))
            self.assertEqual((len(accepted),len(unfinished),len(failed)), (1,0,0))
            self.assertEqual(self.ctx.capacity_gate.in_use, 0)
        finally:
            gate.set()


if __name__ == "__main__":
    unittest.main()
