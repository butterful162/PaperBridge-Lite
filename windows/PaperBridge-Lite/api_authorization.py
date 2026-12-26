"""Ordinary API grants. A scope is descriptive, never a network permission."""
from hashlib import sha256
from threading import Lock
import os
import product_paths as _pb
from pathlib import Path
import re
import time

from api_backend import encode, instructions, request, strict_json
import api_budget
import api_release
from api_budget import Account, UID, binding, check, limits, read, validate_price
from api_plan import DIGEST, REQUEST_SECONDS, capability, identity
from api_price import current, reviewed
import api_trial as trial
import api_quality as quality
from service import candidate_fields, fingerprint

WORK = _pb.WORK
# Populated only in the staged payload by packaging/build.py.
PROFILE_SHA256 = "0000000000000000000000000000000000000000000000000000000000000000"


def require_release():
    """Only the reviewed checkout, interpreter and isolated entry points."""
    import sys
    app = trial.APP
    scripts = {
        app/"api_worker.py": "88ff5bf82e53a464568796c478e3cb9067d7823a42ee747217b64e58897c5704",
        app/"api_workflow.py": "f7c38213b8ee7ced83228ed5d9667e2db6efb9e953e4c7437d555bab3d3dbb66",
        app.parent/"skills/paperbridge-lite/scripts/entry.py": "1f68da4b48e2e330d8b51f4cb73c4f8295d4d4cadf6526880eaf415e2c3ed18c",
    }
    script = Path(sys.argv[0]).resolve()
    main = getattr(sys.modules["__main__"],"__file__",None)
    api_release.verify(app,PROFILE_SHA256)
    if (Path(__file__).resolve()!=app/"api_authorization.py" or WORK!=_pb.WORK
            or not sys.flags.isolated or not sys.dont_write_bytecode
            or not main or Path(main).absolute()!=script or Path(sys.argv[0]).absolute()!=script or script not in scripts
            or sys.flags.no_site!=(script==app/"api_worker.py")
            or Path(sys.executable).resolve()!=(trial.python() if script.name=="entry.py" else Path(sys._base_executable).resolve())
            or trial.hash_file(app/"local-runtime.json")!="a715ca8d858e6d3ac3f342178904d5596d350b442e354babd3941990f44c02c3"
            or trial.hash_file(trial.python())!="0b471133e110cfb53a061cad528ce8e517d7b9ac41a0a396c39ad795a487fc14"
            or trial.hash_file(sys._base_executable)!="4d6f5f81a4bca11191c4c7c6b43632694d0a4ce74e068619d8fdc161d469859a"
            or trial.hash_file(script)!=scripts[script]):
        raise PermissionError("Unapproved API release")


def eligible(work,root,extension=None,*,grant=None,required=False):
    check(work==WORK and root not in (trial.FIRST_ROOT,trial.SECOND_ROOT) and re.fullmatch("api-[0-9a-f]{16}",root))
    folder = work/root
    for path in (work,work/".recovery",folder):
        check(path.resolve(strict=True)==path and not path.is_junction() and not path.is_symlink())
    plan = read(folder/"approved-plan.json")
    config = read(folder/"api-profile.json")
    price = read(folder/"api-price.json")
    record = read(folder/"api-source.json")
    capability(config)
    validate_price(plan,config,price)
    check(extension is None and api_release.standard_plan(plan,config,record))
    if extension is not None:
        price = quality.pricing(plan,extension)
        check(extension["root"]==root and extension["identity"]==plan["identity"]
              and extension["model"]==config["model"] and extension["issued"]<=time.time())
    live = extension or plan
    now = time.time()
    check(not plan.get("first_sample") and config["root_run_id"]==root and config["provider"]=="deepseek"
          and current(price,now) and now<live["deadline"] and live["runtime"]==trial.runtime()
          and record["slot_assigned"] is True and identity(record,config)==plan["identity"])
    from api_closure import owner
    index = read(work/".recovery"/(root+".json"))
    check(grant is None or grant["chain"]==index["chain_id"])
    owner(work,plan,index["chain_id"],grant=grant,required=required,full=False)
    return plan,config


