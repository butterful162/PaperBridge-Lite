"""Personal API workflow. No credentials in the document worker or its input."""
from pathlib import Path
import os
import sys

HERE = Path(__file__).resolve().parent
if __name__=="__main__":
    sys.path[:0] = [str(HERE),str(HERE.parent)]
    from personal_runtime import packages
    sys.path.append(str(packages()))

import argparse
from decimal import Decimal
import re
import shutil
import sqlite3
import time
from uuid import uuid4

from adapter import AdapterError
from api_backend import encode, instructions, plan_batches
import product_paths as _pb
from api_budget import activity, paid, local, effective, Task, BLOCK_HINTS, UID, charge, check, limits, once, read
import api_price as prices
from api_price import price_for
import api_trial as trial
import api_authorization as standard
from api_console import console, read_key, ConsoleError
from api_plan import BACKEND, CAPABILITIES, REQUEST_SECONDS, SAMPLE_SECONDS, approved_plan, configuration, validate_proxy
from delivery import hold_path, ordinary, output_path, validate_run_id
from diagnostics import atomic_json
from paperbridge.daily.resources import DEFAULT, LOW_MEMORY, RESOURCE_MODES, supervise
from personal_runtime import packages
from api_trial import runtime
from recovery import Chain, exclusive, hash_file, run_path
from run import PDF_OPTIMIZATION, read_bound_regions, translation_policy
from service import fingerprint, formula_mode, RATIO_TEMPLATE, RATIO_POLICY, ratio_blocks

WORK = _pb.WORK
FROZEN = "生产联网已冻结，未申领授权、预留费用或解密凭据。可执行 status 或在缓存齐备后执行 resume。"


class Stop(ValueError):
    """Only fixed, non-sensitive descriptions may be presented on the terminal."""


def worker_env():
    system = os.environ["SYSTEMROOT"]
    home = str(_pb.HOME)
    return dict(SYSTEMROOT=system, WINDIR=system, USERPROFILE=home, HOME=home,
                PATH=os.pathsep.join([str(Path(system)/"System32"),system,str(Path(sys._base_executable).parent)]),
                NO_PROXY="127.0.0.1,localhost", PYTHONPATH=os.pathsep.join([str(packages()),str(HERE.parent)]),
                HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                APPDATA=home, LOCALAPPDATA=home)


def route(value):
    if value=="direct":
        return value
    if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}",value):
        raise Stop("连接仅支持 direct 或明确的 127.0.0.1:端口。")
    host,port = value.split(":")
    proxy = [host,int(port)]
    validate_proxy(proxy,list)
    return {"connect":proxy}


def micros(value):
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?",value) or Decimal(value)<=0:
        raise Stop("请输入正金额，最多六位小数。")
    return int(Decimal(value)*1_000_000)


def document_job(folder,job,resource):
    path = folder/"layout-input.json"
    atomic_json(path,job)
    command = [sys._base_executable,"-I","-B","-X","utf8",str(HERE/"api_layout.py"),str(folder),hash_file(path)]
    if not supervise(folder,command,target=HERE,resource=resource,deadline=3600,worker_env=worker_env()):
        raise Stop("PDF 离线处理失败，请检查本次任务的资源与排版回执。")
    if read(folder/"scope.json")["safety"]["status"]!="SCOPE_SAFE":
        raise Stop("SCOPE_BLOCKED，保护范围未通过，禁止派发。请核查 scope.json。")
    check(read(path)==job and hash_file(Path(job["source"]))==job["source_sha256"])
    return read(folder/"collection.json")


def local_file(value):
    from contextlib import ExitStack
    from delivery import pinned_prefix
    path = output_path(value)
    with ExitStack() as stack:
        base,tail = pinned_prefix(stack,path.parent)
        check(not tail and base==path.parent)
        ordinary(path)
    return path


def prepare(work,args):
    transport = route(args.route)
    cost = micros(args.max_cost)
    provider = args.provider
    model = args.model or ("deepseek-flash" if provider=="deepseek" else "gpt-5-mini")
    thinking = args.thinking or ("disabled" if provider=="deepseek" else "high")
    cap = CAPABILITIES.get((provider,model))
    if not cap or thinking not in cap.thinking or not 0<args.output_limit<=cap.max_output:
        raise Stop("模型、推理档位或输出上限不在本地能力表中。")
    check(args.max_tokens>0 and args.seconds>0 and args.epoch>0 and (args.slot or args.epoch==1)
          and (not args.slot or UID.fullmatch(args.slot)))
    if args.first_sample and ((provider,model,thinking,args.output_limit,args.seconds) !=
                              ("deepseek","deepseek-flash","disabled",512,SAMPLE_SECONDS)
                              or (args.max_requests,args.max_tokens,cost) != (2,30000,50000)
                              or not args.low_memory or args.optimize_pdf or args.protect_regions):
        raise Stop("首次小样限 DeepSeek Flash 非思考、低内存、512 输出、2 次、30000 Token、0.05 元、总计 900 秒，单请求限 180 秒。")
    resource = LOW_MEMORY if args.low_memory else DEFAULT
    supplemental = work==trial.WORK/trial.SECOND
    if supplemental:
        trial.supplement_ready()
        check(args.first_sample and transport=="direct" and args.slot
              and read(work/".recovery/enrollment.json")==trial.enrollment(work,args.slot,args.epoch))
    root = trial.SECOND_ROOT if supplemental else "api-"+uuid4().hex[:16]
    scan = run_path(work,root+"-scan")
    original = local_file(args.source)
    check(original.suffix.lower()==".pdf" and ".api-slots" not in original.as_posix().lower().split("/"))
    if supplemental:
        check(original.name=="Synthetic.pdf" and hash_file(original)==trial.PDF)
    scan.mkdir()
    print(f"零模型采集 {scan}",flush=True)
    (scan/"input").mkdir()
    source = scan/"input"/original.name
    with hold_path(original):
        shutil.copyfile(original,source)
        digest = hash_file(original)
        check(hash_file(source)==digest and (not supplemental or digest==trial.PDF))
    regions = read_bound_regions(local_file(args.protect_regions),source) if args.protect_regions else []
    job = dict(source=str(source),source_sha256=digest,regions=regions,resource=resource.name)
    record = document_job(scan,job,resource)
    check(read(scan/"translation-usage.json")["model_calls"]==0)
    policy = translation_policy(record["terms"],record["logical"])
    segmented = provider=="deepseek" and not args.first_sample
    if segmented and any(ratio_blocks(text,RATIO_POLICY) for text in record["logical"]):
        segmented = RATIO_TEMPLATE
    config = configuration(root,provider,model,args.output_limit,thinking,instructions(policy),policy,
                           segmented=segmented,deep=getattr(args,"deep",False))
    record["filename"] = source.name
    record["slot_assigned"] = bool(args.slot)
    partition = plan_batches(record,config,policy,compact="segments" in config)
    from api_closure import predecessor
    prior = predecessor(work,digest)
    if prior:
        check(args.slot and not args.first_sample and provider=="deepseek")
        partition["predecessor"] = prior
    deadline = int(time.time())+args.seconds
    try:
        price = price_for(provider,model,deadline)
    except ValueError:
        raise Stop("缺少当前有效价表，请复核价格后再预检。") from None
    from api_plan import request_limit
    plan = approved_plan(partition,runtime=runtime(),resource=resource.name,optimize=args.optimize_pdf,
                         transport=transport,price_sha256=fingerprint(price),currency=price["currency"],
                         max_requests=args.max_requests if args.max_requests is not None else request_limit(partition,"segments" in config),
                         max_tokens=args.max_tokens,max_cost_micros=cost,deadline=deadline,request_seconds=getattr(args,"request_seconds",None),first_sample=args.first_sample,
                         sample_start=deadline-args.seconds if args.first_sample else None,retries=int("segments" in config),unit_mode="segments" in config)
    task = Task(work,root,policy)
    task.create(plan,record,config,price,args.slot or uuid4().hex,args.epoch)
    summary = describe(*open_task(work,root))
    atomic_json(scan/"preflight.json",summary)
    return summary


