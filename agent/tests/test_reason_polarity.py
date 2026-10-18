"""原因关系的否定与原因内容的负面含义分开，原文、转折与持久化接续可核对。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_business_rules import fresh_ctx
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import DraftService
from zhiyunbox.understand import parse_understanding


class ReasonPolarityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-reason-polarity-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, framework_mode="builtin")
        self.addCleanup(self.ctx.close)

    def save(self, phrase, candidate):
        text = "帮我盯住华曦新材料的一期项目，正式投产时提醒我。" + phrase
        u = parse_understanding({"intent":"create_watch", "company_ref":"华曦新材料", "project_ref":"一期项目",
                                 "condition":{"mode":"production", "source_span":"正式投产时提醒我"},
                                 "reason":candidate, "reason_source_span":candidate}, self.ctx.registry, text)
        saved = DraftService(self.ctx).save(self.ctx.owner_id, text, u)
        return self.ctx.store.get_draft(saved.draft_id)

    def test_denied_cause_cannot_override_affirmed_alternative(self):
        for phrase in ("我关注它不是因为看好新增产能，而是担心客户集中风险",
                       "不是因为看好新增产能才关注，只是担心客户集中风险",
                       "我并非因为看好新增产能，而是因为担心客户集中风险"):
            with self.subTest(phrase=phrase):
                draft = self.save(phrase, "担心客户集中风险")
                self.assertIn("担心客户集中风险", draft.reason)
                self.assertNotIn("看好", draft.reason)
                self.assertIn(draft.reason_source_span, draft.original_user_text)

    def test_denied_or_reported_cause_provides_no_new_reason(self):
        for phrase in ("不是因为看好新增产能", "只是引用：因为看好新增产能",
                       "他说因为看好新增产能", "‘因为看好新增产能’"):
            with self.subTest(phrase=phrase):
                draft = self.save(phrase, "因为看好新增产能")
                self.assertEqual((draft.reason, draft.reason_source_span), ("", ""))
                self.assertIn(phrase, draft.original_user_text)

    def test_affirmed_cause_preserves_negative_content_verbatim(self):
        for phrase, expected in [("因为不看好新增产能", "因为不看好新增产能"),
                                 ("因为没有收入证据而担心回款", "因为没有收入证据而担心回款"),
                                 ("理由是因为不看好新增产能", "因为不看好新增产能")]:
            with self.subTest(phrase=phrase):
                draft = self.save(phrase, expected)
                self.assertEqual(draft.reason, expected)
                self.assertEqual(draft.condition.mode.value, "production")

    def test_bound_short_answer_retains_alternative_not_repeated_denied_cause(self):
        orch = Orchestrator(self.ctx)
        orch.executor.initial_check = lambda *a, **kw: {"status":"not_run"}
        text = "帮我盯住华曦新材料的一期项目。我关注它不是因为看好新增产能，而是担心客户集中风险"
        did = orch.handle(text).data["draft_id"]
        self.assertEqual(self.ctx.store.get_draft(did).reason, "担心客户集中风险")
        class Model:
            def complete_json(self, *a, **kw):
                return {"intent":"create_watch", "reason":"因为看好新增产能", "reason_source_span":"因为看好新增产能",
                        "condition":{"mode":"production", "source_span":"正式投产"}}
        self.ctx.model = Model()
        reply = orch.handle("正式投产", draft_id=did)
        watch = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual(watch.reason_current, "担心客户集中风险")
        self.assertNotIn("看好", watch.reason_current)


if __name__ == "__main__":
    unittest.main()
