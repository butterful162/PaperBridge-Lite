import io
import json
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from diagnostics import failure_lines, provider_fields, usage
from siwc import ConnectTimeout, OfficialHTTP, RESOURCE, SIWCError
from siwc_backend import read_translations


def event(kind, **content):
    return b"data: " + json.dumps({"type":kind,**content}).encode() + b"\n\n"


class DiagnosticTests(unittest.TestCase):
    def test_failure_and_incomplete_account_only_real_usage(self):
        for kind,state in (("response.failed","failed"),("response.incomplete","incomplete")):
            body = {"id":"resp_fixture","status":state,"error":{"code":"new_service_condition",
                    "message":"secret request fixture"},"incomplete_details":{"reason":"max_output_tokens"},
                    "usage":{"input_tokens":7,"output_tokens":5,"total_tokens":12}}
            with self.assertRaises(SIWCError) as error:
                read_translations(io.BytesIO(event(kind,response=body)),1)
            fields = error.exception.diagnostic
            self.assertEqual(fields["terminal_event"],kind)
            self.assertEqual(fields["response_id"],"resp_fixture")
            self.assertEqual(fields["provider_error_code"],"new_service_condition")
            self.assertEqual(fields["usage"]["total_tokens"],12)
            self.assertNotIn("secret",json.dumps(fields))

    def test_leaks_are_rejected_even_under_known_fields(self):
        token = "valid_lowercase_bearer"
        headers = Message()
        headers["x-request-id"] = "req_"+token
        headers["Retry-After"] = "0 "+token
        for code in (token,"sk-super-secret","person@example.org","eyJhbGciOi.fake.jwt",
                     "x"*150,{"code":token}):
            data = provider_fields({"error":{"code":code,"param":"input."+token,"message":token,
                                            "diagnostic":{"code":token}}},headers=headers,secrets=(token,))
            self.assertNotIn(token,json.dumps(data))
            self.assertNotIn("provider_error_code",data)
        self.assertIsNone(usage({"input_tokens":True,"output_tokens":0}))
        self.assertIsNone(usage({"input_tokens":3,"output_tokens":4,"total_tokens":1}))

    def test_http_errors_accept_standard_and_nonstandard_shape(self):
        headers = Message()
        headers["x-request-id"] = "req_fixture123"
        headers["Retry-After"] = "17"
        for status,raw,category in ((429,b'{"error":{"code":"insufficient_quota"}}',"quota"),
                                    (503,b"unstructured HTML","http_admission")):
            http = OfficialHTTP()
            denial = HTTPError(RESOURCE+"/responses",status,"Ignore message",headers,io.BytesIO(raw))
            with patch.object(http.opener,"open",side_effect=denial):
                with self.assertRaises(SIWCError) as failed:
                    with http.open(RESOURCE+"/responses",body={}):
                        self.fail("HTTP denial accepted")
            self.assertEqual(failed.exception.diagnostic["error_category"],category)
            self.assertEqual(failed.exception.diagnostic["request_id"],"req_fixture123")
            self.assertEqual(failed.exception.diagnostic["retry_after"],17)

    def test_transport_does_not_guess_network_phase(self):
        for error,category in ((URLError(ConnectTimeout()),"connection_timeout"),
                               (TimeoutError(),"opening_timeout"),(OSError("raw secret"),"network")):
            http = OfficialHTTP()
            with patch.object(http.opener,"open",side_effect=error):
                with self.assertRaises(SIWCError) as failed:
                    with http.open(RESOURCE+"/responses",body={}):
                        self.fail("Network failure accepted")
            self.assertEqual(failed.exception.diagnostic["error_category"],category)
            self.assertNotIn("secret",str(failed.exception))

    def test_stream_timeout_truncation_deadline_and_identity(self):
        class Slow(io.BytesIO):
            def read1(self,n):
                raise TimeoutError("raw diagnostic")
        opening = event("response.created",response={"id":"resp_open"})
        for data,category in ((Slow(),"read_timeout"),
                              (io.BytesIO(opening),"stream_truncated"),
                              (io.BytesIO(opening+event("response.failed",response={"id":"resp_other"})),"protocol")):
            with self.assertRaises(SIWCError) as failed:
                read_translations(data,1)
            self.assertEqual(failed.exception.diagnostic["error_category"],category)
        with self.assertRaises(SIWCError) as failed:
            read_translations(io.BytesIO(),1,deadline=0)
        self.assertEqual(failed.exception.diagnostic["error_category"],"request_deadline")

    def test_no_receipt_does_not_claim_zero_usage(self):
        with TemporaryDirectory() as work:
            scope = Path(work)
            self.assertIn("requests with unknown usage: unknown","\n".join(failure_lines(scope)))
            (scope/"error-summary.json").write_text('{"schema":1,"error_category":[],"stage":{}}')
            self.assertIn("BLOCKED: unknown",failure_lines(scope)[0])
