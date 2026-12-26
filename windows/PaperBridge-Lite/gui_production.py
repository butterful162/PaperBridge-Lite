"""Official GUI business commands. Only entry.py gui after require_release().
Development builds have no release identity. The test adapter is never imported here.
"""
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace

import api_authorization as auth
import api_workflow as api
from api_budget import Account, read
from api_trial import APP, WORK
from api_release import cli_route,standard_plan
import gui_codex
from gui_queue import PRODUCTION, Queue, need, note, fingerprint, source_ok, Refused
from recovery import hash_file, totals


def production():
    from api_release import verify
    verify(APP,auth.PROFILE_SHA256)
    need(Path(__file__).resolve()==APP/"gui_production.py" and api.WORK==WORK)
    return Queue(WORK/".gui",PRODUCTION,Production())


def factory(payload):
    auth.require_release()
    need(payload["op"] in ("status","attach","inspect","review","correct","versions","deliver","readback","retention-plan","retain","recover","stage","confirm","run","cancel","up","down","accounts","select-cli"))
    need(payload["workspace"]=="workspace")
    return production()


def active(j,run):
    need(j["domain"]==PRODUCTION and j["state"]=="running" and j["run"]==run
         and j["binding"]==j["accepted"] and time.time()<j["runUntil"])


def consume_cli(key,run,paper,identity):
    # Invoked once by the parent after the existing paper and CLI identity checks.
    queue=production()
    with queue.transaction() as jobs:
        j=jobs[key]
        active(j,run)
        source_ok(j["config"])
        need(not j.get("started") and not j["plan"]["api"] and j["plan"]["root"]==paper["run_id"]
             and j["private"]["identity"]==fingerprint(identity)
             and j["source"]==identity["source_sha256"] and fingerprint(paper)==identity["paper_contract_sha256"]
             and fingerprint(paper)==j["private"]["contractDigest"])
        folder=WORK/paper["plan_run_id"]
        need(hash_file(folder/"paper-trial.json")==j["plan"]["planId"])
        if resume:=j["plan"].get("resume"):
            parent=next((x for x in jobs.values() if x["plan"]["root"]==resume["parent"]),None)
            need(parent and not parent.get("successor") and parent.get("verifiedStop")
                 and parent["source"]==j["source"] and parent["state"] in ("blocked","frozen")
                 and j["acceptedRecovery"]==fingerprint(resume) and paper["resume"]==resume)
            parent["successor"]=j["id"]
        # Use the same exclusive paper claim as the terminal. No terminal input or terminal receipt.
        import json
        with (folder/"paper-terminal-claim.json").open("x",encoding="utf8") as f:
            json.dump(dict(route="gui",run_id=paper["run_id"],launch=run,contract_sha256=j["plan"]["planId"]),f)
        j.update(started=True,cliIdentity=fingerprint(identity))
        note(j,"CLI 已申领，正在采集和验证范围")


@contextmanager
def cli_launch(key,run,identity):
    # Serialize process creation with cancel. Once launched the request is in flight.
    from personal_cli import path_digest
    with production().cli_attempt(key,run,identity):
        need(path_digest(Path(gui_codex.resolve_cli()[0]))==identity["cli_exe_path_sha256"],
             "Codex CLI 路径已变化，请重新预检。")
        yield


def consume_api(key,run,info,grant):
    auth.require_release()
    with production().transaction() as jobs:
        j=jobs[key]
        active(j,run)
        source_ok(j["config"])
        need(not j.get("started") and j["plan"]["api"] and j["plan"]["root"]==info["root"]
             and info["plan_id"]==j["plan"]["planId"] and info["authorization_scope"]==j["private"]["scope"])
        if resume:=j["plan"].get("resume"):
            parent=jobs[resume["job"]]
            need(parent["state"]=="blocked" and not parent.get("successor") and parent["plan"]["root"]==info["root"]
                 and j["acceptedRecovery"]==fingerprint(resume) and grant["parent_seal"]==resume["seal"])
            parent["successor"]=j["id"]
        j.update(started=True,claim=grant["claim"],apiRun=grant["run"])
        note(j,"DeepSeek 已绑定本次申领，正在重新采集")
        return grant["digest"]


