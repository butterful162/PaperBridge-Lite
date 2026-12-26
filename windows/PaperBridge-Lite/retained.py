"""Explicit partial reading copy. No translation backend, grant or settlement."""
import json
import product_paths as _pb
from pathlib import Path
import re
import sys
from uuid import uuid4

from diagnostics import atomic_json
from gui_queue import need, source_ok, slot, LIVE
from gui_recovery import read, assess, prior_inventory, repair_records
from recovery import Chain, fingerprint, hash_file, loopback_only, recovery_document_terms
from paperbridge.daily.resources import LOW_MEMORY, supervise

APP=Path(__file__).resolve().parent
WORK=_pb.WORK


def choices(plan,rows,pending):
    missing=set(plan["keys"])-rows["reviewed"].keys()
    need(pending.keys()<=missing and missing<=set(plan["keys"]),"缺口与已通过缓存冲突。")
    return [dict(unit=i,key=k,source_sha256=fingerprint(s),
                 stage=pending[k]["stage"] if k in pending else ("reviewed" if k in rows["drafts"] else "drafts"),
                 reason=pending[k]["feedback"]["reason"] if k in pending else
                        ("待审校" if k in rows["drafts"] else "未翻译"))
            for i,(k,s) in enumerate(zip(plan["keys"],plan["logical"],strict=True),1) if k in missing]


def verify_choice(plan,rows,pending,originals,edits):
    need([u for u in choices(plan,rows,pending) if u["key"] not in edits]==originals,"原文保留范围已变化，请重新核对。")


def source_info(parent):
    from recovery import outcome
    return assess(WORK,parent,layout=outcome(WORK/parent)=="layout_ready")


def checked_edits(plan,policy,edits):
    from service import validate
    from adapter import AdapterError
    need(isinstance(edits,dict) and edits.keys()<=set(plan["keys"]))
    for key,target in edits.items():
        source=plan["logical"][plan["keys"].index(key)]
        need(isinstance(target,str) and target.strip() and len(target)<=30000
             and not re.search(r"@@KEEP_|[\r\n]|<[^>]+>",target)
             and re.search(r"[一-鿿]",target),"请输入中文译文，原样保留公式标记。")
        try:
            validate(source,target)
            need(policy.identifiers_match(source,target),"专名或指标缩写与原文不符。")
            policy.validate_reviewed_terms(source,target)
        except AdapterError as e:
            from gui_queue import Refused
            raise Refused("请核对数字、术语和保护标记。"+e.code) from None
    return edits


def snapshot(info,edits=None):
    import run
    chain=Chain.locate(WORK,info["parent"])
    idx=read(chain.index)
    need(fingerprint(idx)==info["seal"])
    cfg=idx["nodes"][-1]["identity"]["config"]
    terms,logical=recovery_document_terms(chain,idx,cfg)
    policy=run.translation_policy(terms,logical,identity=cfg["cache_identity"])
    plan=read(chain.plan_folder(idx)/"approved-plan.json")
    rows=prior_inventory(run.CACHE,WORK,idx,plan,policy)
    original=choices(plan,rows,repair_records(WORK,idx,plan,rows))
    checked_edits(plan,policy,edits or {})
    return chain,idx,cfg,plan,terms,[u for u in original if u["key"] not in (edits or {})]