def open_task(work,root,*,readonly=False):
    validate_run_id(root)
    check(re.fullmatch("api-[0-9a-f]{16}",root))
    record = read(run_path(work,root)/"api-source.json")
    task = Task(work,root,translation_policy(record["terms"],record["logical"]))
    with exclusive(task.chain.lock,create=False):
        state = task._load(readonly=readonly)
        check(fingerprint(record)==state.plan["identity"]["artifact_sha256"])
        check(record["filename"]==Path(record["filename"]).name)
        source = run_path(work,root+"-scan")/"input"/record["filename"]
        check(hash_file(source)==record["source_sha256"])
        partition = plan_batches(record,state.profile,task.policy,compact=bool(state.plan["retries"]))
        check(all(state.plan[k]==v for k,v in partition.items()))
    return task,state,record,source


def describe(task,state,record,source,*,extra=False):
    plan,cfg,price = state.plan,state.profile,state.price
    unit_mode = local(state.quality) or plan.get("unit_mode",False)
    adaptive = unit_mode or plan["retries"] or (paid(state.quality) and state.quality["kind"]=="paid-replacement-v2")
    account = state.account
    blocks = list(account.blocks)
    complete = not any(state.pending.values())
    from api_closure import lineage, owner, paths
    work,chain = task.chain.work,state.index["chain_id"]
    marker,_,_ = paths(work,record["source_sha256"])
    history,_,_ = lineage(work,record["source_sha256"])
    sibling = marker.exists() and marker.read_bytes()!=chain.encode("ascii")
    hints = [BLOCK_HINTS[key] for key in blocks]
    archived = next((i for i,p in enumerate(history) if p["chain"]==chain),None)
    if archived is not None:
        history = history[:archived]
        sibling = True
        hints.append("本链已永久结案，禁止取消、继续或交付。")
    elif "predecessor" in plan:
        owner(work,plan,chain)
        sibling = False
    elif history:
        sibling = True
    previous = {}
    if "predecessor" in plan:
        prev = plan["predecessor"]
        check(history and fingerprint(history[-1])==fingerprint(prev))
        spent = prev["spent"]
        total = [sum(p["spent"][i] for p in history) for i in range(3)]
        previous = dict(previous_spent=spent,historical_spent=total)
        hints.append(f'上一代 {prev["root"]} 永久结案 {prev["close"]}，已用 {spent[0]} 次、{spent[1]} Token、'
                     f'{spent[2]/1e6:.6f} 元。同源历史 {len(history)} 代累计 {total[0]} 次、{total[1]} Token、'
                     f'{total[2]/1e6:.6f} 元。')
        if paid(state.quality):
            hints.append("本代后继席位已绑定。续作沿用本代缓存及累计预算，不继承前代缓存或授权。")
        elif archived is None:
            hints.append(f'新预算独立，同源风险合计 {(total[2]+plan["max_cost_micros"])/1e6:.6f} 元。'
                         '首次 SEND 同意绑定唯一新根，不继承缓存、余额或额外修订权。')
    if sibling and archived is None:
        hints.append("同源其他链存在未决标记，禁止另起任务绕过。")
    retired = prices.reviewed(price) and not prices.current(price,time.time())
    if retired:
        hints.append("此价表仅供原任务核账，禁止新派发。完整合格缓存仍可离线恢复。")
    sample = plan.get("first_sample",False)
    if task.chain.root==trial.SECOND_ROOT:
        hints.append("独立补充小样 supplement-401。首次任务仍冻结 0.017146 元，本次另限 0.05 元。")
    if sample:
        label = "补充小样" if task.chain.root==trial.SECOND_ROOT else "首次小样"
        hints.append(label+"仅允许整批草稿一次、整批审校一次。失败即停，禁止修订或重发。")
    from api_estimate import workloads
    normal,worst = workloads(record,plan,cfg,task.policy,price,state.pending,state.quality,
                             adaptive=adaptive,unit_mode=unit_mode,extra=extra)
    if adaptive:
        hints.append("单次最多 10 单元。仅按唯一 ID 保存，草稿或审校格式缺项每项最多缩批补一次。"
                     "定修不加次。最大工作量含补译和定修，三项累计上限优先。")
    if "segments" in cfg:
        from api_backend import encode
        # Empty segments give a lower bound on structured JSON overhead, not a token prediction.
        by_key = dict(zip(plan["keys"],plan["logical"],strict=True))
        shapes = [[1+len(task.policy.carrier_spans(by_key[k],by_key[k])) for k in batch] for batch in plan["batches"]]
        overhead = max((len(encode(dict(items=[dict(id=i,segments=[[j,""] for j in range(n)])
                        for i,n in enumerate(batch)]))) for batch in shapes if max(batch)>1),default=0)
        if overhead:
            hints.append(f"按整批估算，分段定修最大空正文 JSON 框架 {overhead} 字节。输出上限不变，截断即停，交付须逐项复核。")
    if not blocks and complete and not sibling:
        command = "api supplement-401 resume" if task.chain.root==trial.SECOND_ROOT else "api resume"
        hints.append(f"缓存齐备，执行 {command} 即可离线排版。")
    elif not blocks and not sibling and not retired:
        if sample:
            try:
                trial.scope(task.chain.work,task.chain.root)
            except (OSError,ValueError,TypeError,KeyError):
                hints.append("小样不符合限定范围、已消费或已过期，联网冻结。")
            else:
                hints.append("限定直连小样。须通过复核并由本人在原生终端确认 SEND，普通任务须另行授权。")
        else:
            if record["slot_assigned"] and prices.reviewed(price):
                hints.append("普通 DeepSeek 任务仅可申请缺项，须在原生终端由本人确认 SEND。")
    if len(state.index["nodes"])>1 and not complete:
        tail,seal = state.history[-1]
        entries = read(tail/"attempts.json",seal["attempts.json"])["entries"]
        if entries:
            last = entries[-1]
            diagnostic = last.get("diagnostic",{})
            reason = diagnostic.get("error_category")
            if reason=="protocol":
                from diagnostics import safe_api_detail
                detail = safe_api_detail(diagnostic)
                if "protocol_stage" in detail:
                    hints.append("协议失败阶段 "+detail["protocol_stage"]+"。")
                    if "candidate_reason" in detail:
                        hints.append(f'候选下标 {detail.get("first_index","未知")}，原因 {detail["candidate_reason"]}。')
            if reason=="authentication":
                stage = {"drafts":"草稿","reviewed":"审校","repair_drafts":"草稿修订",
                         "repair_reviewed":"审校修订","extra_drafts":"额外草稿修订"}.get(last.get("stage"),"未知")
                status = diagnostic.get("http_status")
                http = f"HTTP {status}" if type(status) is int and 100<=status<=599 else "HTTP 状态码不可用"
                budget = "未决预算预留保持冻结" if account.held[0] else "当前无未决预算预留"
                hints.append(f"{stage}阶段认证失败（{http}）。{budget}，请核对凭据和供应商账单。")
            hints.extend([message for code,message in {
                "request_deadline":"请求已超时，请核对用量后再处理。",
                "cancelled":"请求被取消，请核对是否已发出。",
                "protocol":"响应未通过协议检查，未自动重试。",
                "network":"连接或代理故障，未自动切换线路。",
                "local":"本地检查或受控子进程中断，请核对配置及预算。",
                "rate_limit":"服务端限流，停止派发。"
            }.items() if code==reason])
    if not record["slot_assigned"]:
        hints.append("未绑定凭据槽，仅供预检。")
    if not account.fits(effective(plan,state.quality),[normal["requests"],normal["input_tokens"]+normal["output_tokens"],normal["cost_micros"]]):
        hints.append("常规保守估算超出剩余预算，执行时可能提前停止，禁止自动涨额。")
    if not complete and time.time()<price.get("effective",0):
        hints.append("价表尚未生效，不能派发。")
    if not complete and time.time()>=min(state.deadline,price["expires"]):
        hints.append("授权期限或价表已过期，不能派发。")
    if unit_mode:
        from api_paid import individual
        singles = individual(plan,state.quality)
        hints.append("仅译目标，邻文只读。单独请求单元 "+str([i for i,k in enumerate(plan["keys"],1)
                     if k in singles and k in state.pending["reviewed"]])+"。定修逐单元一次，局部失败保留待处理。")
        if state.rows["rejected"]:
            hints.append("上次未通过质量检查 "+str([plan["keys"].index(k)+1 for k in state.rows["rejected"]]))
    if local(state.quality):
        q = state.quality
        hints.append(f'更正单元 {q["units"]}，须重新起草和审校，保留原记录。追加 {q["add"]} 次，'
                     f'累计请求上限 {q["prior_limits"][0]} → {q["limits"][0]}，Token 和费用上限不变。')
    elif paid(state.quality):
        q = state.quality
        indices = [plan["keys"].index(k)+1 for k in q["keys"]]
        hints.append(f'已核账失败 {q["failure"]}，一次替代第 {q["batch"]} 批 {q["stage"]} 单元 {indices}，'
                     f'本次首笔预留 {q["reserve"]}（次、Token、微元）。原费用计入累计预算。')
        hints.append(f'运行时 {q["old_runtime"]} → {q["runtime"]}，续作摘要 {fingerprint(q)}。')
        if not complete and not blocks:
            hints.append("替代成功后同次授权继续缺项。格式补译耗尽后须重新核验及人工确认。")
    elif state.quality:
        q = state.quality
        hints.append(f'恢复计划 {fingerprint(q)}，原终拒 {q["rejection"]}，新期限 {time.ctime(q["deadline"])}。')
        if extra:
            hints.append(f'运行时 {q["old_runtime"]} → {q["runtime"]}，保留原策略 {q["policy"]}。'
                         f'反馈 {q["old_feedback"]} → {q["kind"]}。')
            hints.append(f'仅第 {q["unit"]} 单元，草稿 marker_mismatch 额外修订一次。消费后失败也不补发。'
                         f'成功后其余翻译须另行人工确认。原支出计入总预算。')
    return dict(root=task.chain.root,plan_id=plan["plan_id"],source=source.name,source_sha256=record["source_sha256"],
                provider=cfg["provider"],model=cfg["model"],thinking=cfg["thinking"],output_limit=cfg["output_limit"],
                endpoint=cfg["endpoint"],route=plan["transport"],resource=plan["resource"],optimize=plan["optimize"],
                pages=record["pages"],page_count=len(record["pages"].split(",")),units=len(plan["keys"]),
                slot=state.index["nodes"][0]["identity"]["config"]["slot"] if record["slot_assigned"] else None,
                epoch=state.index["nodes"][0]["identity"]["config"]["epoch"] if record["slot_assigned"] else None,
                batches=len(plan["batches"]),regular=normal,maximum=worst,price=price,price_sha256=fingerprint(price),
                limits=limits(effective(plan,state.quality)),spent=account.spent,held=account.held,blocks=blocks,sibling_unsettled=sibling,
                cached_drafts=len(state.rows["drafts"]),cached_reviewed=len(state.rows["reviewed"]),
                reuse_reviewed=len(set(state.rows["reviewed"]).difference(state.pending["reviewed"])) if not blocks and not sibling else 0,
                offline=complete and not blocks and not sibling,hints=hints,deadline=state.deadline,**previous)


