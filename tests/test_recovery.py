import io
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from adapter import AdapterError
from diagnostics import atomic_json, read_json
from recovery import (Chain, Journal, ZERO, combined, exclusive, inventory, load_plan, loopback_only,
                      make_plan, restore_offline_wire_order, seal)
from run import PROJECT, execute, sha
from service import CodexCandidates, LitePolicy
from siwc import RESOURCE, SIWCError, Sessions, Vault
from siwc_backend import request_approval
from test_siwc import NOW, Provider, Terminal


SOURCES = ["The system is stable.", "The output is correct."]
TARGETS = ["系统稳定。","输出正确。"]


class ScriptedBackend:
    def __init__(self,identity,*,failure=None,invalid=False):
        self.cache_identity = identity
        self.failure = failure
        self.invalid = invalid
        self.last_response = {}
        self.requests = []

    def translate(self, body, count, *, before_send):
        payload = json.loads(body)
        stage = ("repair_" if "validation_feedback" in payload else "") + (
            "reviewed" if "draft" in payload else "drafts")
        if self.failure == "not_sent":
            raise AdapterError("sign_in_required","Sign in")
        before_send()
        self.requests.append((stage,payload["source_texts"]))
        if stage==self.failure:
            error = AdapterError("responses_incomplete","Incomplete")
            error.diagnostic = {"error_category":"response_incomplete",
                                "usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}
            raise error
        values = [dict(zip(SOURCES,TARGETS,strict=True))[source] for source in payload["source_texts"]]
        if self.invalid:
            values = [""]*count
        return values,{"input_tokens":7,"output_tokens":3}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.policy = LitePolicy(PROJECT/"translation-instructions.txt",PROJECT/"cv-glossary.json")
        self.identity = {"backend":"siwc-responses-text-v1","registration":"b"*24,"grant":"d"*64,
                         "model":"fixture-model","source_sha256":"a"*64}
        self.cfg = {"cache_identity":self.identity,"source_path":str(self.work/"source.pdf"),
                    "resource_mode":"default","repairs":[],"bound_regions":[],"online":True}
        self.plan = make_plan(SOURCES,SOURCES,[SOURCES],[],{"regions":{}},
                              {"source_sha256":"a"*64},self.policy,self.identity)
        self.db = self.work/"test.sqlite3"

    def folder(self,name):
        folder = self.work/name
        folder.mkdir()
        return folder

    def journal(self,name):
        folder = self.folder(name)
        return Journal(folder,self.plan,inventory(self.db,self.plan,self.policy),ZERO)

    def engine(self, backend, journal):
        return CodexCandidates(backend,self.policy,self.db,journal.folder/"events.jsonl",journal=journal)

    def test_review_interruption_uses_persisted_drafts(self):
        j = self.journal("first")
        b = ScriptedBackend(self.identity,failure="reviewed")
        with self.assertRaises(AdapterError):
            self.engine(b,j).translate(SOURCES,[])
        self.assertEqual([kind for kind,_ in b.requests],["drafts","reviewed"])
        self.assertEqual(read_json(j.folder/"checkpoint.json")["usage"]["total_tokens"],15)
        self.assertEqual(len(inventory(self.db,self.plan,self.policy)["drafts"]),2)
        k = self.journal("second")
        b = ScriptedBackend(self.identity)
        self.engine(b,k).translate(SOURCES,[])
        self.assertEqual(b.requests,[("reviewed",SOURCES)])
        m = self.journal("third")
        b = ScriptedBackend(self.identity)
        got,_ = self.engine(b,m).translate(SOURCES,[])
        self.assertEqual(got,dict(zip(SOURCES,TARGETS,strict=True)))
        self.assertEqual(b.requests,[])
        self.assertEqual(combined(self.work,["first","second","third"])["total_tokens"],25)

    def test_draft_and_targeted_repair_interruptions(self):
        for i,(stage,invalid) in enumerate((("drafts",False),("repair_drafts",True))):
            j = self.journal("case-"+str(i))
            b = ScriptedBackend(self.identity,failure=stage,invalid=invalid)
            with self.assertRaises(AdapterError):
                self.engine(b,j).translate(SOURCES,[])
            self.assertEqual(j.entries[-1]["state"],"provider_failed")
            self.assertEqual(j.entries[-1]["stage"],stage)
            self.assertEqual(len(inventory(self.db,self.plan,self.policy)["reviewed"]),0)
            if invalid:
                self.assertEqual(j.entries[0]["rejected_keys"],self.plan["keys"])

    def test_approval_failure_before_transport_does_not_increment_usage(self):
        j = self.journal("not-sent")
        with self.assertRaises(AdapterError):
            self.engine(ScriptedBackend(self.identity,failure="not_sent"),j).translate(SOURCES,[])
        self.assertEqual(j.entries[0]["state"],"not_sent")
        self.assertEqual(combined(self.work,["not-sent"]),ZERO)

    def test_sqlite_commit_precedes_checkpoint_and_is_reconciled(self):
        j = self.journal("crash")
        with patch.object(j,"candidate",side_effect=SystemExit(91)):
            with self.assertRaises(SystemExit):
                self.engine(ScriptedBackend(self.identity),j).translate(SOURCES,[])
        stale = read_json(j.folder/"checkpoint.json")
        self.assertEqual(stale["persisted"]["drafts"],{})
        found = inventory(self.db,self.plan,self.policy,checkpoints=[stale])
        self.assertEqual(list(found["drafts"].values()),TARGETS[:1])
        self.assertEqual(combined(self.work,["crash"])["total_tokens"],10)
        j = self.journal("next")
        b = ScriptedBackend(self.identity)
        self.engine(b,j).translate(SOURCES,[])
        self.assertEqual(b.requests[0],("drafts",SOURCES[1:]))

    def test_changed_or_corrupt_cache_blocks(self):
        j = self.journal("cache")
        self.engine(ScriptedBackend(self.identity),j).translate(SOURCES,[])
        expected = read_json(j.folder/"checkpoint.json")
        for target in ("","系统失效。"):
            with closing(sqlite3.connect(self.db)) as db,db:
                db.execute("UPDATE reviewed SET target=? WHERE key=?",(target,self.plan["keys"][0]))
            with self.assertRaises((AdapterError,ValueError)):
                inventory(self.db,self.plan,self.policy,checkpoints=[expected])

    def test_plan_rejects_identity_order_and_policy_drift(self):
        folder = self.folder("plan")
        atomic_json(folder/"approved-plan.json",self.plan)
        self.assertEqual(load_plan(folder,self.policy,self.identity),self.plan)
        for key in ("source_sha256","registration","grant","model"):
            with self.assertRaises(ValueError):
                load_plan(folder,self.policy,{**self.identity,key:"changed"})
        atomic_json(folder/"approved-plan.json",{**self.plan,"logical":list(reversed(SOURCES))})
        with self.assertRaises(ValueError):
            load_plan(folder,self.policy,self.identity)
        changed = make_plan(SOURCES,SOURCES,[SOURCES],[],{"regions":{"1":[]}},
                            {"source_sha256":"a"*64},self.policy,self.identity)
        self.assertNotEqual(changed["plan_id"],self.plan["plan_id"])

    def test_offline_wire_witness_restores_only_sealed_membership(self):
        witness = {"plan_id":self.plan["plan_id"],"wire":list(SOURCES)}
        self.assertEqual(restore_offline_wire_order(SOURCES[::-1],self.plan,witness),SOURCES)
        for observed in (SOURCES[:1],SOURCES+[SOURCES[0]],[SOURCES[0],"different"]):
            with self.assertRaisesRegex(ValueError,"membership"):
                restore_offline_wire_order(observed,self.plan,witness)
        with self.assertRaisesRegex(ValueError,"does not match"):
            restore_offline_wire_order(SOURCES,self.plan,{**witness,"wire":SOURCES[::-1]})

    def test_latest_node_only_and_parent_tamper(self):
        root = self.folder("root")
        chain = Chain(self.work,"root")
        with chain.locked(create=True):
            index = chain.begin(root,self.cfg)
            atomic_json(root/"approved-plan.json",self.plan)
            chain.finish(index,root)
        parent_seal = seal(root)
        child = self.folder("child")
        with chain.locked() as index:
            chain.head(index,"root")
            index = chain.begin(child,self.cfg,index)
            chain.finish(index,child)
        with chain.locked() as index:
            with self.assertRaisesRegex(ValueError,"latest"):
                chain.head(index,"root")
            self.assertEqual(chain.plan_folder(index),root)
        self.assertEqual(seal(root),parent_seal)
        (root/"run.log").write_text("altered")
        with self.assertRaisesRegex(ValueError,"Immutable"):
            chain.verify()

    def test_unsealed_process_exit_and_cycle_rejection(self):
        folder = self.folder("root")
        chain = Chain(self.work,"root")
        with chain.locked(create=True):
            index = chain.begin(folder,self.cfg)
        with chain.locked() as index:
            self.assertEqual(index["nodes"][0]["outcome"],"interrupted")
        index["nodes"].append(index["nodes"][0])
        atomic_json(chain.index,index)
        with self.assertRaisesRegex(ValueError,"cyclic"):
            chain.verify()

    def child_environment(self):
        return {**os.environ,"PYTHONPATH":os.pathsep.join((str(PROJECT),str(PROJECT/"PaperBridge-Lite")))}

    def test_dead_process_unlocks_chain_and_inflight_is_unknown(self):
        j = self.journal("abrupt")
        lock = self.work/"child.lock"
        script = """
import os,sys
from pathlib import Path
from recovery import exclusive,Journal,ZERO
from diagnostics import read_json
j=Journal(Path(sys.argv[1]),read_json(sys.argv[2]),{k:{} for k in ("drafts","reviewed","rejected")},ZERO)
with exclusive(Path(sys.argv[3])):
    row=j.start("drafts",j.plan["keys"])
    if sys.argv[4]=="send": j.sending(row)
    print("locked",flush=True)
    sys.stdin.read()
    os._exit(93)
"""
        plan_file = self.work/"plan.json"
        atomic_json(plan_file,self.plan)
        command = [sys._base_executable,"-X","utf8","-B","-c",script,str(j.folder),str(plan_file),str(lock)]
        for step,expected in (("prepare",0),("send",1)):
            with subprocess.Popen([*command,step],env=self.child_environment(),stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE) as process:
                try:
                    self.assertEqual(process.stdout.readline(),b"locked\r\n")
                    with self.assertRaisesRegex(ValueError,"already active"):
                        with exclusive(lock):
                            self.fail("Second process acquired active lock")
                    process.communicate(b"exit",timeout=8)
                    self.assertEqual(process.returncode,93)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(5)
            with exclusive(lock):
                self.assertEqual(combined(self.work,[j.folder.name])["model_calls_without_usage"],expected)

    def test_stale_unknown_usage_survives_success(self):
        j = self.journal("unknown")
        first = j.start("drafts",self.plan["keys"])
        j.sending(first)
        k = self.journal("known")
        self.engine(ScriptedBackend(self.identity),k).translate(SOURCES,[])
        self.assertEqual(combined(self.work,["unknown","known"]),{
            "model_calls":3,"model_calls_without_usage":1,"input_tokens":14,"output_tokens":6,"total_tokens":20})

    def test_offline_guard_permits_loopback_without_dns_or_remote(self):
        real = socket.getaddrinfo
        with loopback_only():
            with self.assertRaisesRegex(OSError,"local"):
                socket.getaddrinfo("api.openai.com",443)
            with socket.socket() as sock, self.assertRaisesRegex(OSError,"local"):
                sock.connect(("192.0.2.10",443))
            self.assertTrue(socket.getaddrinfo("localhost",80))
        self.assertIs(socket.getaddrinfo,real)

    def test_offline_launcher_skips_auth_and_model_catalog(self):
        runtime = self.folder("runtime")
        work = runtime/"work"
        work.mkdir()
        source = self.work/"fixture.pdf"
        source.write_bytes(b"synthetic bound source")
        identity = {**self.identity,"source_sha256":sha(source)}
        plan = make_plan(SOURCES,SOURCES,[SOURCES],[],{"regions":{}},
                         {"source_sha256":sha(source)},self.policy,identity)
        cfg = {**self.cfg,"source_path":str(source),"cache_identity":identity}
        chain = Chain(work,"root")
        root = work/"root"
        root.mkdir()
        db_file = runtime/"cache/siwc.sqlite3"
        CodexCandidates(None,self.policy,db_file,root/"test-events.jsonl")
        with closing(sqlite3.connect(db_file)) as db,db:
            db.executemany("INSERT INTO reviewed VALUES (?,?)",zip(plan["keys"],TARGETS,strict=True))
        with chain.locked(create=True):
            index = chain.begin(root,cfg)
            atomic_json(root/"approved-plan.json",plan)
            chain.finish(index,root)
        flags = SimpleNamespace(worker=False,low_memory=False,run_id="new",source=source,live=True,
                                probe_pages=None,profile=None,collect_plan=False,reviewed_continuation=None,
                                continue_from="root",offline_only=True,siwc_model=None,protect_regions=None,repairs=None)
        def supervised(folder, command, **settings):
            self.assertFalse(read_json(folder/"chain.json")["config"]["online"])
            self.assertNotIn("PAPERBRIDGE_INTERNAL_SIWC_APPROVAL",os.environ)
            atomic_json(folder/"run-receipt.json",{"exit_code":0,"error":None,"remaining_at_job_close":[]})
            atomic_json(folder/"result.json",{"fixture":True})
            return True
        with (patch.dict(os.environ),patch("run.HERE",runtime),patch("run.supervise",side_effect=supervised),
              patch("siwc.Sessions",side_effect=AssertionError("Offline recovery opened the auth store")), ExitStack() as stack):
            self.assertEqual(execute(flags,None,stack),0)
        self.assertEqual(chain.verify()["nodes"][-1]["outcome"],"layout_ready")

    def test_continuation_consent_and_grant_binding(self):
        provider = Provider()
        vault = self.folder("vale")
        sessions = Sessions(Vault(vault),provider,provider.browser,lambda:NOW)
        selected = sessions.login()
        plan_id = "c"*64
        preview = {"registration":selected,"binding":sessions.binding(selected),"plan_id":plan_id,
                   "reviewed":0,"draft_pending":1,"missing":1,"uncertain_units":1,"usage":ZERO}
        with patch("sys.stdout",io.StringIO()):
            with self.assertRaisesRegex(SIWCError,"approval_does_not_match"):
                request_approval(sessions,"fixture-model","a"*64,"child","test",
                                 stdin=Terminal(""),recovery={**preview,"binding":"wrong"})
            for phrase in ("","SEND "+"a"*12):
                with self.assertRaisesRegex(SIWCError,"not_authorized"):
                    request_approval(sessions,"fixture-model","a"*64,"child","test",stdin=Terminal(phrase),
                                     recovery=preview)
            approval = request_approval(sessions,"fixture-model","a"*64,"child","test",
                                        stdin=Terminal(f"SEND {'a'*12} child {'c'*12}\n"),recovery=preview)
        self.assertEqual(approval.plan_id,plan_id)
        self.assertNotIn(RESOURCE+"/responses",provider.calls)
