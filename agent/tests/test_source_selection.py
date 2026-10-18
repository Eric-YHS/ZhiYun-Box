"""Configured public sources stay distinct from the controlled demo corpus."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from zhiyunbox import cli
from zhiyunbox.app import AppContext
from zhiyunbox.sources import CorpusSource, build_source
from zhiyunbox.sources import SourceUnavailable

AGENT = Path(__file__).resolve().parents[1]


class SourceSelection(unittest.TestCase):
    def test_unknown_source_is_not_silently_replaced_by_demo_data(self):
        settings = SimpleNamespace(source_mode="cninfo-typo", corpus_dir=AGENT / "data/corpus")
        with self.assertRaisesRegex(ValueError, "不支持的资料来源"), \
                patch("zhiyunbox.sources.CorpusSource", side_effect=AssertionError("unexpected fallback")):
            build_source(settings)
        settings.source_mode = "corpus"
        self.assertIsInstance(build_source(settings), CorpusSource)

    def test_cninfo_builds_offline_and_extends_exact_registered_subjects(self):
        with tempfile.TemporaryDirectory(prefix="cninfo-selection-") as directory, \
                patch.dict(os.environ, {}, clear=True), \
                patch("httpx.get", side_effect=AssertionError("constructor network call")), \
                patch("httpx.post", side_effect=AssertionError("constructor network call")):
            root = Path(directory)
            registry = root / "subjects.json"
            registry.write_text(json.dumps({"subjects": [{"code": "600000", "company_id": "pd-bank",
                "company_name": "浦发银行", "projects": [{"project_id": "pd-research",
                                                        "project_name": "研发事项"}]}]},
                ensure_ascii=False), encoding="utf-8")
            ctx = AppContext.load(root=AGENT, db_path=root / "state.db", source_mode="cninfo",
                announcement_registry=registry, announcement_dir=root / "announcements",
                corpus_dir=AGENT / "data/corpus", memory_enabled=False, memory_working_dir=root / "memory",
                model_provider="heuristic", model_profile="", framework_mode="builtin", framework_model="offline")
            try:
                self.assertEqual(ctx.source.source_id, "cninfo-announcements")
                self.assertEqual(ctx.source.policy_id, "cninfo-public-v1")
                self.assertEqual(ctx.registry.companies["pd-bank"]["name"], "浦发银行")
                self.assertEqual(ctx.registry.projects["pd-research"]["company_id"], "pd-bank")
                self.assertEqual(ctx.source.registry[0].code, "600000")
            finally:
                ctx.close()

    def test_cninfo_trial_retains_explicit_source_and_public_sample(self):
        args = cli.build_parser().parse_args(["trial", "--source", "cninfo", "--dir", "output/cninfo-test"])
        self.assertEqual(args.source, "cninfo")
        self.assertEqual(cli.TRIAL_TEXTS[args.source], cli.TRIAL_TEXTS["announcements"])

    def test_registry_conflicts_fail_before_creating_any_watch(self):
        from zhiyunbox.app import _extend_registry_with_announcements
        from zhiyunbox.registry import load_registry
        def subject(cid, code, pid, name="项目甲"):
            return {"code": code, "company_id": cid, "company_name": cid,
                    "projects": [{"project_id": pid, "project_name": name}]}
        cases = {
            "project_cross_company": [subject("alpha", "300073", "shared"),
                                      subject("beta", "002129", "shared")],
            "project_renamed": [subject("alpha", "300073", "shared"),
                                subject("alpha", "300073", "shared", "项目乙")],
            "code_two_companies": [subject("alpha", "300073", "a"), subject("beta", "300073", "b")],
            "corpus_project": [subject("alpha", "300073", "huaxi-p1")],
            "corpus_company": [subject("huaxi", "300073", "alpha-p1")],
            "empty_project": [subject("alpha", "300073", "")],
        }
        with tempfile.TemporaryDirectory(prefix="cninfo-conflict-") as directory:
            path = Path(directory) / "subjects.json"
            for name, subjects in cases.items():
                with self.subTest(name=name):
                    path.write_text(json.dumps({"subjects": subjects}), encoding="utf-8")
                    registry = load_registry(AGENT / "data/corpus/index.json")
                    with self.assertRaises(SourceUnavailable):
                        _extend_registry_with_announcements(registry,
                            SimpleNamespace(source_mode="cninfo", announcement_registry=path))

    def test_repeated_identical_company_and_distinct_projects_remain_supported(self):
        from zhiyunbox.app import _extend_registry_with_announcements
        from zhiyunbox.registry import load_registry
        with tempfile.TemporaryDirectory(prefix="cninfo-repeated-") as directory:
            path = Path(directory) / "subjects.json"
            subjects = [{"code": "300073", "company_id": "alpha", "company_name": "甲公司",
                         "projects": [{"project_id": pid, "project_name": name}]} for pid, name in
                        [("alpha-p1", "甲厂一期"), ("alpha-p2", "甲厂二期"), ("alpha-p1", "甲厂一期")]]
            path.write_text(json.dumps({"subjects": subjects}), encoding="utf-8")
            registry = load_registry(AGENT / "data/corpus/index.json")
            _extend_registry_with_announcements(registry,
                SimpleNamespace(source_mode="cninfo", announcement_registry=path))
            self.assertEqual(set(registry.project_ids_for_company("alpha")), {"alpha-p1", "alpha-p2"})

    def test_known_company_short_name_can_accept_its_full_organization_name(self):
        from zhiyunbox.app import _extend_registry_with_announcements
        from zhiyunbox.registry import SubjectRegistry, derive_aliases
        with tempfile.TemporaryDirectory(prefix="cninfo-fullname-") as directory:
            path = Path(directory) / "subjects.json"
            path.write_text(json.dumps({"subjects": [{"code": "300073", "company_id": "alpha",
                "company_name": "甲材料股份有限公司", "projects": []},
                {"code": "200073", "company_id": "alpha", "company_name": "甲材料", "projects": []}]}),
                encoding="utf-8")
            registry = SubjectRegistry()
            registry.companies["alpha"] = {"id": "alpha", "name": "甲材料", "aliases": derive_aliases("甲材料")}
            _extend_registry_with_announcements(registry,
                SimpleNamespace(source_mode="cninfo", announcement_registry=path))
            self.assertEqual(registry.companies["alpha"]["name"], "甲材料")

    def test_malformed_registration_cannot_be_silently_partially_loaded(self):
        from zhiyunbox.announcement_source import load_registry
        valid = {"code": "300073", "company_id": "alpha"}
        invalid = [None, {}, {"code": "300073"}, {"code": 300073, "company_id": "alpha"},
                   {**valid, "company_id": " "}, {**valid, "company_name": None},
                   {**valid, "projects": {}}, {**valid, "projects": [None]},
                   {**valid, "projects": [{"project_id": None, "project_name": "一期"}]},
                   {**valid, "projects": [{"project_id": "p1", "project_name": " "}]}]
        with tempfile.TemporaryDirectory(prefix="cninfo-malformed-") as directory:
            path = Path(directory) / "subjects.json"
            for item in invalid:
                with self.subTest(item=item):
                    path.write_text(json.dumps({"subjects": [valid, item]}), encoding="utf-8")
                    with self.assertRaises(SourceUnavailable):
                        load_registry(path)
            for payload in [[], {}, {"subjects": {}}, {"subjects": None}]:
                with self.subTest(payload=payload):
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(SourceUnavailable):
                        load_registry(path)
            path.write_text(json.dumps({"subjects": [valid]}), encoding="utf-8")
            self.assertEqual(load_registry(path)[0].projects, [])


if __name__ == "__main__":
    unittest.main()
