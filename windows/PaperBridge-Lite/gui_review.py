"""Read-only review packets and explicit, offline corrections of bound reading pairs."""
from pathlib import Path
import re
import sys

from api_budget import read
from api_trial import WORK
from gui_queue import need, source_ok, slot, LIVE
from recovery import Chain, fingerprint, hash_file


def compact(text):
    return re.sub(r"[\W_]", "", text).casefold()


def locate(source,pages):
    # Require one unique match. PDF line breaks and discretionary hyphens
    # are not reliable anchors. Never turn the unit number into a page guess.
    parts=sorted((compact(s) for s in re.split(r"\{[^{}]*\}",source)),key=len,reverse=True)
    for part in parts:
        if len(part)<8:
            break
        for snippet in (part[:60],part[-60:],part[:24]):
            hits=[n for n,page in enumerate(pages,1) if snippet in page]
            if len(hits)==1:
                return hits[0]
    return 0


def archive(row):
    # Store immutable layout references only. The PDFs already have their own folders.
    if row.get("partialReading") or row["state"]=="complete":
        row.setdefault("older",[]).append({k:row.get(k) for k in ("partialReading","layout","readback","state")})


def packet(j):
    import pymupdf
    from delivery import reviewed_layout
    from retained import snapshot, source_info
    from gui_recovery import prior_inventory
    from run import CACHE,translation_policy
    source_ok(j["config"])
    plan=j["plan"]
    copy=j.get("partialReading")
    pair=bool(copy or j["state"]=="complete")
    need(j.get("started") and not j.get("successor") and (pair or
         (not plan["api"] and j["state"] in ("blocked","frozen"))))
    files={}
    edits={}
    audit=""
    notes={}
    basic=set()
    partial=False
    if pair:
        folder=Path(copy["folder"]).parent if copy else WORK/(j.get("layout") or plan["root"])
        need(folder.parent==WORK and folder.resolve()==folder)
        ids=[copy["readback"]] if copy else sorted(p.name for p in folder.glob("skill-readback-*")
                                                  if (p/"readback-binding.json").is_file())
        need(ids,"没有可验证的双版回读记录。")
        audit=(j.get("readback") or ids[-1]) if not copy else ids[-1]
        reviewed_layout(folder,audit)
        result=read(folder/"result.json")
        need(result["status"]=="REAL_LAYOUT_PRODUCED" and result["source_sha256"]==j["source"])
        if plan["api"]:
            binding=result["api_binding"]
            need(not binding["test_only"] and binding["plan_id"]==plan["planId"])
        else:
            need((copy and read(folder/"choice.json")["parent"]==plan["root"]) or folder.name==plan["root"])
        partial=bool(result.get("partial_translation") or plan.get("retained"))
        for lang,item in result["files"].items():
            path=Path(item["path"])
            need(path.resolve()==path and path.parent==folder/"pdf" and hash_file(path)==item["sha256"])
            files[lang]=dict(path=str(path),digest=item["sha256"])
        logical=read(folder/("collection.json" if plan["api"] else "approved-plan.json"))["logical"]
        targets=read(folder/"reviewed.json")
        for finding in read(folder/"document-term-audit.json")["findings"]:
            if type(finding.get("unit")) is int:
                notes[1+finding["unit"]]="术语建议"
        edits=copy.get("edits",{}) if copy else {}
        if plan["api"]:
            edits={str(x["unit"]):x["target"] for x in binding.get("offline_edit",{}).get("spec",{}).get("unit_edits",[])}
            for review in binding.get("segment_review",[]):
                notes[review["unit"]]="分段译文"
    if not plan["api"]:
        if not pair:
            info=source_info(plan["root"])
            chain,idx,cfg,approved,terms,missing=snapshot(info)
            logical=approved["logical"]
            rows=prior_inventory(CACHE,WORK,idx,approved,translation_policy(terms,logical,identity=cfg["cache_identity"]))
            targets={s:rows["reviewed"][k] for s,k in zip(logical,approved["keys"]) if k in rows["reviewed"]}
            for item in missing:
                notes[item["unit"]]="未完成"
        else:
            approved=read(folder/"approved-plan.json")
            chain=Chain.locate(WORK,plan["root"])
            idx=read(chain.index)
        for node in idx["nodes"]:
            if "attempts.json" in node["seal"]:
                for row in read(WORK/node["run_id"]/"attempts.json")["entries"]:
                    basic.update(row.get("automatic_keys",[]))
    with pymupdf.open(j["config"]["path"]) as doc:
        pages=[compact(page.get_text()) for page in doc]
    units=[]
    for n,s in enumerate(logical,1):
        key=str(n) if plan["api"] else approved["keys"][n-1]
        label="基础校验" if key in basic else "模型审校"
        if key in edits:
            label="人工修正"
        if s not in targets:
            label="保留英文" if pair else "未完成"
        units.append(dict(hint=notes.get(n,"") if n in notes and notes[n]!=label else "",number=n,key=key,page=locate(s,pages),source=s,target=targets.get(s,""),label=label))
    need(len(units)==plan["units"])
    token=fingerprint([j["id"],j["source"],plan["planId"],audit,files,units])
    return dict(binding=token,audit=audit,files=files,units=units,partial=partial,edits=edits)


