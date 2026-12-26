"""Verify an append-only lineage from the original source marker to its sole live tail."""
from contextlib import ExitStack
from hashlib import sha256
import os
import re
import time
from uuid import uuid4

from api_backend import encode, strict_json
from api_budget import paid, UID, check, once, read, limits
from api_plan import DIGEST
from recovery import Chain, exclusive, hash_file
from service import fingerprint

# Audited extra-repair validator (7b1887c), never a runtime selector for dispatch.
B_RUNTIME = "2abd473ee0b9e038797188ef2be40b1d5ad3a0cb1985aab83297fbb89f54d882"
exists = os.path.lexists


def paths(work,source,chain=None):
    check(DIGEST.fullmatch(source))
    domain = work/".recovery"
    check(chain is None or UID.fullmatch(chain))
    suffix = source if chain is None else source+"-"+chain
    result = (domain/("unsettled-"+source),domain/("close-"+suffix),domain/("successor-"+suffix))
    for path in result:
        if exists(path):
            check(path.is_file() and path.resolve(strict=True)==path and not path.is_symlink())
    return result


def canonical(path):
    value = read(path)
    check(path.read_bytes()==encode(value).encode("ascii"))
    return value


def persist(path,value):
    once(path,encode(value))
    check(fingerprint(canonical(path))==fingerprint(value))


def append_record(path,value,chained):
    # A lone witness (interrupted write or deleted tail) is a conflict, never a free slot.
    if chained:
        once(path.with_suffix(".sha256"),sha256(encode(value).encode("ascii")).hexdigest())
    persist(path,value)


def claims(work,root,index):
    """Unattributable burns are unsafe even if no new node was created."""
    domain = work/".recovery"
    nodes = {n["run_id"] for n in index["nodes"][1:]}
    for path in domain.glob("claim-*"):
        claim = path.name[6:]
        check(UID.fullmatch(claim))
        approval = read(work/("approval-"+claim)/"send.json")
        grant = approval["grant"]
        check(claim==grant["claim"] and path.read_bytes()==approval["digest"].encode()==grant["digest"].encode())
        if grant["chain"]==index["chain_id"] or approval["root"]==root:
            check(approval["root"]==root and grant["chain"]==index["chain_id"] and grant["run"] in nodes
                  and fingerprint(read(work/grant["run"]/"api-approval.json"))==fingerprint(grant))


def approvals(work,root,index,resource,at,*,consumed_only=False):
    if not consumed_only:
        claims(work,root,index)
    used = {}
    for node in index["nodes"][1:]:
        grant = read(work/node["run_id"]/"api-approval.json",node["seal"]["api-approval.json"])
        claim = grant["claim"]
        check(UID.fullmatch(claim) and claim not in used
              and (work/".recovery"/("claim-"+claim)).read_bytes()==grant["digest"].encode())
        used[claim] = fingerprint(grant)
    seen = {}
    folders = (work/("approval-"+claim) for claim in used) if consumed_only else work.glob("approval-*")
    for folder in sorted(folders):
        check(re.fullmatch("approval-[a-f0-9]{32}",folder.name) and folder.resolve(strict=True)==folder)
        info = read(folder/"recollect.json")
        if info["root"]!=root:
            if exists(folder/"send.json"):
                check(read(folder/"send.json")["root"]!=root)
            continue
        claim = info["claim"]
        check(UID.fullmatch(claim) and folder.name=="approval-"+claim
              and type(info["expires"]) is int and info["expires"]<=at
              and not exists(work/".recovery"/("cancel-"+claim)) and not exists(folder/"stopped.json"))
        path = folder/"send.json"
        approval = read(path)
        grant = approval["grant"]
        check(approval["root"]==root and grant["chain"]==index["chain_id"]
              and grant["claim"]==claim and grant["expires"]==info["expires"]
              and grant["digest"]==info["digest"]==approval["digest"] and used.get(claim)==fingerprint(grant)
              and ("grant" not in info or fingerprint(info["grant"])==used[claim])
              and hash_file(folder/"collection.json")==approval["collection"])
        jobs = []
        for directory in (folder,folder/"dispatch"):
            receipt = directory/"run-receipt.json"
            check(receipt.resolve(strict=True)==receipt and not exists(directory/"stopped.json"))
            job = read(receipt)
            check(job["error"] is None and job["members_after_root_exit"]==[]
                  and job["remaining_at_job_close"]==[] and type(job["samples"]) is int and job["samples"]>0
                  and job["resource_mode"]==resource and type(job["exit_code"]) is int
                  and (job["exit_code"]==0 if directory==folder else job["exit_code"] in (0,1,2)))
            jobs.append(hash_file(receipt))
        seen[claim] = [hash_file(path),hash_file(folder/"recollect.json"),jobs]
    check(used.keys()==seen.keys())
    return fingerprint(seen)