def scope(plan,config,chain,slot,epoch,pending,balance,extension=None,extra=False):
    check(not plan.get("first_sample") and config["root_run_id"]==plan["identity"]["root_run_id"]
          and fingerprint(config)==plan["identity"]["config_sha256"] and UID.fullmatch(chain)
          and UID.fullmatch(slot) and type(epoch) is int and epoch>0 and not balance["blocks"]
          and any(pending.values()))
    result = dict(kind="standard-v1",root=config["root_run_id"],chain=chain,plan=plan["plan_id"],
                source=plan["identity"]["source_sha256"],backend=config["backend"],provider=config["provider"],
                endpoint=config["endpoint"],model=config["model"],thinking=config["thinking"],
                output_limit=config["output_limit"],transport=plan["transport"],slot=slot,epoch=epoch,
                limits=limits(api_budget.effective(plan,extension)),currency=plan["currency"],price=plan["price_sha256"],runtime=plan["runtime"],
                deadline=plan["deadline"],pending_sha256=fingerprint(pending),balance=balance)
    if "predecessor" in plan:
        from api_closure import intent
        check((not extension or api_budget.paid(extension)) and not extra)
        result.update(successor=fingerprint(intent(plan,chain,slot,epoch)),predecessor=plan["predecessor"])
    if extension:
        kind = "quality-extra-v1" if extra else "quality-followup-v1"
        result.update(kind=extension["kind"] if api_budget.paid(extension) else kind,
                      recovery=fingerprint(extension),runtime=extension["runtime"],
                      deadline=extension["deadline"],price=extension["price"])
    if api_budget.local(extension) or plan.get("unit_mode"):
        result.update(unit_mode=True,redo=extension["units"] if api_budget.local(extension) else [])
    if plan["retries"] or api_budget.local(extension) or (extension and extension["kind"]=="paid-replacement-v2"):
        result.update(format_retry=1,max_units=10)
    return result


def granted(plan,config,grant):
    return scope(plan,config,grant["chain"],grant["slot"],grant["epoch"],grant["pending"],grant["balance"],
                 grant.get("quality"),grant.get("extra",False))


def contract(work,root,claim,digest,*,required=False):
    check(UID.fullmatch(claim) and DIGEST.fullmatch(digest))
    directory = work/("approval-"+claim)
    approval = read(directory/"send.json",digest)
    grant = approval["grant"]
    q = grant.get("quality")
    # One fresh walk per check, with the strongest requirements of this caller.
    plan,config = eligible(work,root,q,grant=grant,required=required)
    end = q["deadline"] if q else min(plan["deadline"],read(work/root/"api-price.json")["expires"])
    if q:
        check(q["chain"]==grant["chain"] and type(grant["extra"]) is bool
              and q["slot"]==grant["slot"] and q["epoch"]==grant["epoch"]
              and q["issued"]<grant["expires"])
        if grant["extra"] or api_budget.paid(q):
            check(q["parent"]==grant["parent_seal"] and q["spent"]==grant["balance"]["spent"]
                  and grant["balance"]["held"]==[0,0,0])
            quality.stage_check(grant,[])
    expected = binding(plan,grant["chain"],grant["parent_seal"],grant["run"],grant["slot"],grant["epoch"],
                       grant["pending"],grant["balance"],grant["expires"],claim,q,grant.get("extra",False))
    now = time.time()
    check(re.fullmatch("send-[0-9a-f]{16}",grant["run"]) and type(grant["expires"]) is int
          and now<grant["expires"]<=min(now+(86400 if "request_seconds" in plan else 1800),end)
          and approval["root"]==root and approval["digest"]==expected["digest"]
          and fingerprint(grant)==fingerprint(expected)
          and fingerprint(approval["scope"])==fingerprint(granted(plan,config,expected))
          and not os.path.lexists(work/".recovery"/("cancel-"+claim)))
    return plan,config,grant


def verified_masks(policy,texts,protected):
    """Only the nonce comes from the candidate. Rebuild each span from sealed text."""
    check(len(texts)==len(protected))
    nonces = set()
    masks = []
    for text,unit in zip(texts,protected,strict=True):
        spans = policy.carrier_spans(text,text)
        check(unit.original==text and "@@KEEP_" not in text and len(unit.values)==len(spans))
        parts = []
        end = 0
        for index,((left,right),(token,value)) in enumerate(zip(spans,unit.values.items(),strict=True)):
            check(end<=left<right<=len(text) and value==text[left:right])
            if index==0:
                match = re.fullmatch(r"@@KEEP_([0-9a-f]{16})_00000@@",token)
                check(match and match[1] not in nonces)
                nonce = match[1]
                nonces.add(nonce)
            check(token==f"@@KEEP_{nonce}_{index:05d}@@")
            parts.extend((text[end:left],token))
            end = right
        masks.append("".join(parts)+text[end:])
        check(unit.masked==masks[-1])
    return masks