def display(info):
    price = info["price"]
    unit = "人民币元" if price["currency"]=="CNY" else "美元"
    def money(amount):
        return f"{Decimal(amount)/1_000_000:.6f} {unit}"
    print(f'{info["root"]}　{info["source"]}　SHA256 {info["source_sha256"]}\n'
          f'{info["provider"]} / {info["model"]}　推理 {info["thinking"]}　单次输出上限 {info["output_limit"]}\n'
          f'{info["page_count"]} 页（{info["pages"]}），{info["units"]} 单元，{info["batches"]} 批，'
          f'资源 {info["resource"]}，无损优化 {info["optimize"]}\n'
          f'草稿缓存 {info["cached_drafts"]}，已审 {info["cached_reviewed"]}，预计复用 {info["reuse_reviewed"]}\n'
          f'IPv4 {info["endpoint"]} 经 {info["route"]}。直连可能受 TUN 影响，代理的远端解析无法在本机验证。\n'
          f'凭据槽 {info["slot"] or "未绑定"}，代次 {info["epoch"] or "无"}')
    if prices.reviewed(price):
        print(f'官方价表快照 {price["version"]}，{price["revision"]}，按高峰全未命中预留。')
        for period,label in (("idle","空闲"),("peak","高峰")):
            rates = price[period]
            print(f'{label}每百万 Token 输入命中 / 未命中 / 输出 '
                  f'{money(rates["input_hit"])} / {money(rates["input_miss"])} / {money(rates["output"])}')
    else:
        print(f'离线演练价 {price["version"]}（非官方报价），每百万输入/输出 '
              f'{money(price["input_miss"])} / {money(price["output"])}')
    print(f'价表摘要 {info["price_sha256"]}，有效至 {time.ctime(price["expires"])}（本机时间）')
    for name,key in (("常规","regular"),("最多","maximum")):
        e = info[key]
        print(f'{name} {e["requests"]} 次，估算输入/输出 Token {e["input_tokens"]}/{e["output_tokens"]}，'
              f'估算费用 {money(e["cost_micros"])}')
    for name,key in (("预算上限","limits"),("累计已用","spent"),("未决预留","held")):
        n,t,c = info[key]
        print(f"{name} {n} 次，{t} Token，{money(c)}")
    print("派发次数为工作量估算，实际派发同时受三项预算及期限约束。")
    print("按请求字节、整批及输出上限保守估计，可能偏离实报，无法保证账单硬封顶。")
    print(*info["hints"],sep="\n",flush=True)


