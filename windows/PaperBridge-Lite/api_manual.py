"""Source-bound offline review of terminal, independently billed draft rejections."""
from contextlib import ExitStack, contextmanager
import json
import re

from api_budget import check, local, once, read
from api_console import console
from delivery import ordinary
from recovery import exclusive, hash_file
from service import RATIO_POLICY, evaluate_candidate, fingerprint, formula_mode, ratio_blocks, validate

SCHEMA = "api-manual-review-v1"


@contextmanager
def settled(task,state):
    """Repeat the root/source/worker exclusion at signing and independent verification."""
    with ExitStack() as locks:
        locks.enter_context(exclusive(task.chain.lock,create=False))
        key = state.plan["identity"]["source_sha256"]
        locks.enter_context(exclusive(task.domain/("source-"+key+".lock"),create=False))
        for folder,_ in state.history:
            locks.enter_context(exclusive(folder/".worker.lock",create=False))
        check(task.chain.verify(inspect_tail=True)==state.index)
        yield


def eligible(task,state):
    """No promotion of the stopped paid state. Verify billing, not model acceptance."""
    import api_authorization as standard
    from api_closure import claims, owner
    work,root = task.chain.work,task.chain.root
    plan,q = state.plan,state.quality
    missing = set(state.pending["reviewed"])
    check(work==standard.WORK and task.domain.resolve(strict=True)==task.domain
          and local(q) and not q["failures"] and not q["redo"]
          and not plan.get("first_sample") and "predecessor" not in plan
          and state.account.blocks==["local_pending","paid_stopped"]
          and state.account.held==[0,0,0] and not state.prior["model_calls_without_usage"]
          and state.account.fits(plan,[0,0,0]) and all(n["seal"] for n in state.index["nodes"])
          and missing and missing==set(state.pending["drafts"])==set(state.rows["rejected"])
          and set(state.rows["drafts"])==set(state.rows["reviewed"])==set(plan["keys"])-missing
          and all(v==[["drafts","identifier_mismatch"]] for v in state.rows["rejected"].values()))
    owner(work,plan,state.index["chain_id"],required=True)
    claims(work,root,state.index)
    check(standard._official_receipts(task,state))
    for folder,_ in state.history:
        check(not any(folder.glob(".active-*")))
    runs = {p.name for p,_ in state.history[1:]}
    for folder in work.glob("approval-*"):
        item = read(folder/"recollect.json")
        if item["root"]==root:
            grant = item["grant"]
            check(folder.name=="approval-"+grant["claim"] and folder.resolve(strict=True)==folder
                  and item["claim"]==grant["claim"] and item["digest"]==grant["digest"]
                  and item["expires"]==grant["expires"] and grant["run"] in runs
                  and not (task.domain/("cancel-"+grant["claim"])).exists()
                  and fingerprint(grant)==fingerprint(read(folder/"send.json")["grant"]))
            runs.remove(grant["run"])
            for directory in (folder,folder/"dispatch"):
                check(not any(directory.glob(".active-*")) and not (directory/"stopped.json").exists())
                job = read(directory/"run-receipt.json")
                check(job["error"] is None and type(job["exit_code"]) is int
                      and (job["exit_code"]==0 if directory==folder else job["exit_code"] in (0,1))
                      and job["resource_mode"]==plan["resource"] and job["samples"]>0
                      and job["members_after_root_exit"]==[] and job["remaining_at_job_close"]==[])
    check(not runs)
    return missing


def origins(task,state,missing):
    """Use the sealed repair response verified by Task._load and segment replay, never a log."""
    from api_segments import reconstruct
    folder,seal = state.history[-1]
    result = {}
    for row in read(folder/"attempts.json",seal["attempts.json"])["entries"]:
        if row["stage"]!="repair_drafts" or not row.get("rejected_keys"):
            continue
        key, = row["keys"]
        check(key in missing and key not in result and row["rejected_keys"]==[key]
              and row["state"]=="provider_completed" and "protocol_mode" not in row)
        name = "repair-evidence-"+row["attempt_id"]+".json"
        data = read(folder/name,seal[name])
        check(data["attempt"]==row["attempt_id"] and seal[name]==row["repair_sha256"]
              and fingerprint(data["returned"])==row["response_sha256"])
        index = state.plan["keys"].index(key)
        source = state.plan["logical"][index]
        unit, = reconstruct(task.policy,[source],data["repair"])
        output, = data["returned"]
        candidate = evaluate_candidate(task.policy,unit,output,"drafts",None,True,False,state.profile)
        check(candidate["error"] and candidate["error"]["reason"]=="identifier_mismatch"
              and candidate["target"] and candidate["differences"])
        result[key] = dict(unit=index+1,key=key,source_sha256=fingerprint([source]),
                           attempt=data["attempt"],repair_sha256=seal[name],
                           candidate=candidate["target"],previous_sha256=fingerprint([candidate["target"]]))
    check(set(result)==missing)
    return sorted(result.values(),key=lambda item:item["unit"])


def envelope(task,state,record,items):
    return dict(schema=SCHEMA,root=task.chain.root,chain=state.index["chain_id"],
                plan_id=state.plan["plan_id"],tail=fingerprint(state.history[-1][1]),
                source_sha256=record["source_sha256"],layout_sha256=record["layout_sha256"],
                retained_sha256=fingerprint(state.rows["reviewed"]),origins_sha256=fingerprint(items))


