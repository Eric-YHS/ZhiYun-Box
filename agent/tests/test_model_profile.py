"""Explicit local model configuration stays outside the delivered project."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zhiyunbox.model_profile import load_profile
from zhiyunbox.config import Settings
from zhiyunbox.llm import OpenAICompatClient


class TestModelProfile(unittest.TestCase):
    def profile(self, folder, key="test-secret"):
        path = Path(folder) / "models.json"
        path.write_text(json.dumps({"providers": {"enterprise-gateway": {
            "baseUrl": "http://127.0.0.1:18000/v1", "apiKey": key,
            "models": [{"id": "test-model"}]}}}), encoding="utf-8")
        return path

    def test_secret_never_appears_in_profile_representation(self):
        with tempfile.TemporaryDirectory() as folder:
            result = load_profile("enterprise-gateway", self.profile(folder))
            self.assertEqual(result.model, "test-model")
            self.assertNotIn("test-secret", repr(result))

    def test_commands_in_key_field_are_not_executed(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                load_profile("enterprise-gateway", self.profile(folder, "!never execute this"))

    def test_profile_used_only_when_explicitly_selected(self):
        with patch.dict("os.environ", {}, clear=True):
            with patch("zhiyunbox.model_profile.load_profile") as reader:
                Settings.load()
                reader.assert_not_called()

    def test_request_options_and_auth_are_sent_without_persisting_secret(self):
        settings = Settings(model_base_url="http://localhost/v1", model_name="test",
                            model_api_key="test-secret", disable_thinking=True)
        self.assertNotIn("test-secret", repr(settings))
        class Response:
            def raise_for_status(self): pass
            def json(self): return {"choices": [{"message": {"content": '{"ok":true}'}}]}
        with patch("zhiyunbox.llm.httpx.post", return_value=Response()) as post:
            result = OpenAICompatClient(settings).complete_json("system", "input")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(post.call_args.kwargs["json"]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer test-secret")

    def test_selected_profile_key_is_not_replaced_by_unrelated_vendor_environment(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "unrelated-openai",
                                       "DASHSCOPE_API_KEY": "unrelated-dashscope"}, clear=True):
            settings = Settings(model_api_key="selected-profile")
            self.assertEqual(settings.get_api_key(), "selected-profile")

    def test_explicit_application_key_still_overrides_profile(self):
        with patch.dict("os.environ", {"ZHIYUNBOX_API_KEY": "explicit-application"}, clear=True):
            self.assertEqual(Settings(model_api_key="selected-profile").get_api_key(), "explicit-application")

    def test_explicit_named_environment_key_still_overrides_profile(self):
        with patch.dict("os.environ", {"TEST_MODEL_KEY": "explicit-named"}, clear=True):
            self.assertEqual(Settings(api_key_env="TEST_MODEL_KEY", model_api_key="selected-profile").get_api_key(),
                             "explicit-named")

    def test_vendor_environment_compatibility_without_profile(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "legacy-compatible"}, clear=True):
            self.assertEqual(Settings().get_api_key(), "legacy-compatible")

    def test_missing_endpoint_does_not_report_present_key_as_missing(self):
        with patch.dict("os.environ", {}, clear=True):
            reason = Settings(model_name="test", model_api_key="selected-profile").missing_model_reason()
            self.assertIn("BASE_URL", reason)
            self.assertNotIn("密钥", reason)


if __name__ == "__main__":
    unittest.main()
