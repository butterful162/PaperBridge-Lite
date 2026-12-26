"""One local user session. A confirmation is intent for one immutable backend plan."""
from contextlib import contextmanager, closing
import json
import msvcrt
import re
import sqlite3
import time
from uuid import uuid4

from service import fingerprint

LIVE = ("running","cancelling")
OPEN = (*LIVE,"queued","frozen")
END = ("blocked","cancelled","complete","frozen","expired")
TEST = "TEST_ONLY_G2A"
PRODUCTION = "GUI_LITE"
DIGEST = re.compile("[0-9a-f]{64}")


class Refused(ValueError):
    pass


def need(ok, message="任务、授权或执行位已变化，请刷新核对。"):
    if not ok:
        raise Refused(message)


def note(j,text):
    j["stage"]=text
    j["events"]=(j["events"]+[time.strftime("%H:%M:%S")+"  "+text])[-32:]


def public(j):
    return {k:v for k,v in j.items() if k not in ("private","session","config","accepted","older")}


def ticket(j):
    return {k:j[k] for k in ("id","binding","source","origin","revision","domain","run")}


def blocks(j):
    # API settlements and unverified exits remain global stops. A sealed CLI
    # interruption still locks its own source and can only yield to a new plan.
    return (j["state"]=="frozen" and not j.get("successor")
            and (j["plan"]["api"] or not j.get("verifiedStop")))


def history_calls(j):
    return j["plan"].get("resume",{}).get("prior",{}).get("model_calls",0)


def binding(j):
    return fingerprint({k:j[k] for k in ("id","domain","source","origin","revision","config","plan","private","expires")})


def source_ok(q):
    from pathlib import Path
    from recovery import hash_file
    path=Path(q["path"])
    need(path.is_absolute() and path.drive and not path.drive.startswith("\\") and path.suffix.lower()==".pdf"
         and path.resolve(strict=True)==path and path.stat().st_nlink==1 and hash_file(path)==q["digest"],
         "来源已变化，请重新导入并预检。")


@contextmanager
def slot(path):
    with path.open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            yield False
        else:
            try:
                yield True
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)


