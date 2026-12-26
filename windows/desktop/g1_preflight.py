"""One JSON request over stdin. No output path, vault, grant, ledger, network driver or send action."""
import base64
import ctypes
from decimal import Decimal
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parent))
from g1_paths import HOME, BASE, events, APP, CATALOG, DESKTOP, DOMAIN, PLANS, ROOT, Block, audit, fixed, setup, source_file

setup()
sys.addaudithook(audit)
from paperbridge.daily.resources import LOW_MEMORY, supervise
from personal_cli import DEFAULT_MODEL, DEFAULT_EFFORT, EFFORTS, require_local_model, root_settings
from api_plan import CAPABILITIES, configuration, request_limit, approved_plan
from api_price import price_for
from service import fingerprint


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream,"sha256").hexdigest()


def read(path):
    return json.loads(fixed(path).read_bytes())


def store(path,value):
    with path.open("x",encoding="utf-8") as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2)


def catalog():
    models=[]
    try:
        if fixed(CATALOG).stat().st_size>4*1024*1024 or CATALOG.stat().st_nlink!=1:
            raise ValueError
        for item in read(CATALOG)["models"]:
            name=item["slug"]
            if item.get("visibility")!="list" or not re.fullmatch("[A-Za-z0-9._-]{1,100}",name):
                continue
            efforts=[]
            for effort in EFFORTS:
                try:
                    require_local_model(name,effort,catalog=CATALOG)
                    root_settings(name,effort)
                    efforts.append(effort)
                except ValueError:
                    continue
            if efforts:
                models.append(dict(api=False,model=name,efforts=efforts,output=0))
    except (OSError,KeyError,TypeError,ValueError):
        models=[]
    for (provider,name),cap in CAPABILITIES.items():
        if provider=="deepseek":
            models.append(dict(api=True,model=name,efforts=list(cap.thinking),output=cap.max_output))
    return dict(models=models,model=DEFAULT_MODEL,effort="medium")


def inspect(name):
    import pymupdf as pdf
    p=source_file(name)
    before=digest(p)
    try:
        with pdf.open(p) as doc:
            if doc.needs_pass or doc.is_encrypted or doc.metadata.get("encryption"):
                raise Block("PDF 已加密，不读取口令。")
            if not doc.is_pdf or doc.is_repaired or not len(doc):
                raise Block("PDF 已损坏或结构不完整。")
            first=doc[0]
            scale=min(220/first.rect.width,300/first.rect.height)
            image=first.get_pixmap(matrix=pdf.Matrix(scale,scale),alpha=False).tobytes("png")
            title=(doc.metadata.get("title") or "").strip()
            if not title:
                title=next((s.strip() for s in first.get_text().splitlines() if s.strip()),p.stem)
            out=dict(path=str(p),bytes=p.stat().st_size,pages=len(doc),title=title[:250],
                     author=(doc.metadata.get("author") or "")[:200],digest=before,
                     thumbnail=base64.b64encode(image).decode("ascii"))
    except Block:
        raise
    except Exception:
        raise Block("PDF 损坏或无法解析首页。") from None
    if digest(p)!=before:
        raise Block("读取期间来源发生变化，请重新导入。")
    return out


def validate(q):
    if set(q)!={"path","digest","api","model","effort","limit","requests","tokens","output","optimize","revision","strategy","timeout","retries"}:
        raise Block("只接受固定的预检字段。")
    if (type(q["api"])!=bool or type(q["optimize"])!=bool or type(q["revision"])!=int or q["revision"]<1
            or not re.fullmatch("[a-f0-9]{64}",q["digest"])):
        raise Block("无效的来源或配置。")
    if (type(q["timeout"])!=int or q["timeout"] not in (240,360,600)
            or type(q["retries"])!=int or not 0<=q["retries"]<=(0 if q["api"] else 2)):
        raise Block("请重新选择超时和重试次数。")
    if q["strategy"] not in (("full","deep") if q["api"] else ("focused","full","deep")):
        raise Block("不支持的审校策略。")
    cap=next((m for m in catalog()["models"] if m["api"]==q["api"] and m["model"]==q["model"]),None)
    if not cap or q["effort"] not in cap["efforts"]:
        raise Block("本地能力表不支持该模型或推理档位。")
    if any(not isinstance(q[k],str) or len(q[k])>16 for k in ("limit","tokens","requests","output")):
        raise Block("预算字段不合法。")
    if q["api"] and (not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?",q["limit"]) or Decimal(q["limit"])<=0
        or not re.fullmatch("[1-9][0-9]{0,11}",q["tokens"])
        or not re.fullmatch("(?:[1-9][0-9]{0,8})?",q["requests"])
        or not re.fullmatch("[1-9][0-9]{0,4}",q["output"]) or int(q["output"])>cap["output"]):
        raise Block("请检查正数预算、Token、请求次数及单次输出上限。")