def api_edit(queue,p,j,edits):
    import api_workflow as api
    task,state,record,source=api.open_task(WORK,j["plan"]["root"],readonly=True)
    need(state.plan["plan_id"]==j["plan"]["planId"] and not any(state.account.held))
    values=api.approved_values(state)
    binding=api.layout_binding(task,state,values)
    need(not binding["test_only"])
    spec={k:binding[k] for k in ("root","chain","plan_id","tail","reviewed_sha256")}
    changes=[]
    for n,s in enumerate(values,1):
        if str(n) in edits and edits[str(n)]!=values[s]:
            changes.append(dict(unit=n,source_sha256=fingerprint([s]),previous_sha256=fingerprint([values[s]]),
                                target=edits[str(n)],rationale="用户在语义审核页面逐项修正"))
    need(changes,"译文没有变化。")
    spec.update(schema="api-offline-edit-v1",source_sha256=j["source"],unit_edits=changes)
    binding,updated,_=api.proof_snapshot(task,state,record,binding,values,spec)
    folder=api.produce_layout(WORK,task,state,record,source,binding,updated)
    audit=sys.modules["__main__"].independent_check(folder,api.LOW_MEMORY)
    with queue.transaction() as jobs:
        row=queue.find(jobs,p["ticket"])
        archive(row)
        row.update(layout=folder.name,readback=audit.name)


def review(queue,p):
    with queue.transaction() as jobs:
        j=queue.find(jobs,p["ticket"])
        need(j["origin"]==p["origin"] and j["config"]==p["config"])
    original=packet(j)
    if p["op"]=="review":
        return original
    edit=p["edit"]
    need(edit["binding"]==original["binding"],"审核版本已改变，请重新打开。")
    unit=next((u for u in original["units"] if u["key"]==edit["key"]),None)
    need(unit and unit["target"]!=edit["target"] and isinstance(edit["target"],str),"请先修改本单元译文。")
    edits={**original["edits"],unit["key"]:edit["target"]}
    if j["plan"]["api"]:
        with slot(queue.lock) as free:
            need(free)
            with queue.transaction() as jobs:
                need(not any(row["state"] in (*LIVE,"queued") for row in jobs.values()))
                need(queue.find(jobs,p["ticket"])==j)
            api_edit(queue,p,j,edits)
    else:
        from retained import retain
        offer=retain(queue,dict(p,op="retention-plan",edits=edits))
        retain(queue,dict(p,op="retain",edits=edits,choice=offer["choice"]))
    with queue.transaction() as jobs:
        row=queue.find(jobs,p["ticket"])
    return packet(row)