def api_args(q,slot):
    args=["prepare",q["path"],"--low-memory","--model",q["model"],"--thinking",q["effort"],
          "--max-cost",q["limit"],"--max-tokens",q["tokens"],"--output-limit",q["output"]]
    if slot is not None:
        args+=["--slot",slot["slot"],"--epoch",str(slot["epoch"])]
    if q["requests"]:
        args+=["--max-requests",q["requests"]]
    if q["optimize"]:
        args.append("--optimize-pdf")
    result=api.parse(args)
    result.deep=q["strategy"]=="deep"
    result.request_seconds=q["timeout"]
    return result


def credential(*,optional=False):
    from api_vault import Vault
    slots=[x for x in Vault(WORK,WORK.parent/"output").list_slots() if x["provider"]=="deepseek" and not x["revoked"]]
    if optional and not slots:
        return None
    need(len(slots)==1,"需要一个明确可用的 DeepSeek 槽，未绑定或多槽时不自动选择。")
    return slots[0]


def api_snapshot(root,parent_id=None):
    api.production_gate(WORK,root)
    task,state,record,source=api.open_task(WORK,root,readonly=True)
    info=api.describe(task,state,record,source)
    slot=credential()
    need(standard_plan(state.plan,state.profile,record) and not any(info["held"])
         and info["epoch"]>0,"正式采集、价表、凭据或预算不符。")
    if not parent_id:
        need(not any(info["spent"]) and len(state.index["nodes"])==1)
    need(not state.quality and not info["blocks"]
         and not info["sibling_unsettled"] and not info["offline"] and info["slot"]==slot["slot"]
         and info["epoch"]==slot["epoch"] and info["resource"]=="low-memory")
    estimate=info["regular"]
    need(state.account.fits(state.plan,[estimate["requests"],estimate["input_tokens"]+estimate["output_tokens"],
                                        estimate["cost_micros"]]),"常规工作量超出剩余预算。")
    scope=auth.scope(state.plan,state.profile,state.index["chain_id"],info["slot"],info["epoch"],
                     state.pending,state.account.balance())
    plan=api_view(root,info,state,record,"DeepSeek 槽 · "+slot["slot"][-6:])
    if parent_id:
        plan["resume"]=dict(parent=root,job=parent_id,priorSpent=info["spent"],reviewed=info["reuse_reviewed"],
                            drafts=info["cached_drafts"],remaining=len(state.pending["reviewed"]),
                            pending=scope["pending_sha256"],seal=fingerprint(state.index["nodes"][-1]["seal"]))
    return plan,dict(scope=scope)


def page_policy(scan):
    data=read(scan/"scope.json")
    return dict(regions=data["regions"],retained=[r["page"] for r in data.get("retained_pages",[])])


def api_view(root,info,state,record,label):
    return dict(treeLimitMiB=api.LOW_MEMORY.peak_limit//1048576,route=info["route"],endpoint=info["endpoint"],
              root=root,planId=info["plan_id"],api=True,digest=info["source_sha256"],scope=record["scope_sha256"],
              effort=info["thinking"],output=info["output_limit"],price=state.price["version"],
              timeout=state.plan["request_seconds"],priceSnapshot=state.price,priceDigest=info["price_sha256"],credential=label,
              batches=list(map(len,state.plan["batches"])),deadline=min(info["deadline"],state.price["expires"]),
              **page_policy(WORK/(root+"-scan")),
              **{k:info[k] for k in ("model","pages","units","regular","maximum","limits","resource","optimize","epoch")})


def cli_snapshot(path):
    from paperbridge.daily.resources import LOW_MEMORY
    from paper_trial import inspect
    info=inspect(path)
    paper=read(path,info["sha256"])
    s=info["scope"]
    layout=read(path.parent/"translation-plan.json")
    return dict(root=info["run_id"],planId=info["sha256"],api=False,digest=s["source_sha256"],
                model=info["model"],effort=info["reasoning_effort"],optimize=info["optimize_pdf"],resource=s["resource_mode"],
                treeLimitMiB=LOW_MEMORY.peak_limit//(1024**2),scope=s["scope"],pages=layout["selected_pages"],units=layout["natural_language_units"],
                batches=s["batches"],**page_policy(path.parent),epoch=0,
                timeout=paper["timeout"],runSeconds=paper["run_seconds"],credential="ChatGPT 本地登录已核验，派发前复查",expected=info["expected_dispatches"],
                limits=[info["max_dispatches"],0,0]),dict(contract=str(path),contractDigest=fingerprint(paper))