def verify_wire(journal,config,wire):
    # Never take a protection map or repair feedback from the outgoing wire.
    row,plan = journal.entries[-1],journal.plan
    keys = row["keys"]
    extra = journal.grant.get("extra")
    quality.stage_check(journal.grant,journal.entries)
    stage = "drafts" if extra else row["stage"].removeprefix("repair_")
    check(stage in ("drafts","reviewed") and set(keys)<=set(journal.grant["pending"][stage]))
    batch = plan["batches"][journal.batch-1]
    check(keys==[k for k in batch if k in keys])
    sources = dict(zip(plan["keys"],plan["logical"],strict=True))
    texts = [sources[k] for k in keys]
    policy = journal.task.policy
    candidate = getattr(journal,"wire_candidate",None)
    check(candidate and candidate[0] is row)
    _,protected,body = candidate
    prompt = strict_json(body)
    masks = verified_masks(policy,texts,protected)
    payload = candidate_fields(policy,texts,plan["context"],stage,masks,config)
    if stage=="reviewed":
        check(all("@@KEEP_" not in journal.rows["drafts"][k] for k in keys))
        payload["draft"] = [policy.mask_draft(s,journal.rows["drafts"][k],protection,config)
                            for s,k,protection in zip(texts,keys,protected,strict=True)]
    if extra:
        payload["validation_feedback"] = quality.feedback(policy,texts[0])
    elif row["stage"]!=stage:
        from api_segments import derive, metadata
        previous = (journal.primary_row if row.get("unit_mode") else
                    journal.entries[-2] if len(journal.entries)>=2 else getattr(journal,"previous",None))
        check(previous and hasattr(journal,"primary"))
        payload = derive(plan,config,policy,journal.rows["drafts"],previous,
                         *journal.primary,row,protected)
        check(fingerprint(metadata(payload))==fingerprint({k:row[k] for k in ("protocol_mode","segment_counts") if k in row}))
    if row.get("unit_mode") and row["stage"]==stage:
        from api_segments import target_only
        target_only(payload,plan["logical"],texts)
    check(encode(payload)==encode(prompt))
    check(wire==request(config,instructions(policy),encode(payload),len(keys)))


