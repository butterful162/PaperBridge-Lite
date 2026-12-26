"""Internal API tasks. Only attempts.json is authoritative for local charges.
Prices are integer micro-currency per million tokens, rounded UP per attempt.
No supplier bill, guaranteed token bound, CLI entry or automatic retry here.
"""
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from api_backend import ApiBackend, encode, instructions, request, strict_json
from api_plan import (CACHE_NAME, DIGEST, NAME, SAMPLE_SECONDS, approval_digest, batch_plan, configuration,
                      validate_plan)
from api_transport import MAX_REQUEST
import api_price as prices
from api_price import band, charge, snapshot
from diagnostics import atomic_json
from recovery import (Chain, Journal, LIMIT, ZERO, exclusive, hash_file, inventory, run_path,
                      seal, totals)
from service import CodexCandidates, candidate_payload, fingerprint, formula_mode, MARKERS

REQUIRED = {"chain.json","api-approval.json","attempts.json","checkpoint.json"}
ROOT = {"approved-plan.json","api-source.json","api-profile.json","api-price.json"}
UID = re.compile("[0-9a-f]{32}")


def check(ok):
    if not ok:
        raise ValueError("API task evidence or authorization mismatch")


def read(path, digest=None):
    with path.open("rb") as stream:
        data = stream.read(LIMIT+1)
    check(len(data) <= LIMIT and (digest is None or sha256(data).hexdigest() == digest))
    return strict_json(data.decode("utf-8"))


def once(path, value):
    with path.open("xb") as stream:
        stream.write(value.encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())


def validate_price(plan, config, price):
    validate_plan(plan)
    if prices.reviewed(price):
        check(config["provider"]=="deepseek" and plan["currency"]=="CNY"
              and fingerprint(price)==plan["price_sha256"]==fingerprint(snapshot(config["model"],price["version"])))
        return
    check(not plan.get("first_sample"))
    check(price.get("version") in ("TEST_ONLY_v1","fixture") and set(price) == {"provider","model","currency","input_miss","output","expires","version"}
          and all(type(price[k]) is int and price[k] > 0 for k in ("input_miss","output","expires"))
          and NAME.fullmatch(price["version"]) and price["currency"] == plan["currency"]
          and price["provider"] == config["provider"] and price["model"] == config["model"]
          and fingerprint(price) == plan["price_sha256"])


def require_current(price,now):
    if prices.reviewed(price):
        check(prices.current(price,now))


def sample_step(plan, previous, stage, keys):
    if not plan.get("first_sample"):
        return
    check(keys == plan["keys"] and len(previous) < 2 and stage == ("drafts","reviewed")[len(previous)])
    if previous:
        draft = previous[0]
        check(draft["stage"]=="drafts" and draft["keys"]==keys and draft["state"]=="provider_completed"
              and draft.get("usage") and not draft.get("rejected_keys") and set(draft.get("saved",{}))==set(keys))


BLOCK_HINTS = {
    "paid_stopped":"续作未完成。旧授权不可复用，须重新核验。",
    "local_pending":"有单元待处理。其余合格译文保留，补齐前禁止交付。请用 local-scope 核验。",
    "quality_stopped":"额外修订已消费且未完整通过，禁止再次修订或继续派发。",
    "sample_failed":"首次小样未通过校验。禁止修订、部分审校或续发，请保留原始记录。",
    "sample_stopped":"首次小样已中止，不可再次派发。请保留回执供复核。",
    "incomplete_repair":"上一轮译文校验未通过，定点修订未完成。可能已计费，禁止自动重发，请保留任务并核对回执。",
    "unknown_usage":"缺少可信用量，预算预留保持冻结，请核对供应商账单。",
    "in_flight":"上一次请求结果未明，禁止重复发送，请保留预留并核对账单。",
    "terminal_rejection":"定点修订后仍未通过质量检查，停止续发，请核查拒绝记录。",
    "paid_without_candidate":"已有用量但缺少合格候选，请核对回执，禁止自动重做。",
    "over_reservation":"实报用量超过预留，已停止派发，请核对账单。",
}


def limits(plan):
    return [plan["max_requests"], plan["max_tokens"], plan["max_cost_micros"]]


