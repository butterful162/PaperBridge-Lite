# SPDX-License-Identifier: AGPL-3.0-only
from collections import Counter
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from email.message import Message
import io
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from adapter import AdapterError
from diagnostics import read_json
from recovery import Chain, cache_key
from run import MODE_ENV, execute, live_candidates
from siwc import OfficialHTTP, RESOURCE, SIWCError
from siwc_backend import (APPROVAL_ENV, Approval, SubscriptionBackend, decode_approval, encode_approval,
                          request_approval)
from test_siwc import PAPER, Terminal, sse


MODEL = "gpt-6.2-sol"
PROFILE = "c"*24
GRANT = "d"*64
SOURCES = ["The air is dry.", "The glass is clear."]
TARGETS = dict(zip(SOURCES, ["空气干燥。", "玻璃透明。"], strict=True))


class SimulatedSessions:
    def __init__(self):
        self.profile, self.grant = PROFILE, GRANT
        self.http = OfficialHTTP()
        self.http.opener = self
        self.requests = []
        self.catalog_queries = 0
        self.visible = {MODEL:"Sol"}
        self.returned_effort = "low"
        self.usage = {"input_tokens":11,"output_tokens":9,"total_tokens":20,
                      "output_tokens_details":{"reasoning_tokens":3}}
        self.reject = False

    def selected(self):
        return self.profile,"test@example.invalid"

    def binding(self, profile):
        return self.grant

    def models(self, profile, *, binding):
        self.catalog_queries += 1
        return self.visible

    def model_preference(self, *args):
        return MODEL

    @contextmanager
    def bearer(self, profile, *, redactions, binding):
        if (profile,binding)!=(self.profile,self.grant):
            raise SIWCError("approval_does_not_match_request")
        yield "SIMULATED"

    def open(self, request, *, timeout):
        self.requests.append(request)
        assert request.full_url == RESOURCE+"/responses" and request.get_method() == "POST"
        body = json.loads(request.data)
        headers = Message()
        headers["x-request-id"] = "req_simulated"
        if self.reject:
            raise HTTPError(request.full_url,400,"Bad Request",headers,io.BytesIO(
                b'{"error":{"code":"subscription_sharing_unsupported_capability","param":"reasoning.effort"}}'))
        headers["Content-Type"] = "text/event-stream"
        incoming = json.loads(body["input"][0]["content"])
        targets = [TARGETS[source] for source in incoming["source_texts"]]
        response = {"id":"resp_simulated","status":"completed","usage":self.usage,
                    "output":[{"type":"message","role":"assistant","content":[
                        {"type":"output_text","text":json.dumps({"translations":targets})}]}]}
        if self.returned_effort is not None:
            response["reasoning"] = {"effort":self.returned_effort}
        stream = io.BytesIO(sse({"type":"response.completed","response":response}))
        stream.headers, stream.status = headers, 200
        return stream


class ReasoningTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SimulatedSessions()
        self.policy = SimpleNamespace(instructions="Fixture policy.",assert_current=lambda:None)
        self.low = Approval(PROFILE,MODEL,PAPER,"fixture",GRANT,reasoning_effort="low")
        self.default = replace(self.low,reasoning_effort=None)
        self.prompt = json.dumps({"source_texts":SOURCES})

    def backend(self, approval=None):
        return SubscriptionBackend(self.sessions,approval or self.low,self.policy)

    def test_default_approval_identity_and_http_bytes(self):
        backend = self.backend(self.default)
        self.assertEqual(decode_approval(encode_approval(self.default)),self.default)
        fields = {"profile":PROFILE,"model":MODEL,"source_sha256":PAPER,"run_id":"fixture",
                  "binding":GRANT,"plan_id":None}
        self.assertEqual(encode_approval(self.default),json.dumps(fields,separators=(",",":")))
        self.assertEqual(backend.cache_identity,{"backend":"siwc-responses-text-v1",
                         "registration":PROFILE,"model":MODEL,"source_sha256":PAPER,"grant":GRANT})
        backend.translate(self.prompt,2)
        baseline = {"model":MODEL,"store":False,"stream":True,"instructions":"Fixture policy."
                    "\nIf a draft array is present, review each draft against the corresponding source and "
                    "correct every defect before returning the full translations. Use validation feedback only "
                    "to diagnose the candidate. Return only one JSON object with a translations array of exactly "
                    "2 nonempty strings. Copy protected markers literally.",
                    "input":[{"role":"user","content":self.prompt}]}
        self.assertEqual(self.sessions.requests[0].data,json.dumps(baseline,ensure_ascii=False).encode())
        self.assertEqual(backend.last_response["reasoning_tokens"],3)
        self.assertNotIn("returned_effort_status",backend.last_response)
        low_backend = self.backend()
        low_backend.translate(self.prompt,2)
        self.assertEqual(json.loads(self.sessions.requests[1].data),{**baseline,"reasoning":{"effort":"low"}})
        self.assertEqual(low_backend.last_response["reasoning_tokens"],3)
        self.assertEqual(low_backend.last_response["returned_effort_status"],"matched")
        self.assertNotEqual(low_backend.cache_identity,backend.cache_identity)
        fixture_policy = SimpleNamespace(system_prompt="Fixture",fingerprint="fixture")
        self.assertNotEqual(cache_key(SOURCES[0],[],fixture_policy,low_backend.cache_identity),
                            cache_key(SOURCES[0],[],fixture_policy,backend.cache_identity))

    def test_unsupported_or_identity_mismatch_never_open_responses(self):
        for approval in (replace(self.low,reasoning_effort="medium"),replace(self.low,reasoning_effort="bogus"),
                         replace(self.low,model="fixture-other"),replace(self.low,profile="b"*24),
                         replace(self.low,binding="e"*64),replace(self.low,binding=None)):
            with self.subTest(approval=approval),self.assertRaises(AdapterError):
                self.backend(approval).translate(self.prompt,2)
        backend = self.backend()
        backend.approval = self.default
        with self.assertRaises(AdapterError):
            backend.translate(self.prompt,2)
        self.assertFalse(self.sessions.requests)

    def test_native_send_and_catalog(self):
        with redirect_stdout(io.StringIO()) as out,self.assertRaisesRegex(SIWCError,"not_authorized"):
            request_approval(self.sessions,MODEL,PAPER,"fixture","fixture.pdf",
                             stdin=Terminal("SEND "+PAPER[:12]),reasoning_effort="low")
        self.assertIn("Reasoning effort: low",out.getvalue())
        self.assertRegex(out.getvalue(),r"SEND a{12} [0-9a-f]{12}")
        self.sessions.visible = {}
        with self.assertRaisesRegex(SIWCError,"model_not_available"):
            request_approval(self.sessions,MODEL,PAPER,"fixture","fixture.pdf",
                             stdin=Terminal(""),reasoning_effort="low")
        self.assertFalse(self.sessions.requests)

    def test_high_identity_and_provider_fail_closed(self):
        high = replace(self.low,reasoning_effort="high")
        fixture_policy = SimpleNamespace(system_prompt="Fixture",fingerprint="fixture")
        keys = {cache_key(SOURCES[0],[],fixture_policy,a.cache_identity())
                for a in (self.default,self.low,high)}
        self.assertEqual(len(keys),3)
        for model, route in (("unqualified-model",RESOURCE),(MODEL,"https://not-a-service.invalid/v1")):
            with patch("siwc_backend.RESOURCE",route),self.assertRaisesRegex(AdapterError,"not_qualified"):
                self.backend(replace(high,model=model)).translate(self.prompt,2)
        self.assertEqual(len(self.sessions.requests),0)
        backend = self.backend(high)
        with self.assertRaisesRegex(AdapterError,"effort_mismatch"):
            backend.translate(self.prompt,2)
        self.assertEqual(backend.last_response["usage"]["total_tokens"],20)
        self.assertEqual(backend.last_response["returned_reasoning_effort"],"low")
        self.sessions.reject = True
        backend = self.backend(high)
        with self.assertRaisesRegex(AdapterError,"unsupported_capability"):
            backend.translate(self.prompt,2)
        with self.assertRaises(AdapterError):
            backend.translate(self.prompt,2)
        self.assertEqual([json.loads(row.data)["reasoning"] for row in self.sessions.requests],
                         [{"effort":"high"}]*2)

    def test_http_rejection_preserves_exact_safe_diagnostics_no_downgrade(self):
        self.sessions.reject = True
        backend = self.backend()
        with self.assertRaisesRegex(AdapterError,"unsupported_capability"):
            backend.translate(self.prompt,2)
        self.assertEqual(backend.last_response["http_status"],400)
        self.assertEqual(backend.last_response["parameter"],"reasoning.effort")
        self.assertEqual(backend.last_response["request_id"],"req_simulated")
        self.assertEqual(backend.requests_without_usage,1)
        with self.assertRaises(AdapterError):
            backend.translate(self.prompt,2)
        self.assertEqual(len(self.sessions.requests),1)

    def test_mismatch_keeps_usage_and_absent_effort_stays_unverified(self):
        self.sessions.returned_effort = "medium"
        backend = self.backend()
        with self.assertRaisesRegex(AdapterError,"effort_mismatch"):
            backend.translate(self.prompt,2)
        self.assertEqual(backend.last_response["returned_reasoning_effort"],"medium")
        self.assertEqual(backend.last_response["usage"]["total_tokens"],20)
        self.assertEqual(backend.requests_without_usage,0)
        self.sessions.returned_effort = self.sessions.usage = None
        backend = self.backend()
        self.assertEqual(backend.translate(self.prompt,2)[1],{})
        self.assertEqual(backend.last_response["returned_effort_status"],"unverified")
        self.assertEqual(backend.requests_without_usage,1)


class ChainEntryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = Path(temp.name)
        (self.runtime/"work").mkdir()
        self.source = self.runtime/"TEST_ONLY-source.pdf"
        self.source.write_bytes(b"%PDF test identity; simulated collection")
        self.sessions = SimulatedSessions()
        self.changes = {}

    def args(self, name, *, parent=None, effort=None, offline=False, worker=False):
        return SimpleNamespace(worker=worker,source=self.source,run_id=name,low_memory=False,
                               profile=None,probe_pages=None,accent_pattern=None,live=True,
                               siwc_model=None if parent else MODEL,repairs=None,protect_regions=None,
                               reviewed_continuation=None,continue_from=parent,offline_only=offline,
                               collect_plan=False,reasoning_effort=effort)

    def invoke(self, name, *, parent=None, effort=None, offline=False, optimize=False):
        args = self.args(name,parent=parent,effort=effort,offline=offline)
        args.optimize_pdf = optimize
        transcript = io.StringIO()
        terminal = Mock()
        terminal.isatty.return_value = True
        terminal.readline.side_effect = lambda: re.findall(r"Type (SEND .+?) to approve",transcript.getvalue())[-1]+"\n"

        def supervisor(folder, command, **kwargs):
            worker = SimpleNamespace(**{**vars(args),"worker":True,**self.changes.get("argv",{})})
            raw = os.environ.get(APPROVAL_ENV)
            if raw and "env" in self.changes:
                os.environ[APPROVAL_ENV] = encode_approval(replace(decode_approval(raw),**self.changes["env"]))
            with patch.dict(os.environ,{MODE_ENV:kwargs["resource"].name}),ExitStack() as stack:
                try:
                    code = execute(worker,Mock(error=Mock(side_effect=ValueError("worker configuration"))),stack)
                    return code==0 and not self.changes.get("interrupt_before_layout")
                except SystemExit as error:
                    if error.code != 93:
                        raise
                    return False

        def collection(service, *rest):
            wire = SOURCES if name == "root" else SOURCES[::-1]
            service.observed,service.occurrences = dict.fromkeys(wire),Counter(wire)
            return ()

        def layout(source, profile, folder, pages, accent, live, repairs, continuation, collect,
                   subscription, regions, resource, *, recovery, optimize_pdf=False):
            self.assertEqual(optimize_pdf, optimize)
            return live_candidates(source,folder,source,"1","",None,None,[],repairs,
                                   subscription=subscription,scope={"regions":{}},recovery=recovery)

        passed_batches = 0
        def batches(logical):
            # The interruption occurs on the first call after both requests in batch 1,
            # after the ordinary journal and SQLite updates.
            self.assertEqual(logical,SOURCES)
            return [[source] for source in logical]

        from service import CodexCandidates
        translate = CodexCandidates.translate
        def stop_after_first(candidates, batch, context):
            nonlocal passed_batches
            if name=="root" and passed_batches:
                raise SystemExit(93)
            result = translate(candidates,batch,context)
            passed_batches += 1
            return result

        with (patch.dict(os.environ,{}),patch("run.HERE",self.runtime),patch("run.run",side_effect=layout),
              patch("run.supervise",side_effect=supervisor),patch("run.with_service",side_effect=collection),
              patch("run.budget"),patch("run.scope_safety",return_value="SCOPE_SAFE"),
              patch("live.make_batches",side_effect=batches),
              patch.object(CodexCandidates,"translate",stop_after_first),
              patch("siwc.Sessions",return_value=self.sessions) as sessions,
              patch.object(sys,"stdin",terminal),redirect_stdout(transcript),ExitStack() as stack):
            code = execute(args,Mock(error=Mock(side_effect=ValueError("invalid arguments"))),stack)
            if offline:
                sessions.assert_not_called()
        return code,transcript.getvalue()

    def test_low_root_to_sealed_online_continue_then_offline(self):
        code,text = self.invoke("root",effort="low")
        self.assertEqual(code,2)
        root = self.runtime/"work/root"
        plan = read_json(root/"approved-plan.json")
        self.assertEqual(plan["identity"]["reasoning_effort"],"low")
        self.assertTrue((root/"wire-order.json").is_file())
        self.assertIn("Reasoning effort: low",text)
        self.assertEqual(len(self.sessions.requests),2)
        self.changes = {"interrupt_before_layout":True}
        code,text = self.invoke("child",parent="root")
        self.assertEqual(code,2)
        self.assertIn("Resume reviewed 1",text)
        self.assertRegex(text,r"SEND [0-9a-f]{12} child [0-9a-f]{12} [0-9a-f]{12}")
        child = self.runtime/"work/child"
        self.assertEqual(read_json(child/"approved-plan.json"),plan)
        self.assertEqual(read_json(child/"reviewed.json"),TARGETS)
        for path, index in ((root,0),(child,1)):
            rows = read_json(path/"attempts.json")["entries"]
            self.assertEqual([row["stage"] for row in rows],["drafts","reviewed"])
            self.assertTrue(all(row["keys"]==[plan["keys"][index]] for row in rows))
            self.assertTrue(all(row["requested_reasoning_effort"]=="low" for row in rows))
        self.assertEqual([json.loads(request.data)["reasoning"] for request in self.sessions.requests],
                         [{"effort":"low"}]*4)
        self.assertEqual(len(Chain(self.runtime/"work","root").verify()["nodes"]),2)
        self.changes = {}
        self.assertEqual(self.invoke("local",parent="child",offline=True)[0],0)
        self.assertEqual(read_json(self.runtime/"work/local/reviewed.json"),TARGETS)
        self.assertEqual(len(self.sessions.requests),4)

    def test_worker_env_or_argv_drift_fails_before_dispatch(self):
        self.changes = {"env":{"reasoning_effort":None}}
        with self.assertRaisesRegex(ValueError,"worker configuration"):
            self.invoke("root",effort="low")
        self.assertFalse(self.sessions.requests)
        self.changes = {"argv":{"reasoning_effort":"default"}}
        with self.assertRaisesRegex(ValueError,"worker configuration"):
            self.invoke("other",effort="low")
        self.assertFalse(self.sessions.requests)

    def test_high_chain_keeps_effort_and_reviewed_candidate_reuse(self):
        self.sessions.returned_effort = "high"
        code,text = self.invoke("root",effort="high")
        self.assertEqual(code,2)
        self.assertRegex(text,r"SEND [a-f0-9]{12} [a-f0-9]{12}")
        self.assertIn("Reasoning effort: high",text)
        root = self.runtime/"work/root"
        plan = read_json(root/"approved-plan.json")
        self.assertEqual(plan["identity"]["reasoning_effort"],"high")
        self.changes = {"interrupt_before_layout":True}
        code,text = self.invoke("child",parent="root")
        self.assertEqual(code,2)
        self.assertIn("Reasoning effort: high",text)
        child = self.runtime/"work/child"
        self.assertEqual(read_json(child/"approved-plan.json"),plan)
        rows = read_json(child/"attempts.json")["entries"]
        self.assertEqual([row["keys"] for row in rows],[[plan["keys"][1]]]*2)
        self.assertTrue(all(json.loads(x.data)["reasoning"]=={"effort":"high"} for x in self.sessions.requests))
        self.assertEqual(len(self.sessions.requests),4)
        self.changes = {}
        self.assertEqual(self.invoke("local",parent="child",offline=True)[0],0)
        self.assertEqual(len(self.sessions.requests),4)

    def test_siwc_pdf_optimization_is_sealed_and_continuation_uses_default(self):
        from pdf_optimization_receipt import ALGORITHM

        code,text = self.invoke("root", optimize=True)
        self.assertEqual(code, 2)
        self.assertIn("Verified lossless PDF size optimization requested", text)
        self.assertIn("to approve this operation", text)
        root = read_json(self.runtime/"work/root/chain.json")
        self.assertEqual(root["config"]["pdf_optimization"], ALGORITHM)
        self.assertEqual(self.invoke("child", parent="root")[0], 0)
        child = read_json(self.runtime/"work/child/chain.json")
        self.assertNotIn("pdf_optimization", child["config"])

    def test_siwc_worker_cannot_change_pdf_optimization_before_dispatch(self):
        for opts, drift, name in ((True, False, "remove-opt-in"), (False, True, "add-opt-in")):
            with self.subTest(opts=opts):
                self.changes = {"argv": {"optimize_pdf": drift}}
                with self.assertRaisesRegex(ValueError, "worker configuration"):
                    self.invoke(name, optimize=opts)
        self.assertFalse(self.sessions.requests)

    def test_low_and_high_drift_never_dispatches(self):
        for desired, altered, name in (("low","high","low-drift"),("high","low","high-drift")):
            self.changes = {"env":{"reasoning_effort":altered}}
            with self.assertRaisesRegex(ValueError,"worker configuration"):
                self.invoke(name,effort=desired)
            self.assertFalse(self.sessions.requests)

    def test_default_chain_and_resume_override_rejected(self):
        root_code,_ = self.invoke("root",effort="default")
        self.assertEqual(root_code,2)
        with self.assertRaisesRegex(ValueError,"invalid arguments"):
            self.invoke("bad",parent="root",effort="low")
        self.assertEqual(len(self.sessions.requests),2)
        self.assertEqual(self.invoke("child",parent="root")[0],0)
        plan = read_json(self.runtime/"work/root/approved-plan.json")
        self.assertNotIn("reasoning_effort",plan["identity"])
        self.assertTrue(all("reasoning" not in json.loads(request.data) for request in self.sessions.requests))