def cli_batch_status(row,checkpoint):
    # Only a persisted review of every key proves completion.
    state=row["state"]
    phase={"drafts":"草稿","repair_drafts":"草稿补译","reviewed":"审校","repair_reviewed":"审校定修"}.get(row["stage"],"翻译")
    if state in ("provider_failed","not_sent"):
        diagnostic=row.get("diagnostic") or {}
        category=diagnostic.get("error_category")
        reason={"cli_arguments":"CLI 启动参数或配置错误","authentication":"登录或凭据异常",
                "model_unavailable":"模型不可用","quota":"额度或速率受限","network":"网络连接异常",
                "protocol":"响应协议异常","request_deadline":"请求超时"}.get(category,"原因未知")
        if diagnostic.get("cli_detail"):
            reason+=" · "+diagnostic["cli_detail"]
        if state=="not_sent":
            if diagnostic.get("provider_error_code")=="codex_start_failed":
                reason="CLI 进程启动失败"
            return f"未派发 · {reason}"
        return f"已派发，{phase}失败 · {reason}"
    if state=="in_flight":
        return f"已派发，等待{phase}返回"
    if state=="provider_completed":
        batch=row.get("batch")
        if (checkpoint and batch and checkpoint.get("batch")==batch and row.get("attempt_id")
                and (checkpoint.get("current") or {}).get("attempt_id")==row["attempt_id"]
                and row["stage"] in ("reviewed","repair_reviewed")):
            keys=checkpoint["batches"][batch-1]
            saved=checkpoint["persisted"]
            if keys and all(k in saved["reviewed"] and k not in saved.get("rejected",{}) for k in keys):
                return "已完成"
        return f"{phase}已返回，待核验"
    return "未派发"


def timings(j,folder):
    import json
    path=folder/"request-times.jsonl"
    if not path.exists():
        return
    labels={"drafts":"起草","reviewed":"审校","repair_drafts":"补译","repair_reviewed":"定修"}
    spans={}
    try:
        for event,uid,phase,at in map(json.loads,path.read_text(encoding="ascii").splitlines()):
            if event=="start":
                spans[uid]=[labels.get(phase,"翻译"),at,None]
            else:
                spans[uid][2]=at
    except (OSError,ValueError,KeyError):
        return
    stages={}
    now=time.time()
    for label,start,end in spans.values():
        stages[label]=stages.get(label,0)+max(0,(end or now)-start)
    if spans:
        label,start,finished=list(spans.values())[-1]
        j["durations"]={k:round(v) for k,v in stages.items()}
        if j["state"]=="running":
            j["stage"]=label if not finished else "正在校验译文"
            if j["completed"]==j["plan"]["units"]:
                j["stage"]="正在排版"
                if list(folder.glob("skill-readback-*")) or j.get("layout"):
                    j["stage"]="独立回读"
                j["durations"]["排版与回读"]=max(0,round(now-(finished or now)))


def observe_attempts(j,folder):
    if not (folder/"attempts.json").is_file():
        return
    ledger=read(folder/"attempts.json")
    rows=ledger["entries"]
    need(ledger["run_id"]==folder.name)
    if rows:
        j["batch"]=rows[-1].get("batch") or 0
        j["stage"]="正在处理第 "+str(j["batch"])+" 批"
    if j["plan"]["api"]:
        grant=read(folder/"api-approval.json")
        root=folder.parent/j["plan"]["root"]
        plan=read(root/"approved-plan.json")
        need(grant["claim"]==j["claim"] and ledger["plan_id"]==plan["plan_id"]==j["plan"]["planId"])
        profile,price=read(root/"api-profile.json"),read(root/"api-price.json")
        account=Account()
        if resume:=j["plan"].get("resume"):
            account.spent=resume["priorSpent"][:]
        for row in rows:
            account.add(row,plan,profile,price,grant)
        j.update(spent=account.spent,held=account.held,calls=account.spent[0]+account.held[0],
                 unknown=any(b!="in_flight" for b in account.blocks))
    else:
        u=totals(rows)
        missing=bool(u["model_calls_without_usage"])
        j.update(calls=u["model_calls"],tokens=None if missing else u["input_tokens"]+u["output_tokens"],
                 unknown=missing,knownTokens=u["total_tokens"],unverified=u["model_calls_without_usage"])
    checkpoint=None
    if (folder/"checkpoint.json").is_file():
        checkpoint=read(folder/"checkpoint.json")
        if j["plan"]["api"]:
            need(checkpoint["plan_id"]==j["plan"]["planId"])
        j["completed"]=len(checkpoint["persisted"]["reviewed"])
        j["drafted"]=len(checkpoint["persisted"]["drafts"])
        j["basic"]=sum(len(row.get("automatic_keys",[])) for row in rows)
    elif (folder/"reviewed.json").is_file():
        j["completed"]=len(read(folder/"reviewed.json"))
    timings(j,folder)
    if rows and j["plan"]["api"]:
        last=rows[-1]
        j["batchStatus"]="已完成" if j["completed"]==j["plan"]["units"] else cli_batch_status(last,checkpoint)
    if rows and not j["plan"]["api"]:
        j["batchStatus"]=cli_batch_status(rows[-1],checkpoint)
        if j["state"]=="frozen" and rows[-1]["state"]=="in_flight":
            j["batchStatus"]="已派发，回执未核实"