def api_result(q,record,key):
    from api_backend import instructions, plan_batches
    from api_budget import Account
    from api_estimate import workloads
    from run import translation_policy
    from service import ratio_blocks, RATIO_POLICY, RATIO_TEMPLATE
    policy=translation_policy(record["terms"],record["logical"])
    segmented=RATIO_TEMPLATE if any(ratio_blocks(s,RATIO_POLICY) for s in record["logical"]) else True
    cfg=configuration(key,"deepseek",q["model"],int(q["output"]),q["effort"],instructions(policy),policy,segmented=segmented,deep=q["strategy"]=="deep")
    record.update(filename=Path(q["path"]).name,slot_assigned=False)
    partition=plan_batches(record,cfg,policy,compact=True)
    cap=request_limit(partition,True)
    n=int(q["requests"]) if q["requests"] else cap
    result=dict(batches=list(map(len,partition["batches"])),requestCap=cap,requested=n,
                profile=cfg,credential="隔离域无可用凭据 · 仅预检",state="unbound",reason="隔离记录不含凭据，不可派发。需另行核对正式计划。")
    deadline=int(time.time())+86400
    try:
        price=price_for("deepseek",q["model"],deadline)
    except ValueError:
        return dict(result,state="fail",reason="缺少有效价表，费用未知，禁止授权。")
    result.update(price=price,deadline=deadline)
    if n>cap:
        return dict(result,state="fail",reason=f"请求上限超过本篇允许的 {cap} 次，请调低或留空自动计算。")
    # Pure plan construction only. The runtime namespace, ID and serialized schema
    # are not accepted by C40. No Task, ledger or dispatchable plan is created.
    plan=approved_plan(partition,runtime=DOMAIN,resource=LOW_MEMORY.name,optimize=q["optimize"],transport="direct",
                       price_sha256=fingerprint(price),currency=price["currency"],max_requests=n,
                       max_tokens=int(q["tokens"]),max_cost_micros=int(Decimal(q["limit"])*1000000),
                       request_seconds=q["timeout"],deadline=deadline,retries=1,unit_mode=True)
    pending=dict(drafts=plan["keys"],reviewed=plan["keys"])
    normal,worst=workloads(record,plan,cfg,policy,price,pending,None,adaptive=True,unit_mode=True)
    result.update(regular=normal,maximum=worst,partitionDigest=plan["plan_id"])
    if not Account().fits(plan,[normal["requests"],normal["input_tokens"]+normal["output_tokens"],normal["cost_micros"]]):
        result.update(state="fail",reason="常规保守估算超过单篇预算、Token 或请求上限。请调整后重新预检。")
    return result


def collect(folder):
    system=os.environ["SYSTEMROOT"]
    home=str(fixed(HOME))
    env=dict(SYSTEMROOT=system,WINDIR=system,USERPROFILE=home,HOME=home,APPDATA=home,LOCALAPPDATA=home,
             PATH=os.pathsep.join([str(Path(system)/"System32"),system,str(Path(sys._base_executable).parent)]),
             NO_PROXY="127.0.0.1,localhost",HF_HUB_OFFLINE="1",TRANSFORMERS_OFFLINE="1",HF_HUB_DISABLE_TELEMETRY="1")
    command=[str(BASE),"-I","-B","-X","utf8",str(DESKTOP/"g1_collect.py"),folder.name]
    return supervise(folder,command,target=folder,worker_env=env,resource=LOW_MEMORY,deadline=900)


def progress(text):
    print("STAGE "+text,flush=True)


