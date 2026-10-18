"""Native tool-history contract and error hygiene, with synthetic HTTP only."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zhiyunbox.config import Settings
from zhiyunbox.llm import ModelError, OpenAICompatClient

SENTINEL = "synthetic-wire-secret"
SCHEMAS = [{"name": "read_project_evidence", "description": "read only",
            "parameters": {"type": "object", "properties": {"doc_id": {"type": "string"}}}}]


def client():
    # Do not read environment credentials or an on-disk model profile.
    result = object.__new__(OpenAICompatClient)
    result.settings = Settings(request_timeout=8, disable_thinking=True)
    result.base_url = "http://unused.local/v1"
    result.model = "mock-only"
    result.api_key = SENTINEL
    return result


def response(message, status=200):
    return httpx.Response(status, json={"choices": [{"message": message}]},
                          request=httpx.Request("POST", "http://unused.local/v1/chat/completions"))


def calls():
    return [{"id": "call-A", "type": "function", "function": {
                "name": "read_project_evidence", "arguments": '{"doc_id":"A"}'}},
            {"id": "call-B", "type": "function", "function": {
                "name": "read_project_evidence", "arguments": '{"doc_id":"B"}'}}]


def wire_history():
    return [{"role": "system", "content": "Read only"},
            {"role": "user", "content": "Read A and B"},
            {"role": "assistant", "content": None, "tool_calls": calls()},
            {"role": "tool", "tool_call_id": "call-B", "name": "read_project_evidence", "content": "B failed"},
            {"role": "tool", "tool_call_id": "call-A", "name": "read_project_evidence", "content": "A succeeded"}]


class WireContract(unittest.TestCase):
    def test_native_history_and_each_observation_are_preserved(self):
        messages = wire_history()
        original = copy.deepcopy(messages)
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"content": "done"})) as post:
            result = client().plan_messages(messages, SCHEMAS, timeout=0.4)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["messages"], original)
        self.assertEqual(messages, original)
        self.assertEqual([m["tool_call_id"] for m in payload["messages"] if m["role"] == "tool"],
                         ["call-B", "call-A"])
        self.assertEqual(payload["tools"][0]["function"], SCHEMAS[0])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(post.call_args.kwargs["timeout"], 0.4)
        self.assertEqual(result, {"action": {"stop": "done"}, "actions": []})

    def test_all_response_calls_keep_ids_and_arguments(self):
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"tool_calls": calls()})):
            result = client().plan_messages(wire_history(), SCHEMAS)
        self.assertEqual(result["actions"], [
            {"tool": "read_project_evidence", "arguments": {"doc_id": "A"}, "call_id": "call-A"},
            {"tool": "read_project_evidence", "arguments": {"doc_id": "B"}, "call_id": "call-B"}])
        self.assertEqual(result["action"], result["actions"][0])

    def test_legacy_single_action_interface_is_unchanged(self):
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"tool_calls": calls()})) as post:
            result = client().plan_tool_call("system", "user", SCHEMAS)
        self.assertEqual(result, {"action": {"tool": "read_project_evidence", "arguments": {"doc_id": "A"}}})
        self.assertEqual(post.call_args.kwargs["json"]["messages"], [
            {"role": "system", "content": "system"}, {"role": "user", "content": "user"}])

    def test_invalid_arguments_are_rejected_instead_of_becoming_empty_object(self):
        for arguments in ("{broken", "[]", "null", "12", '"text"'):
            with self.subTest(arguments=arguments):
                invalid = calls()[0]
                invalid["function"]["arguments"] = arguments
                with patch("zhiyunbox.llm.httpx.post", return_value=response({"tool_calls": [invalid]})):
                    with self.assertRaises(ModelError):
                        client().plan_messages([], SCHEMAS)

    def test_duplicate_call_id_is_rejected(self):
        invalid = calls()
        invalid[1]["id"] = invalid[0]["id"]
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"tool_calls": invalid})):
            with self.assertRaises(ModelError):
                client().plan_messages([], SCHEMAS)

    def test_legacy_response_without_id_still_works(self):
        call = calls()[0]
        del call["id"]
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"tool_calls": [call]})):
            self.assertEqual(client().plan_tool_call("s", "u", SCHEMAS)["action"]["arguments"], {"doc_id": "A"})


class ErrorAndBudget(unittest.TestCase):
    def test_request_failure_redacts_original_exception_and_traceback(self):
        req = httpx.Request("POST", "http://unused.local/?api_key=" + SENTINEL)
        errors = [RuntimeError("Authorization: Bearer " + SENTINEL),
                  httpx.ReadTimeout(SENTINEL, request=req),
                  httpx.ConnectError(SENTINEL, request=req),
                  httpx.HTTPStatusError(SENTINEL, request=req,
                                        response=httpx.Response(503, request=req))]
        for error in errors:
            for method in ("json", "tools"):
                with self.subTest(error=type(error).__name__, method=method):
                    with patch("zhiyunbox.llm.httpx.post", side_effect=error) as post:
                        try:
                            if method == "json":
                                client().complete_json("s", "u")
                            else:
                                client().plan_messages([], SCHEMAS)
                        except ModelError as exc:
                            self.assertNotIn(SENTINEL, str(exc))
                            self.assertNotIn(SENTINEL, "".join(traceback.format_exception(exc)))
                            self.assertIsNone(exc.__cause__)
                            self.assertIsNone(exc.__context__)
                        else:
                            self.fail("failure must raise ModelError")
                    self.assertEqual(post.call_count, 1, "client must not perform unbudgeted retries")

    def test_effective_timeout_never_exceeds_configured_request_limit(self):
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"content": "{}"})) as post:
            client().complete_json("s", "u", timeout=90)
        self.assertEqual(post.call_args.kwargs["timeout"], 8)

    def test_exhausted_or_invalid_budget_never_starts_http(self):
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), patch("zhiyunbox.llm.httpx.post") as post:
                with self.assertRaises(ModelError):
                    client().plan_messages([], SCHEMAS, timeout=timeout)
                post.assert_not_called()

    def test_response_structure_failure_does_not_expose_response_body(self):
        bad = httpx.Response(200, json={"unexpected": SENTINEL},
                             request=httpx.Request("POST", "http://unused.local"))
        with patch("zhiyunbox.llm.httpx.post", return_value=bad):
            with self.assertRaises(ModelError) as raised:
                client().complete_json("s", "u")
        self.assertNotIn(SENTINEL, str(raised.exception))


class BridgeWire(unittest.TestCase):
    def test_bridge_formats_native_messages_and_preserves_multiple_returned_calls(self):
        from agentscope.message import AssistantMsg, SystemMsg, ToolCallBlock, ToolResultBlock, UserMsg
        from zhiyunbox.framework import QwenPawBridgeModel
        native = [SystemMsg("system", "Read only"), UserMsg("user", "Read A and B"),
                  AssistantMsg("assistant", [ToolCallBlock(id="call-A", name="read_project_evidence", input='{"doc_id":"A"}'),
                                             ToolCallBlock(id="call-B", name="read_project_evidence", input='{"doc_id":"B"}')]),
                  AssistantMsg("assistant", [ToolResultBlock(id="call-B", name="read_project_evidence", output="B failed"),
                                             ToolResultBlock(id="call-A", name="read_project_evidence", output="A succeeded")])]
        with patch("zhiyunbox.llm.httpx.post", return_value=response({"tool_calls": calls()})) as post:
            bridge = QwenPawBridgeModel(client(), Settings())
            result = asyncio.run(bridge._call_api("mock", native,
                                 tools=[{"type": "function", "function": SCHEMAS[0]}]))
        wire = post.call_args.kwargs["json"]["messages"]
        self.assertEqual([m["role"] for m in wire], ["system", "user", "assistant", "tool", "tool"])
        self.assertEqual(wire[2]["tool_calls"], calls())
        self.assertEqual([m["tool_call_id"] for m in wire if m["role"] == "tool"], ["call-B", "call-A"])
        self.assertEqual([b.id for b in result.content], ["call-A", "call-B"])
        self.assertEqual([json.loads(b.input) for b in result.content], [{"doc_id": "A"}, {"doc_id": "B"}])

    def test_native_tool_choice_none_does_not_start_http(self):
        from agentscope.message import UserMsg
        from zhiyunbox.framework import QwenPawBridgeModel
        with patch("zhiyunbox.llm.httpx.post") as post:
            bridge = QwenPawBridgeModel(client(), Settings())
            result = asyncio.run(bridge._call_api("mock", [UserMsg("user", "stop")], tool_choice={"mode": "none"}))
        post.assert_not_called()
        self.assertEqual(result.content[0].type, "text")

    def test_formatter_cannot_refund_expired_budget(self):
        from agentscope.message import UserMsg
        from zhiyunbox.framework import QwenPawBridgeModel
        from zhiyunbox.checks import Budget
        budget = Budget(4, 6, 0.03, 1, 1)
        state = {}
        bridge = QwenPawBridgeModel(client(), Settings(), state, budget=budget)
        async def delayed_format(messages):
            await asyncio.sleep(0.05)
            return [{"role": "user", "content": "read"}]
        with patch.object(type(bridge.formatter), "format", side_effect=delayed_format), \
                patch("zhiyunbox.llm.httpx.post") as post:
            result = asyncio.run(bridge._call_api("mock", [UserMsg("user", "read")]))
        post.assert_not_called()
        self.assertIn("incomplete", state)
        self.assertEqual(result.content[0].type, "text")


if __name__ == "__main__":
    unittest.main(verbosity=2)