@dataclass
class Account:
    spent: list = field(default_factory=lambda:[0,0,0])
    held: list = field(default_factory=lambda:[0,0,0])
    blocks: list = field(default_factory=list)
    seen: set = field(default_factory=set)

    def balance(self):
        return dict(spent=self.spent[:], held=self.held[:], blocks=self.blocks[:])

    def fits(self, plan, reserve):
        return all(a+b+c <= cap for a,b,c,cap in zip(self.spent,self.held,reserve,limits(plan),strict=True))

    def add(self, row, plan, profile, price, approval):
        uid = row["attempt_id"]
        check(uid not in self.seen and UID.fullmatch(uid))
        self.seen.add(uid)
        if row["state"] in ("prepared","not_sent"):
            check("reservation" not in row)
            return
        check(not self.blocks and approval["kind"] == "dispatch")
        size, stamp = row["request_bytes"], row["reserved_at"]
        check(type(size) is int and 0 < size <= MAX_REQUEST and DIGEST.fullmatch(row["request_sha256"])
              and type(stamp) is int and 0 < stamp < approval["expires"]
              and row["price_sha256"] == plan["price_sha256"])
        reserve = charge(price,size,profile["output_limit"])
        check(fingerprint(row["reservation"]) == fingerprint(reserve) and self.fits(plan,reserve))
        actual = row.get("usage")
        if actual is None:
            self.held = [a+b for a,b in zip(self.held,reserve)]
            self.blocks.append("in_flight" if row["state"] == "in_flight" else "unknown_usage")
            return
        period,hit = "peak",0
        if prices.reviewed(price):
            finished = row["received_at"]
            check(type(finished) is int and price["effective"] <= stamp)
            period = band(price,stamp,finished)
            hit = row["diagnostic"].get("cache_hit",0)
        consumed = charge(price,actual["input_tokens"],actual["output_tokens"],hit=hit,period=period)
        self.spent = [a+b for a,b in zip(self.spent,consumed)]
        if (actual["input_tokens"] > size or actual["output_tokens"] > profile["output_limit"]
                or any(a>b for a,b in zip(consumed,reserve))):
            self.blocks.append("over_reservation")
        if row["state"] != "provider_completed":
            self.blocks.append("paid_without_candidate")


@dataclass
class Snapshot:
    index: dict
    plan: dict
    profile: dict
    price: dict
    history: list
    account: Account
    rows: dict
    pending: dict
    prior: dict
    quality: dict = None
    affected: dict = None

    @property
    def deadline(self):
        return self.quality["deadline"] if self.quality else self.plan["deadline"]


def remaining(plan, persisted, resolved=None):
    return {stage:[k for k in plan["keys"] if k not in persisted[stage]
                   and (k not in persisted["rejected"] or k==resolved)]
            for stage in ("drafts","reviewed")}


def local(q):
    return isinstance(q,dict) and q.get("kind")=="unit-recovery-v1"


def effective(plan,q):
    if not local(q):
        return plan
    check(type(q["add"]) is int and 0<=q["add"]<=4*len(plan["keys"])
          and q["prior_limits"][0]>=plan["max_requests"]
          and q["limits"]==[q["prior_limits"][0]+q["add"],plan["max_tokens"],plan["max_cost_micros"]])
    return dict(plan,max_requests=q["limits"][0])


def recovery_options(q):
    return {"options":(q["units"],q["add"])} if local(q) else {}


def paid(q):
    return local(q) or isinstance(q,dict) and q.get("kind") in ("paid-replacement-v1","paid-replacement-v2")


def binding(plan, chain, parent, run, slot, epoch, pending, balance, expires, claim, quality=None, extra=False):
    fields = dict(chain=chain,parent_seal=parent,run=run,slot=slot,epoch=epoch,pending=pending,
                  balance=balance,expires=expires,claim=claim)
    digest = approval_digest(plan,**fields)
    if plan.get("unit_mode") or local(quality):
        from api_paid import individual
        fields.update(unit_mode=True,single=sorted(individual(plan,quality)))
    if plan["retries"] or local(quality) or (quality and quality["kind"]=="paid-replacement-v2"):
        fields["adaptive"] = True
    if "predecessor" in plan:
        from api_closure import intent
        check((quality is None or paid(quality)) and not extra)
        fields["successor"] = fingerprint(intent(plan,chain,slot,epoch))
        digest = fingerprint([digest,fields["successor"]])
    if quality is not None:
        fields.update(quality=deepcopy(quality),extra=extra)
        digest = fingerprint([digest,quality,extra])
    return dict(kind="dispatch", **fields, digest=digest)


def slot_lock(domain, slot):
    check(UID.fullmatch(slot))
    return exclusive(domain/("slot-"+slot+".lock"))


def activity(folder, digest):
    # A crashed Windows worker cannot leave an apparently live, unsealed tail.
    check(DIGEST.fullmatch(digest))
    return open(folder/(".active-"+digest),"xb",opener=lambda p,f: os.open(p,f|os.O_TEMPORARY))