def prepare(q):
    validate(q)
    p=source_file(q["path"])
    if digest(p)!=q["digest"]:
        raise Block("来源内容已变更，请重新导入。")
    fixed(PLANS).mkdir(parents=True,exist_ok=True)
    folder=PLANS/("g1-"+uuid4().hex)
    folder.mkdir()
    store(folder/"request.json",dict(q,domain=DOMAIN))
    progress("核对来源并保存本篇只读输入副本")
    with p.open("rb") as src,(folder/"input.pdf").open("xb") as dst:
        import shutil
        shutil.copyfileobj(src,dst)
    if digest(folder/"input.pdf")!=q["digest"]:
        raise Block("复制期间来源发生变化。")
    limit=LOW_MEMORY.peak_limit//1048576
    progress(f"{limit} MiB · 本地版面采集、范围与保护区域检查")
    ok=collect(folder)
    scan=folder/"scan"
    report=dict(domain=DOMAIN,id=folder.name,config=q,dispatchable=False,resource=LOW_MEMORY.name,treeLimitMiB=limit,
                version=1,state="fail",reason="离线采集未完成，请检查 PDF 和资源监督记录。")
    if not ok and (folder/"run.log").exists():
        if b"ScannedPDFError" in (folder/"run.log").read_bytes()[-4096:]:
            report["reason"]="后端判定为扫描件，不能建立文本计划。请检查来源。"
    if ok:
        progress("读取后端范围，核验翻译单元及批次")
        report.update(worker=read(folder/"worker-audit.json"),monitor=events)
        if (report["worker"]["treeLimitMiB"]!=limit or
                read(folder/"run-receipt.json")["tree_limits_bytes"]!=LOW_MEMORY.evidence()["tree_limits_bytes"]):
            raise Block("预检监督上限不一致，已停止。")
        if any(report["worker"]["events"][k] for k in ("protected","external","workers")):
            raise Block("隔离检查未通过。")
        scope=read(scan/"scope.json")
        layout=read(scan/"translation-plan.json")
        paper=read(scan/"paper-scope.json")
        usage=read(scan/"translation-usage.json")
        if layout["source_sha256"]!=q["digest"] or usage!={"model_calls":0,"input_tokens":0,"output_tokens":0} or paper["source_sha256"]!=q["digest"]:
            raise Block("来源或零调用证据不匹配。")
        report.update(paper=paper,usage=usage,pages=layout["selected_pages"],units=layout["natural_language_units"],
                      wire=layout["wire_units"],protected=layout["protected_wire_units"],batches=paper["batches"],
                      safety=scope["safety"],regions=scope["regions"],bibliography=scope["bibliography_only_pages"],
                      retained=[r["page"] for r in scope.get("retained_pages",[])],
                      precision=sorted({r["page"] for r in scope.get("region_protection",{}).get("regions",[]) if "rendering_witness" in r}),
                      appendix=scope["appendix_starts"],captions=len(scope["captions"]),refused=scope["refused"])
        if paper["status"]!="SCOPE_SAFE" or paper["identifier_review"] or not paper["batches"]:
            report["reason"]="范围、标识符或批次需要人工核查，禁止派发。"
        elif q["api"]:
            progress("DeepSeek · 本地分段规划与价格快照核验")
            record=read(scan/"collection.json")
            if record["source_sha256"]!=q["digest"]:
                raise Block("采集来源不匹配。")
            report.update(api_result(q,record,folder.name))
        else:
            sys.path.insert(0,str(ROOT/"skills/paperbridge-lite/scripts"))
            from paper_trial import dispatch_counts
            require_local_model(q["model"],q["effort"],catalog=CATALOG)
            report.update(state="auth",reason="隔离预检通过，正式计划需单独核对并确认。",
                          credential="未检查会话凭据",**dispatch_counts(paper["batches"],q["strategy"]))
    if any(events[k] for k in ("protected","external")):
        raise Block("隔离检查未通过。")
    if digest(source_file(q["path"]))!=q["digest"]:
        raise Block("预检期间来源发生变化，请重新导入。")
    report["files"]={f.name:digest(f) for f in scan.glob("*.json") if f.is_file()}
    store(folder/"preview.json",report)
    return dict(id=folder.name,sha256=digest(folder/"preview.json"))


def restore(q,ref):
    validate(q)
    if digest(source_file(q["path"]))!=q["digest"]:
        raise Block("来源已变更，请重新导入。")
    if not ref:
        return {}
    if not re.fullmatch("g1-[a-f0-9]{32}",ref["id"]):
        raise Block("计划引用无效。")
    folder=fixed(PLANS/ref["id"])
    try:
        preview=fixed(folder/"preview.json")
        report=read(preview)
        if (digest(fixed(folder/"input.pdf"))!=q["digest"] or digest(preview)!=ref["sha256"] or report["domain"]!=DOMAIN or report["dispatchable"] is not False
                or report["id"]!=ref["id"] or report["config"]!=q or report["version"]!=1
                or read(folder/"request.json")!=dict(q,domain=DOMAIN)):
            raise ValueError
        for name,h in report["files"].items():
            if not re.fullmatch("[a-z0-9_-]+[.]json",name) or digest(fixed(folder/"scan"/name))!=h:
                raise ValueError
    except (OSError,ValueError,KeyError):
        raise Block("预检证据缺失、变更或与本篇不符，请重新预检。") from None
    if "price" in report and time.time()>=min(report["price"]["expires"],report["deadline"]):
        raise Block("原计划或价表已过期，请重新预检。")
    return report


def request(payload):
    match payload:
        case {"action":"catalog"} if len(payload)==1:
            return catalog()
        case {"action":"inspect","path":name} if len(payload)==2:
            return inspect(name)
        case {"action":"restore","config":q,"ref":ref} if len(payload)==3:
            return restore(q,ref)
        case {"action":"prepare","config":q} if len(payload)==2:
            return prepare(q)
        case _:
            raise Block("隔离入口拒绝此操作或额外参数。")


if __name__=="__main__":
    try:
        if len(sys.argv)!=1:
            raise Block("禁止额外参数。")
        value=request(json.loads(sys.stdin.buffer.read(65536)))
        print("RESULT "+json.dumps(value,ensure_ascii=True))
    except Exception as exc:
        print("ERROR "+(str(exc) if isinstance(exc,Block) else "离线预检不可用，请核对输入、配置和运行环境。"))
        sys.exit(1)