def historical(task,state,at):
    import api_authorization as standard
    from api_quality import burn, PREVIOUS
    work,root = task.chain.work,task.chain.root
    plan,q = state.plan,state.quality
    check(work==standard.WORK and work.resolve(strict=True)==work
          and task.domain.resolve(strict=True)==task.domain and q and q["runtime"]==B_RUNTIME and plan["runtime"] in PREVIOUS
          and "segments" not in state.profile and "predecessor" not in plan and not plan.get("first_sample")
          and max(plan["deadline"],q["deadline"])<=at<=time.time()
          and state.account.blocks==["quality_stopped"] and state.account.held==[0,0,0]
          and state.account.fits(plan,[0,0,0]) and not state.prior["model_calls_without_usage"]
          and all(n["seal"] for n in state.index["nodes"]) and standard.official_history(task,state))
    source,chain = plan["identity"]["source_sha256"],state.index["chain_id"]
    marker,_,_ = paths(work,source)
    check(marker.read_bytes()==chain.encode())
    record = read(work/root/"api-source.json",state.history[0][1]["api-source.json"])
    name = record["filename"]
    check(re.fullmatch(r"[^/\\:]+",name) and hash_file(work/(root+"-scan")/"input"/name)==source)
    for folder,_ in state.history:
        with exclusive(folder/".worker.lock",create=False):
            pass
    # Task._load replays the original prefix using api_quality.transition(historical=True).
    folder,seal = state.history[-1]
    grant = read(folder/"api-approval.json",seal["api-approval.json"])
    key = q["key"]
    used = burn(task.domain,chain)
    check(grant.get("extra") is True and grant["quality"]==q and used.read_bytes()==grant["digest"].encode()
          and not exists(used.with_suffix(".sealed")) and key not in state.rows["drafts"]
          and key not in state.rows["reviewed"] and state.rows["rejected"]=={key:[["drafts","marker_mismatch"]]})
    row, = read(folder/"attempts.json",seal["attempts.json"])["entries"]
    check(row["stage"]=="extra_drafts" and row["state"]=="provider_completed" and not row.get("saved")
          and row["keys"]==row["rejected_keys"]==[key] and row["batch"]==q["batch"]
          and row["repair_of"]==q["rejection"] and row["reservation"]==q["reserve"])
    events = folder/"model-events.jsonl"
    check(hash_file(events)==seal[events.name])
    event, = [e for e in map(strict_json,events.read_text("utf8").splitlines()) if "validation_error" in e]
    text = plan["logical"][q["unit"]-1]
    values = [text[i:j] for i,j in task.policy.carrier_spans(text,text)]
    keep = event["keep"]
    check(event["key"]==key and event["source"]==text and event["stage"]=="drafts" and event["repair"] is True
          and event["validation_error"]=="marker_mismatch" and event["protected_values"]==values and values
          and fingerprint([event["candidate"]])==row["response_sha256"]
          and keep["expected_order"]==list(range(len(values))) and keep["issues"]
          and set(keep["issues"])<={"order","duplicate","missing","unknown","malformed"}
          and keep["observed_order"]!=keep["expected_order"])
    return dict(kind="settled-failed-extra-v1",source=source,root=root,chain=chain,marker=hash_file(marker),
                head=hash_file(task.anchor),history=fingerprint(state.index),tail=fingerprint(seal),
                plan=plan["plan_id"],runtime=plan["runtime"],extra_runtime=q["runtime"],extension=fingerprint(q),
                original=q["rejection"],original_event=q["event"],attempt=row["attempt_id"],event=fingerprint(event),
                response=row["response_sha256"],consumption=hash_file(used),success_absent=True,
                approvals=approvals(work,root,state.index,plan["resource"],at),retained=fingerprint(state.rows),spent=state.account.spent,
                held=state.account.held,usage=fingerprint(state.prior),limits=limits(plan),currency=plan["currency"])


def _transport(work,index):
    packets = []
    for node in index["nodes"][1:]:
        folder = work/node["run_id"]
        for row in read(folder/"attempts.json",node["seal"]["attempts.json"])["entries"]:
            if row["state"]=="not_sent":
                continue
            uid = row["attempt_id"]
            check(UID.fullmatch(uid) and hash_file(work/".recovery"/("transport-"+uid))==row["transport_sha256"])
            packets.append([uid,hash_file(work/".recovery"/("request-"+uid)),row["transport_sha256"]])
    return fingerprint(packets)