def retain(queue,p):
    import api_workflow
    with slot(queue.lock) as free:
        need(free,"执行位忙，请等待当前任务结束。")
        with queue.transaction() as jobs:
            j=queue.find(jobs,p["ticket"])
            need(not j.get("successor") and j["config"]==p["config"] and j["origin"]==p["origin"]
                 and not any(row["state"] in (*LIVE,"queued") for row in jobs.values()))
            source_ok(j["config"])
        need(not j["plan"]["api"] and j.get("started") and j["state"] in ("blocked","frozen","complete"))
        info=source_info(j["plan"]["root"])
        need(info["source"]==j["source"] and info["scope"]==j["plan"]["scope"])
        edits=p.get("edits") or {}
        chain,idx,cfg,plan,terms,original=snapshot(info,edits)
        need(info["reviewed"] or edits,"尚无可复用译文。")
        choice=dict(edits=edits,parent=info["parent"],seal=info["seal"],plan=info["plan"],originals=original,
                    typesetter=hash_file(APP/"live.py"))
        if p["op"]=="retention-plan":
            return dict(choice=choice,reviewed=info["reviewed"],
                        units=[dict(number=u["unit"],snippet=plan["logical"][u["unit"]-1][:125],
                                    reason=u["reason"]) for u in original])
        need(p["op"]=="retain" and p["choice"]==choice,"保留范围或现场已改变。")
        # An interrupted independent readback can be retried on the exact sealed pair.
        for prior in WORK.glob("partial-*"):
            if (re.fullmatch("partial-[0-9a-f]{16}",prior.name) and prior.resolve()==prior
                    and (prior/"result.json").is_file() and (prior/"chain.json").is_file()
                    and (prior/"choice.json").is_file() and read(prior/"choice.json")==choice
                    and not (prior/"partial-reading.json").exists()):
                node=Chain(WORK,prior.name).verify(sealed_run=prior.name)
                if (node["outcome"]=="layout_ready" and node["identity"]["config"]["partial_choice"]==choice
                        and read(prior/"run-receipt.json")["tree_limits_bytes"]==LOW_MEMORY.evidence()["tree_limits_bytes"]):
                    return check_pair(queue,p,info,original,prior)
        folder=WORK/("partial-"+uuid4().hex[:16])
        folder.mkdir()
        receipt=folder/"choice.json"
        atomic_json(receipt,choice)
        command=[sys._base_executable,"-B","-X","utf8",str(APP/"retained.py"),folder.name,hash_file(receipt)]
        from recovery import worker_status
        layout=Chain(WORK,folder.name)
        with layout.locked(create=True):
            config=dict(cfg,online=False,partial_choice=choice)
            config.pop("pdf_optimization",None)
            index=layout.begin(folder,config)
            atomic_json(folder/"recovery-preflight.json",dict(plan_id=info["plan"],reviewed=info["reviewed"],
                        drafts=info["drafts"],missing=info["remaining"],retained=original))
            ok=supervise(folder,command,target=APP,resource=LOW_MEMORY,deadline=1800,worker_env=api_workflow.worker_env())
            worker_status(folder,"partial_layout_ready" if ok else "interrupted",previous=info["prior"])
            layout.finish(index,folder)
        need(ok,"本地排版未完成，原任务不变。诊断目录 "+folder.name)
        return check_pair(queue,p,info,original,folder)


def check_pair(queue,p,info,original,folder):
    result=read(folder/"result.json")
    need(result.get("retained_units",[])==original and result["real_model_calls"]==0
         and read(folder/"attempts.json")["entries"]==[] and source_info(info["parent"])==info)
    try:
        audit=sys.modules["__main__"].independent_check(folder,LOW_MEMORY)
    except (OSError,ValueError,RuntimeError) as exc:
        from gui_queue import Refused
        raise Refused("独立回读未通过，未交付。请核对 "+folder.name+" 的回读记录。") from exc
    record=dict(partial=bool(result.get("partial_translation")),edits=read(folder/"choice.json")["edits"],folder=str(folder/"pdf"),readback=audit.name,reviewed=info["reviewed"],originals=original)
    atomic_json(folder/"partial-reading.json",record)
    with queue.transaction() as jobs:
        current=queue.find(jobs,p["ticket"])
        need(not current.get("successor"))
        from gui_review import archive
        archive(current)
        current["partialReading"]=record
    return record


def notice(units):
    numbers=", ".join(str(u["unit"]) for u in units)
    return "Partial translation  |  Original English retained: unit "+(numbers if len(numbers)<44 else f"count {len(units)}")