def candidate_input(q,origin):
    import json
    # Validate the reference in the isolated interpreter. It grants no dispatch rights.
    script=APP.parent/"desktop/g1_preflight.py"
    message=json.dumps(dict(action="restore",config=q,ref=origin)).encode()
    out=subprocess.run([sys.executable,"-I","-B","-X","utf8",str(script)],input=message,
                       stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW,check=True).stdout
    need(out.startswith(b"RESULT "))
    preview=json.loads(out[7:])
    need(preview["dispatchable"] is False and preview["domain"]=="LITE_ISOLATED_PREFLIGHT_V1"
         and preview["state"]==("unbound" if q["api"] else "auth")
         and preview["treeLimitMiB"]==api.LOW_MEMORY.peak_limit//1048576
         and preview["config"]==q,"隔离预检已失效，请按当前配置重新预检。")
    return preview


def check_attempts(j,ledger):
    from diagnostics import usage
    rows=ledger["entries"]
    plan=j["plan"]
    need(ledger["run_id"]==plan["root"] and len(rows)==j["calls"]+1
         and j["calls"]+plan.get("resume",{}).get("prior",{}).get("model_calls",0)<plan["limits"][0] and rows[-1]["state"]=="prepared")
    # Only exact repeats of a failed network/timeout request, within the
    # confirmed per-operation allowance and the chain-wide dispatch cap.
    consecutive=0
    for r,nxt in zip(rows,rows[1:]):
        if r["state"]=="provider_failed":
            consecutive+=1
            need(consecutive<=j["config"]["retries"] and
                 r.get("diagnostic",{}).get("error_category") in ("network","request_deadline")
                 and all(r[k]==nxt[k] for k in ("stage","batch","keys","run_id")),
                 "未授权的重复请求。")
        else:
            consecutive=0
            need(r["state"]=="provider_completed" and (u:=usage(r.get("usage"))) and u["output_tokens"]>0,
                 "前次请求未完成或用量未决。")
    phases={}
    for row in rows:
        if row["state"]=="provider_failed":
            continue
        batch=row["batch"]
        need(row["run_id"]==ledger["run_id"] and type(batch) is int and 1<=batch<=len(plan["batches"]))
        groups=[g for g in plan.get("resume",{}).get("repairs",[]) if g["batch"]==batch]
        if groups:
            keyset=set(row["keys"])
            selected=[g for g in groups if keyset.intersection(g["keys"])]
            if selected:
                need(len(selected)==1 and keyset<=set(selected[0]["keys"]))
                group=selected[0]
                phase=(batch,group["stage"])
                previous=phases.get(phase)
                if previous is None:
                    need(row["stage"]=="repair_"+group["stage"] and row["keys"]==group["keys"])
                else:
                    need((previous,row["stage"]) in (("repair_drafts","reviewed"),("reviewed","repair_reviewed")))
                phases[phase]=row["stage"]
                continue
        previous=phases.get(batch)
        initial=("drafts","reviewed") if plan.get("resume") else ("drafts",)
        need(row["stage"] in {None:initial,"drafts":("repair_drafts","reviewed"),
                              "repair_drafts":("reviewed",),"reviewed":("repair_reviewed",)}.get(previous,()))
        phases[batch]=row["stage"]