def _terminal(task,state,at,locks):
    """Called only for the verified current owner or an already linked, closed prefix."""
    import api_authorization as standard
    from api_segments import replay
    work,root = task.chain.work,task.chain.root
    plan,index = state.plan,state.index
    paid = state.account.blocks==["paid_without_candidate"]
    check(work==standard.WORK and work.resolve(strict=True)==work and task.domain.resolve(strict=True)==task.domain
          and not plan.get("first_sample") and not state.quality and "segments" in state.profile
          and at<=time.time() and (paid or state.account.blocks==["terminal_rejection"])
          and state.account.held==[0,0,0] and not state.prior["model_calls_without_usage"]
          and state.account.fits(plan,[0,0,0]) and all(n["seal"] for n in index["nodes"]))
    for folder,_ in state.history:
        locks.enter_context(exclusive(folder/".worker.lock",create=False))
    source = plan["identity"]["source_sha256"]
    marker,_,_ = paths(work,source)
    record = read(work/root/"api-source.json",state.history[0][1]["api-source.json"])
    name = record["filename"]
    check(record["slot_assigned"] is True and re.fullmatch(r"[^/\\:]+",name)
          and hash_file(work/(root+"-scan")/"input"/name)==source)
    rejected = state.rows["rejected"]
    check((not rejected if paid else bool(rejected)) and rejected.keys().isdisjoint(state.rows["drafts"])
          and rejected.keys().isdisjoint(state.rows["reviewed"]))
    replay(plan,state.profile,task.policy,state.history,state.rows["drafts"],rejected=rejected)
    if paid:
        check(standard.official_billing(task,state))
    else:
        check(standard._official_receipts(task,state))
    return dict(kind="settled-failed-paid-v2" if paid else "settled-failed-terminal-v2",source=source,root=root,chain=index["chain_id"],
                marker=hash_file(marker),head=hash_file(task.anchor),history=fingerprint(index),
                predecessor=plan.get("predecessor"),plan=plan["plan_id"],runtime=plan["runtime"],
                price=plan["price_sha256"],rejected=fingerprint(rejected),units=len(rejected),
                approvals=approvals(work,root,index,plan["resource"],at),transport=_transport(work,index),
                retained=fingerprint(state.rows),spent=state.account.spent,held=state.account.held,
                usage=fingerprint(state.prior),limits=limits(plan),currency=plan["currency"])


def _eligible(task,state,at,locks):
    owner(task.chain.work,state.plan,state.index["chain_id"],required=True)
    if "segments" not in state.profile:
        return historical(task,state,at)
    return _terminal(task,state,at,locks)


def closure(work,root,confirm=False):
    import api_workflow as flow
    from api_authorization import require_release
    require_release()
    task,state,*_ = flow.open_task(work,root,readonly=True)
    issued = int(time.time())
    with ExitStack() as locks:
        facts = _eligible(task,state,issued,locks)
    chained = facts["kind"] in ("settled-failed-terminal-v2","settled-failed-paid-v2")
    _,path,successor = paths(work,facts["source"],facts["chain"] if chained else None)
    check(not exists(path) and not exists(successor))
    action = dict(facts=facts,action="permanent-close-v2" if chained else "permanent-close-v1",
                  validator=flow.runtime(),nonce=uuid4().hex,issued=issued,expires=issued+300)
    digest = fingerprint(action)
    reason = (f'{facts["units"]} 个单元永久终拒，拒绝摘要 {facts["rejected"]}' if chained else
              f'追加草稿 {facts["attempt"]} 标记终拒 {facts["event"]}')
    if facts["kind"]=="settled-failed-paid-v2":
        reason = "末笔协议失败，已核账但无合格候选。结案不证明译文合格"
    print(f'旧根 {root} 链 {facts["chain"]} 原件 {facts["source"]} 计划 {facts["plan"]}\n'
          f'{reason}。已核账 {facts["spent"]}（次、Token、人民币微元），'
          f'未决 {facts["held"]}。永久禁止旧链继续或交付，保留旧标记、账本与缓存。不授权发送或创建后继。\n'
          f'证据 {fingerprint(facts)}。本次决定 {digest}。')
    if not confirm:
        return facts
    flow.console()
    check(input(f"仅本人批准永久结案时输入 CLOSE {digest[:12]} > ")=="CLOSE "+digest[:12])
    with exclusive(task.chain.lock,create=False),exclusive(task.domain/("source-"+facts["source"]+".lock"),create=False),ExitStack() as stack:
        for folder,seal in state.history[1:]:
            claim = read(folder/"api-approval.json",seal["api-approval.json"])["claim"]
            stack.enter_context(exclusive(task.domain/("permit-"+claim+".lock"),create=False))
        check(not exists(path) and not exists(successor) and flow.runtime()==action["validator"])
        check(fingerprint(_eligible(task,task._load(readonly=True),issued,stack))==fingerprint(facts))
        now = int(time.time())
        check(issued<=now<action["expires"])
        append_record(path,dict(action=action,approval=digest,closed=now),chained)
    print("永久结案已记录。未创建后继，未授权派发。")


