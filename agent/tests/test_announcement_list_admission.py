"""SZSE standalone list must reject errors and late empty replies without losing true empties."""
import time
from types import SimpleNamespace
import unittest

from zhiyunbox.announcements import list_announcements


class AnnouncementListAdmissionTests(unittest.TestCase):
    def listing(self,post,timeout=1):
        return list_announcements("300069","2025-01-17","2025-01-17",post=post,timeout=timeout)

    def test_nonempty_error_envelopes_are_not_successful_empty_lists(self):
        for body in ({"data":[],"error":"backend failure"},{"data":[],"errors":["backend failure"]}):
            calls=[]
            def post(*args,**kwargs):
                calls.append(1)
                return SimpleNamespace(raise_for_status=lambda:None,json=lambda:body)
            with self.subTest(body=body),self.assertRaises(ValueError):
                self.listing(post)
            self.assertEqual(len(calls),1)

    def test_late_empty_http_reply_is_not_accepted_or_retried(self):
        calls=[]
        def post(*args,**kwargs):
            calls.append(1)
            time.sleep(0.03)
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{"data":[]})
        with self.assertRaises(TimeoutError):
            self.listing(post,timeout=0.01)
        self.assertEqual(len(calls),1)

    def test_json_parsing_consumes_same_deadline(self):
        def parse():
            time.sleep(0.03)
            return {"data":[]}
        with self.assertRaises(TimeoutError):
            self.listing(lambda *a,**kw:SimpleNamespace(raise_for_status=lambda:None,json=parse),timeout=0.01)

    def test_valid_empty_and_empty_error_fields_still_succeed(self):
        for body in ({"data":[]},{"data":[],"error":"","errors":[]}):
            with self.subTest(body=body):
                self.assertEqual(self.listing(lambda *a,**kw:SimpleNamespace(raise_for_status=lambda:None,json=lambda:body)),[])

    def test_exhausted_budget_does_not_start_request(self):
        with self.assertRaises(TimeoutError):
            self.listing(lambda *a,**kw:self.fail("expired budget started HTTP"),timeout=0)


if __name__ == "__main__":
    unittest.main()