class Task:
    """One local domain for work, locks and claims. Policy is the project's verified policy.
    Lock order: root -> source -> slot -> worker -> short permit/cancellation lock.
    """
    def __init__(self, work, root, policy, *, clock=time.time):
        check(NAME.fullmatch(root) and not Path(root).is_reserved())
        self.chain = Chain(Path(work),root)
        self.policy, self.clock = policy, clock
        self.domain = self.chain.directory
        self.db = self.chain.work/"cache"/CACHE_NAME
        self.anchor = self.domain/("api-"+root+".head")

    def create(self, plan, source, config, price, slot, epoch):
        """Seal an immutable zero-dispatch planning node before the first approval."""
        validate_price(plan,config,price)
        require_current(price,self.clock())
        if plan.get("first_sample"):
            check(0 < plan["deadline"]-self.clock() <= SAMPLE_SECONDS)
        check(UID.fullmatch(slot) and type(epoch) is int and epoch>0)
        self._match(plan,source,config)
        with self.chain.locked(create=True):
            folder = run_path(self.chain.work,self.chain.root)
            folder.mkdir()
            settings = dict(cache_identity=plan["identity"], source_path=source["source_sha256"],
                            resource_mode=plan["resource"], repairs=[], bound_regions=[],
                            slot=slot, epoch=epoch, plan_id=plan["plan_id"])
            index = self.chain.begin(folder,settings)
            for name,value in (("approved-plan",plan),("api-profile",config),("api-price",price),
                               ("api-source",source),("api-approval",dict(kind="preflight"))):
                atomic_json(folder/(name+".json"), value)
            Journal(folder,plan,None,ZERO,database=self.db,policy=self.policy)
            self.chain.finish(index,folder)
            self._anchor(index)

    def _match(self, plan, source, config):
        check(configuration(self.chain.root,config["provider"],config["model"],config["output_limit"],
                            config["thinking"],instructions(self.policy),self.policy,deep=config.get("deep_review",False),segmented=config["template"] if "segments" in config else False) == config)
        if plan.get("first_sample"):
            check(source["pages"]=="1" and source["occurrences"]==[1,1] and source["wire"]==plan["logical"]
                  and (config["provider"],config["model"],config["thinking"],config["output_limit"])
                  == ("deepseek","deepseek-flash","disabled",512))
        names = dict(zip(plan["keys"],plan["logical"],strict=True))
        part = batch_plan(source,config,self.policy,[[names[k] for k in b] for b in plan["batches"]])
        check(all(plan[k] == value for k,value in part.items()))

    def _head(self, index):
        nodes = index["nodes"]
        return dict(chain=index["chain_id"], count=len(nodes), tail=fingerprint(nodes[-1]["identity"]),
                    root=fingerprint(nodes[0]["seal"]), seal=fingerprint(nodes[-1]["seal"]))

    def _anchor(self, index):
        atomic_json(self.anchor,self._head(index))

    def _load(self, active=None, *, readonly=False):
        from api_quality import burn, stage_check, transition
        import api_authorization as standard
        import api_paid
        # Never accept history, a prior tally or a seal from the caller.
        index = self.chain.verify(inspect_tail=True)
        check(fingerprint(read(self.anchor)) == fingerprint(self._head(index)))
        nodes = index["nodes"]
        check(not readonly or nodes[-1]["seal"] is not None)
        quality = resolved = None
        root = run_path(self.chain.work,self.chain.root)
        first = nodes[0]["seal"]
        check(first and ROOT <= first.keys())
        plan, source, profile, price = [read(root/name,first[name]) for name in
                ("approved-plan.json","api-source.json","api-profile.json","api-price.json")]
        validate_price(plan,profile,price)
        if "predecessor" in plan and active is None:
            check(nodes[-1]["seal"] is not None)
        if plan.get("first_sample"):
            check(len(nodes)<=2)
        self._match(plan,source,profile)
        settings = nodes[0]["identity"]["config"]
        check(settings["plan_id"] == plan["plan_id"] and settings["cache_identity"] == plan["identity"])
        history, account, prior = [], Account(), dict(ZERO)
        pending = dict(drafts=plan["keys"],reviewed=plan["keys"])
        for i,node in enumerate(nodes):
            folder = run_path(self.chain.work,node["run_id"])
            proof = node["seal"] if node["seal"] is not None else seal(folder)
            check(REQUIRED <= proof.keys() and node["identity"]["config"] == settings
                  and (not i or not ROOT.intersection(proof)))
            grant = read(folder/"api-approval.json",proof["api-approval.json"])
            entries = read(folder/"attempts.json",proof["attempts.json"])["entries"]
            cp = read(folder/"checkpoint.json",proof["checkpoint.json"])
            extra = grant.get("extra") is True
            stage_check(grant,entries)
            if not i:
                check(grant == {"kind":"preflight"} and not entries)
            else:
                check(not paid(quality) or paid(grant.get("quality")))
                if extra or paid(grant.get("quality")):
                    q = grant["quality"]
                    recover = transition if extra else api_paid.transition
                    prefix = Snapshot(index,plan,profile,price,history,account,{},pending,prior,quality)
                    view = recover(self,prefix,q["issued"],q["deadline"],q["runtime"],q["version"],
                                   historical=True,**({} if extra else {"kind":q["kind"],**recovery_options(q)}))
                    quality,price,account,pending = view.quality,view.price,view.account,view.pending
                    used = burn(self.domain,index["chain_id"]) if extra else api_paid.burn(self.domain,index["chain_id"],q)
                    check(used.read_bytes()==grant["digest"].encode("ascii"))
                deadline = quality["deadline"] if quality else plan["deadline"]
                check(UID.fullmatch(grant["claim"]) and type(grant["expires"]) is int
                      and 0 < grant["expires"] <= min(deadline,price["expires"])
                      and not account.blocks and any(pending.values()))
                expected = binding(plan,index["chain_id"],fingerprint(nodes[i-1]["seal"]),folder.name,
                                   settings["slot"],settings["epoch"],pending,account.balance(),
                                   grant["expires"],grant["claim"],quality,extra)
                check(fingerprint(expected) == fingerprint(grant)
                      and self._claim(grant).read_bytes() == grant["digest"].encode("ascii"))
            history.append((folder,proof))
            for j,row in enumerate(entries):
                check(row.get("successor")==grant.get("successor"))
                if plan.get("first_sample"):
                    sample_step(plan,entries[:j],row["stage"],row["keys"])
                billing = dict(plan,price_sha256=quality["price"]) if quality else plan
                account.add(row,effective(billing,quality),profile,price,grant)
                if plan.get("first_sample") and row.get("rejected_keys"):
                    account.blocks.append("sample_failed")
                    continue
                if not grant.get("unit_mode") and not extra and row.get("rejected_keys") and not row["stage"].startswith("repair_"):
                    if j+1 == len(entries) or entries[j+1]["stage"] != "repair_"+row["stage"] or (
                            entries[j+1]["state"]=="not_sent" or (entries[j+1]["state"]=="prepared" and folder!=active)):
                        account.blocks.append("incomplete_repair")
            for k,v in totals(entries).items():
                prior[k] += v
            if extra:
                # In the live node only the prepared single-key call may proceed.
                # A crash before the post-seal receipt must never promote its draft.
                if folder!=active:
                    done = used.with_suffix(".sealed")
                    if (node["seal"] and entries and not account.blocks
                            and entries[0].get("saved",{}).get(quality["key"],{}).get("table")=="drafts"
                            and done.is_file() and done.read_bytes()==fingerprint(proof).encode("ascii")
                            and standard.official_history(self,Snapshot(index,plan,profile,price,history,
                                                                      account,{},pending,prior,quality))):
                        resolved = quality["key"]
                    else:
                        account.blocks.append("quality_stopped")
            rejected = cp["persisted"]["rejected"]
            if resolved and rejected.get(resolved)!=fingerprint([["drafts","marker_mismatch"]]):
                resolved = None
            pending = remaining(plan,cp["persisted"],resolved)
            if grant.get("unit_mode"):
                pending = remaining(plan,dict(cp["persisted"],rejected={}))
                if folder!=active and (rejected or any(k in pending[r["stage"].removeprefix("repair_")]
                        for r in entries for k in r.get("rejected_keys",[])+r.get("missing_keys",[]))):
                    account.blocks.append("local_pending")
                continue
            if (grant.get("adaptive") and folder!=active and not account.blocks
                    and any(k in pending[r["stage"].removeprefix("repair_")]
                            for r in entries for k in r.get("missing_keys",()))):
                account.blocks.append("paid_without_candidate")
            if not extra and any(k!=resolved for k in rejected):
                account.blocks.append("terminal_rejection")
        if plan.get("first_sample") and len(nodes)>1 and active is None and any(pending.values()) and not account.blocks:
            account.blocks.append("sample_stopped")
        rows = inventory(self.db,plan,self.policy,history=history,prior=prior)
        if active is not None:
            check(folder == active and node["seal"] is None)
        elif node["seal"] is None:
            # Only a coherent interrupted node can be sealed. Never repair missing evidence.
            with exclusive(folder/".worker.lock",create=False):
                check(seal(folder) == proof)
                with self.permit(grant["claim"]):
                    self.chain.finish(index,folder)
                    self._anchor(index)
        affected = {}
        if "segments" in profile:
            from api_segments import replay
            original = None
            if local(quality):
                from recovery import _read_rows
                original = _read_rows(self.db,plan,self.policy,formula=formula_mode(profile))["drafts"]
            affected = replay(plan,profile,self.policy,history,rows["drafts"],original=original)
        if formula_mode(profile):
            # Keep a draft permutation visible even if review later restores original order.
            for k,s in zip(plan["keys"],plan["logical"],strict=True):
                for stage in ("drafts","reviewed"):
                    target = rows[stage].get(k)
                    if target and MARKERS.markers(s)!=MARKERS.markers(target):
                        affected.setdefault(k,[]).append([stage,fingerprint(target)])
        if quality is None and os.path.lexists(burn(self.domain,index["chain_id"])):
            account.blocks.append("quality_stopped")
        if paid(quality):
            done = used.with_suffix(".sealed")
            if active is None and (any(pending.values()) or not done.is_file()
                                   or done.read_bytes()!=fingerprint(proof).encode("ascii")):
                account.blocks.append("paid_stopped")
        elif os.path.lexists(api_paid.burn(self.domain,index["chain_id"])):
            account.blocks.append("paid_stopped")
        return Snapshot(index,plan,profile,price,history,account,rows,pending,prior,quality,affected)

    def status(self):
        with exclusive(self.chain.lock,create=False):
            state = self._load()
            return dict(**state.account.balance(),pending=state.pending,usage=state.prior,
                        hints=[BLOCK_HINTS[b] for b in state.account.blocks],
                        currency=state.plan["currency"],reviewed=state.rows["reviewed"])

    def offline(self):
        report = self.status()
        check(not any(report["pending"].values()) and "terminal_rejection" not in report["blocks"])
        return report  # Even a complete cache may carry unresolved charges.

    def _claim(self, grant):
        return self.domain/("claim-"+grant["claim"])

    def _proposal(self, state, run, expires, claim, *, extra=False):
        plan,index = state.plan,state.index
        if state.quality:
            import api_authorization as standard
            check(state.quality["runtime"]==standard.trial.runtime())
            if paid(state.quality):
                from api_paid import burn
                check(not extra and not os.path.lexists(burn(self.domain,index["chain_id"],state.quality))
                      and standard._verify_receipts(self,state,state.quality.get("failures",state.quality.get("failure"))))
            else:
                check(standard.official_history(self,state))
        check(not extra or state.quality)
        require_current(state.price,self.clock())
        if plan.get("first_sample"):
            check(len(index["nodes"])==1 and plan["deadline"]-self.clock()<=SAMPLE_SECONDS)
        check(NAME.fullmatch(run) and not Path(run).is_reserved()
              and not state.account.blocks and any(state.pending.values()) and UID.fullmatch(claim)
              and not run_path(self.chain.work,run).exists() and not self._claim(dict(claim=claim)).exists()
              and type(expires) is int and state.price.get("effective",1) <= self.clock() < expires <= min(state.deadline,state.price["expires"]))
        from api_closure import owner
        owner(self.chain.work,plan,index["chain_id"])
        settings = index["nodes"][0]["identity"]["config"]
        return binding(plan,index["chain_id"],fingerprint(index["nodes"][-1]["seal"]),run,
                       settings["slot"],settings["epoch"],state.pending,state.account.balance(),expires,claim,
                       state.quality,extra)

    def proposal(self, run, expires):
        with exclusive(self.chain.lock,create=False):
            return self._proposal(self._load(),run,expires,uuid4().hex)

    @contextmanager
    def permit(self, claim, *, create=True):
        """Only retry contention on the short lock, never a failed evidence check."""
        check(UID.fullmatch(claim))
        lock = self.domain/("permit-"+claim+".lock")
        end = time.monotonic()+2
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(exclusive(lock,create=create))
                    break
                except ValueError:
                    if time.monotonic()>=end:
                        raise TimeoutError("Cancellation lock unavailable") from None
                    time.sleep(.01)
            yield

    def _cancellable(self, claim, index, plan):
        from api_closure import owner
        work,root = self.chain.work,self.chain.root
        tail = index["nodes"][-1]
        config = index["nodes"][0]["identity"]["config"]
        check(fingerprint(read(self.anchor))==fingerprint(self._head(index))
              and config["plan_id"]==plan["plan_id"] and plan["identity"]["root_run_id"]==root)
        approval = work/("approval-"+claim)
        consumed = self.domain/("claim-"+claim)
        dispatching = tail["seal"] is None
        if dispatching:
            folder = run_path(work,tail["run_id"])
            grant = read(folder/"api-approval.json")
            parent = tail["identity"]["parent_seal"]
            check(tail["outcome"]=="running" and grant["run"]==folder.name and grant["claim"]==claim
                  and DIGEST.fullmatch(grant["digest"])
                  and consumed.read_bytes()==grant["digest"].encode("ascii")
                  and (folder/(".active-"+grant["digest"])).is_file())
            ledger = read(folder/"attempts.json")
            cp = read(folder/"checkpoint.json")
            check(ledger["run_id"]==grant["run"] and ledger["plan_id"]==cp["plan_id"]==plan["plan_id"]
                  and type(ledger["entries"]) is list and ledger["schema"]==cp["schema"]==2
                  and cp["current"]==(ledger["entries"][-1] if ledger["entries"] else None))
        else:
            check(not os.path.lexists(consumed))
            parent = fingerprint(tail["seal"])
        # Direct, offline Task executions have no workflow directory. They still
        # need a live worker and the exact burned grant, never just a proposal.
        if not dispatching or self.policy is None or root.startswith("api-") or os.path.lexists(approval):
            check(approval.resolve(strict=True)==approval)
            info = read(approval/"recollect.json")
            if not dispatching:
                grant = info["grant"]
                check(not os.path.lexists(run_path(work,grant["run"])))
            check(info["root"]==root and info["claim"]==claim and info["digest"]==grant["digest"]
                  and DIGEST.fullmatch(grant["digest"])
                  and type(info["expires"]) is int and info["expires"]==grant["expires"]
                  and fingerprint(info["grant"])==fingerprint(grant)
                  and not any(os.path.lexists(approval/name) for name in
                              ("stopped.json","dispatch/stopped.json","dispatch/run-receipt.json")))
            contract = approval/"send.json"
            if os.path.lexists(contract):
                receipt = read(contract)
                monitor = approval/"dispatch"
                if not dispatching and os.path.lexists(monitor):
                    check((monitor/(".active-"+hash_file(contract))).is_file())
                check(receipt["root"]==root and receipt["digest"]==grant["digest"]
                      and fingerprint(receipt["grant"])==fingerprint(grant)
                      and receipt["collection"]==hash_file(approval/"collection.json"))
                if not plan.get("first_sample"):
                    from api_authorization import granted
                    profile = read(work/root/"api-profile.json",index["nodes"][0]["seal"]["api-profile.json"])
                    check(fingerprint(receipt["scope"])==fingerprint(granted(plan,profile,grant)))
            else:
                check(not dispatching and not os.path.lexists(approval/"dispatch")
                      and (approval/(".active-"+grant["digest"])).is_file())
        expected = binding(plan,index["chain_id"],parent,grant["run"],config["slot"],config["epoch"],
                           grant["pending"],grant["balance"],grant["expires"],claim,
                           grant.get("quality"),grant.get("extra",False))
        check(fingerprint(expected)==fingerprint(grant) and type(grant["expires"]) is int
              and grant["expires"]<=grant.get("quality",plan)["deadline"])
        # Never acquire a root or worker lock underneath a permit.
        owner(work,plan,index["chain_id"],grant=grant,required=dispatching,full=False)
        check(fingerprint(read(self.anchor))==fingerprint(self._head(index)) and self.clock()<grant["expires"])

    def cancel(self, claim):
        from api_closure import owner
        check(UID.fullmatch(claim))
        try:
            # Full lineage verification may open closed ancestors. Do it before
            # the short lock, then recheck the chain, ownership and live tail.
            index = self.chain.verify(inspect_tail=True)
            proof = index["nodes"][0]["seal"]
            plan = read(self.chain.work/self.chain.root/"approved-plan.json",proof["approved-plan.json"])
            owner(self.chain.work,plan,index["chain_id"])
            with self.permit(claim,create=False):
                check(fingerprint(read(self.chain.index))==fingerprint(index))
                self._cancellable(claim,index,plan)
                marker = self.domain/("cancel-"+claim)
                if os.path.lexists(marker):
                    check(marker.resolve(strict=True)==marker and marker.is_file() and marker.stat().st_size==0)
                    return False
                once(marker,"")
                return True
        except TimeoutError:
            raise
        except (ValueError,KeyError,TypeError,IndexError,OSError):
            raise PermissionError("Inactive claim or conflicting cancellation evidence") from None

    def execute(self, grant, confirmed_digest, backend):
        """Rebuild the approval under lock. No mutable caller tally is authoritative."""
        grant = deepcopy(grant)
        with exclusive(self.chain.lock,create=False):
            state = self._load()
            extra = grant.get("extra") is True
            if paid(grant.get("quality")):
                from api_paid import burn, transition
            elif extra:
                from api_quality import burn, transition
            if extra or paid(grant.get("quality")):
                q = grant["quality"]
                state = transition(self,state,q["issued"],q["deadline"],q["runtime"],q["version"],
                                   **({} if extra else {"kind":q["kind"],**recovery_options(q)}))
            expected = self._proposal(state,grant["run"],grant["expires"],grant["claim"],extra=extra)
            check(fingerprint(grant)==fingerprint(expected) and confirmed_digest==expected["digest"]
                  and isinstance(backend,ApiBackend) and backend.config==state.profile
                  and backend.cache_identity==state.plan["identity"] and backend.policy is self.policy)
            source = state.plan["identity"]["source_sha256"]
            with exclusive(self.domain/("source-"+source+".lock")), slot_lock(self.domain,grant["slot"]):
                if state.quality or "predecessor" in state.plan:
                    from api_worker import ControlledBackend
                    check(isinstance(backend,ControlledBackend) and backend.standard is not None)
                backend.check_dispatch(self.chain.work,state.plan,grant)
                require_current(state.price,self.clock())
                check(self.clock()<grant["expires"])
                marker = self.domain/("unsettled-"+source)
                existing = marker.exists()
                from api_closure import owner
                owner(self.chain.work,state.plan,state.index["chain_id"],grant=grant)
                with self.permit(grant["claim"]):
                    check(self.clock()<grant["expires"] and not os.path.lexists(self.domain/("cancel-"+grant["claim"])))
                    if "predecessor" in state.plan:
                        owner(self.chain.work,state.plan,state.index["chain_id"],grant=grant,bind=True,full=False)
                    if getattr(backend,"trial",None) is not None:
                        from api_trial import consume
                        consume(self.chain.work,state.plan,grant,backend.trial)
                    if extra or paid(state.quality):
                        if not existing:
                            check(local(q) and q["redo"] and "predecessor" not in state.plan)
                            once(marker,state.index["chain_id"])
                        used = burn(self.domain,grant["chain"]) if extra else burn(self.domain,grant["chain"],q)
                        once(used,confirmed_digest)
                    elif not existing:
                        once(marker,state.index["chain_id"])
                    once(self._claim(grant),confirmed_digest)
                    folder = run_path(self.chain.work,grant["run"])
                    folder.mkdir()
                    self.chain.begin(folder,state.index["nodes"][0]["identity"]["config"],state.index)
                    self._anchor(state.index)
                with exclusive(folder/".worker.lock",create=False),activity(folder,confirmed_digest):
                    atomic_json(folder/"api-approval.json",grant)
                    journal = BudgetJournal(self,folder,state,grant)
                    backend.journal = journal
                    candidates = CodexCandidates(backend,self.policy,self.db,folder/"model-events.jsonl",journal=journal)
                    by_key = dict(zip(state.plan["keys"],state.plan["logical"],strict=True))
                    try:
                        if extra:
                            journal.batch = q["batch"]
                            good,bad = candidates.translate([by_key[q["key"]]],state.plan["context"])
                            check(not bad and not good and len(journal.entries)==1)
                        else:
                            from api_paid import groups
                            parts = (groups(state.plan,state.pending,state.quality) if journal.flexible
                                     else enumerate(state.plan["batches"],1))
                            for n,keys in parts:
                                journal.batch = n
                                candidates.translate([by_key[k] for k in keys],state.plan["context"])
                                check(not self._load(folder).account.blocks)
                    finally:
                        journal.closed = True
                        final = self._load(folder)
                        with self.permit(grant["claim"]):
                            self.chain.finish(final.index,folder)
                            self._anchor(final.index)
                        if final.plan.get("first_sample"):
                            final = self._load()
                    if extra:
                        import api_authorization as standard
                        check(not final.account.blocks and q["key"] in final.rows["drafts"]
                              and standard.official_history(self,final)
                              and not journal.cancelled.exists())
                        once(used.with_suffix(".sealed"),fingerprint(final.index["nodes"][-1]["seal"]))
                        check(not self._load().account.blocks)
                        return {}
                    # Only a normally completed, sealed owner may release its source.
                    check(not any(final.pending.values()) and not final.account.blocks
                          and not any(final.account.held) and final.index["nodes"][-1]["seal"])
                    owner(self.chain.work,final.plan,final.index["chain_id"],grant=grant,required=True)
                    if paid(final.quality):
                        import api_authorization as standard
                        check(not journal.cancelled.exists() and standard.official_history(self,final))
                        once(used.with_suffix(".sealed"),fingerprint(final.index["nodes"][-1]["seal"]))
                        check(not self._load().account.blocks)
                    if "predecessor" not in final.plan:
                        marker.unlink()
                    return final.rows["reviewed"]