def witness(record):
    return {k:v for k,v in record.items() if k not in ("filename","slot_assigned")}


def job_inputs(state,record,source):
    return dict(source=str(source),source_sha256=record["source_sha256"],regions=record["regions"],
                resource=state.plan["resource"],witness=witness(record))


def layout_binding(task,state,values):
    check(not state.account.blocks and not any(state.pending.values()))
    check(values==approved_values(state) and len(values)==len(state.plan["keys"]))
    recovery = {"quality_sha256":fingerprint(state.quality)} if state.quality else {}
    from api_closure import owner
    owner(task.chain.work,state.plan,state.index["chain_id"],required="predecessor" in state.plan)
    if "predecessor" in state.plan:
        recovery["successor"] = read(state.history[1][0]/"api-approval.json",state.history[1][1]["api-approval.json"])["successor"]
    if formula_mode(state.profile):
        recovery["formula_policy"] = formula_mode(state.profile)
    if state.affected:
        from api_semantic import manifest
        recovery["segment_review"] = manifest(state)
    return dict(**recovery,root=task.chain.root,chain=state.index["chain_id"],plan_id=state.plan["plan_id"],
                tail=fingerprint(state.index["nodes"][-1]["seal"]),usage=state.prior,
                reviewed_sha256=fingerprint(values),test_only=not standard.official_history(task,state))


def approved_values(state):
    return {s:state.rows["reviewed"][k] for s,k in zip(state.plan["logical"],state.plan["keys"],strict=True)}


def check_edit(edit,source,previous):
    from offline_repair import CJK_RE, EDIT_FIELDS
    check(isinstance(edit,dict) and set(edit)==EDIT_FIELDS and type(edit["unit"]) is int)
    target,reason = edit["target"],edit["rationale"]
    check(edit["source_sha256"]==fingerprint([source]) and isinstance(target,str)
          and target!=previous and CJK_RE.search(target) and "@@KEEP" not in target
          and isinstance(reason,str) and reason.strip() and len(reason)<=500
          and all(c.isprintable() or c.isspace() and c not in "\r\n\t\v\f" for c in target+reason))


def proof_values(binding,values,source_sha256,policy,spec):
    """Bind the proposed edits to the unchanged, complete model snapshot."""
    from offline_repair import apply_edits, EDIT_FIELDS
    expected = {k:binding[k] for k in ("root","chain","plan_id","tail","reviewed_sha256")}
    expected.update(schema="api-offline-edit-v1",source_sha256=source_sha256)
    check(isinstance(spec,dict) and set(spec)==set(expected)|{"unit_edits"}
          and all(spec[k]==v for k,v in expected.items()) and fingerprint(values)==binding["reviewed_sha256"])
    edits = spec["unit_edits"]
    check(isinstance(edits,list) and 0<len(edits)<=len(values))
    logical = list(values)
    last = 0
    for edit in edits:
        check(isinstance(edit,dict) and set(edit)==EDIT_FIELDS)
        unit = edit["unit"]
        check(type(unit) is int and last<unit<=len(logical))
        last = unit
        source = logical[unit-1]
        check_edit(edit,source,values[source])
    updated,_ = apply_edits(values,logical,spec,formula=binding.get("formula_policy",False))
    return updated,check_terms(logical,updated,policy)


def check_terms(logical,updated,policy):
    from run import document_term_audit
    audit = document_term_audit(logical,updated,policy,{})
    if audit["unresolved_units"] or any(f["blocking"] for f in audit["findings"]):
        raise Stop("校订后全文术语、标识符或量纲仍有阻断，未启动排版。")
    return audit["findings"]


def proof_snapshot(task,state,record,binding,values,spec):
    from dataclasses import replace
    from api_layout import check_values
    from api_semantic import manifest
    updated,notes = proof_values(binding,values,record["source_sha256"],task.policy,spec)
    # Each change needs independent review, including edits without any formulas.
    digest = fingerprint(spec)
    affected = dict(state.affected or {})
    for edit in spec["unit_edits"]:
        key = state.plan["keys"][edit["unit"]-1]
        affected[key] = [*affected.get(key,[]),["offline-edit",digest]]
    reviews = manifest(replace(state,affected=affected))
    for item in reviews:
        source = state.plan["logical"][item["unit"]-1]
        if updated[source]!=values[source]:
            item.update(origin="offline-editor",model_target=item["target"],
                        model_review=item.pop("review"),target=fingerprint(updated[source]))
    result = dict(binding,reviewed_sha256=fingerprint(updated),segment_review=reviews,
                  offline_edit=dict(origin="offline-editor",digest=digest,spec=spec))
    check_values(updated,result,task.policy)
    return result,updated,notes


