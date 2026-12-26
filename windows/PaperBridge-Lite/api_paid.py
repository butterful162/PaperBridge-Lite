"""Independent continuation of billed partial work and explicit cache corrections."""
from dataclasses import replace
import os

import api_price
import api_quality
import api_trial
from api_budget import Account, UID, check, limits, read, local, effective
from service import fingerprint


V2 = "paid-replacement-v2"


def burn(domain,chain,q=None):
    check(UID.fullmatch(chain))
    if local(q):
        from api_budget import DIGEST
        check(DIGEST.fullmatch(q["parent"]))
        return domain/("paid-"+chain+"-"+q["parent"])
    if q and q.get("previous"):
        check(q["kind"]==V2 and UID.fullmatch(q["failure"]))
        return domain/("paid-"+chain+"-"+q["failure"])
    return domain/("paid-"+chain)


def individual(plan,q):
    # A lower-case continuation or an unfinished clause makes both sides targets in isolation.
    keys,texts = plan["keys"],plan["logical"]
    result = set(q["single"] if local(q) else ())
    for i,(a,b) in enumerate(zip(texts,texts[1:])):
        if a.rstrip().endswith((",",":",";","-")) or (
                b.lstrip()[:1].islower() and not a.rstrip().endswith((".","!","?"))):
            result.update(keys[i:i+2])
    return result


def groups(plan,pending,q):
    """Keep old batch numbers. Finish the failed phase before untouched work."""
    from api_backend import chunks
    singles = individual(plan,q) if local(q) or plan.get("unit_mode") else set()
    first = q["keys"] if q and q["kind"]==V2 else []
    if first:
        yield q["batch"],first
    for n,batch in enumerate(plan["batches"],1):
        for drafting in (False,True):
            rest = [k for k in batch if k not in first and k in pending["reviewed"]
                    and (k in pending["drafts"])==drafting]
            start = 0
            for i,key in enumerate(rest):
                if key in singles:
                    for part in chunks(rest[start:i]):
                        yield n,part
                    yield n,[key]
                    start = i+1
            for part in chunks(rest[start:]):
                yield n,part


