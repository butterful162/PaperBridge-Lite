# SPDX-License-Identifier: AGPL-3.0-only
"""Synthetic OAuth provider, real local callback, and offline candidate checks."""
from contextlib import contextmanager, redirect_stdout
from email.message import Message
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from run import DEFAULT, PROJECT, live_candidates
from adapter import AdapterError, LocalServer
from service import CodexCandidates, LitePolicy, Service
from siwc import (AUTH, DISCOVERY, DYNAMIC, RESOURCE, SCOPES, TOKEN, OfficialHTTP,
                  SIWCError, Sessions, Vault, b64, loopback)
from siwc_backend import Approval, SubscriptionBackend, request_approval


CLIENT = "oaiapp_synthetic"
ACCESS = "fixture-a"
REFRESH = "fixture-r"
PAPER = "a" * 64
NOW = 1_000_000


class Provider:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.identity = {"sub": "fixture-subject", "iss": AUTH, "exp": NOW + 3600,
                         "email": "reader@example.invalid"}
        self.client, self.scopes = CLIENT, SCOPES
        self.calls, self.forms = [], []
        self.nonce, self.challenge = "", ""
        self.change_signature = False
        self.failures = {}
        self.response = completed(["研究结果为 2。"])
        self.content_type = "text/event-stream"
        self.response_url = RESOURCE + "/responses"

    def browser(self, build, *, state=None, client=None, error=None):
        redirect = "http://127.0.0.1:1111/auth/callback"
        url = build(redirect)
        self.params = {name: value[0] for name, value in parse_qs(urlsplit(url).query).items()}
        assert self.params["redirect_uri"] == redirect
        self.nonce, self.challenge = self.params["nonce"], self.params["code_challenge"]
        reply = {"state": self.params["state"] if state is None else state}
        reply.update({"error": error} if error else {"client_id": client or self.client, "code": "fixture-code"})
        return urlencode(reply), redirect

    def json(self, url, *, form=None, token=None):
        self.calls.append(url)
        if url in self.failures:
            raise self.failures[url]
        if url == DISCOVERY:
            return {"issuer": AUTH, "jwks_uri": AUTH + "/keys", "revocation_endpoint": AUTH + "/revoke"}
        if url == AUTH + "/keys":
            public = self.key.public_key().public_numbers()
            return {"keys": [{"kid": "fixture", "kty": "RSA", "alg": "RS256",
                              "n": b64(public.n.to_bytes(256)), "e": b64(public.e.to_bytes(3))}]}
        if url == RESOURCE + "/models":
            assert token in {ACCESS, "fixture-a-new"}
            return {"models": [{"slug": "fixture-model", "display_name": "Fixture", "visibility": "list"},
                               {"slug": "hidden", "display_name": "Hidden", "visibility": "hidden"}]}
        if url != TOKEN:
            raise AssertionError("Unexpected endpoint")
        self.forms.append(form)
        assert form["resource"] == RESOURCE and "client_secret" not in form
        token_reply = {"token_type": "Bearer", "expires_in": 3600,
                       "access_token": ACCESS, "refresh_token": REFRESH, "scope": self.scopes}
        if form["grant_type"] == "refresh_token":
            assert "scope" not in form and form["refresh_token"] == REFRESH
            return {**token_reply, "access_token": "fixture-a-new", "refresh_token": "fixture-r-new"}
        assert b64(hashlib.sha256(form["code_verifier"].encode()).digest()) == self.challenge
        assert form["client_id"] == self.client and self.client != DYNAMIC
        header = b64(b'{"alg":"RS256","kid":"fixture"}')
        identity = b64(json.dumps({"nonce": self.nonce, "aud": self.client, **self.identity}).encode())
        digits = f"{header}.{identity}"
        signature = self.key.sign(digits.encode(), padding.PKCS1v15(), hashes.SHA256())
        if self.change_signature:
            signature = bytes([signature[0] ^ 1]) + signature[1:]
        return {**token_reply, "id_token": f"{digits}.{b64(signature)}"}

    @contextmanager
    def open(self, url, *, form=None, body=None, token=None, timeout=None):
        self.calls.append(url)
        if url in self.failures:
            raise self.failures[url]
        if url == AUTH + "/revoke":
            self.forms.append(form)
            yield None
        elif url == RESOURCE + "/responses":
            assert token in {ACCESS, "fixture-a-new"}
            assert body["store"] is False and body["stream"] is True
            assert set(body) == {"model", "store", "stream", "instructions", "input"}
            stream = io.BytesIO(self.response)
            stream.headers = Message()
            if self.content_type is not None:
                stream.headers["cOnTeNt-TyPe"] = self.content_type
            stream.geturl = lambda: self.response_url
            yield stream
        else:
            raise AssertionError("Unexpected endpoint")