def layout(work,root,*,edits=None,preview_only=False):
    check(not preview_only or edits is not None)
    task,state,record,source = open_task(work,root,readonly=edits is not None)
    if edits is not None:
        import api_manual
        edits = local_file(edits)
        check(edits.suffix.lower()==".json" and ".api-slots" not in edits.as_posix().lower().split("/"))
        spec = read(edits)
        if isinstance(spec,dict) and spec.get("schema")==api_manual.SCHEMA:
            binding,values,notes = api_manual.snapshot(task,state,record,spec)
            print(f"人工补审 {root} 原件 {source}，保留 {len(state.rows['reviewed'])} 条已审译文，全文提示 {notes!r}")
            for item,edit in zip(binding["manual_review"]["origins"],spec["unit_edits"],strict=True):
                text = state.plan["logical"][item["unit"]-1]
                print(f'{item["unit"]} {text!r}\n拒绝候选 {item["candidate"]!r}\n补审 {values[text]!r}\n理由 {edit["rationale"]!r}')
            print("补审摘要",binding["manual_review"]["digest"],"未写入模型缓存。导出仍须逐项语义签署。")
            if preview_only:
                return
            return produce_layout(work,task,state,record,source,binding,values,manual_path=edits)
    if state.account.blocks or any(state.pending.values()):
        display(describe(task,state,record,source))
        raise Stop("缺项或账本未决，禁止排版和交付。")
    values = approved_values(state)
    binding = layout_binding(task,state,values)
    if edits is not None:
        binding,updated,notes = proof_snapshot(task,state,record,binding,values,spec)
        digest = binding["offline_edit"]["digest"]
        print(f"零模型离线校订 {root}，原 API 记录保留，全文提示 {len(notes)} 条，TEST_ONLY={binding['test_only']}")
        for edit in spec["unit_edits"]:
            source_text = state.plan["logical"][edit["unit"]-1]
            print(f"{edit['unit']} {source_text!r}\n原译 {values[source_text]!r}\n校订 {updated[source_text]!r}\n理由 {edit['rationale']!r}")
        print(f"校订摘要 {digest}。新建独立排版，仍须回读与人工语义审核。")
        if preview_only:
            return
        console()
        expected = "EDIT "+digest[:12]
        if input(f"本人确认全部校订请输入 {expected} > ")!=expected or fingerprint(read(local_file(edits)))!=digest:
            raise Stop("校订未确认或清单变化，未启动排版。")
        values = updated
    return produce_layout(work,task,state,record,source,binding,values)


def produce_layout(work,task,state,record,source,binding,values,*,manual_path=None):
    check(work==task.chain.work)
    folder = run_path(work,"api-layout-"+uuid4().hex[:16])
    if manual_path is not None:
        from api_manual import confirm
        binding = confirm(task,state,folder,binding,manual_path)
    resource = RESOURCE_MODES[state.plan["resource"]]
    job = dict(job_inputs(state,record,source),binding=binding,reviewed=values,optimize=state.plan["optimize"])
    config = dict(cache_identity=state.plan["identity"],source_path=str(source),resource_mode=resource.name,
                  repairs=[],bound_regions=record["regions"],online=False,api_binding=binding)
    if job["optimize"]:
        config["pdf_optimization"] = PDF_OPTIMIZATION
    chain = Chain(work,folder.name)
    with chain.locked(create=True):
        if manual_path is None:
            folder.mkdir()
        index = chain.begin(folder,config)
        try:
            document_job(folder,job,resource)
        finally:
            chain.finish(index,folder)
    validate_layout(folder,read(folder/"result.json"))
    return folder


def validate_layout(folder,result):
    node = Chain.locate(folder.parent,folder.name).verify(sealed_run=folder.name)
    if "native_inline_math_sha256" in result or "native_parent" in result.get("api_binding",{}):
        from api_native_math import validate
        return validate(folder,result,node)
    config = node["identity"]["config"]
    binding = config["api_binding"]
    task,state,record,source = open_task(folder.parent,binding["root"],
                                         readonly="offline_edit" in binding or "manual_review" in binding)
    if "manual_review" in binding:
        from api_manual import verify_snapshot
        expected,values = verify_snapshot(task,state,record,folder,binding)
    else:
        values = approved_values(state)
        expected = layout_binding(task,state,values)
    if "offline_edit" in binding:
        expected,values,_ = proof_snapshot(task,state,record,expected,values,binding["offline_edit"]["spec"])
    check(node["outcome"]=="layout_ready" and config["cache_identity"]==state.plan["identity"]
          and fingerprint(expected)==fingerprint(binding)==fingerprint(result["api_binding"])
          and result["backend"]==BACKEND and result["source_sha256"]==record["source_sha256"]
          and result["source"]==str(source) and result["resource_mode"]==state.plan["resource"]
          and result["status"]==("TEST_ONLY_LAYOUT_PRODUCED" if binding["test_only"] else "REAL_LAYOUT_PRODUCED")
          and result["real_model_calls"]==0 and state.plan["optimize"]==("pdf_optimization" in config)
          and read(folder/"reviewed.json")==values and read(folder/"layout-input.json")==dict(
              job_inputs(state,record,source),binding=binding,reviewed=values,optimize=state.plan["optimize"]))
    return {k:node["seal"][k] for k in ("chain.json","collection.json","layout-input.json","validated-wire.json",
                                         "translation-usage.json")}


def recovery_view(task,state,unit,seconds):
    from api_quality import transition
    start = int(task.clock())
    view = transition(task,state,start,start+seconds,runtime(),prices.VERSION)
    check(view.quality["unit"]==unit)
    return view


def paid_view(task,state,seconds):
    from api_paid import transition
    if isinstance(seconds,tuple):
        duration,units,add = seconds
        start = int(task.clock())
        return transition(task,state,start,start+duration,runtime(),prices.VERSION,
                          kind="unit-recovery-v1",options=(units,add))
    start = int(task.clock())
    return transition(task,state,start,start+seconds,runtime(),prices.VERSION)


def preview(work,root,*,repair=None,continuation=None):
    """Show the same scope as SEND without proposing a claim or opening a slot."""
    task,state,record,source = open_task(work,root,readonly=bool(repair) or continuation is not None)
    if continuation is not None:
        check(not repair)
        state = paid_view(task,state,continuation)
    if repair:
        state = recovery_view(task,state,*repair)
    plan,profile = standard.eligible(work,root,state.quality)
    info = describe(task,state,record,source,extra=bool(repair))
    display(info)
    check(state.plan==plan and state.profile==profile and not info["sibling_unsettled"]
          and not info["offline"] and not info["blocks"] and state.account.fits(effective(plan,state.quality),charge(state.price,1,profile["output_limit"])))
    scope = standard.scope(plan,profile,state.index["chain_id"],info["slot"],info["epoch"],
                           state.pending,state.account.balance(),state.quality,bool(repair))
    print(f'授权范围摘要 {fingerprint(scope)}　计划 {scope["plan"]}　后端 {scope["backend"]}')
    print(f'草稿缺项 {len(state.pending["drafts"])}，审校缺项 {len(state.pending["reviewed"])}。'
          f'含必要上下文，单请求最长 {REQUEST_SECONDS} 秒，计划到期 {time.ctime(state.deadline)}。')
    print("仅预览，未验证槽内容、未签发或消费授权。真实派发仍需本人在原生终端确认 SEND。")
    return scope


def production_gate(work=None,root=None,extension=None):
    if work is not None:
        try:
            check(re.fullmatch("api-[0-9a-f]{16}",root) and work in (standard.WORK,trial.WORK,trial.WORK/trial.SECOND))
            if not read(work/root/"approved-plan.json").get("first_sample"):
                standard.eligible(work,root,extension)
                standard.require_release()
                return False
            trial.scope(work,root)
            return True
        except PermissionError:
            raise Stop(FROZEN) from None
        except (ValueError,KeyError,TypeError,OSError):
            raise Stop("生产联网冻结。请核对任务、运行时、凭据绑定、价表期限和许可状态。") from None
    from api_driver import require_isolation
    try:
        require_isolation()
    except PermissionError:
        raise Stop(FROZEN) from None
    raise Stop("生产联网冻结，演练价格未经真实核准，正式价表也不构成联网授权。")