def fill(state,policy,items,header,spec):
    from api_workflow import check_edit, check_terms
    check(isinstance(spec,dict) and set(spec)==set(header)|{"unit_edits"}
          and all(spec[k]==v for k,v in header.items()) and type(spec["unit_edits"]) is list)
    targets = state.rows["reviewed"].copy()
    for item,edit in zip(items,spec["unit_edits"],strict=True):
        source = state.plan["logical"][item["unit"]-1]
        check_edit(edit,source,item["candidate"])
        check(edit["unit"]==item["unit"] and edit["previous_sha256"]==item["previous_sha256"]
              and item["key"] not in targets)
        # Human substitutions receive no model formula permutation permission.
        validate(source,edit["target"])
        check(ratio_blocks(source,RATIO_POLICY)==ratio_blocks(edit["target"],RATIO_POLICY))
        targets[item["key"]] = edit["target"]
    values = {s:targets[k] for s,k in zip(state.plan["logical"],state.plan["keys"],strict=True)}
    return values,check_terms(state.plan["logical"],values,policy)


def snapshot(task,state,record,spec):
    from api_layout import check_values
    from api_semantic import manifest
    from api_segments import JOIN
    with settled(task,state):
        items = origins(task,state,eligible(task,state))
    header = envelope(task,state,record,items)
    values,notes = fill(state,task.policy,items,header,spec)
    reviews = manifest(state)
    digest = fingerprint(spec)
    for item in items:
        source = state.plan["logical"][item["unit"]-1]
        check(JOIN not in source)
        reviews.append(dict(unit=item["unit"],key=item["key"],source=fingerprint(source),
                            target=fingerprint(values[source]),origin="manual-review",
                            evidence=[["rejected-draft",item["repair_sha256"]],["manual-review",digest]]))
    bind_occurrences(task,record,reviews)
    result = dict(root=header["root"],chain=header["chain"],plan_id=header["plan_id"],tail=header["tail"],
                  usage=state.prior,quality_sha256=fingerprint(state.quality),reviewed_sha256=fingerprint(values),
                  segment_review=reviews,manual_review=dict(spec=spec,digest=digest,origins=items),test_only=True)
    if formula_mode(state.profile):
        result["formula_policy"] = formula_mode(state.profile)
    check_values(values,result,task.policy)
    return result,values,notes


def bind_occurrences(task,record,reviews):
    """Recover exact collection keys from the source-bound layout, including spacing edits."""
    from live import original_units
    from service import spacing_safe
    layout = read(task.chain.work/(task.chain.root+"-scan")/"translation-plan.json")
    check(fingerprint(layout)==record["layout_sha256"] and layout["source_sha256"]==record["source_sha256"]
          and layout["scope_status"]=="SCOPE_SAFE")
    counts = dict(zip(record["wire"],record["occurrences"],strict=True))
    raw = original_units(record["wire"],layout)
    check(len(raw)==len(record["logical"]))
    for item in reviews:
        i = item["unit"]-1
        text,wire = record["logical"][i],raw[i]
        check(fingerprint(text)==item["source"] and wire in counts)
        if wire!=text:
            restored,limit = wire,len(wire)
            changes = [r for r in layout.get("prose_gaps",[]) if r["wire"]==fingerprint(wire)]
            for row in sorted(changes,key=lambda x:-x["start"]):
                a,b = row["start"],row["end"]
                check(0<=a<b<=limit)
                restored,limit = restored[:a]+row["text"]+restored[b:],a
            check(restored==text and wire.replace(" ","")==text.replace(" ","") and spacing_safe(wire,text))
            item["wire_source"] = wire
        item["occurrences"] = [counts[wire]]


def decision(folder,binding):
    check(re.fullmatch("api-layout-[a-f0-9]{16}",folder.name))
    return dict(kind="native-manual-review-v1",layout=folder.name,proposal=fingerprint(binding),
                units=[r["unit"] for r in binding["manual_review"]["origins"]])


def confirm(task,state,folder,binding,path):
    from api_authorization import require_release
    require_release()
    console()
    record = decision(folder,binding)
    expected = "REVIEW "+fingerprint(record)[:12]
    check(input(f"本人逐项核对原件和补审译文后输入 {expected} > ")==expected)
    with settled(task,state):
        eligible(task,state)
        check(fingerprint(read(path))==binding["manual_review"]["digest"])
        # Independent, create-only receipt. Never create a dispatch grant or modify a paid node.
        folder.mkdir()
        receipt = folder/"manual-review.json"
        once(receipt,json.dumps(record,sort_keys=True))
        once(task.domain/(folder.name+".manual"),hash_file(receipt))
    return signed(task,folder,binding)


def signed(task,folder,binding):
    from api_authorization import PROFILE_SHA256
    from api_release import verify
    verify(task.chain.work.parent,PROFILE_SHA256)
    path = folder/"manual-review.json"
    anchor = task.domain/(folder.name+".manual")
    ordinary(path)
    ordinary(anchor)
    digest = anchor.read_text("ascii")
    check(fingerprint(read(path,digest))==fingerprint(decision(folder,binding)))
    return dict(binding,test_only=False,manual_receipt=digest)


def verify_snapshot(task,state,record,folder,binding):
    expected,values,_ = snapshot(task,state,record,binding["manual_review"]["spec"])
    if binding["test_only"] is False:
        expected = signed(task,folder,expected)
    else:
        check(not (folder/"manual-review.json").exists() and not (task.domain/(folder.name+".manual")).exists())
    check(fingerprint(expected)==fingerprint(binding))
    return expected,values