def _closed(work,source,marker,path,chain,prior,chained,full):
    data = canonical(path)
    action = data["action"]
    facts = action["facts"]
    root = facts["root"]
    check(set(data)=={"action","approval","closed"} and set(action)=={"facts","action","validator","nonce","issued","expires"}
          and action["action"]==("permanent-close-v2" if chained else "permanent-close-v1")
          and fingerprint(action)==data["approval"] and UID.fullmatch(action["nonce"]) and DIGEST.fullmatch(action["validator"])
          and all(type(n) is int for n in (data["closed"],action["issued"],action["expires"]))
          and action["issued"]<=data["closed"]<=time.time() and data["closed"]<action["expires"]==action["issued"]+300
          and facts["kind"] in (("settled-failed-terminal-v2","settled-failed-paid-v2") if chained else ("settled-failed-extra-v1",))
          and facts["source"]==source and facts["chain"]==chain and re.fullmatch("api-[0-9a-f]{16}",root)
          and hash_file(marker)==facts["marker"] and hash_file(path.parent/("api-"+root+".head"))==facts["head"])
    check(fingerprint(facts.get("predecessor"))==fingerprint(prior))
    if full:
        import api_workflow as flow
        task,state,*_ = flow.open_task(work,root,readonly=True)
        with ExitStack() as locks:
            if chained:
                # Incoming ownership is established by traversal. A closed ancestor
                # cannot be tested for live ownership again (that would recurse).
                rebuilt = _terminal(task,state,action["issued"],locks)
            else:
                rebuilt = historical(task,state,action["issued"])
            check(fingerprint(rebuilt)==fingerprint(facts))
    else:
        # Site-free workers can recheck sealed history and external evidence without loading PDF tools.
        index = Chain(work,root).verify(inspect_tail=True)
        check(index["chain_id"]==chain and fingerprint(index)==facts["history"] and all(n["seal"] for n in index["nodes"]))
        plan = read(work/root/"approved-plan.json",index["nodes"][0]["seal"]["approved-plan.json"])
        check(plan["identity"]["source_sha256"]==source and plan["plan_id"]==facts["plan"]
              and fingerprint(plan.get("predecessor"))==fingerprint(prior)
              and approvals(work,root,index,plan["resource"],action["issued"])==facts["approvals"])
        transport = _transport(work,index)
        if chained:
            check(transport==facts["transport"])
        else:
            from api_quality import burn
            used = burn(path.parent,chain)
            check(not prior and hash_file(used)==facts["consumption"] and not exists(used.with_suffix(".sealed")))
    return dict(root=root,chain=chain,close=hash_file(path),spent=facts["spent"])


def intent(plan,chain,slot,epoch):
    return dict(kind="sole-successor-v1",predecessor=plan["predecessor"],chain=chain,
                plan=plan["plan_id"],identity=plan["identity"],runtime=plan["runtime"],
                price=plan["price_sha256"],budget=limits(plan),deadline=plan["deadline"],
                slot=slot,epoch=epoch,route=plan["transport"])


def _candidate(work,root,chain,prev):
    from api_budget import Task, validate_price
    from api_plan import identity
    check(re.fullmatch("api-[0-9a-f]{16}",root) and UID.fullmatch(chain))
    task = Task(work,root,None)
    index = task.chain.verify(inspect_tail=True)
    nodes = index["nodes"]
    config,seal = nodes[0]["identity"]["config"],nodes[0]["seal"]
    plan,profile,price,record = [read(work/root/name,seal[name]) for name in
                                 ("approved-plan.json","api-profile.json","api-price.json","api-source.json")]
    validate_price(plan,profile,price)
    check(fingerprint(read(task.anchor))==fingerprint(task._head(index))
          and index["chain_id"]==chain and config["plan_id"]==plan["plan_id"]
          and plan["identity"]==config["cache_identity"]==identity(record,profile)
          and profile["root_run_id"]==root and profile["provider"]=="deepseek"
          and profile.get("segments") and record["slot_assigned"] is True
          and fingerprint(plan["predecessor"])==fingerprint(prev) and not plan.get("first_sample"))
    claims(work,root,index)
    return intent(plan,chain,config["slot"],config["epoch"]),nodes