class Queue:
    def __init__(self,folder,domain,adapter):
        need(domain in (TEST,PRODUCTION))
        need(folder.resolve()==folder)
        folder.mkdir(exist_ok=True,parents=True)
        self.db=folder/"queue.sqlite3"
        self.lock=folder/"execution.lock"
        for f in (self.db,self.lock):
            need(f.resolve()==f and (not f.exists() or f.stat().st_nlink==1))
        self.domain,self.adapter=domain,adapter

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.db,timeout=10)) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, state TEXT NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            old=dict(db.execute("SELECT id,state FROM jobs"))
            jobs={key:json.loads(v) for key,v in old.items()}
            need(all(j["domain"]==self.domain and key==j["id"] and j["binding"]==binding(j) for key,j in jobs.items()))
            yield jobs
            need(sum(j["state"] in LIVE for j in jobs.values())<=1)
            for key,j in jobs.items():
                body=json.dumps(j,ensure_ascii=False,separators=(",",":"))
                if old.get(key)!=body:
                    db.execute("INSERT OR REPLACE INTO jobs VALUES(?,?)",(key,body))

    def stage(self,session,origin,q,parent=None):
        need(re.fullmatch("g1-[a-f0-9]{32}",origin["id"]) and DIGEST.fullmatch(origin["sha256"])
             and DIGEST.fullmatch(q["digest"]) and type(q["revision"])==int and q["revision"]>0)
        if parent is None:
            plan,private=self.adapter.prepare(q,origin)
            need("resume" not in plan)
        else:
            with self.transaction() as jobs:
                old=self.find(jobs,parent)
                need(old["config"]==q and old["origin"]==origin
                     and old["state"] in ("frozen","blocked") and not old.get("successor"))
            if q["api"]:
                need(old["state"]=="blocked" and old.get("started") and not old["unknown"]
                     and not old.get("offline") and not any(old["held"]),"费用仍待核账，或仅需离线排版。")
                plan,private=self.adapter.prepare(q,origin,old)
                info=plan["resume"]
                need(info["job"]==old["id"] and info["priorSpent"]==old["spent"])
            else:
                info=self.adapter.inspect(old)
                from gui_recovery import capacity
                capacity(info)
                plan,private=self.adapter.prepare(q,origin,info)
            need(plan["resume"]==info and info["parent"]==old["plan"]["root"])
        source_ok(q)
        need(plan["digest"]==q["digest"] and plan["model"]==q["model"] and plan["effort"]==q["effort"]
             and plan["optimize"] is q["optimize"] and plan["api"] is q["api"] and plan["resource"]=="low-memory")
        j=dict(domain=self.domain,id=("test-" if self.domain==TEST else "gui-")+uuid4().hex,source=q["digest"],
               revision=q["revision"],origin=origin,config=q,session=session,plan=plan,private=private,
               expires=min(int(time.time())+1800,plan["deadline"]),events=[],state="review",rank=0,
               spent=[0,0,0],held=[0,0,0],calls=0,completed=0,batch=0,unknown=False,run="",claim="")
        j["binding"]=binding(j)
        if parent:
            j.update(completed=info["reviewed"],batch=info.get("batch",0))
            if q["api"]:
                j.update(spent=info["priorSpent"],calls=info["priorSpent"][0])
        note(j,"恢复计划待本人核对" if parent else "新计划待逐篇核对")
        with self.transaction() as jobs:
            for other in jobs.values():
                if other["source"]!=j["source"]:
                    continue
                if parent and other["id"]==old["id"]:
                    need(not other.get("successor") and other["run"]==old["run"])
                    other["verifiedStop"]=True
                    continue
                if other.get("successor"):
                    continue
                if parent and other["state"] in ("expired","cancelled","blocked") and not other.get("started"):
                    continue
                need(other["state"] not in OPEN and not (other["origin"]==origin and other.get("accepted"))
                     and not (other["state"]=="blocked" and other.get("started") and not other["plan"]["api"]),
                     "本篇已占用或该版本已授权，请核对原任务。")
                if other["state"]=="review":
                    other["state"]="expired"
                    note(other,"已由新计划替代")
            jobs[j["id"]]=j
        return public(j)

    @staticmethod
    def find(jobs,t):
        j=jobs.get(t.get("id"))
        need(j and t==ticket(j))
        return j

    def check(self,j):
        need(time.time()<(j["expires"] if j["state"]=="review" else j["runUntil"]),"授权窗口已过期，请重新预检。")
        source_ok(j["config"])
        self.adapter.verify(j)

    def confirm(self,session,t,config,retained=None,resume=None):
        with self.transaction() as jobs:
            j=self.find(jobs,t)
            need(j["session"]==session and j["state"]=="review" and j["config"]==config)
        need(j["plan"].get("resume")==resume,"请核对本次恢复范围、累计请求上限及未核实用量风险。")
        pages=j["plan"].get("retained",[])
        need((retained or [])==pages and (not pages or all(type(n) is int for n in retained)),
             "请明确确认本篇保留原文的页码。")
        self.check(j)
        with self.transaction() as jobs:
            j=self.find(jobs,t)
            need(j["session"]==session and j["state"]=="review" and time.time()<j["expires"])
            need(not any(blocks(x) for x in jobs.values()),"存在未决任务，暂停授权。")
            if resume:
                parent=(jobs.get(resume["job"]) if j["plan"]["api"] else
                        next((x for x in jobs.values() if x["plan"]["root"]==resume["parent"]),None))
                need(parent and not parent.get("successor") and parent["state"] in ("frozen","blocked")
                     and parent["source"]==j["source"] and parent.get("verifiedStop"))
                j["acceptedRecovery"]=fingerprint(resume)
            need(not any(x["id"]!=j["id"] and x["source"]==j["source"] and x["state"] in OPEN
                         and not x.get("successor") and not (resume and x is parent)
                         for x in jobs.values()),"该论文已在队列中。")
            j.update(accepted=j["binding"],state="queued",rank=max(x["rank"] for x in jobs.values())+1)
            if pages:
                j["confirmed_retained"]=pages
                note(j,"已确认部分翻译，保留原文页 "+str(pages))
            note(j,"本篇已确认，等待串行执行")
            return public(j)

    def change(self,t,action):
        with self.transaction() as jobs:
            j=self.find(jobs,t)
            if action in ("up","down"):
                queued=self.waiting(jobs)
                need(j in queued)
                k=queued.index(j)+(1 if action=="down" else -1)
                need(0<=k<len(queued))
                other=queued[k]
                j["rank"],other["rank"]=other["rank"],j["rank"]
            elif action=="cancel":
                if j["state"] in ("queued","review"):
                    j["state"]="cancelled"
                    j["receipt"]=dict(run="",state="cancelled",time=int(time.time()),domain=self.domain)
                    note(j,"后端确认撤销，未派发")
                else:
                    need(j["state"] in LIVE and j["run"])
                    self.adapter.cancel(j)
                    j["state"]="cancelling"
                    note(j,"已请求停止，等待在途结果与终态")
            else:
                raise Refused("不支持此操作。")
            return public(j)

    @staticmethod
    def waiting(jobs):
        return sorted((x for x in jobs.values() if x["state"]=="queued"),key=lambda x:x["rank"])

    def update(self,key,run,fn):
        with self.transaction() as jobs:
            j=jobs[key]
            need(j["run"]==run and j["state"] in LIVE)
            fn(j)
            return j

    @contextmanager
    def cli_attempt(self,key,run,identity):
        # The same write transaction covers the final check and creation of the CLI process.
        with self.transaction() as jobs:
            j=jobs[key]
            need(j["state"]=="running" and j["run"]==run and j["accepted"]==j["binding"]
                 and time.time()<j["runUntil"] and j.get("started") and not j["plan"]["api"]
                 and j["cliIdentity"]==fingerprint(identity) and history_calls(j)+j["calls"]<j["plan"]["limits"][0])
            source_ok(j["config"])
            if self.domain==PRODUCTION:
                self.adapter.before_launch(j)
            yield
            j["calls"]+=1
            note(j,"CLI 请求已启动，等待返回")

    def status(self,session,attach=False,inspect=False):
        if attach:
            with slot(self.lock) as free,self.transaction() as jobs:
                for j in jobs.values():
                    if j["state"] in ("queued","review") and j["session"]!=session:
                        j["state"]="expired"
                        note(j,"会话结束，旧确认失效，未自动重放")
                    if free and j["state"] in LIVE:
                        j["state"]="frozen"
                        j["unknown"]=True
                        note(j,"执行位中断，未收到终态，禁止自动重发")
        with self.transaction() as jobs:
            rows=list(jobs.values())
        for j in rows:
            if j.get("successor"):
                continue
            if (inspect or attach) and j.get("started") and j["state"] in ("frozen","blocked") and not j["plan"]["api"] and self.domain==PRODUCTION:
                try:
                    info=self.adapter.inspect(j)
                    j.update(verifiedStop=True,assessment=info,completed=info["reviewed"],checkError="")
                except Exception as e:
                    j.update(verifiedStop=self.adapter.terminal(j),assessment=None,checkError=str(e) if isinstance(e,Refused) else "无法校验旧执行现场。")
                with self.transaction() as current:
                    row=current[j["id"]]
                    if row["run"]==j["run"] and not row.get("successor"):
                        row.update(verifiedStop=j["verifiedStop"],checkError=j["checkError"],assessment=j["assessment"])
                continue
            if j["state"] in LIVE or ((attach or inspect) and j.get("started")):
                try:
                    self.adapter.observe(j)
                except Exception:
                    j["stage"]="后端状态暂不可读，等待核实"
                    j["checkError"]=j["stage"]
                    j["unknown"]=True
                if (j["plan"]["api"] and j["state"] in ("blocked","frozen") and j.get("receipt")
                        and j.get("started") and not j["unknown"] and not any(j["held"])):
                    with self.transaction() as current:
                        row=current[j["id"]]
                        if row["state"]==j["state"] and not row.get("successor"):
                            j.update(state="blocked",checkError="")
                            note(j,"费用已核对，可离线排版" if j.get("offline") else "费用已核对，请重新确认缺项")
                            row.update(j)
                    continue
                if j["state"] not in LIVE and (j["unknown"] or j["state"]=="frozen") and not (
                        j["state"]=="complete" and not j["plan"]["api"] and j.get("unverified") and not j.get("checkError")):
                    j.update(state="frozen",unknown=True)
                    with self.transaction() as current:
                        row=current[j["id"]]
                        row.update(state="frozen",unknown=True,stage=j["stage"])
                        if (row["run"]==j["run"]
                                and j.get("batch",0)>0 and j.get("batchStatus")):
                            row.update(batch=j["batch"],batchStatus=j["batchStatus"])
        # Keep a review-only proposal off the active card until the user confirms.
        return [public(j) for j in rows if not j.get("successor")
                and not (j["state"]=="cancelled" and not j.get("accepted")) and not (
            j["plan"].get("resume") and not j.get("started") and j["state"] not in (*LIVE,"queued"))]

    def run(self,session):
        with slot(self.lock) as free:
            need(free,"已有任务占用执行位。")
            with self.transaction() as jobs:
                need(not any(x["state"] in LIVE or blocks(x) for x in jobs.values()))
                waiting=self.waiting(jobs)
                need(waiting)
                j=waiting[0]
                need(j["session"]==session and j["accepted"]==j["binding"] and not j["run"]
                     and (not j["plan"].get("resume") or j.get("acceptedRecovery")==fingerprint(j["plan"]["resume"]))
                     and j.get("confirmed_retained",[])==j["plan"].get("retained",[]))
                run=uuid4().hex
                now=int(time.time())
                j.update(state="running",run=run,startedAt=now,
                         runUntil=min(j["plan"]["deadline"],now+j["plan"].get("runSeconds",86400)))
                note(j,"派发前复核来源、计划与预算")
            key=j["id"]
            state,reason="blocked","派发前核验失败，旧确认已失效"
            try:
                self.check(j)
                state,reason="frozen","执行结果未核实，保留现场并冻结"
                outcome=self.adapter.execute(self,j)
                need(outcome[0] in END)
                state,reason=outcome
            except Exception:
                pass
            def finish(current):
                if current["state"]=="cancelling" and state=="blocked" and not current.get("started"):
                    current["state"]="cancelled"
                    note(current,"后端确认停止，未派发")
                else:
                    current["state"]=state
                    current["unknown"]|=state=="frozen"
                    note(current,reason)
                current["receipt"]=dict(run=run,state=current["state"],time=int(time.time()),domain=self.domain)
            return public(self.update(key,run,finish))