def cli_session(q,plan,private):
    from personal_cli import PersonalCodexBackend,root_settings,check_local_session,request_identity
    from adapter import AdapterError
    settings=root_settings(q["model"],q["effort"])
    paper=read(Path(private["contract"]),plan["planId"])
    need(paper["source"]==q["path"] and paper["output_dir"] is None and not paper.get("region_manifest"))
    need(q["strategy"]==paper["strategy"])
    need(q["timeout"]==paper["timeout"] and q["retries"]==paper["retries"])
    settings.timeout_seconds=paper["timeout"]
    settings.codex_executable=paper["cli_path"]
    backend=PersonalCodexBackend(settings)
    identity=request_identity(backend,q["digest"],plan["root"],paper_contract=paper)
    try:
        check_local_session(backend,identity)
    except (AdapterError,OSError,ValueError):
        raise Refused("请在设置中核对 Codex CLI 安装、ChatGPT 登录及可用模型。") from None
    if resume:=plan.get("resume"):
        from gui_recovery import same_cli
        old=read(WORK/resume["root"]/"chain.json")["config"]["cache_identity"]
        same_cli(old,identity)
        need(paper["resume"]==resume and paper["scope"]["scope"]==resume["scope"])
    plan["credential"]="ChatGPT · "+gui_codex.account(paper["cli_path"])
    private["identity"]=fingerprint(identity)


def cli_command(j):
    p=j["plan"]
    entry=APP.parent/"skills/paperbridge-lite/scripts/entry.py"
    args=["translate",j["config"]["path"],"--run-id",p["root"],"--model",p["model"],
          "--reasoning-effort",p["effort"],"--low-memory","--paper-contract",j["private"]["contract"],
          "--gui-ticket",j["id"],j["run"]]
    if p["optimize"]:
        args.append("--optimize-pdf")
    need(cli_route(APP,entry,args))
    return [sys.executable,"-I","-B","-X","utf8",str(entry),*args]