def verify(ticket,config,*,released):
    """Worker sees only the active, claimed request in this exact task and chain."""
    claim = ticket["claim"]
    plan,profile,grant = contract(WORK,config["root_run_id"],claim,ticket["standard"],required=True)
    proxy = ticket["proxy"]
    check(fingerprint(config)==fingerprint(profile) and ticket["plan"]==plan["plan_id"]
          and ticket["chain"]==grant["chain"] and ticket["approval"]==grant["digest"]
          and (ticket["slot"],ticket["epoch"])==(grant["slot"],grant["epoch"])
          and plan["transport"]==("direct" if proxy is None else {"connect":proxy})
          and ticket["expires"]==grant["expires"] and 0<ticket["end_ns"]-time.monotonic_ns()<=plan.get("request_seconds",REQUEST_SECONDS)*10**9
          and (WORK/".recovery"/("claim-"+claim)).read_bytes()==grant["digest"].encode("ascii"))
    folder = WORK/grant["run"]
    check(fingerprint(read(folder/"api-approval.json"))==fingerprint(grant))
    check(ticket.get("successor")==grant.get("successor") and ticket.get("adaptive") is grant.get("adaptive"))
    ledger = read(folder/"attempts.json")
    rows = ledger["entries"]
    row = rows[-1]
    check(row.get("successor")==grant.get("successor"))
    check(ledger["plan_id"]==plan["plan_id"] and ledger["run_id"]==row["run_id"]==grant["run"])
    quality.stage_check(grant,rows)
    from api_segments import MODE
    fields = ("protocol_mode","segment_counts")
    check(fingerprint({k:row[k] for k in fields if k in row})==
          fingerprint({k:ticket[k] for k in fields if k in ticket}))
    q = grant.get("quality")
    if api_budget.paid(q):
        from api_paid import burn
        check("segments" in config and burn(WORK/".recovery",grant["chain"],q).read_bytes()==grant["digest"].encode())
    if any(k in row for k in fields):
        check("segments" in config and row.get("protocol_mode")==MODE
              and row["stage"] in ("repair_drafts","repair_reviewed")
              and len(row["segment_counts"])==ticket["count"])
        if grant.get("unit_mode"):
            check(len(row["keys"])==1)  # check_gaps verified the exact primary ID and membership.
        elif len(rows)>=2:
            check(rows[-2]["attempt_id"]==row["repair_of"] and rows[-2]["rejected_keys"]==row["keys"])
        else:
            check(api_budget.paid(q) and q["primary"]==row["repair_of"] and q["keys"]==row["keys"])
    if q and not api_budget.paid(q):
        check("segments" not in config)
        used = quality.burn(WORK/".recovery",grant["chain"])
        if grant["extra"]:
            check(used.read_bytes()==grant["digest"].encode("ascii")
                  and not used.with_suffix(".sealed").exists())
        else:
            check(used.is_file() and used.with_suffix(".sealed").is_file())
    stage = "drafts" if grant.get("extra") else row["stage"].removeprefix("repair_")
    check(row["stage"] in ("drafts","reviewed","repair_drafts","repair_reviewed",quality.EXTRA)
          and 0<len(row["keys"])==ticket["count"] and row["attempt_id"]==ticket["attempt"]
          and set(row["keys"])<=set(grant["pending"][stage])
          and row["state"]==("in_flight" if released else "prepared"))
    if released:
        price = quality.pricing(plan,q) if q else read(WORK/config["root_run_id"]/"api-price.json")
        if q:
            plan = dict(api_budget.effective(plan,q),price_sha256=q["price"])
        check(row["request_sha256"]==ticket["request"] and row["price_sha256"]==plan["price_sha256"]
              and fingerprint(read(folder/"checkpoint.json")["current"])==fingerprint(row)
              and row.get("usage") is None and row["reserved_at"]<=time.time())
        check(fingerprint(price)==plan["price_sha256"] and price["effective"]<=row["reserved_at"])
        account = Account(**grant["balance"])
        for entry in rows:
            account.add(entry,plan,profile,price,grant)
        check(account.blocks==["in_flight"] and account.held==row["reservation"])
    return row


class StandardPermit:
    """One child, one live handoff, one durable burn, at most one driver."""
    def __init__(self,packet):
        from api_driver import require_standard_transport
        require_release()
        require_standard_transport()
        self.ticket,self.config = packet["ticket"],packet["config"]
        self.packet = fingerprint(packet)
        self.binding = fingerprint([self.ticket,self.config])
        self.marker = WORK/".recovery"/("request-"+self.ticket["attempt"])
        self.row = verify(self.ticket,self.config,released=True)
        trial.accept("request",self.packet)
        api_budget.once(self.marker,self.packet)
        self.lock = Lock()
        self.used = self.closed = False
        self.driver = self.origin = self.peer = None

    def recheck(self):
        require_release()
        check(self.used and not self.closed and self.binding==fingerprint([self.ticket,self.config])
              and self.marker.read_bytes()==self.packet.encode("ascii")
              and fingerprint(verify(self.ticket,self.config,released=True))==fingerprint(self.row))
        check(time.time()<self.ticket["expires"] and time.monotonic_ns()<self.ticket["end_ns"])

    def take(self,route,wire,deadline):
        with self.lock:
            check(not self.used and not self.closed)
            self.used = True
        try:
            check(route.endpoint==self.config["endpoint"]==trial.ENDPOINT
                  and (None if route.proxy is None else list(route.proxy))==self.ticket["proxy"]
                  and deadline==self.ticket["end_ns"]/1e9 and len(wire)==self.row["request_bytes"]
                  and sha256(wire).hexdigest()==self.ticket["request"])
            self.recheck()
        except BaseException:
            self.closed = True
            raise