def mark_partial(doc,units,whole,plans):
    import pymupdf as pdf
    text=notice(units)
    for page in doc:
        if page.number+1 in whole:
            continue
        w,h=page.rect.width,page.rect.height
        size=min(9,(w-50)/pdf.get_text_length(text,fontsize=1))
        if size<7:
            continue
        for y in (h-27,27,h-46,46):
            box=pdf.Rect(19,y-13,w-19,y+5)
            if any(box.intersects(rect) for _,rect,_ in plans.get(page.number+1,())):
                continue
            if any(box.intersects(link["from"]) for link in page.get_links()):
                continue
            pix=page.get_pixmap(clip=box,colorspace=pdf.csGRAY)
            if min(pix.samples,default=0)<250:
                continue
            page.insert_text((25,y),text,fontsize=size,color=(.22,.30,.42))
            return
    raise ValueError("No safe margin for partial-translation notice")


def inspect_originals(folder,data,reviewed,original,zh,dual):
    from service import validate
    items=data["retained_units"]
    plan=read(folder/"approved-plan.json")
    choice=read(folder/"choice.json")
    need(choice["originals"]==items and choice["plan"]==plan["plan_id"])
    info=source_info(choice["parent"])
    need(info["seal"]==choice["seal"])
    chain,idx,cfg,approved,terms,selection=snapshot(info,choice["edits"])
    need(plan==approved and selection==items)
    head=read(WORK/choice["parent"]/"checkpoint.json")
    cp=read(folder/"checkpoint.json")["persisted"]["reviewed"]
    need(cp==head["persisted"]["reviewed"])
    expected=dict(cp)
    expected.update({k:fingerprint(v) for k,v in choice["edits"].items()})
    need({k:fingerprint(reviewed[s]) for s,k in zip(plan["logical"],plan["keys"],strict=True)
          if s in reviewed}==expected)
    def clean(s):
        return re.sub(r"[\W_]","",s).casefold()
    pages=[clean(page.get_text()) for page in zh]
    right=[clean(p.get_text(clip=(p.rect.width/2,0,p.rect.width,p.rect.height))) for p in dual]
    need(any(clean(notice(items)) in a and clean(notice(items)) in b for a,b in zip(pages,right)))
    proof=[]
    for item in items:
        text=plan["logical"][item["unit"]-1]
        need(text not in reviewed)
        validate(text,text)
        spans=[clean(s) for s in re.split(r"\{(?:v\d+|paperbridge_join)\}",text) if clean(s)]
        def found(page):
            pos=0
            for span in spans:
                i=page.find(span,pos)
                if i<0:
                    return False
                pos=i+len(span)
            return True
        matches=[i for i,(a,b) in enumerate(zip(pages,right),1) if spans and found(a) and found(b)]
        need(matches,"保留单元在双版中未完整检出。")
        proof.append(dict(unit=item["unit"],pages=matches,spans=len(spans)))
        reviewed[text]=text  # In-memory expected layout map only.
    return proof


def worker():
    import run
    def offline(event,args):
        if event in ("subprocess.Popen","os.system"):
            raise PermissionError("Offline typesetting only")
    sys.addaudithook(offline)
    name,digest=sys.argv[1:]
    need(re.fullmatch("partial-[0-9a-f]{16}",name))
    folder=WORK/name
    receipt=folder/"choice.json"
    need(receipt.resolve()==receipt and hash_file(receipt)==digest)
    choice=read(receipt)
    from recovery import exclusive
    with exclusive(folder/".worker.lock",create=False),loopback_only():
        identity=Chain(WORK,name).worker_identity(folder)
        need(identity["config"]["partial_choice"]==choice and identity["config"]["online"] is False)
        info=source_info(choice["parent"])
        chain,idx,cfg,plan,terms,units=snapshot(info,choice["edits"])
        need(info["seal"]==choice["seal"] and info["plan"]==choice["plan"] and units==choice["originals"])
        cfg=dict(cfg,online=False,manual_edits=choice["edits"],originals=units,repair_cache=True,ancestor_index=idx,wire_plan=plan,
                 wire_witness=chain.wire_order(idx,plan,online=False),expected_plan=info["plan"],
                 document_terms=terms,prior_usage=info["prior"],checkpoints=[])
        run.run(chain.source(idx["nodes"][0]["identity"]),None,folder,live=True,subscription=None,
                repairs=cfg["repairs"],recovery=cfg,resource=LOW_MEMORY)
        need(read(folder/"attempts.json")["entries"]==[])


if __name__=="__main__":
    worker()