def check_gaps(grant,entries):
    # One format retry per primary ID and stage, never an extra quality repair.
    primary = None
    seen,retried = {},set()
    for row in entries:
        keys,stage = row["keys"],row["stage"]
        pending = grant["pending"][stage.removeprefix("repair_")]
        check(0<len(keys)<=10 and keys==[k for k in pending if k in keys])
        if grant.get("unit_mode"):
            check(not set(keys).intersection(grant["single"]) or len(keys)==1)
            if stage.startswith("repair_"):
                check(primary and len(keys)==1 and primary["attempt_id"]==row["repair_of"]
                      and primary["stage"]==stage[7:] and keys[0] in primary["rejected_keys"])
            else:
                primary = row
        for k in keys:
            token = stage,k
            if token in seen:
                prior = seen[token]
                check(token not in retried and not stage.startswith("repair_")
                      and prior["state"]=="provider_completed" and prior["usage"]
                      and k in prior.get("missing_keys",())
                      and len(keys)<=(len(prior["keys"])+1)//2)
                retried.add(token)
            seen[token] = row


def stage_check(grant,entries):
    q = grant["quality"]
    if local(q):
        check(grant.get("unit_mode") and grant["extra"] is False and q["parent"]==grant["parent_seal"]
              and q["spent"]==grant["balance"]["spent"] and grant["balance"]["held"]==[0,0,0]
              and q["remaining"]==fingerprint(grant["pending"]))
        return
    stage = q["stage"].removeprefix("repair_")
    check(grant["extra"] is False and q["parent"]==grant["parent_seal"]
          and q["spent"]==grant["balance"]["spent"] and grant["balance"]["held"]==[0,0,0]
          and q["remaining"]==fingerprint(grant["pending"])
          and set(q["keys"])<=set(grant["pending"][stage]))
    if entries:
        first = entries[0]
        check(first["stage"]==q["stage"] and first["keys"]==q["keys"]
              and first["batch"]==q["batch"] and first.get("repair_of")==q.get("primary")
              and first["attempt_id"]!=q["failure"]
              and ("reservation" not in first or first["reservation"]==q["reserve"]))
        for prev,row in zip(entries,entries[1:]):
            check(prev["state"]=="provider_completed" and prev.get("usage")
                  and row["stage"]!=api_quality.EXTRA
                  and (q["kind"]==V2 or not (row["stage"]==first["stage"] and set(row["keys"]).intersection(first["keys"]))))
            if prev.get("rejected_keys"):
                check(row["stage"]=="repair_"+prev["stage"] and row["repair_of"]==prev["attempt_id"]
                      and row["keys"]==prev["rejected_keys"])


def first_size(task,state,row,keys,cp):
    """Rebuild the smaller operation. Random mask nonces have fixed byte width."""
    from api_backend import instructions, encode, request
    from api_segments import prepare
    from service import candidate_payload, formula_mode
    plan,profile,policy = state.plan,state.profile,task.policy
    names = dict(zip(plan["keys"],plan["logical"],strict=True))
    texts = [names[k] for k in keys]
    phase = row["stage"].removeprefix("repair_")
    units,prompt = candidate_payload(policy,texts,plan["context"],phase,profile)
    if not state.rows and row["stage"]!="drafts":
        from recovery import _read_rows
        state = replace(state,rows=_read_rows(task.db,plan,policy,formula=formula_mode(profile)))
    if phase=="reviewed":
        drafts = state.rows["drafts"]
        check(all(fingerprint(drafts[k])==cp["drafts"][k] for k in keys))
        prompt["draft"] = [policy.mask_draft(text,drafts[k],u,profile)
                           for text,k,u in zip(texts,keys,units,strict=True)]
    if phase!=row["stage"]:
        _,_,feedback = repair_context(task,state)
        prepare(prompt,units,feedback,True,profile)
    return len(request(profile,instructions(policy),encode(prompt),len(keys)))


def local_view(task,state,issued,deadline,runtime,version,redo,add,*,historical=False):
    """Recompute a request-count-only extension and cache corrections from the sealed prefix."""
    from api_budget import paid, remaining
    from api_closure import approvals, claims, owner, _transport
    from recovery import exclusive
    import api_authorization as standard
    plan,work,root = state.plan,task.chain.work,task.chain.root
    index = dict(state.index,nodes=state.index["nodes"][:len(state.history)])
    chain = index["chain_id"]
    check(work==standard.WORK and "segments" in state.profile and not plan.get("first_sample")
          and 1<=deadline-issued<=7200 and len(index["nodes"])>1 and all(n["seal"] for n in index["nodes"])
          and not any(state.account.held) and not state.prior["model_calls_without_usage"]
          and (not state.quality or paid(state.quality))
          and set(state.account.blocks)<={"terminal_rejection","local_pending","paid_without_candidate","paid_stopped","incomplete_repair"})
    folder,seal = state.history[-1]
    cp = read(folder/"checkpoint.json",seal["checkpoint.json"])["persisted"]
    check(type(redo) is list and all(type(n) is int and 1<=n<=len(plan["keys"]) for n in redo)
          and redo==sorted(set(redo)) and type(add) is int and 0<=add<=4*len(plan["keys"]))
    replace_keys = [plan["keys"][i-1] for i in redo]
    check(all(k in cp["drafts"] for k in replace_keys))
    previous = limits(effective(plan,state.quality))
    cap = [previous[0]+add,*previous[1:]]
    view = {t:{k:v for k,v in cp[t].items() if k not in replace_keys} for t in ("drafts","reviewed")}
    pending = remaining(plan,dict(view,rejected={}))
    check(any(pending.values()) and cap[0]>state.account.spent[0])
    rows = [r for p,s in state.history for r in read(p/"attempts.json",s["attempts.json"])["entries"]]
    failures = [r["attempt_id"] for r in rows if r["state"]=="provider_failed"]
    solo = set(replace_keys).union(cp["rejected"])
    for r in rows:
        solo.update(r.get("missing_keys",()))
        solo.update(r.get("rejected_keys",()))
    cfg = index["nodes"][0]["identity"]["config"]
    price = api_price.snapshot(state.profile["model"],version)
    q = dict(kind="unit-recovery-v1",root=root,chain=chain,base=plan["plan_id"],identity=plan["identity"],
             parent=fingerprint(seal),slot=cfg["slot"],epoch=cfg["epoch"],issued=issued,deadline=deadline,
             old_runtime=plan["runtime"],runtime=runtime,version=version,price=fingerprint(price),
             model=state.profile["model"],previous=fingerprint(state.quality),spent=state.account.spent[:],
             prior_limits=previous,add=add,limits=cap,failures=failures,retained=fingerprint(cp),
             remaining=fingerprint(pending),redo=replace_keys,units=redo,
             single=[k for k in pending["reviewed"] if k in solo],
             transport=_transport(work,index),approvals=approvals(work,root,index,plan["resource"],issued,consumed_only=True))
    check(api_quality.pricing(plan,q)==price and fingerprint(price)==plan["price_sha256"]
          and state.account.fits(effective(plan,q),api_price.charge(price,1,state.profile["output_limit"])))
    if not historical:
        check(index==state.index and runtime==api_trial.runtime() and issued<=task.clock()<deadline
              and api_price.current(price,task.clock()) and standard._verify_receipts(task,state,failures)
              and not os.path.lexists(burn(task.domain,chain,q))
              and not os.path.lexists(burn(task.domain,chain,q).with_suffix(".sealed")))
        for p,_ in state.history:
            with exclusive(p/".worker.lock",create=False):
                pass
        claims(work,root,index)
        complete = not any(state.pending.values()) and not state.account.blocks
        if complete:
            check(redo and standard.official_history(task,state))
        else:
            check(state.account.blocks!=["paid_stopped"] or any(state.pending.values()))
        owner(work,plan,chain,required=not complete or "predecessor" in plan)
    account = Account(spent=state.account.spent[:],seen=state.account.seen.copy())
    return replace(state,quality=q,pending=pending,account=account)


def transition(task,state,issued,deadline,runtime,version,*,historical=False,kind=V2,options=None):
    """Reconstruct from the sealed prefix on every load, including during dispatch."""
    if kind=="unit-recovery-v1":
        return local_view(task,state,issued,deadline,runtime,version,*options,historical=historical)
    check(not local(state.quality) and (historical or not state.plan.get("unit_mode")))
    import api_authorization as standard
    from api_closure import approvals, claims, owner, _transport
    from recovery import exclusive
    work,root = task.chain.work,task.chain.root
    plan,profile = state.plan,state.profile
    index = dict(state.index,nodes=state.index["nodes"][:len(state.history)])
    chain = index["chain_id"]
    from api_budget import paid
    from api_backend import chunks
    adaptive = kind==V2
    check(adaptive or (historical and kind=="paid-replacement-v1"))
    blocks = ["paid_without_candidate"]
    if state.quality:
        check(adaptive and paid(state.quality) and not burn(task.domain,chain,state.quality).with_suffix(".sealed").exists())
        if not historical:
            blocks.append("paid_stopped")
    check(work==standard.WORK and "segments" in profile and not plan.get("first_sample")
          and state.account.blocks==blocks
          and not any(state.account.held) and not state.prior["model_calls_without_usage"]
          and all(node["seal"] for node in index["nodes"]))
    folder,seal = state.history[-1]
    cp = read(folder/"checkpoint.json",seal["checkpoint.json"])["persisted"]
    entries = read(folder/"attempts.json",seal["attempts.json"])["entries"]
    check(entries and not cp["rejected"])
    row = entries[-1]
    selected = row["keys"]
    if adaptive and row["state"]!="provider_failed":
        # A quality repair for a different ID can be the last successful request.
        for attempt in reversed(entries):
            table = attempt["stage"].removeprefix("repair_")
            gaps = [k for k in attempt.get("missing_keys",()) if k in state.pending[table]]
            if gaps:
                row,selected = attempt,gaps
                break
        else:
            raise ValueError("No outstanding billed gap")
    stage = row["stage"].removeprefix("repair_")
    check(((row["state"]=="provider_failed" and row["diagnostic"]["error_category"]=="protocol")
           or (adaptive and row["state"]=="provider_completed" and row.get("missing_keys")))
          and row["usage"] and stage in ("drafts","reviewed"))
    # The replacement must be exactly the first outstanding operation in batch order.
    todo = ((i,t,[k for k in batch if k in state.pending[t]])
            for i,batch in enumerate(plan["batches"],1) for t in ("drafts","reviewed"))
    if adaptive:
        check(selected and set(selected)<=set(state.pending[stage]))
        if row["stage"]==stage and (plan["retries"] or state.quality or len(selected)>2):
            selected = chunks(selected,min(10,(len(row["keys"])+1)//2))[0]
    else:
        check(next((a for a in todo if a[2]),None)==(row["batch"],stage,row["keys"]))
    detail = {}
    if row["stage"]!=stage:
        check(("paid-primary.json" in seal or row.get("repair_sha256")) and (not adaptive or len(selected)<=10))
        detail["primary"] = row["repair_of"]
    if adaptive:
        detail["failures"] = [r["attempt_id"] for p,s in state.history
                              for r in read(p/"attempts.json",s["attempts.json"])["entries"]
                              if r["state"]=="provider_failed"]
        if state.quality:
            detail["previous"] = fingerprint(state.quality)
    price = api_price.snapshot(profile["model"],version)
    size = first_size(task,state,row,selected,cp) if adaptive else row["request_bytes"]
    reserve = api_price.charge(price,size,profile["output_limit"])
    check(state.account.fits(plan,reserve) and fingerprint(price)==plan["price_sha256"])
    settings = index["nodes"][0]["identity"]["config"]
    q = dict(kind=kind,root=root,chain=chain,base=plan["plan_id"],
             parent=fingerprint(seal),identity=plan["identity"],slot=settings["slot"],epoch=settings["epoch"],
             old_runtime=plan["runtime"],runtime=runtime,issued=issued,deadline=deadline,
             model=profile["model"],price=fingerprint(price),version=version,
             failure=row["attempt_id"],attempt=fingerprint(row),batch=row["batch"],stage=row["stage"],
             keys=selected,reserve=reserve,spent=state.account.spent[:],limits=limits(plan),
             retained=fingerprint(cp),remaining=fingerprint(state.pending),transport=_transport(work,index),
             approvals=approvals(work,root,index,plan["resource"],issued,consumed_only=True),**detail)
    check(api_quality.pricing(plan,q)==price)
    if not historical:
        check(index==state.index and not os.path.lexists(burn(task.domain,chain,q))
              and runtime==api_trial.runtime() and issued<=task.clock()<deadline
              and api_price.current(price,task.clock()) and (standard._verify_receipts(task,state,q["failures"]) if adaptive
                   else standard.official_billing(task,state)))
        check(not os.path.lexists(burn(task.domain,chain,q).with_suffix(".sealed")))
        for prior,_ in state.history:
            with exclusive(prior/".worker.lock",create=False):
                pass
        claims(work,root,index)
        owner(work,plan,chain,required=True)
        if not adaptive and "primary" in detail:
            repair_context(task,state)
    account = Account(spent=state.account.spent[:],seen=state.account.seen.copy())
    return replace(state,quality=q,account=account)


def repair_context(task,state):
    """No fallback to a new primary if the original repair cannot be reconstructed."""
    import api_segments as seg
    folder,seal = state.history[-1]
    failed = read(folder/"attempts.json",seal["attempts.json"])["entries"][-1]
    primary, = [r for p,s in state.history for r in read(p/"attempts.json",s["attempts.json"])["entries"]
                if r["attempt_id"]==failed["repair_of"]]
    name = "repair-evidence-"+failed["attempt_id"]+".json" if failed.get("repair_sha256") else "paid-primary.json"
    e = read(folder/name,seal[name])
    def restore(row,seeds):
        names = dict(zip(state.plan["keys"],state.plan["logical"],strict=True))
        return seg.reconstruct(task.policy,[names[k] for k in row["keys"]],seeds)
    prior = restore(primary,e["prior"])
    units = restore(failed,e["repair"])
    prompt = seg.derive(state.plan,state.profile,task.policy,state.rows["drafts"],primary,
                        prior,e["outputs"],failed,units)
    seg.match_wire(state.profile,task.policy,failed,prompt)
    check(seg.metadata(prompt)=={k:failed[k] for k in ("protocol_mode","segment_counts") if k in failed})
    remaining = failed.get("missing_keys",failed["keys"])
    feedback = [v for k,v in zip(failed["keys"],prompt["validation_feedback"],strict=True) if k in remaining]
    return primary,(prior,e["outputs"]),feedback


def accepted(task,state):
    """Only a completed, independently attested replacement can supply the missing work."""
    from api_authorization import _verify_receipts
    q = state.quality
    folder,seal = state.history[-1]
    grant = read(folder/"api-approval.json",seal["api-approval.json"])
    rows = read(folder/"attempts.json",seal["attempts.json"])["entries"]
    if local(q):
        return (bool(rows) and grant.get("quality")==q and not state.account.blocks
                and not any(state.pending.values()) and not state.rows["rejected"]
                and burn(task.domain,q["chain"],q).read_bytes()==grant["digest"].encode()
                and _verify_receipts(task,state,q["failures"]))
    table = q["stage"].removeprefix("repair_")
    return (bool(rows) and grant.get("quality")==q and rows[0]["state"]=="provider_completed"
            and not state.account.blocks and not any(state.pending.values())
            and all(k in state.rows[table] for k in q["keys"])
            and burn(task.domain,q["chain"],q).read_bytes()==grant["digest"].encode()
            and _verify_receipts(task,state,q.get("failures",q["failure"])))
