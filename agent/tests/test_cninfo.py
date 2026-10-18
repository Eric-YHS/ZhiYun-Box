"""巨潮公开列表严格准入及既有来源机制复用；全部离线、临时目录。"""
from copy import deepcopy
from dataclasses import asdict
from datetime import date
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from zhiyunbox.announcement_source import SubjectMapping
from zhiyunbox.announcements import Announcement, AnnouncementFetcher, FetchResult, PageState
from zhiyunbox.cninfo import CninfoAnnouncementSource, CninfoClient, REFERER
from zhiyunbox.sources import SourceUnavailable


def row(identifier="1225587923", code="600000", org="gssh0600000", day="2026-09-30"):
    # Timestamp and path represent the same disclosure day, not the machine timezone.
    return dict(secCode=code, secName="浦发银行", orgId=org, announcementId=identifier,
        announcementTitle="董事会会议决议公告", announcementTime=1790697600000,
        adjunctUrl=f"finalpage/{day}/{identifier}.PDF", adjunctType="PDF", adjunctSize=80)


def page(items, total=None, more=False):
    return dict(announcements=items, totalAnnouncement=len(items) if total is None else total,
                totalRecordNum=len(items) if total is None else total, hasMore=more)


def response(data):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: deepcopy(data))


class SnapshotFetcher:
    def __init__(self):
        self.revision, self.bad, self.records = "v1", False, []

    def fetch(self, announcement, timeout=None):
        text = ("项目已正式投产。" * 20) if not self.bad else ("\x01" * 50 + "正文" * 50)
        return FetchResult(announcement, status="ok", sha256=self.revision,
            page_states=[asdict(PageState(1, text=text))])

    def append_index(self, result):
        self.records.append(result.record())


class CninfoTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zyb-cninfo-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.calls = []
        self.catalog = {"stockList":[{"code":"600000", "orgId":"gssh0600000", "zwjc":"浦发银行"},
                                    {"code":"300069", "orgId":"opaque-org-69", "zwjc":"金利华电"}]}

    def client(self, pages=None, catalog=None):
        def get(url, **kwargs):
            self.calls.append(("GET", kwargs))
            return response(self.catalog if catalog is None else catalog)
        def post(url, **kwargs):
            self.calls.append(("POST", kwargs))
            number = kwargs["data"]["pageNum"]
            return response((pages or {1:page([])})[number])
        return CninfoClient(get=get, post=post)

    def listing(self, client, **kwargs):
        return client.list_announcements("600000", "2026-07-01", "2026-10-18", **kwargs)

    def source(self, client, fetcher=None, **kwargs):
        return CninfoAnnouncementSource([SubjectMapping("600000", "company", "浦发银行", [
            {"project_id":"p1", "project_name":"隔离项目"}])], self.directory,
            client=client, fetcher=fetcher or SnapshotFetcher(), clock=lambda:date(2026,10,18), **kwargs)

    def test_exact_org_lookup_and_both_markets_use_one_provider(self):
        client = self.client({1:page([row()])})
        first = self.listing(client)
        self.assertEqual((first.total, first.has_more), (1,False))
        self.assertEqual(first[0].ann_id, "cninfo-600000-1225587923")
        self.assertEqual((first[0].source,first[0].publish_time), ("cninfo","2026-09-30"))
        self.assertEqual(self.calls[-1][1]["data"]["stock"], "600000,gssh0600000")
        other = self.client({1:page([row(code="300069", org="opaque-org-69")])})
        other.list_announcements("300069","2026-07-01","2026-10-18")
        self.assertEqual(self.calls[-1][1]["data"]["stock"], "300069,opaque-org-69")
        self.assertEqual(self.calls[-1][1]["data"]["column"], "szse")

    def test_two_pages_and_catalog_cache_retain_server_metadata(self):
        client = self.client({1:page([row()],2,True), 2:page([row("1225587907")],2,False)})
        first, second = self.listing(client,limit=1), self.listing(client,limit=1,page_num=2)
        self.assertTrue(first.has_more)
        self.assertFalse(second.has_more)
        self.assertNotEqual(first[0].ann_id,second[0].ann_id)
        self.assertEqual([method for method,_ in self.calls], ["GET","POST","POST"])

    def test_unknown_or_ambiguous_org_never_guesses_or_lists(self):
        for catalog in ({"stockList":[{"code":"600001","orgId":"other","zwjc":"另一公司"}]},
                        {"stockList":[self.catalog["stockList"][0]] * 2}):
            with self.subTest(catalog=catalog):
                self.calls.clear()
                with self.assertRaises(SourceUnavailable):
                    self.listing(self.client(catalog=catalog))
                self.assertEqual([method for method,_ in self.calls], ["GET"])

    def test_bad_catalog_and_http200_bad_list_are_errors_not_empty(self):
        for catalog in ({}, {"stockList":[]}, {"stockList":[None]}):
            with self.subTest(catalog=catalog), self.assertRaises(ValueError):
                self.listing(self.client(catalog=catalog))
        for data in ({}, {"announcements":None}, page([],1,False), page([],0,True),
                     {**page([]),"error":"upstream failed"}, {**page([]),"errors":["upstream failed"]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.listing(self.client({1:data}))

    def test_strict_security_id_path_date_and_format(self):
        for update in ({"secCode":"600001"}, {"orgId":"wrong"}, {"announcementId":"../bad"},
                       {"adjunctUrl":"https://other.invalid/file.pdf"},
                       {"adjunctUrl":"finalpage/2026-09-29/1225587923.PDF"},
                       {"adjunctUrl":"finalpage/2026-09-30/999.PDF"},
                       {"announcementTime":True}, {"adjunctType":"HTML"}, {"announcementTitle":""}):
            item = row()
            item.update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.listing(self.client({1:page([item])}))
        with self.assertRaises(ValueError):
            self.client({1:page([row()])}).list_announcements("600000","2026-10-01","2026-10-18")

    def test_invalid_request_does_not_start_network(self):
        client = self.client()
        for code in ("60000", "６０００００", "600000;other"):
            with self.subTest(code=code), self.assertRaises(ValueError):
                client.list_announcements(code,"2026-07-01","2026-10-18")
        for kwargs in ({"page_num":0}, {"page_num":True}, {"limit":51}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.listing(client,**kwargs)
        self.assertEqual(self.calls,[])

    def test_short_page_and_duplicate_ids_do_not_claim_complete(self):
        for data in (page([row()],3,True), page([row(),row()],2,False)):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.listing(self.client({1:data}),limit=2)

    def test_deadline_includes_lookup_and_list(self):
        limits = []
        def get(*args, **kwargs):
            limits.append(kwargs["timeout"])
            time.sleep(0.005)
            return response(self.catalog)
        def post(*args, **kwargs):
            limits.append(kwargs["timeout"])
            return response(page([]))
        self.listing(CninfoClient(get=get,post=post), timeout=0.5)
        self.assertGreater(limits[0],limits[1])
        with self.assertRaises(TimeoutError):
            self.listing(CninfoClient(get=get,post=lambda *a,**kw:self.fail("expired budget must not list")), timeout=0.001)

    def test_transient_lookup_retries_within_budget_but_schema_does_not(self):
        attempts = []
        def get(*args,**kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise httpx.ConnectError("controlled reset")
            return response(self.catalog)
        with patch("zhiyunbox.cninfo.time.sleep"):
            self.listing(CninfoClient(get=get,post=lambda *a,**kw:response(page([]))))
        self.assertEqual(len(attempts),2)

    def test_late_empty_response_is_rejected_without_retry(self):
        attempts = []
        def post(*args,**kwargs):
            attempts.append(1)
            time.sleep(0.03)
            return response(page([]))
        client = CninfoClient(get=lambda *a,**kw:response(self.catalog),post=post)
        with self.assertRaises(TimeoutError):
            self.listing(client,timeout=0.01)
        self.assertEqual(len(attempts),1)

    def test_json_parse_time_is_in_deadline_and_late_catalog_is_not_cached(self):
        def parse():
            time.sleep(0.03)
            return self.catalog
        client = CninfoClient(get=lambda *a,**kw:SimpleNamespace(raise_for_status=lambda:None,json=parse),
                              post=lambda *a,**kw:self.fail("late stock lookup must not list"))
        with self.assertRaises(TimeoutError):
            self.listing(client,timeout=0.01)
        self.assertIsNone(client._stocks)

    def test_error_catalog_is_not_cached_or_used_and_can_recover_later(self):
        for field in ("error","errors"):
            with self.subTest(field=field):
                attempts,listed = [],[]
                def get(*args,**kwargs):
                    attempts.append(1)
                    data = deepcopy(self.catalog)
                    if len(attempts) == 1:
                        data[field] = "backend failure" if field == "error" else ["backend failure"]
                    return response(data)
                def post(*args,**kwargs):
                    listed.append(1)
                    return response(page([]))
                client = CninfoClient(get=get,post=post)
                with self.assertRaises(ValueError):
                    self.listing(client)
                self.assertIsNone(client._stocks)
                self.assertEqual((len(attempts),len(listed)),(1,0))
                self.assertEqual(self.listing(client),[])
                self.assertEqual((len(attempts),len(listed)),(2,1))

    def test_subclass_reuses_versions_quality_and_origin_without_szse_identity(self):
        client = self.client({1:page([row()])})
        fetcher = SnapshotFetcher()
        source = self.source(client,fetcher)
        initial = source.search("company","p1",limit=1)
        self.assertEqual((initial[0].source_id,initial[0].policy_id), ("cninfo-announcements","cninfo-public-v1"))
        known = {initial[0].doc_id:initial[0].document_hash}
        unchanged = source.search("company","p1",limit=1,known_hashes=known)
        self.assertEqual(unchanged,[])
        self.assertEqual(unchanged.report["unchanged"],1)
        fetcher.revision = "v2"
        revised = source.search("company","p1",limit=1,known_hashes=known)
        self.assertNotEqual(revised[0].document_hash,initial[0].document_hash)
        self.assertEqual(fetcher.records[-1]["source"],"cninfo")
        fetcher.bad = True
        bad = source.search("company","p1",limit=1)
        self.assertEqual(bad,[])
        self.assertIn("编码质量",bad.coverage_gap)

    def test_source_bad_structure_leaves_gap_instead_of_no_material(self):
        source = self.source(self.client({1:{}}))
        with self.assertRaises(SourceUnavailable):
            source.search("company","p1")
        self.assertFalse(source.last_report["window_complete"])
        self.assertTrue(source.coverage_gap())

    def test_fetcher_keeps_true_origin_and_legacy_default(self):
        item = self.listing(self.client({1:page([row()])}))[0]
        requests = []
        def download(*args,**kwargs):
            requests.append(kwargs)
            return SimpleNamespace(raise_for_status=lambda:None, content=b"<html>not PDF</html>")
        fetched = AnnouncementFetcher(self.directory, download=download).fetch(item)
        self.assertEqual(fetched.status,"parse_failed")
        self.assertEqual(fetched.record()["source"],"cninfo")
        self.assertEqual(requests[0]["headers"]["Referer"],REFERER)
        legacy = Announcement("old","300069","旧样本","旧标题","2026-09-30","/old.pdf","https://example.invalid/old.pdf")
        self.assertEqual(FetchResult(legacy).record()["source"],"szse")


if __name__ == "__main__":
    unittest.main()
