"""One append-only, separately approved repair of a sealed draft KEEP rejection."""
from dataclasses import replace
import json
import os
import re

import api_price
import api_trial
from api_backend import encode, instructions, request
from api_budget import paid, Account, check, read, limits
from api_plan import DIGEST
from service import candidate_payload, fingerprint, numbers, MARKERS

# Compatible source/masking/cache ABI. Never accept an arbitrary old runtime.
PREVIOUS = {
    "9cabb48ef4b1e247cd7d335a8739c284c660e01038eab8c840ef1c023f0d4d27":"ordered-v1",
    "f6915fe45090e7fecd459a6720d11e69276f2cb551de4728d362fa1247e5acdc":"positions-v2",
}
EXTRA = "extra_drafts"
GUIDANCE = ("上次草稿定点修订仍有标记错误。仅依据本次原文重译这一项。逐字、依次、各复制一次"
            "本次 source_texts 中的 KEEP 标记。可拆句，或在语义适合时用“均来自”等句式保序。")


def feedback(policy,text):
    spans = policy.carrier_spans(text,text)
    check(spans)
    return [dict(reason="marker_mismatch",expected_numbers=sorted(numbers(text,MARKERS.pattern).items()),
                 keep=dict(expected_order=list(range(len(spans))),guidance=GUIDANCE))]


def burn(domain,chain):
    check(re.fullmatch("[0-9a-f]{32}",chain))
    return domain/("quality-"+chain)


# Compatible protocol and cache ABI at the last release, never a live runtime override.
PAID_BASE = "3492d2c4c0f225b7ec3f270d418d7b1dcd3d0b5a9382fdbc43fd2c64993b71d0"


C28_RUNTIME = "7f95794defd169c6c4b48bc3afbbca3944907c16753f7a8f134c210eb230645b"
C25_RUNTIME = "9472cb796a4abca6370b14c2014075d554ec3e8e90518027f28dbbfec7426d08"


def pricing(plan,q):
    price = api_price.snapshot(q["model"],q["version"])
    check(q["base"]==plan["plan_id"] and q["old_runtime"]==plan["runtime"]
          and (plan["runtime"]==q["runtime"] or (plan["runtime"] in (PAID_BASE,C25_RUNTIME,C28_RUNTIME) if paid(q) else plan["runtime"] in PREVIOUS))
          and DIGEST.fullmatch(q["runtime"]) and fingerprint(price)==q["price"]
          and type(q["issued"]) is int and type(q["deadline"]) is int
          and price["effective"]<=q["issued"]<q["deadline"]<=price["expires"]
          and q["deadline"]-q["issued"]<=7200)
    return price


def evidence(task,state):
    """Use only the verified prefix. Never read a candidate supplied by the caller."""
    from api_authorization import official_history
    plan = state.plan
    check("predecessor" not in plan and "segments" not in state.profile
          and not state.quality and state.account.blocks==["terminal_rejection"]
          and state.account.held==[0,0,0] and not state.prior["model_calls_without_usage"]
          and official_history(task,state))
    source = read(state.history[0][0]/"api-source.json",state.history[0][1]["api-source.json"])
    check(source["slot_assigned"] is True)
    folder,seal = state.history[-1]
    persisted = read(folder/"checkpoint.json",seal["checkpoint.json"])["persisted"]
    key, = persisted["rejected"]
    check(persisted["rejected"][key]==fingerprint([["drafts","marker_mismatch"]])
          and key not in persisted["drafts"] and key not in persisted["reviewed"])
    for path,proof in state.history[1:]:
        prior = read(path/"api-approval.json",proof["api-approval.json"])
        check(not os.path.lexists(task.domain/("cancel-"+prior["claim"])))
        for item in read(path/"attempts.json",proof["attempts.json"])["entries"]:
            if item["state"]=="not_sent":
                check(not item.get("usage") and not any(k in item for k in
                      ("request_sha256","response_sha256","transport_sha256","reservation","reserved_at"))
                      and not any(os.path.lexists(task.domain/(prefix+item["attempt_id"]))
                                  for prefix in ("request-","transport-")))
    entries = read(folder/"attempts.json",seal["attempts.json"])["entries"]
    row, = [x for x in entries if x.get("saved",{}).get(key,{}).get("table")=="rejected"]
    # A multi-output repair has no preserved raw successful siblings. Its
    # response digest cannot be re-derived from the one retained failure.
    check(row["stage"]=="repair_drafts" and row["keys"]==row["rejected_keys"]==[key])
    primary, = [item for item in entries if item["attempt_id"]==row["repair_of"]]
    check(primary["stage"]=="drafts" and primary["rejected_keys"]==[key]
          and primary["batch"]==row["batch"])
    events = folder/"model-events.jsonl"
    check(api_trial.hash_file(events)==seal[events.name])
    text = plan["logical"][plan["keys"].index(key)]
    event, = [e for e in map(json.loads,events.read_text("utf8").splitlines())
              if e.get("key")==key and e.get("repair") and e["stage"]=="drafts"]
    check(event["source"]==text and event["validation_error"]=="marker_mismatch"
          and fingerprint([event["candidate"]])==row["response_sha256"]
          and event["protected_values"]==[text[i:j] for i,j in task.policy.carrier_spans(text,text)])
    return key,row,text,persisted,fingerprint(event)


