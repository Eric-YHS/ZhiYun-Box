"""Transport timeouts are distinguishable without leaking errors or extending budgets."""
from __future__ import annotations

import traceback
import unittest
from unittest.mock import patch

import httpx

from test_llm_wire import SCHEMAS, SENTINEL, client
from zhiyunbox.llm import ModelError


class ModelTimeoutCategory(unittest.TestCase):
    def invoke(self, method, *, timeout=0.07):
        model = client()  # synthetic configuration; no environment/profile credentials
        if method == "json":
            return model.complete_json("system", "user", timeout=timeout)
        if method == "legacy_tools":
            return model.plan_tool_call("system", "user", SCHEMAS, timeout=timeout)
        return model.plan_messages([], SCHEMAS, timeout=timeout)

    def test_each_httpx_timeout_propagates_category_on_every_public_entry(self):
        req = httpx.Request("POST", "http://unused.local/?api_key=" + SENTINEL)
        for kind in (httpx.TimeoutException, httpx.ConnectTimeout, httpx.ReadTimeout,
                     httpx.WriteTimeout, httpx.PoolTimeout):
            for method in ("json", "tools", "legacy_tools"):
                with self.subTest(kind=kind.__name__, method=method):
                    with patch("zhiyunbox.llm.httpx.post", side_effect=kind(SENTINEL, request=req)) as post:
                        try:
                            self.invoke(method)
                        except ModelError as exc:
                            self.assertEqual(exc.category, "request_timeout")
                            self.assertIn("请求超时", str(exc))
                            self.assertNotIn(SENTINEL, "".join(traceback.format_exception(exc)))
                            self.assertIsNone(exc.__cause__)
                            self.assertIsNone(exc.__context__)
                        else:
                            self.fail("timeout must raise a classified ModelError")
                    self.assertEqual(post.call_count, 1, "classification must not introduce client retries")
                    self.assertEqual(post.call_args.kwargs["timeout"], 0.07)

    def test_non_timeout_errors_cannot_gain_timeout_category_from_their_text(self):
        req = httpx.Request("POST", "http://unused.local/?api_key=" + SENTINEL)
        errors = [httpx.ConnectError("timed out " + SENTINEL, request=req),
                  RuntimeError("TimeoutException " + SENTINEL)]
        errors += [httpx.HTTPStatusError("timeout " + SENTINEL, request=req,
                                        response=httpx.Response(status, request=req))
                   for status in (408, 429, 503, 504)]
        for error in errors:
            with self.subTest(kind=type(error).__name__), patch("zhiyunbox.llm.httpx.post", side_effect=error):
                try:
                    self.invoke("json")
                except ModelError as exc:
                    self.assertEqual(exc.category, "model_error")
                    self.assertNotIn(SENTINEL, "".join(traceback.format_exception(exc)))
                    self.assertIsNone(exc.__cause__)
                    self.assertIsNone(exc.__context__)
                else:
                    self.fail("non-timeout error must raise ModelError")

    def test_invalid_budget_does_not_become_a_timeout_or_start_http(self):
        with patch("zhiyunbox.llm.httpx.post") as post:
            with self.assertRaises(ModelError) as raised:
                self.invoke("json", timeout=0)
        post.assert_not_called()
        self.assertEqual(raised.exception.category, "model_error")

    def test_bad_response_and_truncated_output_keep_their_existing_categories(self):
        req = httpx.Request("POST", "http://unused.local")
        malformed = httpx.Response(200, json={"bad": SENTINEL}, request=req)
        truncated = httpx.Response(200, json={"choices": [
            {"finish_reason": "length", "message": {"content": "{}"}}]}, request=req)
        for reply, category in ((malformed, "model_error"), (truncated, "response_truncated")):
            with self.subTest(category=category), patch("zhiyunbox.llm.httpx.post", return_value=reply):
                with self.assertRaises(ModelError) as raised:
                    self.invoke("json")
                self.assertEqual(raised.exception.category, category)
                self.assertNotIn(SENTINEL, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