def terminal(info,grant):
    try:
        console()
    except ConsoleError as error:
        raise Stop(str(error)) from None
    check(info["slot"]==grant["slot"] and info["epoch"]==grant["epoch"])
    display(info)
    if "authorization_scope" in info:
        label = "单次额外草稿修订" if grant.get("extra") else "普通翻译"
        if local(grant.get("quality")):
            label = "局部续作"
        elif paid(grant.get("quality")):
            label = "一次协议替代及剩余翻译"
        print(f'{label}授权范围摘要 {fingerprint(info["authorization_scope"])}。')
    print(f'计划 {info["plan_id"]}\n一次授权 {grant["digest"]}　申领 {grant["claim"]}\n'
          f'仅发送缺项，草稿 {len(grant["pending"]["drafts"])}，审校 {len(grant["pending"]["reviewed"])}，'
          f'到期 {time.ctime(grant["expires"])}。论文文本和术语将发往上列端点，可能产生费用。',flush=True)
    print(f"发送范围含本次缺项的原文、上下文、必要术语及审校草稿。单请求最多 {REQUEST_SECONDS} 秒，且不超过批准期限。")
    if info["route"]=="direct":
        print("确认使用应用层 IPv4 直连，限本次预算。消费后不可重开，异常也不自动重试。")
    if "successor" in grant:
        print("仅此后继计划",grant["successor"],"。首次获批派发后永久占用唯一后继，不能更换或重置。")
    if local(grant.get("quality")):
        q = grant["quality"]
        for action,value in (("REDO",",".join(map(str,q["units"]))),("ADD",q["add"])):
            if value:
                expected = f"{action} {value}"
                if input(f"本人确认本次范围请输入 {expected} > ")!=expected:
                    raise Stop("已取消更正或追加额度，未消费。")
    if input("仅本人同意时输入 SEND 并回车，其他输入取消 > ")!="SEND":
        raise Stop("已取消，未申领授权。")
    return grant["digest"]


def authorize(work,root,*,repair=None,continuation=None,gui=None):
    try:
        task,state,record,source = open_task(work,root,readonly=bool(repair) or continuation is not None)
    except (OSError,ValueError,KeyError,TypeError):
        raise Stop("原件、计划或历史证据核验失败，未签发授权。") from None
    if repair:
        state = recovery_view(task,state,*repair)
    if continuation is not None:
        check(not repair)
        state = paid_view(task,state,continuation)
    production_gate(work,root,state.quality)
    info = describe(task,state,record,source,extra=bool(repair))
    if prices.reviewed(state.price) and not prices.current(state.price,time.time()):
        raise Stop("原价表已停用，仅支持历史查询与离线恢复。")
    if not state.price.get("effective",0)<=time.time()<min(state.deadline,state.price["expires"]):
        raise Stop("价表或任务不在有效期内，请核对价表并重新预检。")
    if info["blocks"] or info["sibling_unsettled"] or info["offline"] or not record["slot_assigned"]:
        display(info)
        raise Stop("当前任务不需要或不具备发送资格。")
    check((state.quality or state.plan)["runtime"]==runtime())
    if not state.plan.get("first_sample"):
        check(state.account.fits(effective(state.plan,state.quality),charge(state.price,1,state.profile["output_limit"])))
    try:
        from api_vault import Vault
        Vault(work,work.parent/"output").envelope(info["provider"],info["slot"],info["epoch"])
    except (ValueError,OSError,KeyError,TypeError):
        raise Stop("凭据槽不存在、已停用或代次不匹配。用 api slot list 核对后重新预检。") from None
    run = "send-"+uuid4().hex[:16]
    duration=1800
    if gui is not None:
        duration=min(86400,1800+state.plan["max_requests"]*(state.plan["request_seconds"]+15))
    expires = min(int(time.time())+duration,state.deadline,state.price["expires"])
    grant = (task._proposal(state,run,expires,uuid4().hex,extra=bool(repair)) if repair or continuation is not None
             else task.proposal(run,expires))
    check(grant["balance"]==state.account.balance() and grant["pending"]==state.pending)
    if not state.plan.get("first_sample"):
        info["authorization_scope"] = standard.granted(state.plan,state.profile,grant)
    production_gate(work,root,state.quality)
    if gui is None:
        digest = terminal(info,grant)
    else:
        check(not repair and continuation is None and not state.quality and not state.plan.get("first_sample"))
        from gui_production import consume_api
        digest = consume_api(*gui,info,grant)
    check(digest==grant["digest"])
    folder = work/("approval-"+grant["claim"])
    folder.mkdir()
    resource = RESOURCE_MODES[state.plan["resource"]]
    claim = grant["claim"]
    progress = folder/"recollect.json"
    marker = task.domain/("cancel-"+claim)
    contract = folder/"send.json"
    with activity(folder,digest):
        with task.permit(claim):
            atomic_json(progress,dict(root=root,claim=claim,digest=digest,expires=grant["expires"],grant=grant))
        print(f"正重新采集 PDF，尚未派发。另一终端可执行 api cancel {root} {claim}",flush=True)
        try:
            document_job(folder,job_inputs(state,record,source),resource)
            with task.permit(claim):
                if os.path.lexists(marker):
                    raise Stop("重新采集期间已取消，未申领授权或派发。")
                if time.time()>=grant["expires"]:
                    raise Stop("重新采集后授权已过期，未派发。请重新查询状态。")
                approval = dict(root=root,grant=grant,digest=digest,collection=hash_file(folder/"collection.json"))
                if "authorization_scope" in info:
                    approval["scope"] = info["authorization_scope"]
                atomic_json(contract,approval)
        except BaseException:
            with task.permit(claim):
                atomic_json(folder/"stopped.json",dict(cancelled=os.path.lexists(marker)))
            raise
    return contract,hash_file(contract),resource


def dispatch(contract,digest):
    from api_worker import ControlledBackend
    from api_vault import Vault
    approval = read(contract,digest)
    work = contract.parent.parent
    approved = production_gate(work,approval["root"],approval["grant"].get("quality"))
    task,state,record,source = open_task(work,approval["root"])
    grant = approval["grant"]
    if not state.plan.get("first_sample"):
        check(approved is False)
        standard.contract(work,approval["root"],grant["claim"],digest)
    check(contract==work/("approval-"+grant["claim"])/"send.json" and grant["digest"]==approval["digest"]
          and grant.get("quality",state.plan)["runtime"]==runtime() and record["slot_assigned"])
    fresh = read(contract.parent/"collection.json",approval["collection"])
    check(dict(fresh,working_sha256=record["working_sha256"])==witness(record))
    transport = state.plan["transport"]
    backend = ControlledBackend(record,state.profile,task.policy,vault=Vault(work,work.parent/"output"),
                                deadline=time.monotonic()+max(0,grant["expires"]-time.time()),
                                proxy=None if transport=="direct" else tuple(transport["connect"]))
    if state.plan.get("first_sample"):
        check(approved is True)
        backend.trial = digest
    else:
        backend.standard = digest
    task.execute(grant,approval["digest"],backend)