def handle(queue,p):
    session=p["session"]
    need(re.fullmatch("[a-f0-9]{32}",session))
    op=p["op"]
    if op=="select-cli" and queue.domain==PRODUCTION:
        need(isinstance(p["path"],str))
        with queue.transaction() as jobs:
            need(not any(j["state"] in (*LIVE,"queued") for j in jobs.values()),"请先等待队列空闲。")
            return queue.adapter.accounts(p["path"])
    if op=="accounts" and queue.domain==PRODUCTION:
        return queue.adapter.accounts()
    if op in ("versions","deliver"):
        if queue.domain==PRODUCTION:
            from gui_export import export
            return export(queue,p)
        return queue.adapter.export(p)
    if op in ("review","correct") and queue.domain==PRODUCTION:
        from gui_review import review
        return review(queue,p)
    if op=="readback" and queue.domain==PRODUCTION:
        from gui_production import recheck
        return recheck(queue,p)
    if op in ("retain","retention-plan") and queue.domain==PRODUCTION:
        from retained import retain
        return retain(queue,p)
    if op=="inspect":
        return queue.status(session,inspect=True)
    if op=="recover" and queue.domain==PRODUCTION:
        need(p.get("ticket"))
        return queue.stage(session,p["origin"],p["config"],p["ticket"])
    if op in ("attach","status"):
        return queue.status(session,op=="attach")
    if op=="stage":
        return queue.stage(session,p["origin"],p["config"])
    if op=="confirm":
        return queue.confirm(session,p["ticket"],p["config"],p.get("retained"),p.get("resume"))
    if op=="run":
        return queue.run(session)
    if op in ("cancel","up","down"):
        return queue.change(p["ticket"],op)
    raise Refused("未开放此操作。")


def serve(factory):
    import sys
    from contextlib import redirect_stdout
    from io import StringIO
    try:
        payload=json.loads(sys.stdin.buffer.read(4*1024*1024))
        with redirect_stdout(StringIO()):
            value=handle(factory(payload),payload)
        print("RESULT "+json.dumps(value,ensure_ascii=True))
    except Exception as e:
        import traceback
        failure=traceback.extract_tb(e.__traceback__)[-1]
        print("ERROR "+(str(e) if isinstance(e,Refused) else
                       f"候选预检未完成 · {type(e).__name__} / {failure.name} L{failure.lineno}"))
        return 2
    return 0