def _bound(work,link,prev,source):
    identity = canonical(link)["identity"]
    chain,root = identity["chain"],identity["identity"]["root_run_id"]
    expected,nodes = _candidate(work,root,chain,prev)
    check(len(nodes)>=2 and expected["identity"]["source_sha256"]==source
          and fingerprint(identity)==fingerprint(expected))
    first = read(work/nodes[1]["run_id"]/"api-approval.json")
    check(UID.fullmatch(first["claim"]) and first["successor"]==fingerprint(identity)
          and first["parent_seal"]==fingerprint(nodes[0]["seal"])
          and (link.parent/("claim-"+first["claim"])).read_bytes()==first["digest"].encode())
    check(link.read_bytes()==encode(dict(identity=identity,first=first["digest"],initial=first["parent_seal"])).encode("ascii"))
    return identity


def lineage(work,source,*,full=True):
    """Walk only from the immutable original marker. Reject forks, cycles and orphan edges."""
    marker,legacy,_ = paths(work,source)
    domain = marker.parent
    found = {p for kind in ("close","successor") for p in domain.glob(kind+"-"+source+"*")}
    history,chains,roots = [],set(),set()
    link = bound = None

    def consume(path,chained):
        check(path in found)
        found.remove(path)
        if chained:
            witness = path.with_suffix(".sha256")
            check(witness in found and witness.resolve(strict=True)==witness
                  and witness.read_bytes()==hash_file(path).encode("ascii"))
            found.remove(witness)

    if exists(marker):
        chain = marker.read_bytes().decode("ascii")
        check(UID.fullmatch(chain))
        while True:
            check(chain not in chains)
            chains.add(chain)
            chained = bool(history) or not exists(legacy)
            _,path,outgoing = paths(work,source,chain if chained else None)
            if not exists(path):
                break
            consume(path,chained)
            prev = _closed(work,source,marker,path,chain,history[-1] if history else None,chained,full)
            check(prev["root"] not in roots and (not bound or prev["root"]==bound["identity"]["root_run_id"]))
            roots.add(prev["root"])
            history.append(prev)
            link = outgoing
            if not exists(link):
                # Legacy edges had no separate witness. A later burn also proves consumption.
                for claim in domain.glob("claim-*"):
                    approval = read(work/("approval-"+claim.name[6:])/"send.json")
                    check(approval.get("scope",{}).get("predecessor",{}).get("chain")!=chain)
                bound = None
                break
            consume(link,chained)
            bound = _bound(work,link,prev,source)
            check(bound["identity"]["root_run_id"] not in roots)
            chain = bound["chain"]
    check(not found)
    return history,link,bound


def predecessor(work,source):
    history,_,bound = lineage(work,source)
    check(not bound and (history or not exists(paths(work,source)[0])))
    return history[-1] if history else None


def owner(work,plan,chain,*,grant=None,bind=False,required=False,full=True):
    """Binding requires the dispatch locks and the caller's short claim lock."""
    source = plan["identity"]["source_sha256"]
    history,link,bound = lineage(work,source,full=full)
    marker,_,_ = paths(work,source)
    if "predecessor" not in plan:
        check(not history and ((not required and not exists(marker)) or marker.read_bytes()==chain.encode()))
        return
    root = plan["identity"]["root_run_id"]
    check(history and fingerprint(history[-1])==fingerprint(plan["predecessor"])
          and all(p["chain"]!=chain and p["root"]!=root for p in history))
    if bound:
        check(bound["chain"]==chain and bound["identity"]["root_run_id"]==root
              and bound["plan"]==plan["plan_id"])
        identity = bound
    else:
        identity,nodes = _candidate(work,root,chain,history[-1])
        check(not required and len(nodes)==1 and identity["plan"]==plan["plan_id"])
    check(fingerprint(identity)==fingerprint(intent(plan,chain,identity["slot"],identity["epoch"])))
    if grant is not None:
        check(grant["successor"]==fingerprint(identity) and
              ("quality" not in grant or (bound and paid(grant["quality"]) and grant["extra"] is False)))
    if bind and not bound:
        check(grant and UID.fullmatch(grant["claim"]) and grant["parent_seal"]==fingerprint(nodes[0]["seal"])
              and grant["balance"]==dict(spent=[0]*3,held=[0]*3,blocks=[]))
        check(not exists(link.parent/("cancel-"+grant["claim"])) and grant["expires"]>time.time())
        append_record(link,dict(identity=identity,first=grant["digest"],initial=grant["parent_seal"]),
                      link.name!="successor-"+source)