def transition(task,state,issued,deadline,runtime,version,*,historical=False):
    """Reconstruct the only admissible exception. Never mutate the blocked snapshot."""
    plan,profile = state.plan,state.profile
    check("predecessor" not in plan and "segments" not in profile)
    key,row,text,persisted,event = evidence(task,state)
    chain = state.index["chain_id"]
    price = api_price.snapshot(profile["model"],version)
    if not historical:
        check(not os.path.lexists(burn(task.domain,chain).with_suffix(".sealed")))
        check(state.index["nodes"][-1]["seal"] and not os.path.lexists(burn(task.domain,chain))
              and (task.domain/("unsettled-"+plan["identity"]["source_sha256"])).read_bytes()==chain.encode()
              and state.rows["rejected"]=={key:[["drafts","marker_mismatch"]]}
              and runtime==api_trial.runtime() and issued<=task.clock()<deadline
              and api_price.current(price,task.clock()))
    _,payload = candidate_payload(task.policy,[text],plan["context"],"drafts")
    payload["validation_feedback"] = feedback(task.policy,text)
    size = len(request(profile,instructions(task.policy),encode(payload),1))
    reserve = api_price.charge(price,size,profile["output_limit"])
    check(state.account.fits(plan,reserve))
    q = dict(kind="draft-keep-v1",chain=chain,root=task.chain.root,base=plan["plan_id"],
             parent=fingerprint(state.history[-1][1]),identity=plan["identity"],old_runtime=plan["runtime"],
             old_policy=profile["policy_sha256"],policy=task.policy.fingerprint,
             slot=state.index["nodes"][0]["identity"]["config"]["slot"],
             epoch=state.index["nodes"][0]["identity"]["config"]["epoch"],
             old_feedback=PREVIOUS.get(plan["runtime"],"positions-v2"),feedback=fingerprint(payload["validation_feedback"]),
             runtime=runtime,issued=issued,deadline=deadline,old_price=plan["price_sha256"],
             model=profile["model"],version=version,price=fingerprint(price),key=key,batch=row["batch"],
             unit=plan["keys"].index(key)+1,reason="marker_mismatch",rejection=row["attempt_id"],
             primary=row["repair_of"],response=row["response_sha256"],event=event,
             retained=fingerprint(persisted),remaining=fingerprint(state.pending),
             limits=limits(plan),spent=state.account.spent[:],reserve=reserve)
    check(pricing(plan,q)==price and q["policy"]==q["old_policy"])
    account = Account(spent=state.account.spent[:],seen=state.account.seen.copy())
    return replace(state,quality=q,price=price,account=account,pending=dict(drafts=[key],reviewed=[]))


def stage_check(grant,entries):
    check(all(row.get("unit_mode") is grant.get("unit_mode") for row in entries))
    if grant.get("adaptive"):
        from api_paid import check_gaps
        check_gaps(grant,entries)
    else:
        check(not any("missing_keys" in row for row in entries))
    if paid(grant.get("quality")):
        from api_paid import stage_check as check_replacement
        return check_replacement(grant,entries)
    if grant.get("extra"):
        q = grant["quality"]
        check(len(entries)<=1 and grant["pending"]==dict(drafts=[q["key"]],reviewed=[]))
        for row in entries:
            check(row["stage"]==EXTRA and row["keys"]==[q["key"]] and row["batch"]==q["batch"]
                  and row["repair_of"]==q["rejection"]
                  and ("reservation" not in row or row["reservation"]==q["reserve"]))
    else:
        check(all(row["stage"]!=EXTRA for row in entries))