def send(work,root,*,repair=None,continuation=None,gui=None):
    try:
        path,digest,resource = authorize(work,root,repair=repair,continuation=continuation,**({"gui":gui} if gui is not None else {}))
    except (Stop,ValueError,KeyError,TypeError,OSError,KeyboardInterrupt,EOFError) as error:
        # No exception strings, document text, credential identifiers or approval tokens.
        domain = work/".recovery"
        if (work==WORK and re.fullmatch("api-[0-9a-f]{16}",root) and domain.is_dir()
                and domain.resolve()==domain and (work/root/"approved-plan.json").is_file()
                and root not in (trial.FIRST_ROOT,trial.SECOND_ROOT)):
            reason = "frozen" if isinstance(error,Stop) and str(error)==FROZEN else "not_authorized"
            once(domain/("denied-"+root+"-"+uuid4().hex),encode(dict(root=root,reason=reason,at=int(time.time()))))
        raise
    monitor = path.parent/"dispatch"
    monitor.mkdir()
    command = [sys._base_executable,"-I","-B","-X","utf8",str(Path(__file__).resolve()),str(path),digest]
    with activity(monitor,digest),trial.handoff("send",digest):
        ok = supervise(monitor,command,target=HERE,resource=resource,deadline=max(1,read(path)["grant"]["expires"]-time.time()+100),worker_env=worker_env())
    display(describe(*open_task(work,root)))
    if not ok:
        raise Stop("派发中止。请核对账本和状态，禁止自动重试。")
    if repair:
        print("额外草稿修订完成。已停止，请重新核对 scope 后另行人工授权剩余翻译。")
        return None
    return layout(work,root)


class Parser(argparse.ArgumentParser):
    def error(self,message):
        raise Stop("参数不合法。仅支持固定端点，禁止明文密钥或自定义 URL。用 api --help 查看命令。")


def parse(argv):
    parser = Parser(prog="entry.py api",allow_abbrev=False,description="个人 API 后端（独立补充小样使用 api supplement-401 前缀）")
    modes = parser.add_subparsers(dest="action",required=True)
    prep = modes.add_parser("prepare",allow_abbrev=False,help="零模型预检，DeepSeek 使用已核人民币快照，OpenAI 仅用演练价")
    prep.add_argument("source",type=Path)
    prep.add_argument("--provider",choices=("deepseek","openai"),default="deepseek")
    prep.add_argument("--model")
    prep.add_argument("--thinking")
    prep.add_argument("--output-limit",type=int,default=8192)
    prep.add_argument("--max-cost",required=True,help="人民币元，OpenAI 以美元单列")
    prep.add_argument("--max-tokens",type=int,required=True)
    prep.add_argument("--max-requests",type=int)
    prep.add_argument("--seconds",type=int,default=86400)
    prep.add_argument("--first-sample",action="store_true",help="限定合成小样，--seconds 900，单请求 180 秒，直连，禁修禁重发")
    prep.add_argument("--low-memory",action="store_true")
    prep.add_argument("--optimize-pdf",action="store_true")
    prep.add_argument("--route",default="direct",help="direct 或 127.0.0.1:端口")
    prep.add_argument("--protect-regions",type=Path)
    prep.add_argument("--slot",help="已有凭据槽的随机编号，省略时仅预检")
    prep.add_argument("--epoch",type=int,default=1)
    slot = modes.add_parser("slot",allow_abbrev=False,help="DeepSeek 本机凭据，仅原生终端录入")
    operations = slot.add_subparsers(dest="operation",required=True)
    for operation in ("list","add","rotate","revoke"):
        cmd = operations.add_parser(operation,allow_abbrev=False)
        if operation in ("rotate","revoke"):
            cmd.add_argument("slot")
            cmd.add_argument("--epoch",type=int,required=True)
    for action,help_text in (("scope","离线查看普通任务授权范围，不签发"),("send","仅缺项，原生终端逐篇确认"),("status","查询预算和恢复资格"),
                             ("resume","仅完整缓存离线排版和回读"),("cancel","请求取消当前申领")):
        mode = modes.add_parser(action,help=help_text,allow_abbrev=False)
        mode.add_argument("root")
        if action=="cancel":
            mode.add_argument("claim")
    for name,text in (("local-scope","只读估算单元续作及追加次数"),("local-resume","确认单元更正、追加次数及续作")):
        mode = modes.add_parser(name,allow_abbrev=False,help=text)
        mode.add_argument("root")
        mode.add_argument("--seconds",required=True,type=int)
        mode.add_argument("--redo-unit",type=int,action="append",default=[])
        mode.add_argument("--add-requests",type=int,default=0)
    for name,text in (("paid-scope","只读核验已核账协议失败续作范围"),("paid-resume","独立确认一次协议替代和剩余翻译")):
        mode = modes.add_parser(name,allow_abbrev=False,help=text)
        mode.add_argument("root")
        mode.add_argument("--seconds",required=True,type=int)
    for name,help_text in (("quality-scope","预览一次草稿标记终拒修订"),("quality-repair","仅一次独立人工授权的单元修订")):
        mode = modes.add_parser(name,allow_abbrev=False,help=help_text)
        mode.add_argument("root")
        mode.add_argument("--unit",required=True,type=int)
        mode.add_argument("--seconds",required=True,type=int)
    for name,text in (("close-scope","只读核查已核账终拒的结案资格"),("close","永久封存已核账的终拒链，不能撤回")):
        mode = modes.add_parser(name,allow_abbrev=False,help=text)
        mode.add_argument("root")
    native = modes.add_parser("native-math",allow_abbrev=False,help="离线派生已回读的 API 布局，回填原生分式")
    native.add_argument("root")
    native.add_argument("--edits",required=True,type=Path)
    for name in ("proof-scope","proof-layout"):
        mode = modes.add_parser(name,allow_abbrev=False,help="预览离线校订" if name=="proof-scope" else "确认校订并离线排版")
        mode.add_argument("root")
        mode.add_argument("--edits",required=True,type=Path)
    mode = modes.add_parser("semantic-review",allow_abbrev=False,help="按出现位置审核分段修订及最终 PDF")
    mode.add_argument("root")
    mode.add_argument("audit")
    mode.add_argument("--draft",type=Path,help="导入未签署的本地语义审核草稿")
    mode.add_argument("--draft-sha256",help="独立核对过的草稿文件 SHA-256")
    args = parser.parse_args(argv)
    if args.action=="semantic-review" and (args.draft is not None or args.draft_sha256 is not None):
        if (args.draft is None or args.draft.suffix.lower()!=".json"
                or not re.fullmatch("[0-9a-f]{64}",args.draft_sha256 or "")):
            raise Stop("请同时提供 JSON 草稿和已核验的完整 SHA-256。")
    return args