def proof(origin,peer,contract,packet,plan_id,approval,row,response,detail):
    # Bind the response before IPC to the precise in-flight attempt, not to a task flag.
    fields = ("run_id","attempt_id","batch","stage","keys","request_sha256","request_bytes",
              "price_sha256","reservation","reserved_at")
    return fingerprint([origin,peer,contract,packet,plan_id,approval,{k:row[k] for k in fields},response,detail])


def official_history(task,state):
    """A live successor must still own the source, including at delivery."""
    if task.chain.work!=WORK:
        return False
    if "predecessor" in state.plan:
        from api_closure import owner
        try:
            owner(WORK,state.plan,state.index["chain_id"],required=True)
        except (OSError,ValueError,KeyError,TypeError):
            return False
    if api_budget.paid(state.quality):
        from api_paid import accepted
        return accepted(task,state)
    return _official_receipts(task,state)


def _official_receipts(task,state):
    """Also used for a closed ancestor after its incoming link has been verified."""
    return _verify_receipts(task,state,None)


def official_billing(task,state):
    """Billing only. A paid failure can never attest an accepted translation."""
    if (state.account.blocks!=["paid_without_candidate"] or any(state.account.held)
            or state.prior["model_calls_without_usage"] or "segments" not in state.profile):
        return False
    folder,seal = state.history[-1]
    rows = read(folder/"attempts.json",seal["attempts.json"])["entries"]
    if not rows or rows[-1]["state"]!="provider_failed":
        return False
    last = rows[-1]
    table = last["stage"].removeprefix("repair_")
    return (table in ("drafts","reviewed") and bool(last["keys"])
            and all(k in state.plan["keys"] and k not in state.rows[table] for k in last["keys"])
            and _verify_receipts(task,state,last["attempt_id"]))


def _verify_receipts(task,state,failed):
    plan,profile = state.plan,state.profile
    if (task.chain.work!=WORK or plan.get("first_sample") or profile["provider"]!="deepseek"
            or profile["endpoint"]!=trial.ENDPOINT or not reviewed(state.price)
            or task.chain.root in (trial.FIRST_ROOT,trial.SECOND_ROOT) or any(state.account.held)):
        return False
    count = 0
    failures = 0
    expected_failures = set(failed) if isinstance(failed,list) else (set() if failed is None else {failed})
    try:
        for folder,seal in state.history[1:]:
            grant = read(folder/"api-approval.json",seal["api-approval.json"])
            path = WORK/("approval-"+grant["claim"])/"send.json"
            digest = trial.hash_file(path)
            approval = read(path,digest)
            check(approval["root"]==task.chain.root and approval["digest"]==grant["digest"]
                  and trial.hash_file(path.parent/"collection.json")==approval["collection"]
                  and fingerprint(approval["grant"])==fingerprint(grant)
                  and fingerprint(approval["scope"])==fingerprint(granted(plan,profile,grant)))
            for row in read(folder/"attempts.json",seal["attempts.json"])["entries"]:
                check(row.get("successor")==grant.get("successor"))
                if row["state"]=="not_sent":
                    continue
                attempt = row["attempt_id"]
                packet = (task.domain/("request-"+attempt)).read_text("ascii")
                detail = dict(row["diagnostic"],usage=row["usage"])
                check(detail["http_status"]==200 and detail["usage"] and DIGEST.fullmatch(packet))
                receipt = read(task.domain/("transport-"+attempt),row["transport_sha256"])
                check(DIGEST.fullmatch(row["transport_sha256"]) and DIGEST.fullmatch(receipt["peer"]))
                if attempt in expected_failures:
                    failures += 1
                    check(row["state"]=="provider_failed" and detail["error_category"]=="protocol"
                          and not {"response_sha256","content_sha256","repair_sha256","saved","rejected_keys"}.intersection(row))
                    response = receipt["response"]
                else:
                    check(row["state"]=="provider_completed")
                    response = row["response_sha256"]
                check(DIGEST.fullmatch(response))
                expected = proof("deepseek-windows-tls-v1",receipt["peer"],digest,packet,plan["plan_id"],
                                 grant["digest"],row,response,detail)
                check(receipt["proof"]==expected)
                if "protocol_mode" in row or failed is not None:
                    check(receipt["response"]==response)
                count += 1
        return failures==len(expected_failures) and count>0 and count==state.account.spent[0]==state.prior["model_calls"]
    except (OSError,ValueError,KeyError,TypeError):
        return False