def sse(event):
    return b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\r\n\r\n"


def completed(values, *, raw=None, response_id="resp_fixture"):
    return sse({"type": "response.completed", "response": {"id": response_id, "status": "completed", "output": [
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": json.dumps({"translations": values}) if raw is None else raw},
        ]},
    ], "usage": {"input_tokens": 11, "output_tokens": 9}}})


class Terminal(io.StringIO):
    def isatty(self):
        return True


class SIWCTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.provider = Provider()
        self.now = NOW
        self.sessions = Sessions(Vault(self.root), self.provider, self.provider.browser, lambda: self.now)
        self.policy = LitePolicy(PROJECT/"translation-instructions.txt", PROJECT/"cv-glossary.json")

    def login(self):
        return self.sessions.login()

    def test_responses_sse_media_type_and_opening(self):
        active = self.login()
        opening = sse({"type": "response.created", "response": {"object": "response", "id": "resp_fixture"}})
        response = completed(["研究结果为 2。"])
        for media_type, stream in (('TeXT/eVEnT-sTrEam; ChArSet="UTF-8"', response),
                                   (None, b": ready\r\n\r\nevent: response.created\r\n" + opening + response)):
            with self.subTest(media_type=media_type):
                self.provider.content_type, self.provider.response = media_type, stream
                self.assertEqual(self.backend(active).translate("{}", 1),
                                 (["研究结果为 2。"], {"input_tokens": 11, "output_tokens": 9}))

    def test_responses_missing_media_type_still_fails_closed(self):
        active = self.login()
        opening = sse({"type": "response.created", "response": {"object": "response", "id": "resp_fixture"}})
        complete = completed(["研究结果为 2。"])
        bad_type = "invalid_responses_content_type"
        for type_header, stream, error in (
            ("text/plain", opening + complete, bad_type),
            ("application/json", opening + complete, bad_type),
            (None, b'{"translations":["not an SSE response"]}', bad_type),
            (None, b"<html>invalid</html>\r\n" + opening + complete, bad_type),
            (None, complete, bad_type),
            (None, opening, "responses_stream_interrupted"),
            (None, opening + completed([], raw='{"translations":["x"],"extra":true}'), "invalid_responses_output"),
            (None, opening + completed(["研究结果为 2。"], response_id="resp_other"),
             "responses_stream_identity_mismatch"),
            (None, b":" + b"x" * (64 * 1024), "responses_stream_limit"),
            (None, sse({"type": "error", "code": "subscription_sharing_usage_limit_exceeded"}),
             "subscription_sharing_usage_limit_exceeded"),
        ):
            with self.subTest(type_header=type_header, error=error):
                self.provider.content_type, self.provider.response = type_header, stream
                with self.assertRaises(AdapterError) as result:
                    self.backend(active).translate("{}", 1)
                self.assertEqual(result.exception.code, error)
        self.provider.content_type, self.provider.response = None, opening + complete
        self.provider.response_url = RESOURCE + "/unexpected"
        with self.assertRaises(AdapterError) as result:
            self.backend(active).translate("{}", 1)
        self.assertEqual(result.exception.code, bad_type)

    def backend(self, profile):
        return SubscriptionBackend(self.sessions, Approval(profile, "fixture-model", PAPER, "task"), self.policy)

    def test_registration_and_windows_store(self):
        active = self.login()
        self.assertEqual(self.provider.params["client_id"], DYNAMIC)
        self.assertEqual(self.provider.params["agent_name_hint"], "PaperBridge-Lite")
        self.assertEqual(self.provider.params["code_challenge_method"], "S256")
        self.assertEqual(self.sessions.selected(), (active, "reader@example.invalid"))
        self.assertNotIn(REFRESH.encode(), self.sessions.vault.file.read_bytes())
        self.assertEqual(self.sessions.models(active), {"fixture-model": "Fixture"})
        self.assertEqual(self.sessions.login(active), active)
        self.assertIn("id_token_hint", self.provider.params)
        self.assertEqual(CLIENT, self.provider.params["client_id"])
        self.assertNotIn("agent_name_hint", self.provider.params)

    def test_callback_and_identity_rejections_do_not_select(self):
        for options, expected in (({"state": "bad"}, "invalid_callback_state"),
                                  ({"error": "access_denied"}, "authorization_denied"),
                                  ({"client": DYNAMIC}, "invalid_callback_client")):
            with self.subTest(expected=expected), self.assertRaisesRegex(SIWCError, expected):
                self.sessions.browser = lambda build: self.provider.browser(build, **options)
                self.login()
        self.assertEqual(self.provider.calls, [])
        self.sessions.browser = self.provider.browser
        for claims in ({"nonce": "bad"}, {"iss": "bad"}, {"aud": "bad"}, {"exp": NOW}, {"sub": ""}):
            with self.subTest(claims=claims), patch.dict(self.provider.identity, claims):
                with self.assertRaisesRegex(SIWCError, "invalid_id_token"):
                    self.login()
        self.provider.change_signature = True
        with self.assertRaisesRegex(SIWCError, "invalid_id_token"):
            self.login()
        self.assertEqual(self.sessions.accounts(), [])

    def test_workspaces_with_same_email_and_account_switch(self):
        first = self.login()
        self.provider.client = "oaiapp_second_fixture"
        second = self.login()
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.sessions.accounts()), 2)
        with self.assertRaisesRegex(AdapterError, "approval_does_not_match_request"):
            self.backend(first).translate("{}", 1)
        self.provider.client = CLIENT
        with patch.dict(self.provider.identity, {"sub": "another-subject"}):
            with self.assertRaisesRegex(SIWCError, "wrong_chatgpt_account"):
                self.sessions.login(first)
        self.assertEqual(self.sessions.selected()[0], second)
        self.assertEqual(self.sessions.login(first), first)

    def test_permission_and_model_catalog(self):
        self.provider.scopes = "openid profile email"
        with self.assertRaisesRegex(SIWCError, "plan_permission_required"):
            self.login()
        saved, = self.sessions.accounts()
        self.assertEqual(saved["session_status"],"plan_permission_required")
        self.provider.scopes = SCOPES
        self.sessions.login(saved["profile"],enable_plan=True)
        self.assertEqual(self.provider.params["prompt"],"consent")
        with self.assertRaisesRegex(SIWCError, "model_not_available_for_account"):
            request_approval(self.sessions, "hidden", PAPER, "task", "fixture",
                             stdin=Terminal("SEND aaaaaaaaaaaa"))
        self.assertNotIn(RESOURCE + "/responses", self.provider.calls)

    def test_refresh_rotation_and_logout(self):
        active = self.login()
        self.now += 3550
        self.sessions.models(active)
        self.sessions.models(active)
        self.assertEqual([f["grant_type"] for f in self.provider.forms], ["authorization_code", "refresh_token"])
        self.assertTrue(self.sessions.logout())
        self.assertEqual(self.provider.forms[-1],
                         {"token": "fixture-r-new", "token_type_hint": "refresh_token", "client_id": CLIENT})
        self.assertFalse(self.sessions.accounts()[0]["locally_signed_in"])
        with self.assertRaisesRegex(SIWCError, "sign_in_required"):
            self.sessions.models(active)

    def test_revoked_and_temporary_failure(self):
        active = self.login()
        self.now += 3601
        self.provider.failures[TOKEN] = SIWCError("siwc_preview_unavailable", 503)
        with self.assertRaisesRegex(SIWCError, "siwc_preview_unavailable"):
            self.sessions.models(active)
        self.assertTrue(self.sessions.accounts()[0]["locally_signed_in"])
        self.provider.failures[TOKEN] = SIWCError("invalid_grant", 400)
        with self.assertRaisesRegex(SIWCError, "invalid_grant"):
            self.sessions.models(active)
        self.assertFalse(self.sessions.accounts()[0]["locally_signed_in"])
        del self.provider.failures[TOKEN]
        self.provider.identity["exp"] = self.now + 3600
        self.sessions.login(active)
        self.provider.failures[AUTH + "/revoke"] = SIWCError("network_or_protocol_error")
        with patch("siwc.time.sleep"):
            self.assertFalse(self.sessions.logout())
        self.assertFalse(self.sessions.accounts()[0]["locally_signed_in"])

    def test_tty_approval_must_match_document_and_selected_account(self):
        self.login()
        with self.assertRaisesRegex(SIWCError, "interactive_document_approval_required"):
            request_approval(self.sessions, "fixture-model", PAPER, "task", "fixture", stdin=io.StringIO())
        disclosure = io.StringIO()
        with redirect_stdout(disclosure):
            with self.assertRaisesRegex(SIWCError, "document_submission_not_authorized"):
                request_approval(self.sessions, "fixture-model", PAPER, "task", "fixture", stdin=Terminal("n"))
            approval = request_approval(self.sessions, "fixture-model", PAPER, "task", "fixture",
                                        stdin=Terminal("SEND aaaaaaaaaaaa\n"))
        for sha, run in ((PAPER, "other"), ("b" * 64, "task")):
            with self.assertRaisesRegex(SIWCError, "approval_does_not_match_request"):
                approval.check(self.sessions, sha, run)
        self.assertIn(RESOURCE + "/responses", disclosure.getvalue())
        self.assertIn(PAPER, disclosure.getvalue())
        self.assertNotIn(RESOURCE + "/responses", self.provider.calls)

    def test_provider_failures_pause_this_run(self):
        active = self.login()
        for response, expected in (
            (b"", "responses_stream_interrupted"),
            (sse({"type": "response.incomplete"}), "responses_incomplete"),
            (sse({"type": "response.output_item.done", "item": {"type": "function_call"}}),
             "responses_tool_action_rejected"),
            (completed([]), "invalid_responses_output"),
            (completed([], raw='{"translations":["a"],"translations":["b"]}'), "invalid_responses_output"),
            (sse({"type": "response.failed", "response": {"error": {
                "code": "subscription_sharing_usage_limit_exceeded", "message": REFRESH}}}),
             "subscription_sharing_usage_limit_exceeded"),
        ):
            with self.subTest(expected=expected):
                self.provider.response = response
                backend = self.backend(active)
                with self.assertRaisesRegex(AdapterError, expected) as raised:
                    backend.translate("{}", 1)
                self.assertNotIn(REFRESH, str(raised.exception))
                with self.assertRaises(AdapterError) as paused:
                    backend.translate("{}", 1)
                self.assertEqual(paused.exception.code, "subscription_paused")
                self.assertEqual(backend.requests, 1)
                has_usage = expected == "invalid_responses_output"
                self.assertEqual(backend.requests_without_usage, 0 if has_usage else 1)
                if has_usage:
                    self.assertEqual(raised.exception.diagnostic["usage"]["total_tokens"],20)
        self.provider.failures[RESOURCE + "/responses"] = SIWCError("subscription_sharing_user_not_eligible", 403)
        with self.assertRaisesRegex(AdapterError, "subscription_sharing_user_not_eligible"):
            self.backend(active).translate("{}", 1)

    def test_candidates_review_cache_and_isolation(self):
        active = self.login()
        backend = self.backend(active)
        candidates = CodexCandidates(backend, self.policy, self.root/"test.sqlite3", self.root/"audit.jsonl")
        source = "The research result is 2."
        context = [{"role": "user", "content": "Fixture"}]
        self.assertEqual(candidates.translate([source], context), ({source: "研究结果为 2。"}, {}))
        self.assertEqual(backend.requests, 2)
        self.assertEqual(candidates.counts["input_tokens"], 22)
        candidates.translate([source], context)
        self.assertEqual(backend.requests, 2)
        self.assertNotIn(REFRESH, candidates.audit.read_text("utf-8"))
        key = candidates.key(source, context)
        for attr in backend.cache_identity:
            with patch.dict(backend.cache_identity, {attr: "different"}):
                self.assertNotEqual(key, candidates.key(source, context))
        with patch.object(candidates.policy, "fingerprint", "different"):
            self.assertNotEqual(key, candidates.key(source, context))
        self.provider.response = completed(["研究结果为 3。"])
        rejected_source = "The other synthetic result was 2."
        self.assertEqual(candidates.translate([rejected_source], context),
                         ({}, {rejected_source: "numbers_changed"}))

    def test_live_candidate_entry_requires_approval_and_reuses_review(self):
        active = self.login()
        source = self.root/"source.pdf"
        source.write_bytes(b"identity fixture")
        identity = hashlib.sha256(source.read_bytes()).hexdigest()
        text = "The research result is 2."

        def collect(service, *args):
            self.assertTrue(service.collect)
            service.observed[text] = None
            return ()

        for number, approved, calls in ((1, False, 0), (2, True, 2), (3, True, 0)):
            folder = self.root/str(number)
            folder.mkdir()
            scope = {"refused": [], "bibliography_ambiguous": []}
            with patch("run.with_service", collect), patch("run.budget") as gate, patch("run.HERE", self.root):
                if not approved:
                    with self.assertRaisesRegex(ValueError, "approval for this document"):
                        live_candidates(source, folder, source, "1", None, None, None, [], [], scope=scope)
                else:
                    approval = Approval(active, "fixture-model", identity, folder.name)
                    wire, reviewed, usage = live_candidates(source, folder, source, "1", None, None, None, [], [],
                                                            subscription=(self.sessions, approval), scope=scope)
                    gate.assert_called_once_with(folder, "codex_translation", target=self.root, resource=DEFAULT)
                    self.assertEqual(wire, reviewed)
                    self.assertEqual(wire, {text: "研究结果为 2。"})
                    self.assertEqual(usage["model_calls"], calls)
        self.assertEqual(self.provider.calls.count(RESOURCE + "/responses"), 2)

    def test_real_callback_and_loopback_service_have_no_external_route(self):
        def mock_browser(url):
            params = parse_qs(urlsplit(url).query)
            redirect = params["redirect_uri"][0]
            query = urlencode({"code": "local", "state": "fixture"})
            worker = threading.Thread(target=lambda: urlopen(redirect + "?" + query, timeout=4).close(),
                                      daemon=True)
            worker.start()
            return True
        with patch("siwc.webbrowser.open", mock_browser):
            query, address = loopback(lambda redirect: AUTH + "/authorize?" + urlencode({"redirect_uri": redirect}))
            self.assertEqual(parse_qs(query)["code"], ["local"])
            self.assertEqual(urlsplit(address).hostname, "127.0.0.1")
        service = Service(self.root/"endpoint.jsonl", "", supplied={})
        with LocalServer(service, "fixture-only", 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_port}"
            try:
                for path, headers, code in (
                    ("/v1/chat/completions", {}, 401),
                    ("/v1/chat/completions", {"Authorization": "Bearer fixture-only", "Origin": "http://x.invalid"}, 403),
                    ("/v1/responses", {"Authorization": "Bearer fixture-only"}, 404),
                ):
                    with self.subTest(code=code):
                        with self.assertRaises(HTTPError) as raised:
                            with urlopen(Request(origin+path, b"{}", headers), timeout=4):
                                pass
                        raised.exception.close()
                        self.assertEqual(raised.exception.code, code)
            finally:
                server.shutdown()
                thread.join()
        self.assertFalse(service.observed)
        self.assertEqual(self.provider.calls, [])
        with self.assertRaisesRegex(SIWCError, "untrusted_endpoint"):
            with OfficialHTTP().open("https://fixture.invalid/v1/responses"):
                self.fail("A nonofficial URL was allowed")


if __name__ == "__main__":
    unittest.main()