class Production:
    def before_launch(self,j):
        folder=WORK/j["plan"]["root"]
        ledger=read(folder/"attempts.json")
        check_attempts(j,ledger)
        if info:=j["plan"].get("resume"):
            from gui_recovery import before_send
            before_send(folder,info,ledger["entries"][-1])

    def terminal(self,j):
        from gui_recovery import terminal_cli
        return terminal_cli(WORK,j)

    def inspect(self,j):
        from gui_recovery import inspect_job
        return inspect_job(WORK,j)

    @staticmethod
    def accounts(selection=None):
        slot=credential(optional=True)
        return dict(**gui_codex.status(selection),slot=slot["slot"] if slot else "",epoch=slot["epoch"] if slot else 0)

    def prepare(self,q,origin,resume=None):
        auth.require_release()
        source_ok(q)
        need(type(q["api"])==bool and type(q["optimize"])==bool)
        preview=candidate_input(q,origin)
        if resume and q["api"]:
            plan,private=api_snapshot(resume["plan"]["root"],resume["id"])
            need(plan["planId"]==resume["plan"]["planId"] and plan["priceSnapshot"]==preview["price"]
                 and plan["limits"]==resume["plan"]["limits"] and plan["timeout"]==q["timeout"]
                 and plan["scope"]==preview["paper"]["scope"] and plan["treeLimitMiB"]==preview["treeLimitMiB"]
                 and plan["resume"]["priorSpent"]==resume["spent"],"费用或计划有变化，请先核对后端状态。")
            return plan,private
        if resume:
            need(resume["source"]==q["digest"] and resume["scope"]==preview["paper"]["scope"])
        if q["api"]:
            slot=credential(optional=True)
            info=api.prepare(WORK,api_args(q,slot))
            if slot:
                plan,private=api_snapshot(info["root"])
            else:
                _,state,record,_=api.open_task(WORK,info["root"],readonly=True)
                plan=api_view(info["root"],info,state,record,"尚未配置 · 仅预检")
                plan.update(epoch=0,dispatchable=False)
                private={}
            need(plan["output"]==int(q["output"]) and plan["limits"]==[preview["requested"],int(q["tokens"]),
                 int(Decimal(q["limit"])*1000000)] and plan["priceSnapshot"]==preview["price"])
        else:
            from paper_trial import prepare
            from adapter import AdapterError
            try:
                result=prepare(SimpleNamespace(source=Path(q["path"]),model=q["model"],reasoning_effort=q["effort"],
                               timeout=q["timeout"],retries=q["retries"],strategy=q["strategy"],optimize_pdf=q["optimize"],resume=resume,low_memory=True,output_dir=None,protect_regions=None,codex_exe=gui_codex.resolve_cli()[0]))
            except AdapterError:
                raise Refused("请在设置中检查 Codex CLI 安装及登录状态。") from None
            plan,private=cli_snapshot(Path(result["contract"]))
            if resume:
                need(plan["limits"][0]==resume["limit"])
                plan.update(resume=resume,expected=resume["expected"])
            cli_session(q,plan,private)
            plan["deadline"]=int(time.time())+86400
        need(plan["timeout"]==q["timeout"])
        need(plan["scope"]==preview["paper"]["scope"] and plan["pages"]==preview["pages"]
             and plan["units"]==preview["units"] and plan["batches"]==preview["batches"]
             and plan["retained"]==preview["retained"] and plan["regions"]==preview["regions"],"正式范围与预检有差异，请重新预检。")
        return plan,private

    def verify(self,j):
        auth.require_release()
        p=j["plan"]
        need(j["domain"]==PRODUCTION and p.get("dispatchable",True) is True,"未绑定正式凭据，不可派发。")
        candidate_input(j["config"],j["origin"])
        if p["api"]:
            plan,private=api_snapshot(p["root"],p.get("resume",{}).get("job"))
        else:
            gui_codex.check_binding(read(Path(j["private"]["contract"]),p["planId"]))
            plan,private=cli_snapshot(Path(j["private"]["contract"]))
            if info:=p.get("resume"):
                from gui_recovery import assess, capacity
                need(assess(WORK,info["parent"])==info,"旧任务已变化或已有后续任务，不能重复恢复。")
                capacity(info)
                plan.update(resume=info,expected=info["expected"])
            cli_session(j["config"],plan,private)
            plan["deadline"]=p["deadline"]
        need(plan==p and private==j["private"],"正式范围、预算、价格或凭据代次已变化，请重新预检。")

    def cancel(self,j):
        if j["plan"]["api"] and j["claim"]:
            api.cancel(WORK,j["plan"]["root"],j["claim"])

    def observe(self,j):
        if not j.get("started"):
            return
        p=j["plan"]
        folder=WORK/(j["apiRun"] if p["api"] else p["root"])
        terminal=j["state"] not in ("running","cancelling")
        stage=j["stage"]
        launched=j["calls"]
        observe_attempts(j,folder)
        if not p["api"] and (terminal or j["calls"]<launched):
            need(j["calls"]==launched,"CLI 申领与用量不一致，需核实。")
        if terminal:
            if p["api"]:
                self.balance(j)
            else:
                self.cli_receipt(j)
            j["stage"]=stage

    @staticmethod
    def balance(row):
        p=row["plan"]
        info=api.describe(*api.open_task(WORK,p["root"],readonly=True))
        need(info["plan_id"]==p["planId"] and info["source_sha256"]==row["source"])
        row.update(spent=info["spent"],held=info["held"],completed=info["cached_reviewed"],
                   calls=info["spent"][0]+info["held"][0],
                   offline=info["offline"],unknown=bool(info["blocks"] or info["sibling_unsettled"] or any(info["held"])))

    @staticmethod
    def cli_receipt(row):
        folder=WORK/row["plan"]["root"]
        Production.check_cli_records(row,folder)

    @staticmethod
    def check_cli_records(row,folder):
        receipt=read(folder/"run-receipt.json")
        need(not receipt["remaining_at_job_close"] and not receipt["error"])
        # Even a zero count can mean the attempt journal was truncated before settlement.
        usage=read(folder/"translation-usage.json")
        need(usage["model_calls"]==row["calls"] and usage["model_calls_without_usage"]==row.get("unverified",0))
        if row["calls"]:
            need((folder/"attempts.json").is_file() and
                 usage["input_tokens"]+usage["output_tokens"]==row["knownTokens"])

    def reconcile_cli(self,row):
        self.observe(row)
        try:
            self.cli_receipt(row)
        except (OSError,ValueError,KeyError,TypeError):
            # Preserve observed batch evidence, but never settle on a missing or
            # inconsistent receipt. The caller freezes before checking exit/cancel.
            row.update(unknown=True,tokens=None)

    def execute(self,queue,j):
        p=j["plan"]
        root=p["root"]
        ok=False
        try:
            if p["api"]:
                folder=api.send(WORK,root,gui=(j["id"],j["run"]))
                result=read(folder/"result.json")
                need(result["api_binding"]["test_only"] is False and result["api_binding"]["root"]==root
                     and result["api_binding"]["plan_id"]==p["planId"] and result["status"]=="REAL_LAYOUT_PRODUCED")
                queue.update(j["id"],j["run"],lambda row:row.update(layout=folder.name))
                sys.modules["__main__"].independent_check(folder,api.LOW_MEMORY)
                ok=True
            else:
                ok=subprocess.run(cli_command(j),cwd=APP.parent,stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                  creationflags=subprocess.CREATE_NO_WINDOW).returncode==0
        except Exception as exc:
            # Keep location only. Never record exceptions containing provider data.
            import traceback
            with (WORK/".gui"/(j["run"]+".log")).open("xb") as log:
                log.write((type(exc).__name__+" "+" ".join(f"{Path(x.filename).name}:{x.lineno}"
                           for x in traceback.extract_tb(exc.__traceback__))).encode())
        def reconcile(row):
            if not row.get("started"):
                return
            layout=WORK/row.get("layout",p["root"])
            if (layout/"result.json").is_file():
                row.update(layout=layout.name,canCheck=not ok)
            if p["api"]:
                self.observe(row)
                self.balance(row)
                if row["state"]=="cancelling":
                    need((WORK/".recovery"/("cancel-"+row["claim"])).is_file())
            else:
                self.reconcile_cli(row)
        row=queue.update(j["id"],j["run"],reconcile)
        if ok and not p["api"] and row.get("unknown") and row.get("unverified"):
            return "complete","双版回读完成，部分请求用量仍待核实"
        if row["unknown"]:
            return "frozen","后端用量或结算未决，保留预留并冻结" if p["api"] else "CLI 用量未核实，请核对恢复计划"
        if row["state"]=="cancelling" and not ok:
            if row.get("started") and not p["api"]:
                return "blocked","已停止，可继续翻译或保留未完成部分的英文"
            if row.get("started") and p["api"]:
                return "blocked","已停止，核对结算后可继续处理缺项"
            return "cancelled","后端已结束，后续派发已停止"
        if ok and row.get("started"):
            return "complete","排版及独立回读完成，未签署或导出"
        return "blocked","后端停止，保留原任务证据，不自动重试"


