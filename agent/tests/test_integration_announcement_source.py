"""集成边界：公开公告来源接入常规查证链路后的行为。

覆盖范围有限且如实声明：只用已验证的深交所入口，公司/项目必须来自显式注册
映射（不按名称相似自动归属），列表分页/截断边界如实表达，下载与覆盖不完整
沿用业务层 incomplete 规则。

断言的是真实状态：注册解析、游标、去重、分页截断、下载范围、覆盖缺口、
披露日期与溯源字段；不联网（列表与下载都注入替身），不写业务库以外的文件。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from zhiyunbox.announcement_source import (  # noqa: E402
    MAX_PAGE_SIZE, AnnouncementSource, SubjectMapping, load_registry,
)
from zhiyunbox.announcements import Announcement, FetchResult  # noqa: E402
from zhiyunbox.sources import SourceUnavailable  # noqa: E402


def _ann(code: str, day: str, title: str, key: str) -> Announcement:
    return Announcement(ann_id=f"{code}-{day}-{key}", code=code, name="样例",
                        title=title, publish_time=day, attach_path=f"/{code}/{key}.pdf",
                        pdf_url=f"https://disc.static.szse.cn/download/{code}/{key}.pdf")


class _StubFetcher:
    """下载替身：记录被调用的公告，按脚本决定成功/失败/缺页。"""

    def __init__(self, out_dir: Path, *, fail: set[str] | None = None,
                 partial: set[str] | None = None) -> None:
        self.out_dir = out_dir
        self.text_dir = out_dir / "text"
        self.text_dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[str] = []
        self.fail = fail or set()
        self.partial = partial or set()

    def fetch(self, ann: Announcement) -> FetchResult:
        self.calls.append(ann.ann_id)
        result = FetchResult(announcement=ann, fetched_at="2026-10-18T00:00:00")
        result.sha256 = f"sha-{ann.ann_id}"
        result.pages = 2
        if ann.ann_id in self.fail:
            result.status = "download_failed"
            result.error = "连接被重置"
            return result
        path = self.text_dir / f"{ann.ann_id}.txt"
        path.write_text(f"[[page 1]]\n{ann.title} 正文内容。\n", encoding="utf-8")
        result.text_path = str(path)
        result.chars = len(ann.title) + 6
        if ann.ann_id in self.partial:
            result.status = "partial"
            result.error = "1/2 页抽取失败（第 2 页），已保留可用页，缺页不算已查完"
        else:
            result.status = "ok"
        return result

    def append_index(self, result: FetchResult) -> None:
        return None


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="zyb-annsrc-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.registry = [SubjectMapping(
            code="300073", company_id="dangsheng", company_name="当升科技",
            projects=[{"project_id": "dangsheng-p1", "project_name": "磷酸铁锂一体化项目"}])]

    def _source(self, items, *, page_size=20, max_pages=5, limit=20, **kw):
        def list_fn(code, since, until, limit=MAX_PAGE_SIZE, page_num=1):
            per = int(limit)
            start = (page_num - 1) * per
            return list(items)[start:start + per]

        fetcher = _StubFetcher(self.tmp / "ann", **kw)
        src = AnnouncementSource(
            self.registry, self.tmp / "ann", page_size=page_size, max_pages=max_pages,
            list_fn=list_fn, fetcher=fetcher,
            clock=lambda: __import__("datetime").date(2026, 10, 18))
        src._limit = limit
        return src, fetcher


class TestRegistryIsExplicit(Base):
    def test_missing_registry_raises_instead_of_guessing(self):
        with self.assertRaises(SourceUnavailable):
            load_registry(self.tmp / "not-here.json")

    def test_empty_registry_raises(self):
        path = self.tmp / "empty.json"
        path.write_text(json.dumps({"subjects": []}), encoding="utf-8")
        with self.assertRaises(SourceUnavailable):
            load_registry(path)

    def test_registry_round_trip(self):
        path = self.tmp / "registry.json"
        path.write_text(json.dumps({"subjects": [{
            "code": "002129", "company_id": "tclzh", "company_name": "TCL中环",
            "projects": [{"project_id": "tclzh-bc",
                          "project_name": "BC电池及组件基地产能升级改造项目"}]}]},
            ensure_ascii=False), encoding="utf-8")
        loaded = load_registry(path)
        self.assertEqual(loaded[0].code, "002129")
        self.assertEqual(loaded[0].project_name("tclzh-bc"),
                         "BC电池及组件基地产能升级改造项目")

    def test_unregistered_subject_is_not_matched_by_name(self):
        src, fetcher = self._source([])
        self.assertFalse(src.resolve(company_id="未注册公司")["registered"])
        self.assertEqual(src.search(company_id="未注册公司"), [])
        self.assertEqual(fetcher.calls, [], "未注册主体不能去猜着查")
        self.assertIn("未查询", src.coverage_gap(),
                      "没去查就不能让业务层按'查过且没有新材料'收尾")

    def test_similar_name_without_registration_is_not_attributed(self):
        """名称相似但没注册：不能因为"像"就归属到已注册的项目。"""
        src, _ = self._source([])
        self.assertEqual(src.resolve(company_id="当升科技股份有限公司")["codes"], [])
        self.assertEqual(src.resolve(project_id="磷酸铁锂项目二期")["codes"], [])


class TestCursorAndDedupe(Base):
    def test_cursor_filters_older_announcements(self):
        items = [_ann("300073", "2026-05-01", "早期公告", "a"),
                 _ann("300073", "2026-06-01", "中期公告", "b"),
                 _ann("300073", "2026-07-01", "最新公告", "c")]
        src, fetcher = self._source(items)
        docs = src.search(company_id="dangsheng", project_id="dangsheng-p1",
                          since="2026-06-01|300073-2026-06-01-b", limit=10)
        self.assertEqual([d.doc_id for d in docs], ["300073-2026-06-01-b", "300073-2026-07-01-c"],
                         "游标日仍需查询，随机ID不表示同日新增的先后顺序")
        self.assertEqual(fetcher.calls, ["300073-2026-06-01-b", "300073-2026-07-01-c"],
                         "未提供已读hash时保留游标当天，仍排除游标日前材料")

    def test_duplicate_announcements_are_deduped(self):
        item = _ann("300073", "2026-07-01", "同一份公告", "same")
        src, fetcher = self._source([item, item, item])
        docs = src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=10)
        self.assertEqual(len(docs), 1, "同一份披露只能出现一次")
        self.assertEqual(fetcher.calls, [item.ann_id], "同一份披露只能下载一次")

    def test_cursor_of_uses_disclosure_date_and_doc_id(self):
        src, _ = self._source([])
        class _D:
            published_at = "2026-07-01"
            doc_id = "x"
        self.assertEqual(src.cursor_of(_D()), "2026-07-01|x")
        self.assertEqual(src.after_cursor("2026-07-01|x"), ("2026-07-01", "x"))
        self.assertEqual(src.after_cursor(""), ("", ""))


class TestPaginationBoundary(Base):
    def test_full_pages_up_to_limit_are_marked_truncated(self):
        """翻到上限仍是满页：如实记为截断，不说成"区间内已查完"。"""
        items = [_ann("300073", f"2026-07-{(d % 28) + 1:02d}", f"公告{d}", f"k{d}")
                 for d in range(MAX_PAGE_SIZE * 3)]

        def list_fn(code, since, until, limit=MAX_PAGE_SIZE, page_num=1):
            per = int(limit)
            start = (page_num - 1) * per
            return items[start:start + per]

        src = AnnouncementSource(
            self.registry, self.tmp / "ann", page_size=MAX_PAGE_SIZE, max_pages=3, list_fn=list_fn,
            fetcher=_StubFetcher(self.tmp / "ann"),
            clock=lambda: __import__("datetime").date(2026, 10, 18))
        src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=200)
        self.assertTrue(src.last_report["truncated"], "翻满上限必须记为截断")
        self.assertEqual(src.last_report["pages_used"], 3)
        self.assertEqual(src.last_report["listed"], MAX_PAGE_SIZE * 3)
        self.assertIn("未取到", src.coverage_gap())

    def test_complete_listing_precedes_selecting_this_round_documents(self):
        """倒序接口必须先取到底再取最旧一批，否则推进游标会丢后页材料。

        旧期望允许“第一页够limit就停”，只看数量不能证明后续页已覆盖。
        """
        items = [_ann("300073", f"2026-07-{(d % 28) + 1:02d}", f"公告{d}", f"k{d}")
                 for d in range(60)]
        src, _ = self._source(items, page_size=MAX_PAGE_SIZE)
        src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=20)
        self.assertFalse(src.last_report["truncated"], "第二页不满，列表窗口完整")
        self.assertTrue(src.last_report["window_complete"],
                        "先取完整列表，随后只下载本轮要用的20份")
        self.assertEqual(src.last_report["pages_used"], 2)
        self.assertEqual(src.last_report["listed"], 60)
        self.assertEqual(src.coverage_gap(), "")

    def test_last_page_not_full_is_not_truncated(self):
        def list_fn(code, since, until, limit=MAX_PAGE_SIZE, page_num=1):
            return [] if page_num > 1 else [_ann("300073", "2026-07-01", "唯一公告", "only")]

        src = AnnouncementSource(
            self.registry, self.tmp / "ann", max_pages=5, list_fn=list_fn,
            fetcher=_StubFetcher(self.tmp / "ann"),
            clock=lambda: __import__("datetime").date(2026, 10, 18))
        src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=20)
        self.assertFalse(src.last_report["truncated"], "取到底就不算截断")
        self.assertEqual(src.coverage_gap(), "")

    def test_page_size_is_capped(self):
        src, _ = self._source([], page_size=999)
        self.assertLessEqual(src.page_size, MAX_PAGE_SIZE)


class TestDownloadScopeAndGaps(Base):
    def test_only_needed_documents_are_downloaded(self):
        items = [_ann("300073", f"2026-07-{d:02d}", f"公告{d}", f"k{d}") for d in range(1, 11)]
        src, fetcher = self._source(items)
        src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=3)
        self.assertEqual(len(fetcher.calls), 3,
                         f"只下载本轮要用的 3 份，实际下载 {len(fetcher.calls)}")
        self.assertEqual(src.last_report["listed"], 10)
        self.assertEqual(src.last_report["downloaded"], 3)

    def test_partial_download_is_a_gap_but_keeps_usable_page(self):
        items = [_ann("300073", "2026-07-01", "缺页公告", "p"),
                 _ann("300073", "2026-07-02", "完整公告", "ok")]
        src, _ = self._source(items, partial={"300073-2026-07-01-p"})
        docs = src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=10)
        self.assertEqual(len(docs), 2, "缺页但可用：保留可用页，不整份丢掉")
        self.assertEqual(src.last_report["by_status"].get("partial"), 1)
        self.assertIn("缺页", src.coverage_gap())

    def test_all_downloads_failing_is_a_gap_not_no_material(self):
        """全部下载失败：不是"没有新材料"，必须留下覆盖缺口交给业务层 incomplete。"""
        items = [_ann("300073", "2026-07-01", "失败公告", "f")]
        src, _ = self._source(items, fail={"300073-2026-07-01-f"})
        docs = src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=10)
        self.assertEqual(docs, [])
        self.assertEqual(src.last_report["by_status"].get("download_failed"), 1)
        self.assertTrue(src.last_report["gaps"], "下载失败要逐条记账")
        self.assertTrue(src.coverage_gap(),
                        "全部下载失败必须报覆盖缺口，不能让业务层按'查完但没材料'收尾")

    def test_empty_window_has_no_gap(self):
        """区间内确实没有公告：才是真正的没有新材料，不留缺口。"""
        src, _ = self._source([])
        docs = src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=10)
        self.assertEqual(docs, [])
        self.assertEqual(src.coverage_gap(), "")

    def test_list_failure_is_reported_as_unavailable(self):
        def list_fn(code, since, until, limit=MAX_PAGE_SIZE, page_num=1):
            raise RuntimeError("列表接口 500")

        src = AnnouncementSource(
            self.registry, self.tmp / "ann", list_fn=list_fn,
            fetcher=_StubFetcher(self.tmp / "ann"),
            clock=lambda: __import__("datetime").date(2026, 10, 18))
        with self.assertRaises(SourceUnavailable):
            src.search(company_id="dangsheng", project_id="dangsheng-p1")


class TestProvenanceFields(Base):
    def test_documents_keep_disclosure_date_and_source_fields(self):
        items = [_ann("300073", "2026-04-16", "历史公告", "h")]
        src, fetcher = self._source(items)
        docs = src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=10)
        doc = docs[0]
        self.assertEqual(doc.published_at, "2026-04-16", "历史披露保留披露日期，不冒充实时")
        self.assertEqual(doc.doc_type, "announcement")
        self.assertEqual(doc.source_id, "szse-announcements")
        self.assertTrue(doc.policy_id)
        self.assertEqual(doc.company_id, "dangsheng")
        self.assertEqual(doc.project_id, "dangsheng-p1")
        self.assertEqual(doc.project_name, "磷酸铁锂一体化项目")
        self.assertIn("disc.static.szse.cn", doc.url)
        self.assertIn("历史公告", doc.content, "正文必须真的读到，不是只有元数据")

    def test_describe_reports_registration_and_last_run(self):
        items = [_ann("300073", "2026-07-01", "公告", "a")]
        src, _ = self._source(items)
        src.search(company_id="dangsheng", project_id="dangsheng-p1", limit=1)
        info = src.describe()
        self.assertEqual(info["source_id"], "szse-announcements")
        self.assertEqual(info["registered"][0]["code"], "300073")
        self.assertEqual(info["last_report"]["returned"], 1)
        self.assertTrue(info["last_report"]["online"], "在线获取与本地重放要能区分")


if __name__ == "__main__":
    unittest.main(verbosity=2)
