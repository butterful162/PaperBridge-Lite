"""One private stdio exchange per API attempt. Ordinary transport requires a live single-request StandardPermit."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
if __name__=="__main__":
    sys.path[:0] = [str(HERE.parent),str(HERE.parents[1])]

from base64 import b64decode
from contextlib import contextmanager, nullcontext
import ctypes
from ctypes import wintypes
from hashlib import sha256
import os
import subprocess
import threading
import time
from uuid import uuid4

import api_segments as segments
import api_trial as trial
import api_authorization as standard
from api_backend import ApiBackend, check_echo, decode_response, encode, request, strict_json
from api_budget import UID, check
from api_plan import DIGEST, REQUEST_SECONDS, capability
from api_transport import MAX_BODY, MAX_REQUEST, Route
from api_vault import _dpapi, slot_identity, valid
from diagnostics import safe_api_detail
from service import fingerprint

MAX_FRAME = 2*MAX_REQUEST + 65536
CONTROL = 1024


def request_end(deadline,expires,seconds=REQUEST_SECONDS):
    now = time.monotonic_ns()
    return min(int(deadline*1e9),now+seconds*10**9,now+expires*10**9-time.time_ns())


def send(stream, obj, limit):
    data = encode(obj).encode()
    check(0 < len(data) <= limit)
    stream.write(len(data).to_bytes(4,"big")+data)
    stream.flush()


class PipeEOF(ValueError):
    pass


def receive(stream, limit):
    prefix = stream.read(4)
    if len(prefix)!=4:
        raise PipeEOF
    size = int.from_bytes(prefix,"big")
    check(0 < size <= limit)
    data = stream.read(size)
    if len(data)!=size:
        raise PipeEOF
    return strict_json(data.decode("utf-8"))


def validate(packet,*,production=True,released=False):
    ticket, config = packet["ticket"],packet["config"]
    capability(config)
    check(set(packet)=={"ticket","config","envelope","body"} and
          all(UID.fullmatch(ticket[k]) for k in ("attempt","claim","chain")) and
          all(DIGEST.fullmatch(ticket[k]) for k in ("plan","approval","request","profile")) and
          ticket["profile"]==fingerprint(config) and ticket["provider"]==config["provider"]
          and ticket["model"]==config["model"] and type(ticket["expires"]) is int
          and time.time()<ticket["expires"] and type(ticket["end_ns"]) is int
          and time.monotonic_ns()<ticket["end_ns"])
    proxy = ticket["proxy"]
    check(proxy is None or type(proxy) is list)
    route = Route(config["endpoint"],tuple(proxy) if proxy is not None else None)
    expected = slot_identity(ticket["provider"],ticket["slot"],ticket["epoch"])
    check(fingerprint(packet["envelope"]["identity"])==fingerprint(expected))
    wire = packet["body"].encode()
    check(0 < len(wire) <= MAX_REQUEST and sha256(wire).hexdigest()==ticket["request"])
    body = strict_json(packet["body"])
    system, user = body["messages"]
    prompt = strict_json(user["content"])
    check(fingerprint(segments.metadata(prompt))==fingerprint(
        {k:ticket[k] for k in ("protocol_mode","segment_counts") if k in ticket}))
    base = system["content"]
    if "protocol_mode" in ticket:
        check("standard" in ticket and fingerprint(base)==config["segment_system"])
    check(prompt.pop("unit_ids")==list(range(ticket["count"]))
          and request(config,base,encode(prompt),ticket["count"],on_wire=True)==wire)
    if "standard" in ticket:
        check("trial" not in ticket)
        standard.verify(ticket,config,released=released)
        standard.require_release()
    elif production or "trial" in ticket:
        check(DIGEST.fullmatch(ticket.get("trial","")))
        trial.verify(ticket,config,released=released)
    return route,wire


def serve(sender,*,production=False):
    """Untrusted service text stays here. The parent sees safe counts and accepted strings only."""
    incoming, outgoing = sys.stdin.buffer,sys.stdout.buffer
    packet = receive(incoming,MAX_FRAME)
    route,wire = validate(packet,production=production)
    ticket, envelope = packet["ticket"],packet["envelope"]
    nonce = uuid4().hex
    ready = dict(nonce=nonce,binding=fingerprint(packet),attempt=ticket["attempt"])
    send(outgoing,ready,CONTROL)
    permit = receive(incoming,CONTROL)
    check(permit==dict(ready,permit=True) and incoming.read(1)==b"")
    validate(packet,production=production,released=True)
    if "standard" in ticket:
        check(production)
        permit = standard.StandardPermit(packet)
    else:
        permit = trial.Permit(packet) if production else None
    detail,values,marker = {},None,None
    stage = "local"
    key = bytearray()
    try:
        key = _dpapi(bytearray(b64decode(envelope["blob"],validate=True)),envelope["identity"],False)
        valid(key)
        marker = key.decode("ascii")
        check_echo(strict_json(packet["body"]),marker)
        validate(packet,production=production,released=True)
        status,text = sender(route,wire,key,ticket["end_ns"]/1e9,detail,
                             **({"permit":permit} if production else {}))
        values,_ = decode_response(status,text,packet["config"],ticket["count"],marker,detail,ticket.get("segment_counts"),
                                   flexible=ticket.get("adaptive") is True)
        stage = "echo_block"
        check_echo(values,marker)
        stage = "commitment"
        if "protocol_mode" in ticket:
            content = sha256(text.encode("utf-8")).hexdigest()
            commitment = segments.commitment(values,content)
        else:
            commitment = fingerprint(values)
        if type(permit) is standard.StandardPermit and permit.origin and detail.get("usage"):
            from api_budget import once
            evidence = standard.proof(permit.origin,permit.peer,ticket["standard"],permit.packet,ticket["plan"],
                                      ticket["approval"],permit.row,commitment,safe_api_detail(detail))
            once(standard.WORK/".recovery"/("transport-"+ticket["attempt"]),
                 encode(dict(peer=permit.peer,proof=evidence,**(
                     {"response":commitment} if "segments" in packet["config"] else {}))))
    except Exception as exc:
        values = None
        detail["error_category"] = ("request_deadline" if isinstance(exc,TimeoutError)
                                    else "network" if isinstance(exc,OSError) else "protocol")
        if detail["error_category"]=="protocol":
            detail.setdefault("protocol_stage",stage)
    finally:
        if permit is not None:
            permit.closed = True
        key[:] = bytes(len(key))
    # Also attest measured usage when a v2 response has no usable candidate.
    if ("segments" in packet["config"] and values is None and detail.get("usage")
            and type(permit) is standard.StandardPermit and permit.origin):
        from api_budget import once
        kind = "invalid-segments" if "protocol_mode" in ticket else "invalid-values"
        rejected = fingerprint([kind,sha256(text.encode("utf8")).hexdigest()])
        proof = standard.proof(permit.origin,permit.peer,ticket["standard"],permit.packet,ticket["plan"],
                               ticket["approval"],permit.row,rejected,safe_api_detail(detail))
        once(standard.WORK/".recovery"/("transport-"+ticket["attempt"]),
             encode(dict(peer=permit.peer,proof=proof,response=rejected)))
    result = dict(attempt=ticket["attempt"],values=values,detail=safe_api_detail(detail))
    if "protocol_mode" in ticket and values is not None:
        result.update(structured_items=result.pop("values"),content_sha256=content)
    check(marker is not None and marker not in encode(result) and (values is None or time.monotonic_ns()<ticket["end_ns"]))
    send(outgoing,result,MAX_BODY+CONTROL)


def child_limits(job):
    # JOB_OBJECT_BASIC_LIMIT_INFORMATION. No grandchildren or breakaway.
    class Basic(ctypes.Structure):
        _fields_ = [(name,ctypes.c_int64) for name in ("process","job")] + [
            ("flags",wintypes.DWORD),("min",ctypes.c_size_t),("max",ctypes.c_size_t),
            ("count",wintypes.DWORD),("affinity",ctypes.c_size_t),
            ("priority",wintypes.DWORD),("scheduling",wintypes.DWORD)]
    info = Basic(flags=0x2000|8,count=1)
    # Kill-on-close requires the extended limit class. Keep the existing flags.
    buffer = ctypes.create_string_buffer(ctypes.sizeof(info)+48+4*ctypes.sizeof(ctypes.c_size_t))
    ctypes.memmove(buffer,ctypes.byref(info),ctypes.sizeof(info))
    check(job.k.SetInformationJobObject(job.h,9,buffer,len(buffer)))


@contextmanager
def child(end_ns, cancelled):
    from paperbridge.mathdev.capture_runtime import OwnedJob
    from paperbridge.daily.resources import MODE_ENV
    member = wintypes.BOOL()
    kernel = ctypes.WinDLL("kernel32")
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE,wintypes.HANDLE,ctypes.c_void_p]
    check(kernel.IsProcessInJob(-1,None,ctypes.byref(member)) and member.value
          and os.environ.get(MODE_ENV) in ("low-memory","default"))
    job = OwnedJob()
    proc,watcher = None,None
    stop = threading.Event()
    try:
        child_limits(job)
        proc = subprocess.Popen([sys._base_executable,"-I","-B","-S","-X","utf8",str(HERE)],
            cwd=HERE.parent,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            close_fds=True,env={"SYSTEMROOT":os.environ["SYSTEMROOT"]},
            creationflags=subprocess.CREATE_NO_WINDOW | 4)
        job.assign_and_resume(proc)
        def watch():
            while not stop.wait(.025):
                if time.monotonic_ns() >= end_ns or cancelled.exists():
                    if proc.poll() is None:
                        proc.kill()
                    return
        watcher = threading.Thread(target=watch,daemon=True)
        watcher.start()
        yield proc
        check(proc.wait(timeout=max(0,(end_ns-time.monotonic_ns())/1e9))==0
              and not proc.stdout.read(1))
        # Windows can signal the process handle before removing the PID from the Job.
        drain_end = min(end_ns,time.monotonic_ns()+1_000_000_000)
        while job.ids():
            check(time.monotonic_ns()<drain_end)
            time.sleep(.01)
    finally:
        stop.set()
        if watcher is not None:
            watcher.join()
        job.close()
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()
            proc.stdin.close()


class ControlledBackend(ApiBackend):
    def __init__(self, source, config, policy, *, vault, deadline, proxy=None):
        super().__init__(source,config,policy,driver=None,clock=time.monotonic,
                         deadline=deadline,proxy=proxy,echo_marker=uuid4().hex)
        self.vault = vault
        self.trial = self.standard = None

    def check_dispatch(self, work, plan, grant):
        from adapter import AdapterError
        from api_driver import require_isolation
        from paperbridge.daily.resources import MODE_ENV
        super().check_dispatch(work,plan,grant)
        check(self.vault.work==work and self.vault.folder==work/".api-slots"
              and os.environ.get(MODE_ENV)==plan["resource"])
        try:
            if self.standard is not None:
                check(self.trial is None)
                frozen,profile,bound = standard.contract(work,self.config["root_run_id"],grant["claim"],self.standard)
                check(frozen==plan and profile==self.config and fingerprint(bound)==fingerprint(grant))
                standard.require_release()
                from api_driver import require_standard_transport
                require_standard_transport()
            elif self.trial is None:
                require_isolation()
            else:
                frozen,profile = trial.scope(work,self.config["root_run_id"])
                check(frozen==plan and self.config==profile and self.route.proxy is None)
            self.vault.envelope(self.config["provider"],grant["slot"],grant["epoch"])
            if self.standard is not None:
                trial.accept("send",self.standard)
        except (OSError,ValueError):
            raise AdapterError("local","API dispatch unavailable") from None

    def _invoke(self, wire, count, permit):
        from paperbridge.daily.resources import budget, MODE_ENV, RESOURCE_MODES
        j = self.journal
        grant, row = j.grant,j.entries[-1]
        check(not j.closed and self.vault.work==j.task.chain.work and not j.cancelled.exists()
              and os.environ[MODE_ENV]==j.plan["resource"])
        if self.standard is not None:
            standard.verify_wire(j,self.config,wire)
        budget(j.folder,"codex_translation",resource=RESOURCE_MODES[j.plan["resource"]],record=False)
        envelope = self.vault.envelope(self.config["provider"],grant["slot"],grant["epoch"])
        end_ns = request_end(self.deadline,grant["expires"],j.plan.get("request_seconds",REQUEST_SECONDS))
        check(end_ns>time.monotonic_ns())
        ticket = dict(provider=self.config["provider"],model=self.config["model"],profile=fingerprint(self.config),
                      proxy=self.route.proxy,slot=grant["slot"],epoch=grant["epoch"],chain=grant["chain"],
                      approval=grant["digest"],claim=grant["claim"],attempt=row["attempt_id"],count=count,
                      plan=j.plan["plan_id"],request=sha256(wire).hexdigest(),expires=grant["expires"],end_ns=end_ns)
        if self.trial is not None:
            ticket["trial"] = self.trial
        elif self.standard is not None:
            ticket["standard"] = self.standard
            if getattr(j,"flexible",False):
                ticket["adaptive"] = True
            if "successor" in grant:
                ticket["successor"] = grant["successor"]
            ticket.update({k:row[k] for k in ("protocol_mode","segment_counts") if k in row})
        packet = dict(ticket=ticket,config=self.config,body=wire.decode(),envelope=envelope)
        try:
            return self._exchange(packet,end_ns,j,grant,row,count,permit)
        except Exception as error:
            if j.cancelled.exists():
                self.last_response["error_category"] = "cancelled"
            elif time.monotonic_ns()>=end_ns or isinstance(error,(TimeoutError,subprocess.TimeoutExpired)):
                self.last_response["error_category"] = "request_deadline"
            elif isinstance(error,(PipeEOF,BrokenPipeError)):
                self.last_response["error_category"] = "local"
            raise

    def _exchange(self,packet,end_ns,j,grant,row,count,permit):
        ticket,envelope = packet["ticket"],packet["envelope"]
        controlled = self.trial is not None or self.standard is not None
        proof = trial.handoff("request",fingerprint(packet)) if controlled else nullcontext()
        with child(end_ns,j.cancelled) as process, proof:
            send(process.stdin,packet,MAX_FRAME)
            ready = receive(process.stdout,CONTROL)
            check(set(ready)=={"attempt","binding","nonce"} and UID.fullmatch(ready["nonce"])
                  and ready["attempt"]==row["attempt_id"] and ready["binding"]==fingerprint(packet))
            def release(saved):
                check(saved is row and row["request_sha256"]==ticket["request"]
                      and time.monotonic_ns()<end_ns and time.time()<grant["expires"] and not j.cancelled.exists())
                self.verify_binding()
                check(self.vault.work==j.task.chain.work and self.route.binding==j.plan["transport"])
                check(self.vault.envelope(self.config["provider"],grant["slot"],grant["epoch"])==envelope)
                send(process.stdin,dict(ready,permit=True),CONTROL)
                process.stdin.close()
            j.release = release
            try:
                permit()
            finally:
                del j.release
            result = receive(process.stdout,MAX_BODY+CONTROL)
            check(result["attempt"]==ticket["attempt"])
            detail = safe_api_detail(result["detail"])
            # No v2 IPC counts reach exception accounting before the child's proof.
            bound = self.standard is not None and "segments" in self.config
            if bound:
                from api_driver import require_standard_transport
                from api_budget import read
                if not detail.get("usage"):
                    self.last_response.update(detail)
                    self.last_response.setdefault("protocol_stage","usage")
                    raise ValueError("Unverified response usage")
                self.last_response["protocol_stage"] = "commitment"
                receipt = j.task.domain/("transport-"+row["attempt_id"])
                row["transport_sha256"] = trial.hash_file(receipt)
                witness = read(receipt,row["transport_sha256"])
                check(witness["proof"]==standard.proof(require_standard_transport(),witness["peer"],
                      ticket["standard"],fingerprint(packet),ticket["plan"],ticket["approval"],row,witness["response"],detail))
            self.last_response.update(detail)
            check("error_category" not in detail and detail.get("http_status")==200)
            if "protocol_mode" in ticket:
                check(set(result)=={"structured_items","content_sha256","attempt","detail"})
                values = segments.parse(result["structured_items"],ticket["segment_counts"],gaps=bool(ticket.get("adaptive")))
                row["content_sha256"] = result["content_sha256"]
                digest = segments.commitment(values,row["content_sha256"])
            else:
                check(set(result)=={"values","attempt","detail"})
                values = result["values"]
                check(type(values) is list and len(values)==count and all(
                    (s is None and ticket.get("adaptive")) or (type(s) is str and s.strip()) for s in values))
                digest = fingerprint(values)
            if bound:
                check(digest==witness["response"] and detail.get("gap_mask",0)==
                      sum(1<<i for i,v in enumerate(values) if v is None))
            self.last_response["protocol_stage"] = "echo_block"
            check_echo(values,self.marker)
            self.last_response.pop("protocol_stage",None)
            if self.standard is not None:
                row["response_sha256"] = digest
                if detail.get("usage") and not bound:
                    receipt = j.task.domain/("transport-"+row["attempt_id"])
                    row["transport_sha256"] = trial.hash_file(receipt)
            return values,detail.get("usage",{})


if __name__=="__main__":
    if sys.argv[1:]==["--check-release"]:
        from api_release import check_process
        sys.exit(check_process())
    from api_driver import official
    try:
        serve(official,production=True)
    except BaseException:
        os._exit(77)
