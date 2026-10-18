"""HTTP schema/error boundary with synthetic responses; no network/model API."""
import json
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import httpx

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.checks import CheckService
from zhiyunbox.deadline import DeadlineExceeded
from zhiyunbox.sources import HttpDocumentSource, SourceUnavailable


CANARY = "SYNTHETIC_HTTP_KEY_TEST_18A9"
CURSOR = "2026-01-01|completed-prefix"
SUCCESS = "2026-01-01T10:00:00+08:00"


class FetchPlanner:
    name = "http-contract-test-planner"

    def plan_tool_call(self, *args, **kwargs):
        return {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}}


class HttpSourceContract(unittest.TestCase):
    def setUp(self):
        self.source = HttpDocumentSource("https://synthetic.invalid/api", timeout=9)

    def response(self, payload, status=200):
        request = httpx.Request("GET", "https://user:" + CANARY +
                                "@synthetic.invalid/documents?api_key=" + CANARY)
        return httpx.Response(status, json=payload, request=request)

    def assert_safe(self, callback, category):
        with self.assertRaises(SourceUnavailable) as captured:
            callback()
        error = captured.exception
        self.assertIn(category, str(error))
        self.assertNotIn(CANARY, str(error))
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)

    def test_response_schema_rejects_false_empty_and_invalid_records(self):
        bad = [{}, {"error": CANARY}, {"documents": {}}, {"documents": ""},
               {"documents": None}, [], None, {"documents": [None]},
               {"documents": [{}]}, {"documents": [{"id": " "}]},
               {"documents": [{"id": True}]}, {"documents": [{"id": "d1", "title": [CANARY]}]}]
        for payload in bad:
            with self.subTest(payload=payload):
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response(payload)):
                    self.assert_safe(self.source.search, "资料接口")

    def test_legal_empty_and_existing_id_text_optional_fields_stay_compatible(self):
        with patch("zhiyunbox.sources.httpx.get", return_value=self.response({"documents": []})):
            self.assertEqual(self.source.search(), [])
        document = {"id": 42, "text": "项目原文", "extra_field": {"ignored": True}}
        with patch("zhiyunbox.sources.httpx.get", return_value=self.response({"documents": [document]})) as get:
            result = self.source.search(company_id="c", project_id="p", since=CURSOR, limit=3, timeout=0.7)
        self.assertEqual((result[0].doc_id, result[0].content, result[0].policy_id),
                         ("42", "项目原文", "http-v1"))
        self.assertEqual(get.call_args.kwargs, {"params": {"company_id": "c", "project_id": "p",
                              "since": CURSOR, "limit": 3}, "timeout": 0.7})
        with patch("zhiyunbox.sources.httpx.get", return_value=self.response(document)):
            self.assertEqual(self.source.get("42").content, "项目原文")
        for body in [{"content": "按请求路径绑定的正文"}, {"text": "兼容正文"}]:
            with self.subTest(body=body):
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response(body)):
                    result = self.source.get("d1")
                self.assertEqual(result.doc_id, "d1")
                self.assertEqual(result.content, next(iter(body.values())))

    def test_get_requires_object_valid_matching_id_and_text_field_types(self):
        for payload in [{}, [], None, {"error": CANARY}, {"unknown": "value"},
                        {"doc_id": "different"}, {"doc_id": "", "content": "正文"},
                        {"id": "d1", "content": {"key": CANARY}}]:
            with self.subTest(payload=payload):
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response(payload)):
                    self.assert_safe(lambda: self.source.get("d1"), "资料接口")

    def test_error_categories_hide_original_message_and_entire_exception_chain(self):
        for method, args in [("search", ()), ("get", ("d1",))]:
            for error, category in [(httpx.ReadTimeout(CANARY), "网络超时"),
                                    (httpx.ConnectError(CANARY), "网络失败"),
                                    (RuntimeError(CANARY), "请求失败")]:
                with self.subTest(method=method, error=type(error).__name__):
                    with patch("zhiyunbox.sources.httpx.get", side_effect=error):
                        self.assert_safe(lambda: getattr(self.source, method)(*args), category)
            with patch("zhiyunbox.sources.httpx.get", return_value=self.response({}, status=503)):
                self.assert_safe(lambda: getattr(self.source, method)(*args), "HTTP状态失败（503）")
            broken = httpx.Response(200, content=("invalid JSON " + CANARY).encode(),
                                    request=httpx.Request("GET", "https://synthetic.invalid"))
            with patch("zhiyunbox.sources.httpx.get", return_value=broken):
                self.assert_safe(lambda: getattr(self.source, method)(*args), "JSON解析失败")

    def test_business_deadline_type_and_native_request_timeout_are_preserved(self):
        deadline = DeadlineExceeded("controlled budget exhausted")
        with patch("zhiyunbox.sources.httpx.get", side_effect=deadline) as get:
            with self.assertRaises(DeadlineExceeded) as captured:
                self.source.get("d1", timeout=0.2)
        self.assertIs(captured.exception, deadline)
        self.assertEqual(get.call_args.kwargs["timeout"], 0.2)

    def test_error_signal_rejects_otherwise_valid_envelope_but_empty_signals_stay_compatible(self):
        for signal in [{"error": CANARY}, {"errors": [CANARY]}]:
            with self.subTest(signal=signal):
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response({"documents": [], **signal})):
                    self.assert_safe(self.source.search, "错误信号")
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response({"content": "正文", **signal})):
                    self.assert_safe(lambda: self.source.get("d1"), "错误信号")
        for signal in [{"error": ""}, {"error": None}, {"errors": []}, {"metadata": {"note": "extra"}}]:
            with self.subTest(signal=signal):
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response({"documents": [], **signal})):
                    self.assertEqual(self.source.search(), [])
                with patch("zhiyunbox.sources.httpx.get", return_value=self.response({"content": "正文", **signal})):
                    self.assertEqual(self.source.get("d1").content, "正文")


