"""Read-only recovery assessment for terminal, source-bound personal CLI jobs."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

from service import CodexCandidates, MARKERS, numbers
from recovery import cache_key

from gui_queue import need, Refused
from recovery import (Chain, LIMIT, fingerprint, hash_file, inventory,
                      load_plan, read_json, recovery_document_terms, totals)


class ResumedCandidates(CodexCandidates):
    # Look up candidates under the verified root plan, while the backend
    # continues to require the NEW run ID and approval for every dispatch.
    def key(self, source, context):
        return cache_key(source,context,self.policy,self.journal.plan["identity"])

    def translate(self, sources, context):
        # Finish an interrupted review repair before repairing missing drafts.
        # Only failed keys are in these groups. Other sources use normal cache hits.
        by_key={self.key(s,context):s for s in sources}
        pending=getattr(self,"pending_repairs",{})
        accepted,failed={},{}
        for stage in ("reviewed","drafts",None):
            group=[s for k,s in by_key.items() if pending.get(k,{}).get("stage")==stage]
            if not group:
                continue
            self.repair_stage=stage
            result,errors=super().translate(group,context)
            accepted.update(result)
            failed.update(errors)
        return {s:accepted[s] for s in sources if s in accepted},failed

    def repair_feedback(self,sources,context,stage):
        if self.repair_stage!=stage:
            return None
        return [self.pending_repairs[self.key(s,context)]["feedback"] for s in sources]


def read(path):
    return read_json(path, LIMIT)


def same_cli(old, new):
    # A new launch must have its own contract and run ID. All model, source,
    # installation, home and protocol fields must still match.
    changing = {"root_run_id","paper_contract_sha256"}
    need(all(old[k]!=new[k] for k in changing)
         and {k:v for k,v in old.items() if k not in changing}
             == {k:v for k,v in new.items() if k not in changing},
         "来源、模型、CLI 安装或账户目录绑定已变化，无法沿用旧缓存。")


def repair_records(work,index,plan,rows):
    """Reconstruct outstanding feedback from the sealed ledger, never from untrusted candidate text."""
    pending={}
    source=dict(zip(plan["keys"],plan["logical"],strict=True))
    for node in index["nodes"]:
        folder=work/node["run_id"]
        if "attempts.json" not in node["seal"]:
            continue
        evidence={}
        if "model-events.jsonl" in node["seal"]:
            with (folder/"model-events.jsonl").open(encoding="utf8") as stream:
                for line in stream:
                    event=json.loads(line)
                    if "validation_error" in event:
                        evidence[event["key"],event["stage"],event["repair"]]=event
        for attempt in read(folder/"attempts.json")["entries"]:
            stage=attempt["stage"].removeprefix("repair_")
            repair=attempt["stage"].startswith("repair_")
            need(stage in ("drafts","reviewed") and 1<=attempt["batch"]<=len(plan["batches"]))
            batch=plan["batches"][attempt["batch"]-1]
            if repair:
                need(all(k in rows[stage] or pending.get(k,{}).get("stage")==stage
                         for k in attempt["keys"]),"定修请求缺少先前的拒绝证据。")
            need(attempt["keys"]==[k for k in batch if k in attempt["keys"]])
            for key in attempt.get("rejected_keys",[]):
                need(key in attempt["keys"] and attempt["state"]=="provider_completed")
                if key in rows[stage]:
                    continue
                event=evidence.get((key,stage,repair))
                need(event and event["source"]==source[key] and event["validation_error"],
                     "拒绝原因与原单元无法对应，保留现场。")
                detail=dict(reason=event["validation_error"],
                            expected_numbers=sorted(numbers(source[key],MARKERS.pattern).items()))
                if event.get("identifier_differences"):
                    detail["identifier_differences"]=event["identifier_differences"]
                pending[key]=dict(stage=stage,feedback=detail)
    for key,records in rows["rejected"].items():
        need(len(records)==1 and key in pending and records[0]==[
            pending[key]["stage"],pending[key]["feedback"]["reason"]],
            "缓存拒绝记录缺少对应的封存证据。")
    for key,item in pending.items():
        need(key not in rows["reviewed"] and (item["stage"]=="reviewed")== (key in rows["drafts"]),
             "待修阶段与已通过的缓存冲突。")
    return pending


def prior_inventory(default,work,index,plan,policy):
    # The original cache is never edited to release a rejection. Each repair
    # successor owns a separate snapshot of just the validated positives.
    groups={}
    for node in index["nodes"]:
        if "checkpoint.json" not in node["seal"]:
            continue
        folder=work/node["run_id"]
        path=folder/"cli-repair.sqlite3" if node["identity"]["config"].get("repair_cache") else default
        groups.setdefault(path,[]).append(read(folder/"checkpoint.json"))
    previous=None
    need(groups,"缺少可校验的检查点。")
    for path,checks in groups.items():
        need(path.is_file() and path.resolve()==path,"未找到可验证的翻译缓存。")
        rows=inventory(path,plan,policy,checkpoints=checks)
        saved=checks[-1]["persisted"]
        need(all(set(rows[k])==set(saved[k]) for k in rows),"缓存与最后检查点不符。")
        if previous:
            need(all(previous[k].items()<=rows[k].items() for k in ("drafts","reviewed")),
                 "续译缓存未完整继承已通过的单元。")
        previous=rows
    return rows


def seed_cache(folder,rows):
    path=folder/"cli-repair.sqlite3"
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db,db:
        for table in ("drafts","reviewed"):
            db.execute(f"CREATE TABLE {table}(key TEXT PRIMARY KEY,target TEXT NOT NULL)")
            db.executemany(f"INSERT INTO {table} VALUES(?,?)",rows[table].items())
        db.execute("CREATE TABLE rejected(key TEXT,stage TEXT,reason TEXT,PRIMARY KEY(key,stage))")
    return path


def remaining(plan, rows, usage, limit, pending=None):
    reviewed, drafted = set(rows["reviewed"]), set(rows["drafts"])
    pending=pending or {}
    need(set(rows["rejected"])<=set(pending) and reviewed<=drafted<=set(plan["keys"]),
         "拒绝证据不完整或缓存不匹配。")
    phases=[]
    repairs=[]
    for n,batch in enumerate(plan["batches"],1):
        for stage in ("reviewed","drafts"):
            keys=[k for k in batch if pending.get(k,{}).get("stage")==stage]
            if keys:
                phases.append((n,"repair_"+stage))
                repairs.append(dict(batch=n,stage=stage,keys=keys,
                                    reasons=[pending[k]["feedback"]["reason"] for k in keys]))
                if stage=="drafts":
                    phases.append((n,"reviewed"))
        normal=set(batch)-pending.keys()
        phases.extend((n,s) for s,done in (("drafts",drafted),("reviewed",reviewed)) if normal-done)
    n,phase = phases[0] if phases else (0,"layout")
    return dict(reviewed=len(reviewed),drafts=len(drafted),remaining=len(plan["keys"])-len(reviewed),
                batch=n,phase=phase,expected=len(phases),limit=limit,prior=usage,repairs=repairs)


def exited(receipt):
    return (not receipt["remaining_at_job_close"] and not receipt["members_after_root_exit"]
            and receipt["exit_code"] is not None and not receipt["error"])


def terminal_cli(work,j):
    # A damaged cache must block this paper, not every independent CLI job.
    try:
        name=j["plan"]["root"]
        if (j["plan"]["api"] or not j.get("started") or j["receipt"]["run"]!=j["run"]
                or j["state"] not in ("blocked","frozen") or j["receipt"]["state"]!=j["state"]):
            return False
        chain=Chain.locate(work,name)
        node=chain.head(read(chain.index),name)
        receipt=work/name/"run-receipt.json"
        return (node["outcome"]=="interrupted" and node["seal"]["run-receipt.json"]==hash_file(receipt)
                and node["identity"]["config"]["cache_identity"]["source_sha256"]==j["source"]
                and exited(read(receipt)))
    except (OSError,ValueError,KeyError,TypeError,IndexError):
        return False


def assess(work, name, *, layout=False):
    """Never acquire a write lock, repair a seal, or synthesize a usage record."""
    from run import CACHE, translation_policy
    from personal_cli import BACKEND

    chain=Chain.locate(work,name)
    index=read(chain.index)
    tail=chain.head(index,name,layout_repair=layout)
    need(tail["outcome"]==("layout_ready" if layout else "interrupted") and all(n["seal"] for n in index["nodes"]),
         "中断现场尚未封存，禁止重复运行。")
    need(chain.verify(sealed_run=name)==tail)
    cfg=tail["identity"]["config"]
    owner=cfg["cache_identity"]
    root=index["nodes"][0]
    paper=root["identity"]["config"]["paper_contract"]
    need(owner["backend"]==BACKEND and owner["root_run_id"]==chain.root
         and owner["paper_contract_sha256"]==fingerprint(paper) and not cfg.get("bound_regions"))
    need(hash_file(chain.source(root["identity"]))==owner["source_sha256"]
         ==hash_file(Path(cfg["source_path"])),"原文或输入快照已变化，不能续译。")
    policy=translation_policy(*recovery_document_terms(chain,index,cfg),identity=owner)
    plan=load_plan(chain.plan_folder(index),policy,owner)
    need(chain.wire_order(index,plan,online=False) and paper["scope"]["batches"]==list(map(len,plan["batches"])))
    checkpoints=[]
    for node in index["nodes"]:
        folder=work/node["run_id"]
        need((node==tail or node["outcome"]=="interrupted") and "run-receipt.json" in node["seal"])
        receipt=read(folder/"run-receipt.json")
        need(exited(receipt),
             "无法确认旧执行进程已退出，暂不允许恢复。")
        if "attempts.json" not in node["seal"]:
            need("checkpoint.json" not in node["seal"] and checkpoints)
            continue
        attempts=read(folder/"attempts.json")["entries"]
        cp=read(folder/"checkpoint.json")
        need(cp["ordered_keys"]==plan["keys"] and cp["batches"]==plan["batches"]
             and cp["current"]==(attempts[-1] if attempts else None) and cp["usage"]==totals(attempts)
             and all(a["state"] not in ("prepared","in_flight") for a in attempts),
             "请求流水和检查点不一致，或仍有在途请求。")
        if "translation-usage.json" in node["seal"]:
            measured=read(folder/"translation-usage.json")
            need(all(measured.get(k)==v for k,v in cp["usage"].items()),"历史用量与流水不一致。")
        checkpoints.append(cp)
    need(checkpoints and CACHE.is_file(),"未找到可验证的翻译缓存。")
    try:
        rows=prior_inventory(CACHE,work,index,plan,policy)
    except ValueError:
        raise Refused("缓存内容与封存检查点不符，当前论文禁止重新派发。") from None
    saved=checkpoints[-1]["persisted"]
    need(all(set(rows[k])==set(saved[k]) for k in rows),"缓存与最后检查点不符。")
    usage=chain.previous(index)
    need(usage==checkpoints[-1]["chain_usage"],"历史用量与链路累计值不一致。")
    from personal_cli import TRIAL_DISPATCH_LIMIT
    limit=TRIAL_DISPATCH_LIMIT*len(plan["batches"])
    summary=remaining(plan,rows,usage,limit,repair_records(work,index,plan,rows))
    return dict(summary,parent=name,root=chain.root,seal=fingerprint(index),plan=plan["plan_id"],
                scope=plan["scope"],model=owner["model"],effort=owner["reasoning_effort"],
                source=owner["source_sha256"],optimize=paper["optimize_pdf"])


def inspect_job(work, j):
    need(j.get("started") and j["state"] in ("frozen","blocked") and not j["plan"]["api"]
         and j["receipt"]["run"]==j["run"] and j["receipt"]["state"]==j["state"],
         "没有可核对的 CLI 中断回执。")
    p=j["plan"]
    try:
        info=assess(work,p["root"])
        prior=p.get("resume",{}).get("prior",{}).get("model_calls",0)
        need(info["prior"]["model_calls"]==prior+j["calls"] and info["source"]==j["source"]
             and info["scope"]==p["scope"] and info["model"]==p["model"] and info["effort"]==p["effort"]
             and info["optimize"]==p["optimize"] and p["limits"][0]==info["limit"],
             "累计请求或来源、配置与原计划不匹配。")
        return info
    except Refused:
        raise
    except Exception as exc:
        raise Refused("中断证据、术语计划或缓存校验失败，已保留现场。"+type(exc).__name__) from None


def capacity(info):
    need(info["prior"]["model_calls"]+info["expected"]<=info["limit"],
         "累计派发上限不足以完成余下批次，禁止续译。")


def before_send(folder, info, entry):
    # Even if a cached value disappears after approval, do not re-send it.
    cp=read(folder/"checkpoint.json")
    need(cp["plan_id"]==info["plan"] and cp["current"]==entry)
    batch=cp["batches"][entry["batch"]-1]
    keys=entry["keys"]
    stage=entry["stage"].removeprefix("repair_")
    need(keys and keys==[k for k in batch if k in keys]
         and not set(keys).intersection(cp["persisted"][stage])
         and (stage!="reviewed" or set(keys)<=cp["persisted"]["drafts"].keys()),
         "该请求重复使用已完成单元或缺少已验证草稿。")