class BudgetJournal(Journal):
    def __init__(self, task, folder, state, grant):
        self.task, self.grant, self.closed = task, grant, False
        self.overlay = local(state.quality)
        self.unit_mode = bool(grant.get("unit_mode"))
        self.flexible = bool(grant.get("adaptive"))
        self.paid_resume = paid(state.quality)
        if self.paid_resume and "primary" in state.quality:
            from api_paid import repair_context
            self.previous,self.primary,self.resume_feedback = repair_context(task,state)
        self.cancelled = task.domain/("cancel-"+grant["claim"])
        super().__init__(folder,state.plan,None,state.prior,database=task.db,policy=task.policy,
                         history=state.history)

    def bind(self, wire):
        check(not self.closed and self.entries[-1]["state"]=="prepared" and 0 < len(wire) <= MAX_REQUEST)
        self.wire = len(wire),sha256(wire).hexdigest()

    def start(self, stage, keys):
        # Do not let the next in-memory flush recreate a deleted active ledger.
        check(not self.closed and self.task.chain.worker_identity(self.folder)["run_id"]==self.folder.name)
        disk = read(self.folder/"attempts.json")
        cp = read(self.folder/"checkpoint.json")
        check(fingerprint(disk["entries"])==fingerprint(self.entries) and cp["persisted"]==self.persisted
              and cp["current"]==(self.entries[-1] if self.entries else None))
        sample_step(self.plan,self.entries,stage,keys)
        return super().start(stage,keys)

    def sending(self, row):
        # The worker already owns the root, source and slot. Replay the sealed
        # prefix before taking the short lock, then recheck the live request.
        check(not self.closed and self.entries[-1] is row and row["state"]=="prepared")
        current = self.task._load(self.folder)
        from api_closure import owner
        owner(self.task.chain.work,current.plan,current.index["chain_id"],grant=self.grant,required=True)
        with self.task.permit(self.grant["claim"]):
            check(not self.closed and self.entries[-1] is row and row["state"]=="prepared")
            disk = read(self.folder/"attempts.json")["entries"]
            check(not current.account.blocks and fingerprint(disk)==fingerprint(self.entries)
                  and read(self.folder/"api-approval.json")==self.grant)
            if current.plan.get("first_sample"):
                sample_step(current.plan,disk[:-1],row["stage"],row["keys"])
                check(self.plan==current.plan)
                policy = self.task.policy
                texts = current.plan["logical"]
                protected,payload = candidate_payload(policy,texts,[],row["stage"])
                if row["stage"]=="reviewed":
                    payload["draft"] = [policy.mask_draft(s,current.rows["drafts"][k],protection)
                                        for s,k,protection in zip(texts,row["keys"],protected,strict=True)]
                expected = request(current.profile,instructions(policy),encode(payload),2)
                check(self.wire==(len(expected),sha256(expected).hexdigest()))
            size,digest = self.wire
            reserve = charge(current.price,size,current.profile["output_limit"])
            stamp = int(self.task.clock())
            require_current(current.price,stamp)
            check(current.price.get("effective",1) <= stamp < self.grant["expires"] and not os.path.lexists(self.cancelled)
                  and current.account.fits(effective(current.plan,current.quality),reserve))
            row.update(request_bytes=size,request_sha256=digest,reservation=reserve,
                       reserved_at=stamp,price_sha256=fingerprint(current.price))
            self.writing = True
            super().sending(row)
            # A failed flush or incoherent readback never grants a permit.
            check(read(self.folder/"attempts.json")["entries"][-1]==row
                  and read(self.folder/"checkpoint.json")["current"]==row
                  and self.task.clock()<self.grant["expires"])
            self.writing = False
            if hasattr(self,"release"):
                self.release(row)

    def finish(self,row,detail,*,failed):
        if not getattr(self,"writing",False):
            if row["state"]=="in_flight":
                row["received_at"] = int(self.task.clock())
            super().finish(row,detail,failed=failed)
            if (failed and detail.get("usage") and detail.get("error_category")=="protocol"
                    and row["stage"].startswith("repair_") and "transport_sha256" in row
                    and ("quality" not in self.grant or self.flexible)):
                # Preserve only previously authenticated primary outputs and mask seeds.
                # Never capture the failed HTTP body or treat it as a candidate.
                from api_segments import nonces
                prior,outputs = self.primary
                data = dict(prior=nonces(prior),outputs=outputs,repair=nonces(self.wire_candidate[1]))
                if len(encode(data).encode())<=LIMIT:
                    atomic_json(self.folder/"paid-primary.json",data)