class HttpCheckAccounting(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zyb-http-accounting-")
        self.addCleanup(temporary.cleanup)
        self.ctx = fresh_ctx(temporary.name, owner="http-contract-owner", model_profile="",
                             framework_mode="builtin", framework_model="offline",
                             max_react_rounds=2, max_round_seconds=10, max_tool_seconds=3)
        self.addCleanup(self.ctx.close)
        self.ctx.source = HttpDocumentSource("https://synthetic.invalid/api")
        self.ctx.model = FetchPlanner()
        self.watch = seed_watch(self.ctx)
        self.task = next(t for t in self.ctx.store.list_tasks(self.watch.watch_id) if t.kind.value == "retrieval")
        self.task.last_success_at = SUCCESS
        self.task.source_cursors_by_provider[self.ctx.source.source_id] = CURSOR
        self.ctx.store.save_task(self.task)

    def run_check(self):
        run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        task = self.ctx.store.get_task(self.task.task_id)
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.kind == "check.requested" and e.payload.get("retry")]
        return run, task, retries

    def test_malformed_search_keeps_watermarks_and_increases_real_retry_backoff(self):
        for payload, minutes in [({}, 5), ({"error": CANARY}, 15)]:
            with self.subTest(payload=payload):
                response = httpx.Response(200, json=payload, request=httpx.Request("GET", "https://synthetic.invalid"))
                with patch("zhiyunbox.sources.httpx.get", return_value=response):
                    run, task, retries = self.run_check()
                self.assertEqual((run.status, run.source_status, task.status.value), ("failed", "failed", "failed"))
                self.assertEqual(task.last_success_at, SUCCESS)
                self.assertEqual(task.source_cursors_by_provider[self.ctx.source.source_id], CURSOR)
                self.assertEqual((datetime.fromisoformat(task.next_run_at) -
                                  datetime.fromisoformat(task.last_attempt_at)).total_seconds(), minutes * 60)
                self.assertEqual(len(retries), task.consecutive_failures)
                self.assertNotIn(CANARY, json.dumps([run.model_dump(mode="json"), task.model_dump(mode="json")]))
                self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id), [])
                self.assertEqual(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id), [])

    def test_legal_empty_search_is_committed_without_retry(self):
        response = httpx.Response(200, json={"documents": []}, request=httpx.Request("GET", "https://synthetic.invalid"))
        with patch("zhiyunbox.sources.httpx.get", return_value=response):
            run, task, retries = self.run_check()
        self.assertEqual((run.status, run.source_status), ("committed", "no_material"))
        self.assertNotEqual(task.last_success_at, SUCCESS)
        self.assertEqual(task.source_cursors_by_provider[self.ctx.source.source_id], CURSOR)
        self.assertEqual(retries, [])

    def test_error_signal_with_empty_documents_fails_without_success_watermark(self):
        for signal in [{"error": CANARY}, {"errors": [CANARY]}]:
            with self.subTest(signal=signal):
                response = httpx.Response(200, json={"documents": [], **signal},
                                          request=httpx.Request("GET", "https://synthetic.invalid"))
                with patch("zhiyunbox.sources.httpx.get", return_value=response):
                    run, task, retries = self.run_check()
                self.assertEqual((run.status, run.source_status), ("failed", "failed"))
                self.assertEqual((task.last_success_at, task.source_cursors_by_provider[self.ctx.source.source_id]),
                                 (SUCCESS, CURSOR))
                self.assertEqual(len(retries), task.consecutive_failures)
                self.assertNotIn(CANARY, json.dumps([run.model_dump(mode="json"), task.model_dump(mode="json")]))

    def test_transport_and_status_secrets_do_not_reach_persisted_errors(self):
        request = httpx.Request("GET", "https://user:" + CANARY + "@synthetic.invalid?token=" + CANARY)
        cases = [("network", httpx.ConnectError(CANARY, request=request)),
                 ("status", httpx.Response(503, request=request)),
                 ("timeout", httpx.ReadTimeout(CANARY, request=request))]
        for label, result in cases:
            with self.subTest(label=label):
                kwargs = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with patch("zhiyunbox.sources.httpx.get", **kwargs):
                    run, task, retries = self.run_check()
                stored = self.ctx.store.get_run(run.run_id)
                self.assertEqual((stored.status, stored.source_status), ("failed", "failed"))
                self.assertTrue(stored.error)
                self.assertTrue(task.last_error)
                self.assertNotIn(CANARY, json.dumps([stored.model_dump(mode="json"), task.model_dump(mode="json")]))
                self.assertEqual((task.last_success_at, task.source_cursors_by_provider[self.ctx.source.source_id]),
                                 (SUCCESS, CURSOR))
                self.assertEqual(len(retries), task.consecutive_failures)


if __name__ == "__main__":
    unittest.main()