def manage_slot(work,args):
    from api_vault import Vault
    vault = Vault(work,work.parent/"output")
    op = args.operation
    if op=="list":
        rows = [r for r in vault.list_slots() if r["provider"]=="deepseek"]
        for row in rows:
            print(f'deepseek {row["slot"]} 代次 {row["epoch"]} {"已在本机停用" if row["revoked"] else "已保存"}')
        if not rows:
            print("尚无 DeepSeek 凭据槽。")
        return
    console()
    params = {}
    if op!="add":
        check(UID.fullmatch(args.slot) and args.epoch>0)
        params = dict(slot=args.slot,epoch=args.epoch)
        vault.envelope("deepseek",**params)
        print(f"DeepSeek 槽 {args.slot}，当前代次 {args.epoch}，原代次任务将不能继续派发。")
        if op=="revoke":
            if input("仅停用本地槽，不撤销供应商密钥。输入 REVOKE 确认 > ")!="REVOKE":
                raise Stop("已取消，未修改凭据槽。")
            vault.revoke("deepseek",**params)
            print("本机凭据槽已停用。供应商侧密钥需另行撤销。")
            return
    key = read_key()
    try:
        from api_vault import valid
        try:
            valid(key)
        except ValueError:
            raise Stop("密钥格式或长度不符合要求，未保存。") from None
        if work==trial.WORK/trial.SECOND:
            trial.supplement_ready()
            work.mkdir()  # Only a valid first enrollment may create this directory.
        item = vault.put("deepseek",key,**params)
    finally:
        key[:] = bytes(len(key))
    if work==trial.WORK/trial.SECOND:
        once(work/".recovery/enrollment.json",encode(trial.enrollment(work,item["slot"],item["epoch"])))
    print(f'已保存 DeepSeek 凭据。预检使用 --slot {item["slot"]} --epoch {item["epoch"]}')


def cancel(work,root,claim):
    check(UID.fullmatch(claim))
    try:
        recorded = Task(work,root,None).cancel(claim)
    except PermissionError:
        raise Stop("申领已结束、过期或活动证据不匹配，未更改取消标记。") from None
    if recorded:
        print("已记录取消。重采中的 PDF 会先完成本地采集，禁止后续派发。在途用量未明确前保留预算。")
    else:
        print("该申领已标记取消，未重复写入。在途用量未明确前保留预算。")


def main(argv,entry):
    try:
        supplemental = argv[:1]==[trial.SECOND]
        command = "api supplement-401" if supplemental else "api"
        args = parse(argv[1:] if supplemental else argv)
        work = WORK
        if supplemental:
            check(WORK==trial.WORK)
            work = WORK/trial.SECOND
            if args.action=="slot" and args.operation=="add":
                trial.supplement_ready()
                check(not os.path.lexists(work))
            else:
                check(work.resolve(strict=True)==work and not work.is_junction() and not work.is_symlink())
                if args.action=="slot":
                    check(args.operation in ("list","revoke"))
                elif args.action!="prepare":
                    check(args.root==trial.SECOND_ROOT)
        if args.action in ("close-scope","close"):
            from api_closure import closure
            check(not supplemental)
            closure(work,args.root,args.action=="close")
        elif args.action=="semantic-review":
            from api_semantic import review
            check(not supplemental and re.fullmatch("api-layout-[a-f0-9]{16}",args.root))
            review(run_path(work,args.root),args.audit,args.draft,args.draft_sha256)
        elif args.action=="proof-scope":
            check(not supplemental)
            layout(work,args.root,edits=args.edits,preview_only=True)
        elif args.action=="local-scope":
            check(not supplemental and 1<=args.seconds<=7200)
            preview(work,args.root,continuation=(args.seconds,sorted(args.redo_unit),args.add_requests))
        elif args.action=="paid-scope":
            check(not supplemental and 1<=args.seconds<=7200)
            preview(work,args.root,continuation=args.seconds)
        elif args.action in ("quality-scope","quality-repair"):
            check(not supplemental and 1<=args.seconds<=7200 and args.unit>0)
            operation = preview if args.action=="quality-scope" else send
            operation(work,args.root,repair=(args.unit,args.seconds))
        elif args.action=="slot":
            manage_slot(work,args)
        elif args.action=="prepare":
            display(prepare(work,args))
        elif args.action=="scope":
            preview(work,args.root)
        elif args.action=="status":
            display(describe(*open_task(work,args.root)))
            for path in work.glob("approval-*/recollect.json"):
                folder = path.parent
                if (folder/"send.json").exists() or (folder/"stopped.json").exists():
                    continue
                item = read(path)
                if item["root"]==args.root and time.time()<item["expires"]:
                    claim = item["claim"]
                    check(UID.fullmatch(claim) and folder.name=="approval-"+claim)
                    if (work/".recovery"/("cancel-"+claim)).exists():
                        print(f"{claim} 已标记取消。")
                    else:
                        print(f"重采待完成或中断，尚无派发契约。可执行 {command} cancel {args.root} {claim}")
        elif args.action=="cancel":
            cancel(work,args.root,args.claim)
        else:
            if args.action=="native-math":
                from api_native_math import derive
                check(not supplemental and args.edits.suffix.lower()==".json"
                      and ".api-slots" not in args.edits.resolve().as_posix().lower().split("/"))
                spec = read(local_file(args.edits))
                check(args.root==spec["parent"])
                folder = derive(work,spec)
            elif args.action=="proof-layout":
                check(not supplemental)
                folder = layout(work,args.root,edits=args.edits)
            elif args.action=="local-resume":
                check(not supplemental and 1<=args.seconds<=7200)
                folder = send(work,args.root,continuation=(args.seconds,sorted(args.redo_unit),args.add_requests))
            elif args.action=="paid-resume":
                check(not supplemental and 1<=args.seconds<=7200)
                folder = send(work,args.root,continuation=args.seconds)
            else:
                folder = (send if args.action=="send" else layout)(work,args.root)
            audit = entry.independent_check(folder)
            entry.announce_review(folder,audit)
            if read(folder/"result.json")["api_binding"].get("segment_review"):
                print(f"导出前须逐项复核。api semantic-review {folder.name} {audit.name}")
        return 0
    except KeyboardInterrupt:
        print(f"操作已中断。派发状态请用 {command} status 核对，禁止自动重试。",file=sys.stderr)
    except (Stop,ConsoleError) as error:
        print(str(error),file=sys.stderr)
    except (OSError,RuntimeError,ValueError,KeyError,TypeError,AdapterError,sqlite3.Error,EOFError):
        print("API 已阻断。请核对本地参数、来源、价表、任务证据及预算，保留原链，不自动重试。",file=sys.stderr)
    return 2


if __name__=="__main__":
    if sys.argv[1:]==["--check-release"]:
        from api_release import check_process
        sys.exit(check_process())
    try:
        dispatch(Path(sys.argv[1]),sys.argv[2])
    except Exception:
        raise SystemExit("API dispatch blocked") from None
