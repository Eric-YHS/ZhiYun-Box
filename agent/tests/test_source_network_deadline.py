"""Total PDF budget and per-call Retry-After, isolated from network and model services."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from zhiyunbox import announcements as A
from zhiyunbox.announcement_source import AnnouncementSource, SubjectMapping
from zhiyunbox.cninfo import CninfoClient


class SourceNetworkDeadline(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.ann = A.Announcement('budget-doc', '300073', 'issuer', 'controlled',
                                  '2026-10-18', 'test.pdf', 'https://disc.static.szse.cn/test.pdf')
        self.addCleanup(patch.stopall)
        patch.object(A, '_PAGE_PARSE_CACHE', A._PageParseCache()).start()

    def response(self, status=200, *, content=b'pdf', retry_after=None):
        return httpx.Response(status, content=content,
            headers={'Retry-After': retry_after} if retry_after is not None else {},
            request=httpx.Request('GET', self.ann.pdf_url))

    @contextmanager
    def stream(self, response):
        try:
            yield response
        finally:
            response.close()

    def test_visible_chunks_stop_at_deadline_and_close_response(self):
        now = [0.0]
        chunks = []
        def iterate():
            for i in range(10):
                now[0] += .03
                chunks.append(i)
                yield b'abc'
        response = SimpleNamespace(headers={}, raise_for_status=lambda: None,
            iter_bytes=iterate, close=lambda: setattr(response, 'closed', True), closed=False)
        with patch.object(A.time, 'monotonic', side_effect=lambda: now[0]), \
             patch('httpx.stream', side_effect=lambda *a, **kw: self.stream(response)):
            with self.assertRaises(TimeoutError):
                A._download_pdf(self.ann.pdf_url, .08, {})
        self.assertEqual(chunks, [0, 1, 2], 'one read may finish after deadline, but no fourth read')
        self.assertTrue(response.closed)

    def test_declared_or_actual_size_limit_closes_response(self):
        for headers, chunks in (({'Content-Length': '11'}, [b'x']), ({}, [b'123456', b'123456'])):
            response = SimpleNamespace(headers=headers, raise_for_status=lambda: None,
                iter_bytes=lambda: iter(chunks), close=lambda: setattr(response, 'closed', True), closed=False)
            with self.subTest(headers=headers), patch.object(A, 'MAX_PDF_BYTES', 10), \
                 patch('httpx.stream', side_effect=lambda *a, **kw: self.stream(response)):
                with self.assertRaises(ValueError):
                    A._download_pdf(self.ann.pdf_url, time.monotonic()+1, {})
                self.assertTrue(response.closed)

    def test_injected_late_body_not_parsed_or_cached(self):
        response = self.response(content=b'late')
        def download(*a, **kw):
            time.sleep(.03)
            return response
        with patch.object(A, '_extract_pdf_pages') as parser:
            result = A.AnnouncementFetcher(self.directory, download=download).fetch(self.ann, timeout=.01)
        self.assertEqual(result.status, 'download_failed')
        self.assertEqual(result.page_states, [])
        self.assertFalse(result.pdf_path)
        parser.assert_not_called()
        self.assertTrue(response.is_closed)
        self.assertEqual(len(A._PAGE_PARSE_CACHE._entries), 0)

    def test_injected_oversize_body_is_deterministic(self):
        calls = []
        def download(*a, **kw):
            calls.append(1)
            return self.response(content=b'12345678901')
        with patch.object(A, 'MAX_PDF_BYTES', 10), patch.object(A, '_extract_pdf_pages') as parser:
            result = A.AnnouncementFetcher(self.directory, download=download).fetch(self.ann)
        self.assertEqual(result.status, 'download_failed')
        self.assertEqual(calls, [1])
        parser.assert_not_called()

    def test_late_parser_preserves_raw_only_and_later_attempt_can_succeed(self):
        fetcher = A.AnnouncementFetcher(self.directory, download=lambda *a, **kw: self.response())
        pages = [A.PageState(1, chars=80, text='readable controlled text ' * 4)]
        def delayed(data):
            time.sleep(.03)
            return pages, ''
        with patch.object(A, '_extract_pdf_pages', side_effect=delayed):
            failed = fetcher.fetch(self.ann, timeout=.01)
        self.assertEqual(failed.status, 'parse_failed')
        self.assertTrue(Path(failed.pdf_path).is_file())
        self.assertFalse(failed.text_path)
        self.assertEqual(failed.page_states, [])
        self.assertEqual(len(A._PAGE_PARSE_CACHE._entries), 0)
        with patch.object(A, '_extract_pdf_pages', return_value=(pages, '')):
            good = fetcher.fetch(self.ann)
        self.assertEqual(good.status, 'ok')
        self.assertEqual(good.sha256, failed.sha256)
        self.assertEqual(len(A._PAGE_PARSE_CACHE._entries), 1)

    def test_source_rejects_late_fetcher_without_index_or_document(self):
        class Fetcher:
            indexed = 0
            def fetch(inner, ann, timeout=None):
                time.sleep(.03)
                return A.FetchResult(ann, status='ok', page_states=[{
                    'page': 1, 'status': 'ok', 'chars': 80, 'text': 'readable text '*8}])
            def append_index(inner, result):
                inner.indexed += 1
        fetcher = Fetcher()
        source = AnnouncementSource([SubjectMapping('300073', 'issuer', 'issuer')], self.directory,
            list_fn=lambda *a, **kw: [self.ann], fetcher=fetcher)
        with patch.object(source, '_clock', return_value=datetime(2026,10,18).date()):
            result = source.search('issuer', timeout=.01)
        self.assertEqual(result, [])
        self.assertIn('预算', result.coverage_gap)
        self.assertEqual(fetcher.indexed, 0)

    def test_retry_after_seconds_insufficient_budget_does_not_sleep_or_retry(self):
        response = self.response(429, retry_after='2')
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            with patch.object(A.time, 'monotonic', return_value=10), patch.object(A.time, 'sleep') as sleep:
                self.assertFalse(A._wait_retry(exc, 1, 11))
                sleep.assert_not_called()

    def test_retry_after_http_date_respects_server_wait(self):
        now = datetime(2026,10,18,2,0,0,tzinfo=timezone.utc)
        response = self.response(503, retry_after='Sun, 18 Oct 2026 02:00:02 GMT')
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            with patch.object(A, 'datetime') as clock, patch.object(A.time, 'monotonic', return_value=10), \
                 patch.object(A.time, 'sleep') as sleep:
                clock.now.return_value = now
                self.assertTrue(A._wait_retry(exc, 1, 14))
                sleep.assert_called_once_with(2.0)

    def test_invalid_or_past_retry_header_keeps_bounded_backoff(self):
        for value in ('invalid', 'NaN', '-2', 'Sun, 18 Oct 2020 02:00:02 GMT'):
            response = self.response(503, retry_after=value)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                with self.subTest(value=value), patch.object(A.time, 'monotonic', return_value=10), \
                     patch.object(A.time, 'sleep') as sleep:
                    self.assertTrue(A._wait_retry(exc, 1, 14))
                    sleep.assert_called_once_with(.2)

    def test_deterministic_http_error_never_waits(self):
        response = self.response(401, retry_after='1')
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            with patch.object(A.time, 'sleep') as sleep:
                self.assertFalse(A._wait_retry(exc, 1, time.monotonic()+2))
                sleep.assert_not_called()

    def test_cninfo_rate_limit_stops_and_next_call_can_recover(self):
        calls = []
        def get(*a, **kw):
            calls.append(1)
            if len(calls)==1:
                return self.response(429, retry_after='2')
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
                'stockList':[{'code':'300073','orgId':'org-controlled','zwjc':'issuer'}]})
        post=lambda *a, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda:{
            'announcements':[], 'totalAnnouncement':0, 'totalRecordNum':0, 'hasMore':False})
        client=CninfoClient(get=get,post=post)
        with self.assertRaises(httpx.HTTPStatusError):
            client.list_announcements('300073','2026-10-01','2026-10-18',timeout=.1)
        self.assertEqual(calls,[1])
        self.assertIsNone(client._stocks)
        self.assertEqual(client.list_announcements('300073','2026-10-01','2026-10-18'),[])
        self.assertEqual(calls,[1,1])

    def test_index_failure_keeps_original_exception_and_current_failed_report(self):
        class Fetcher:
            def fetch(inner, ann, timeout=None):
                return A.FetchResult(ann, status='ok', page_states=[{
                    'page':1, 'status':'ok', 'chars':80, 'text':'readable controlled text '*4}])
            def append_index(inner, result):
                pass
        fetcher=Fetcher()
        source=AnnouncementSource([SubjectMapping('300073','issuer','issuer')],self.directory,
            list_fn=lambda *a,**kw:[self.ann],fetcher=fetcher)
        source._clock=lambda:datetime(2026,10,18).date()
        self.assertEqual(len(source.search('issuer')),1)
        previous=source.last_report
        failure=PermissionError('controlled current index write failure')
        with patch.object(fetcher,'append_index',side_effect=failure):
            with self.assertRaises(PermissionError) as caught:
                source.search('issuer')
        self.assertIs(caught.exception,failure)
        self.assertNotEqual(source.last_report,previous)
        self.assertFalse(source.last_report['window_complete'])
        self.assertEqual(source.last_report['failure_category'],'index_write_error')
        self.assertEqual(source.last_report['failed_doc_id'],self.ann.ann_id)
        self.assertIn('current index',source.coverage_gap())
        self.assertEqual(len(source.search('issuer')),1)
        self.assertEqual(source.coverage_gap(),'')

    def test_index_failure_is_not_committed_as_no_material_by_check_service(self):
        from test_business_rules import fresh_ctx
        from test_coverage_and_authorization import LocalSource
        from zhiyunbox.orchestrator import Orchestrator
        from zhiyunbox.checks import CheckService
        ctx=fresh_ctx(str(self.directory/'business'),framework_mode='builtin',model_profile='')
        self.addCleanup(ctx.close)
        ctx.source=LocalSource([])
        wid=Orchestrator(ctx).handle('帮我关注华曦新材料一期项目，正式投产时提醒我').data['watch_id']
        before=next(t for t in ctx.store.list_tasks(wid) if t.kind.value=='retrieval').last_success_at
        class Fetcher:
            def fetch(inner, ann, timeout=None):
                return A.FetchResult(ann,status='ok',page_states=[{
                    'page':1,'status':'ok','chars':80,'text':'一期项目已正式投产。'*8}])
            def append_index(inner, result):
                raise PermissionError('controlled index unavailable')
        ctx.source=AnnouncementSource([SubjectMapping('300073','huaxi','华曦新材料',[{
            'project_id':'huaxi-p1','project_name':'一期项目'}])],self.directory/'business-source',
            list_fn=lambda *a,**kw:[self.ann],fetcher=Fetcher())
        ctx.source._clock=lambda:datetime(2026,10,18).date()
        run=CheckService(ctx).run(wid,'scheduled_review')
        self.assertNotEqual(run.status,'committed')
        self.assertNotEqual(run.source_status,'no_material')
        self.assertEqual(ctx.store.list_facts(ctx.owner_id,watch_id=wid),[])
        self.assertEqual(ctx.store.list_evidence(ctx.owner_id,wid),[])
        self.assertEqual(ctx.store.list_notifications(ctx.owner_id,wid),[])
        task=next(t for t in ctx.store.list_tasks(wid) if t.kind.value=='retrieval')
        self.assertEqual(task.last_success_at,before)
        self.assertEqual(ctx.source.last_report['failure_category'],'index_write_error')


if __name__ == '__main__':
    unittest.main()