def recheck(queue,p):
    from gui_queue import slot,LIVE
    from recovery import Chain
    with slot(queue.lock) as free:
        need(free)
        with queue.transaction() as jobs:
            row=queue.find(jobs,p["ticket"])
            need(not row.get("successor") and row.get("started") and row["state"] in ("frozen","blocked","cancelled")
                 and not any(j["state"] in (*LIVE,"queued") for j in jobs.values()))
            source_ok(row["config"])
        plan=row["plan"]
        if plan["api"]:
            Production.balance(row)
            need(row["offline"] and not row["unknown"],"已有预留或缺项，不能重新排版。")
        if row.get("canCheck"):
            folder=WORK/row["layout"]
        else:
            need(plan["api"])
            folder=api.layout(WORK,plan["root"])
        node=Chain.locate(WORK,folder.name).verify(sealed_run=folder.name)
        result=read(folder/"result.json")
        need(node["outcome"]=="layout_ready" and result["source_sha256"]==row["source"])
        if plan["api"]:
            need(result["api_binding"]["plan_id"]==plan["planId"] and not result["api_binding"]["test_only"])
        else:
            need(folder.name==plan["root"])
        audit=sys.modules["__main__"].independent_check(folder,api.LOW_MEMORY)
        with queue.transaction() as jobs:
            j=queue.find(jobs,p["ticket"])
            j.update(layout=folder.name,readback=audit.name,state="complete",canCheck=False,completed=plan["units"])
            note(j,"复用现有译文，双版回读完成")
            return public(j)
