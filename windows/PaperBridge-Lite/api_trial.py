"""Reviewed single-use synthetic trials on the trusted Windows desktop. No ambient switches."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from hashlib import sha256
import os
import product_paths as _pb
from pathlib import Path
import re
import sys
import time
import _winapi

from api_backend import encode
from api_budget import UID, check, limits, once, read, validate_price
from api_plan import DIGEST, REQUEST_SECONDS, SAMPLE_SECONDS, SAMPLE_TEXT, identity
from api_price import current, snapshot
from personal_runtime import python
from recovery import hash_file
from service import fingerprint

APP = Path(__file__).resolve().parent
WORK = _pb.WORK
PDF = "046ef41f8bf5ccbf661cc6580d11dcdfcc8157fe4f24ac6a9ac291b4e472af01"
PRICE = "2b10df2236c5191c684c33c78366754d67768bec52b1b2baa6f288d82e028412"
ENDPOINT = "https://api.deepseek.com/chat/completions"
CUTOFF = 1797955200  # 2026-12-23 00:00 Beijing, even if the active pointer changes
USED = "first-sample-used"
FIRST_ROOT = "api-8875a9cf79ad466c"
FIRST_RUN = "send-d771331ff8334aaa"
SECOND_ROOT = "api-791d297535deb6ea"
SECOND = "supplement-401"
PRIOR_SHA256 = "4f07cf17e0d6b761ef468fe306e4c71cd5a8548fafb9d59d6de52a543e4a7d3d"


def prior_digest():
    # Pin the original sealed nodes, claim, attempt, contract and unresolved source.
    domain = WORK/".recovery"
    check((domain/USED).resolve(strict=True)==domain/USED)
    used = read(domain/USED)
    check(used["root"]==FIRST_ROOT and UID.fullmatch(used["claim"]))
    paths = [domain/name for name in (USED,"first-sample-drafts","unsettled-"+PDF,
             FIRST_ROOT+".json","api-"+FIRST_ROOT+".head","claim-"+used["claim"])]
    paths.append(WORK/("approval-"+used["claim"])/"send.json")
    for node in (FIRST_ROOT,FIRST_RUN):
        paths.extend(WORK/node/name for name in ("chain.json","api-approval.json","attempts.json","checkpoint.json"))
    paths.extend(WORK/FIRST_ROOT/name for name in ("approved-plan.json","api-source.json","api-price.json","api-profile.json"))
    check(not os.path.lexists(domain/"first-sample-reviewed"))
    check(all(path.resolve(strict=True)==path for path in paths))
    return fingerprint([(path.relative_to(WORK).as_posix(),hash_file(path)) for path in paths])


def runtime():
    HERE = Path(__file__).resolve().parent
    paths = [*HERE.glob("*.py"),*HERE.glob("local-*.json"),*HERE.parent.glob("*.py"),
             *(HERE.parent/"paperbridge").rglob("*.py"),
             HERE.parent/"skills/paperbridge-lite/scripts/entry.py",python(),Path(sys._base_executable)]
    return fingerprint([(path.relative_to(HERE.parent).as_posix(),hash_file(path)) for path in sorted(paths)])


def trial_work(root):
    return WORK/SECOND if root==SECOND_ROOT else WORK


def used_path(work):
    # Both burns survive outside the supplemental workspace, even if it is lost.
    return WORK/".recovery"/(SECOND+"-used" if work==WORK/SECOND else USED)


def supplement_ready():
    now = time.time()
    price = snapshot("deepseek-flash")
    check(Path(__file__).resolve().parent==APP and prior_digest()==PRIOR_SHA256
          and current(price,now) and fingerprint(price)==PRICE
          and not os.path.lexists(used_path(WORK/SECOND)) and now+SAMPLE_SECONDS<=CUTOFF)


def enrollment(work,slot,epoch):
    check(work==WORK/SECOND and work.resolve(strict=True)==work and prior_digest()==PRIOR_SHA256)
    check(UID.fullmatch(slot) and slot!=read(WORK/".recovery"/USED)["slot"] and type(epoch) is int and epoch==1)
    return dict(root=SECOND_ROOT,prior=PRIOR_SHA256,slot=slot,epoch=epoch,runtime=runtime())


def scope(work,root,*,unused=True):
    check(Path(__file__).resolve().parent==APP and work==trial_work(root) and re.fullmatch("api-[0-9a-f]{16}",root))
    domain = work/".recovery"
    folder = work/root
    for path in (work,domain,folder):
        check(path.resolve(strict=True)==path and not path.is_junction() and not path.is_symlink())
    if unused:
        check(not os.path.lexists(used_path(work)))
    plan = read(folder/"approved-plan.json")
    config = read(folder/"api-profile.json")
    price = read(folder/"api-price.json")
    record = read(folder/"api-source.json")
    validate_price(plan,config,price)
    if root==SECOND_ROOT:
        nodes = read(domain/(root+".json"))["nodes"]
        check(type(nodes) is list and 1<=len(nodes)<=2)
        settings = nodes[0]["identity"]["config"]
        expected = enrollment(work,settings["slot"],settings["epoch"])
        check(read(domain/"enrollment.json")==expected and plan["runtime"]==expected["runtime"]
              and settings["plan_id"]==plan["plan_id"])
    now = time.time()
    check(plan.get("first_sample") is True and plan["transport"]=="direct"
          and plan["price_sha256"]==PRICE and current(price,now)
          and plan["sample_start"]<=now<plan["deadline"]<=CUTOFF
          and plan["deadline"]-plan["sample_start"]==SAMPLE_SECONDS==900 and REQUEST_SECONDS==180
          and config["root_run_id"]==root and config["provider"]=="deepseek" and config["endpoint"]==ENDPOINT
          and (config["model"],config["thinking"],config["output_limit"])==("deepseek-flash","disabled",512)
          and plan["identity"]==identity(record,config) and record["slot_assigned"] is True
          and record["filename"]=="Synthetic.pdf" and record["source_sha256"]==PDF and record["pages"]=="1"
          and record["wire"]==record["logical"]==list(SAMPLE_TEXT) and record["occurrences"]==[1,1]
          and record["context"]==record["regions"]==record["terms"]["entries"]==[]
          and record["terms"]["source_sha256"]==PDF and fingerprint(record["terms"])==record["terms_sha256"])
    source = work/(root+"-scan")/"input"/"Synthetic.pdf"
    check(source.resolve(strict=True)==source and hash_file(source)==PDF)
    return plan,config


# Each supervised child must consume a live, auto-reset Windows event from its
# own parent. The on-disk contract and command arguments alone are insufficient.
def event_name(parent,kind,digest):
    check(kind in ("send","request") and DIGEST.fullmatch(digest))
    return f"Local\\PaperBridge-5C-{parent}-{kind}-{digest}"


@contextmanager
def handoff(kind,digest):
    create = ctypes.WinDLL("kernel32",use_last_error=True).CreateEventW
    create.argtypes = (ctypes.c_void_p,wintypes.BOOL,wintypes.BOOL,wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    event = create(None,False,True,event_name(os.getpid(),kind,digest))
    error = ctypes.get_last_error()
    check(event)
    try:
        check(error!=183)  # ERROR_ALREADY_EXISTS
        yield
    finally:
        _winapi.CloseHandle(event)


def accept(kind,digest):
    acquire = ctypes.WinDLL("kernel32").OpenEventW
    acquire.argtypes = (wintypes.DWORD,wintypes.BOOL,wintypes.LPCWSTR)
    acquire.restype = wintypes.HANDLE
    event = acquire(0x100000,False,event_name(os.getppid(),kind,digest))
    check(event)
    try:
        check(_winapi.WaitForSingleObject(event,0)==0)
    finally:
        _winapi.CloseHandle(event)


def binding(root,plan,grant,contract):
    bound = dict(root=root,chain=grant["chain"],plan=plan["plan_id"],claim=grant["claim"],
                 digest=grant["digest"],contract=contract,slot=grant["slot"],epoch=grant["epoch"],
                 expires=grant["expires"])
    if root==SECOND_ROOT:
        bound.update(trial=SECOND,prior=PRIOR_SHA256,runtime=plan["runtime"],pdf=PDF,price=PRICE,
                     starts=plan["sample_start"],limits=limits(plan))
    return bound


def consume(work,plan,grant,contract):
    # Called inside the existing source and slot locks, before claim or execution node.
    root = plan["identity"]["root_run_id"]
    frozen,_ = scope(work,root)
    domain = work/".recovery"
    check(fingerprint(frozen)==fingerprint(plan) and grant["expires"]==plan["deadline"]
          and not (domain/("cancel-"+grant["claim"])).exists())
    approval = read(work/("approval-"+grant["claim"])/"send.json",contract)
    check(approval["root"]==root and approval["grant"]==grant and approval["digest"]==grant["digest"])
    if root==SECOND_ROOT:
        check(read(domain/"enrollment.json")==enrollment(work,grant["slot"],grant["epoch"]))
    accept("send",contract)
    once(used_path(work),encode(binding(root,plan,grant,contract)))


def verify(ticket,config,*,released):
    root = config["root_run_id"]
    work = trial_work(root)
    plan,profile = scope(work,root,unused=False)
    domain = work/".recovery"
    claim = ticket["claim"]
    contract = ticket["trial"]
    approval = read(work/("approval-"+claim)/"send.json",contract)
    grant = approval["grant"]
    check(approval["root"]==root and approval["digest"]==grant["digest"]==ticket["approval"]
          and fingerprint(config)==fingerprint(profile) and ticket["plan"]==plan["plan_id"]
          and ticket["chain"]==grant["chain"] and claim==grant["claim"]
          and (ticket["slot"],ticket["epoch"])==(grant["slot"],grant["epoch"])
          and ticket["expires"]==grant["expires"]==plan["deadline"] and ticket["proxy"] is None
          and ticket["count"]==2 and 0<ticket["end_ns"]-time.monotonic_ns()<=REQUEST_SECONDS*10**9
          and re.fullmatch("send-[0-9a-f]{16}",grant["run"])
          and read(used_path(work))==binding(root,plan,grant,contract)
          and (domain/("claim-"+claim)).read_bytes()==grant["digest"].encode("ascii")
          and not (domain/("cancel-"+claim)).exists())
    if root==SECOND_ROOT:
        enrolled = read(domain/"enrollment.json")
        check((grant["slot"],grant["epoch"])==(enrolled["slot"],enrolled["epoch"]))
    folder = work/grant["run"]
    rows = read(folder/"attempts.json")["entries"]
    check([v["stage"] for v in rows] in (["drafts"],["drafts","reviewed"]))
    row = rows[-1]
    check(row["keys"]==plan["keys"] and row["attempt_id"]==ticket["attempt"]
          and row["state"]==("in_flight" if released else "prepared"))
    if released:
        check(row["request_sha256"]==ticket["request"] and row["price_sha256"]==PRICE
              and read(folder/"checkpoint.json")["current"]==row)
    return row["stage"]


class Permit:
    """Child only, minted once after the durable in-flight transition, before DPAPI."""
    def __init__(self,packet):
        self.ticket,self.config = packet["ticket"],packet["config"]
        stage = verify(self.ticket,self.config,released=True)
        accept("request",fingerprint(packet))
        work = trial_work(self.config["root_run_id"])
        prefix = SECOND if work==WORK/SECOND else "first-sample"
        once(work/".recovery"/(prefix+"-"+stage),self.ticket["attempt"])
        self.used = self.closed = False

    def take(self,route,wire,deadline):
        check(not self.used and route.endpoint==ENDPOINT and route.proxy is None
              and sha256(wire).hexdigest()==self.ticket["request"] and deadline==self.ticket["end_ns"]/1e9)
        verify(self.ticket,self.config,released=True)
        self.used = True
