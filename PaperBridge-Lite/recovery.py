# SPDX-License-Identifier: AGPL-3.0-only
"""Durable, linear continuation of supervised SIWC tasks."""
from contextlib import closing, contextmanager
from collections import Counter
from hashlib import file_digest
import ipaddress
import json
import msvcrt
from pathlib import Path
import re
import socket
import sqlite3
from uuid import uuid4

from adapter import AdapterError
from diagnostics import atomic_json, optional_record, read_json, usage
from service import POLICY_VERSION, PROTOCOL_VERSION, fingerprint, validate


LIMIT = 16*1024*1024
PARENT_FILES = ("chain.json","approved-plan.json","checkpoint.json","attempts.json","error-summary.json",
                "status.json","run.log","run-receipt.json","samples.jsonl","stages.jsonl","reviewed.json",
                "rejected.json","translation-usage.json","translation-plan.json","scope.json","result.json",
                "collect.jsonl","model-events.jsonl","validated-wire.json","recovery-preflight.json",
                "offline-wire-order.json","wire-order.json","document-terms.json","document-term-audit.json",
                "candidate-layout-normalizations.jsonl","continuation.json")
ZERO = {"model_calls":0,"model_calls_without_usage":0,"input_tokens":0,"output_tokens":0,"total_tokens":0}
ID = re.compile(r"[A-Za-z0-9_-]{1,50}")
ATTEMPT_STATES = {"prepared","not_sent","in_flight","provider_failed","provider_completed"}
WIRE_ORDER_SCHEMA = 1


class WireOrderError(ValueError):
    """A source-free recovery planning diagnostic."""


def hash_file(path):
    with Path(path).open("rb") as stream:
        return file_digest(stream,"sha256").hexdigest()


def run_path(work, name):
    if not isinstance(name,str) or ID.fullmatch(name) is None:
        raise ValueError("Invalid recovery task identity")
    path = work/name
    if path.resolve() != work.resolve()/name:
        raise ValueError("Recovery tasks must use a direct local task path")
    return path


@contextmanager
def exclusive(path, *, create=True):
    with path.open("a+b" if create else "r+b") as handle:
        # Windows releases byte-range locks when the owning handle/process exits.
        # Locking beyond EOF is allowed, so the lock file never needs a write.
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            raise ValueError("Recovery chain or worker is already active") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)


def seal(folder):
    return {name:hash_file(folder/name) for name in PARENT_FILES if (folder/name).is_file()}


class Chain:
    def __init__(self, work, root):
        self.work = work.resolve()
        run_path(self.work,root)
        self.directory = self.work/".recovery"
        self.index = self.directory/(root+".json")
        self.lock = self.directory/(root+".lock")
        self.root = root

    @contextmanager
    def locked(self, *, create=False):
        if create:
            self.directory.mkdir(exist_ok=True)
        with exclusive(self.lock,create=create):
            if create:
                if self.index.exists():
                    raise ValueError("Recovery root already exists")
                yield None
            else:
                yield self.verify()

    def verify(self, *, active=None, sealed_run=None):
        index = read_json(self.index,LIMIT)
        nodes = index["nodes"]
        if (index["schema"]!=1 or index["root_run_id"]!=self.root or not nodes
                or nodes[0]["run_id"]!=self.root or len(nodes)!=len({n["run_id"] for n in nodes})):
            raise ValueError("Invalid or cyclic recovery chain")
        previous = None
        baseline = nodes[0]["identity"]["config"]
        for node in nodes:
            path = run_path(self.work,node["run_id"])
            identity = read_json(path/"chain.json",LIMIT)
            if (identity != node["identity"] or identity["run_id"] != node["run_id"]
                    or identity["chain_id"] != index["chain_id"] or identity["root_run_id"] != self.root
                    or identity["parent_run_id"] != (previous["run_id"] if previous else None)
                    or identity["parent_seal"] != (fingerprint(previous["seal"]) if previous else None)):
                raise ValueError("Parent task identity or chain seal changed")
            for key in ("cache_identity","source_path","resource_mode","repairs","bound_regions"):
                if identity["config"][key]!=baseline[key]:
                    raise ValueError("Recovery node changed the root identity")
            for key in ("wire_order_schema","document_term_schema"):
                if identity["config"].get(key)!=baseline.get(key):
                    raise WireOrderError("Recovery planning format changed in the chain")
            if node["seal"] is None:
                if sealed_run is not None:
                    raise ValueError("Layout task has no completed recovery seal")
                if node is not nodes[-1]:
                    raise ValueError("Unfinished node has an illegal child")
                if active is not None and path==active:
                    break  # The caller already holds this worker's exclusive lock.
                with exclusive(path/".worker.lock",create=False):
                    node["seal"] = seal(path)
                    node["outcome"] = outcome(path)
                    atomic_json(self.index,index)
            elif node["seal"] != seal(path):
                raise ValueError("Immutable task evidence changed")
            if node["run_id"] == sealed_run:
                return node
            previous = node
        if sealed_run is not None:
            raise ValueError("Layout task is missing from the sealed recovery chain")
        return index

    def begin(self, folder, config, index=None):
        if index is None:
            index = {"schema":1,"root_run_id":self.root,"chain_id":uuid4().hex,"nodes":[]}
        nodes = index["nodes"]
        parent = nodes[-1] if nodes else None
        identity = {"schema":1,"chain_id":index["chain_id"],"run_id":folder.name,"root_run_id":self.root,
                    "parent_run_id":parent["run_id"] if parent else None,
                    "parent_seal":fingerprint(parent["seal"]) if parent else None, "config":config}
        (folder/".worker.lock").touch(exist_ok=False)
        atomic_json(folder/"chain.json",identity)
        nodes.append({"run_id":folder.name,"identity":identity,"seal":None,"outcome":"running"})
        atomic_json(self.index,index)
        return index

    def finish(self,index,folder):
        node = index["nodes"][-1]
        if node["run_id"] != folder.name:
            raise ValueError("Recovery head changed during supervision")
        node["seal"] = seal(folder)
        node["outcome"] = outcome(folder)
        atomic_json(self.index,index)

    @classmethod
    def locate(cls,work,name):
        identity = read_json(run_path(work,name)/"chain.json",LIMIT)
        return cls(work,identity["root_run_id"])

    def head(self,index,name):
        node = index["nodes"][-1]
        if node["run_id"]!=name:
            raise ValueError("Only the latest recovery task can be continued")
        if node["outcome"] == "layout_ready":
            raise ValueError("This recovery chain already has both layout files")
        return node

    def plan_folder(self,index):
        for node in reversed(index["nodes"]):
            if node["seal"] and "approved-plan.json" in node["seal"]:
                return run_path(self.work,node["run_id"])
        raise ValueError("No source-bound recovery plan was saved")

    def wire_order(self,index,plan,*,online):
        root = index["nodes"][0]
        folder = run_path(self.work,self.root)
        identity = root["identity"]
        if identity["config"].get("wire_order_schema") == WIRE_ORDER_SCHEMA:
            if not root["seal"] or not {"approved-plan.json","wire-order.json"} <= root["seal"].keys():
                raise WireOrderError("Root plan and wire-order witness were not both sealed")
            for name in ("approved-plan.json","wire-order.json"):
                if not (folder/name).is_file() or hash_file(folder/name)!=root["seal"][name]:
                    raise WireOrderError("Sealed root plan or wire-order witness changed")
            if read_json(folder/"approved-plan.json",LIMIT)!=plan:
                raise WireOrderError("Selected recovery plan differs from the sealed root plan")
            return load_wire_order(folder,identity,plan)
        return None

    def source(self,identity):
        original = Path(identity["config"]["source_path"])
        snapshot = run_path(self.work,self.root)/"approved-source"/original.name
        return snapshot if snapshot.is_file() else original

    def worker_identity(self,folder):
        index = read_json(self.index,LIMIT)
        node = index["nodes"][-1]
        identity = read_json(folder/"chain.json",LIMIT)
        if node["run_id"]!=folder.name or node["identity"]!=identity or node["seal"] is not None:
            raise ValueError("Worker is not the active recovery task")
        return identity

    def previous(self,index):
        return combined(self.work,[n["run_id"] for n in index["nodes"]])


def reviewed_origin(work, name, source_sha256):
    """Anchor a local review to its rejected task without extending the sending chain."""
    prior = run_path(work,name)
    plan = read_json(prior/"translation-plan.json",LIMIT)
    if plan.get("source_sha256") != source_sha256 or (prior/"result.json").exists():
        raise ValueError("Review requires a rejected task for this source")
    files = ("run-receipt.json","translation-plan.json","reviewed.json","rejected.json")
    origin = {key:hash_file(prior/key) for key in files}
    usage = optional_record(prior/"translation-usage.json",LIMIT)
    if ((prior/"chain.json").exists() or (prior/".worker.lock").exists()
            or Chain(work,name).index.exists() or (prior/"approved-plan.json").exists()
            or str(usage.get("backend","")).startswith("siwc-")):
        node = Chain.locate(work,name).verify(sealed_run=name)
        if (node["identity"]["config"]["cache_identity"]["source_sha256"] != source_sha256
                or not {*files,"approved-plan.json"} <= node["seal"].keys()):
            raise ValueError("Invalid sealed review origin")
        origin["prior_seal"] = fingerprint(node["seal"])
    return origin


def reviewed_identity(source_sha256, continuation):
    return {"source_sha256":source_sha256, "reviewed_continuation":fingerprint(continuation)}


def outcome(folder):
    receipt = optional_record(folder/"run-receipt.json")
    if (receipt.get("exit_code")==0 and not receipt.get("error") and not receipt.get("remaining_at_job_close")
            and (folder/"result.json").is_file()):
        return "layout_ready"
    return "interrupted"


def scope_identity(scope):
    # Temporary carrier names and staged PDF serialization IDs vary between
    # independent collection runs. Bind the effective geometry and decisions.
    keep = ("regions","bibliography_only_pages","appendix_starts","bibliography_ambiguous",
            "refused","safety","front_matter","captions","caption_decorations")
    result = {k:scope[k] for k in keep if k in scope}
    caption = scope.get("caption_layout",{})
    result["caption_layout"] = {k:v for k,v in caption.items() if k!="staged_sha256"}
    figures = [{k:v for k,v in item.items() if k not in ("carrier_file","carrier_sha256")}
               for item in scope.get("region_protection",{}).get("regions",())
               if item.get("method")=="reviewed_native_figure"]
    if figures:
        result["source_bound_figures"] = figures
    tables = [{k:v for k,v in item.items() if k not in ("carrier_file","carrier_sha256")}
              for item in scope.get("region_protection",{}).get("regions",())
              if item.get("method")=="reviewed_native_table"]
    if tables:
        result["source_bound_tables"] = tables
    recovered = [{k:v for k,v in item.items() if k not in ("carrier_file","carrier_sha256")}
                 for item in scope.get("region_protection",{}).get("regions",())
                 if item.get("method") in ("subthreshold_visual_recovery",
                                           "automatic_caption_boundary",
                                           "automatic_tight_caption_boundary")]
    if recovered:
        result["recovered_regions"] = recovered
    if scope.get("source_bound_captions"):
        result["source_bound_captions"] = scope["source_bound_captions"]
    return result


def cache_key(source,context,policy,identity):
    return fingerprint({"source":source,"context":context,"target":"zh",
                        "glossary_policy":policy.fingerprint,"policy":POLICY_VERSION,
                        "protocol":PROTOCOL_VERSION,**identity})


def make_plan(logical, inputs, batches, context, scope, plan, policy, identity):
    record = {"schema":1,"source_sha256":plan["source_sha256"],"scope":fingerprint(scope_identity(scope)),
              "wire":fingerprint(inputs),"layout_plan":fingerprint(plan),"logical":logical,
              "context":context,"policy":policy.fingerprint,"protocol":PROTOCOL_VERSION,
              "quality":POLICY_VERSION,"identity":identity}
    record["keys"] = [cache_key(s,context,policy,identity) for s in logical]
    keyed = dict(zip(logical,record["keys"],strict=True))
    record["batches"] = [[keyed[s] for s in batch] for batch in batches]
    record["plan_id"] = fingerprint(record)
    return record


def load_plan(folder,policy,identity):
    plan = read_json(folder/"approved-plan.json",LIMIT)
    plan_id = plan["plan_id"]
    if (plan["schema"]!=1 or fingerprint({k:v for k,v in plan.items() if k!="plan_id"})!=plan_id
            or plan["identity"]!=identity or plan["policy"]!=policy.fingerprint
            or plan["quality"]!=POLICY_VERSION or plan["protocol"]!=PROTOCOL_VERSION
            or plan["keys"]!=[cache_key(s,plan["context"],policy,identity) for s in plan["logical"]]
            or [k for batch in plan["batches"] for k in batch]!=plan["keys"]
            or len(set(plan["keys"]))!=len(plan["keys"])):
        raise ValueError("Recovery plan or candidate identity mismatch")
    policy.assert_current()
    return plan


def recovery_document_terms(chain,index,config):
    from document_terms import SCHEMA, SUPPORTED_REVISIONS, build, source_bound
    from service import LitePolicy, MARKERS

    schema = config.get('document_term_schema')
    if schema is None:
        return None, None  # Historical plans retain their exact policy and cache identity.
    if schema!=SCHEMA:
        raise WireOrderError('Unsupported frozen document terminology format')
    root = index['nodes'][0]
    folder = run_path(chain.work,root['run_id'])
    try:
        for name in ('document-terms.json','approved-plan.json'):
            if not root['seal'] or root['seal'].get(name)!=hash_file(folder/name):
                raise ValueError('Unsealed document terminology')
        record = read_json(folder/'document-terms.json',LIMIT)
        plan = read_json(folder/'approved-plan.json',LIMIT)
        source_sha = config['cache_identity']['source_sha256']
        if plan['quality']!=POLICY_VERSION:
            raise ValueError('Frozen translation quality version differs')
        revision = record.get('revision')
        if revision not in SUPPORTED_REVISIONS:
            raise ValueError('Unsupported document terminology revision')
        source_keys = {'wire_identifiers','wire_identifier_review','wire_spacing','wire_spacing_review','caption_literals'}
        if source_keys & record.keys():
            layout = read_json(folder/'translation-plan.json',LIMIT)
            if fingerprint(layout)!=plan['layout_plan']:
                raise ValueError('Frozen identifier page scope changed')
            source = chain.source(root['identity'])
            if hash_file(source)!=source_sha:
                raise ValueError('Frozen identifier source changed')
            tracked, embedded = (), None
            if {'wire_spacing','wire_spacing_review'} & record.keys():
                project_root = Path(__file__).resolve().parents[1]
                base_policy = LitePolicy(project_root/"translation-instructions.txt",project_root/"cv-glossary.json")
                tracked, embedded = base_policy.spacing_patterns()
            expected = source_bound(plan['logical'],source_sha,MARKERS.pattern,source,layout['selected_pages'],
                                    tracked_patterns=tracked,embedded_pattern=embedded,revision=revision)
            literals = {line["source"]:line["literals"] for line in layout["local_lines"] if line.get("literals")}
            if literals:
                expected["caption_literals"] = literals
        else:
            expected = build(plan['logical'],source_sha,MARKERS.pattern,revision=revision)
        if record!=expected:
            raise ValueError('Document term planning inputs changed')
        return record,plan['logical']
    except (OSError,ValueError,KeyError,TypeError,RecursionError):
        raise WireOrderError('Frozen document terminology is missing, changed or unsupported') from None


def restore_offline_wire_order(observed,plan,witness):
    """Use the sealed order only when the current capture proves the same membership."""
    ordered = witness.get("wire")
    if (witness.get("plan_id")!=plan["plan_id"] or not isinstance(ordered,list)
            or any(not isinstance(item,str) for item in ordered)
            or fingerprint(ordered)!=plan["wire"]):
        raise ValueError("Offline wire-order witness does not match the sealed plan")
    if len(ordered)!=len(observed) or len(set(ordered))!=len(ordered) or set(ordered)!=set(observed):
        raise ValueError("Offline collection changed the sealed wire membership")
    return ordered


def wire_binding(identity, plan):
    return {"schema":WIRE_ORDER_SCHEMA,"root_run_id":identity["root_run_id"],"chain_id":identity["chain_id"],
            **{key:plan[key] for key in ("source_sha256","scope","plan_id","layout_plan")},
            "wire_fingerprint":plan["wire"]}


def load_wire_order(folder, identity, plan):
    try:
        witness = read_json(folder/"wire-order.json",LIMIT)
    except (OSError,ValueError,RecursionError):
        raise WireOrderError("Root wire-order witness is missing or unreadable") from None
    ordered, counts = witness.get("wire"), witness.get("occurrences")
    binding = wire_binding(identity,plan)
    if (any(witness.get(k)!=v for k,v in binding.items()) or not isinstance(ordered,list)
            or any(not isinstance(item,str) for item in ordered) or len(ordered)!=len(set(ordered))
            or fingerprint(ordered)!=plan["wire"] or not isinstance(counts,list) or len(counts)!=len(ordered)
            or any(type(count) is not int or count<1 for count in counts)):
        raise WireOrderError("Root wire-order witness does not bind to this source, scope and plan")
    return witness


def save_root_plan(folder, identity, plan, ordered, occurrences, policy):
    # Publish the plan last. A crash before its atomic replace cannot publish a
    # resumable plan, and neither file is sufficient to dispatch a request.
    witness = {**wire_binding(identity,plan),"wire":ordered,"occurrences":[occurrences[item] for item in ordered]}
    try:
        atomic_json(folder/"wire-order.json",witness)
        atomic_json(folder/"approved-plan.json",plan)
        if (load_plan(folder,policy,identity["config"]["cache_identity"])!=plan
                or load_wire_order(folder,identity,plan)!=witness):
            raise WireOrderError("Root plan or wire-order witness failed readback")
    except (OSError,ValueError,RecursionError):
        raise WireOrderError("Root plan and wire-order witness could not be persisted and verified") from None


def restore_wire_order(observed, occurrences, plan, witness):
    if witness.get("schema")!=WIRE_ORDER_SCHEMA:
        return restore_offline_wire_order(observed,plan,witness)
    ordered = witness["wire"]
    if (Counter(observed)!=Counter(ordered)
            or occurrences!=dict(zip(ordered,witness["occurrences"],strict=True))):
        raise WireOrderError("Collected wire membership or occurrence counts differ from the sealed plan")
    return ordered


def inventory(database,plan,policy,*,checkpoints=()):
    """Read and revalidate exact SQLite rows. No auth store is required."""
    rows = {"drafts":{},"reviewed":{},"rejected":{}}
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            for source,key in zip(plan["logical"],plan["keys"],strict=True):
                for stage in ("drafts","reviewed"):
                    found = db.execute(f"SELECT target FROM {stage} WHERE key=?",(key,)).fetchone()
                    if found is not None:
                        target, = found
                        validate(source,target)
                        if not policy.identifiers_match(source,target):
                            raise AdapterError("identifier_mismatch","Persisted candidate must be reviewed",422)
                        if stage=="reviewed":
                            policy.validate_reviewed_terms(source,target)
                        rows[stage][key] = target
                rejection = db.execute("SELECT stage,reason FROM rejected WHERE key=?",(key,)).fetchall()
                if rejection:
                    rows["rejected"][key] = sorted([list(triple) for triple in rejection])
    for checkpoint in checkpoints:
        if not checkpoint:
            continue
        if checkpoint.get("plan_id")!=plan["plan_id"]:
            raise ValueError("Prior checkpoint was collected under another scope")
        for stage in ("drafts","reviewed","rejected"):
            for key,digest in checkpoint["persisted"][stage].items():
                if key not in rows[stage] or fingerprint(rows[stage][key])!=digest:
                    raise ValueError("Persisted candidate disagrees with immutable checkpoint")
    return rows


def totals(attempts):
    result = dict(ZERO)
    for row in attempts:
        if row["state"] not in ATTEMPT_STATES:
            raise ValueError("Invalid request attempt state")
        if row["state"] in ("prepared","not_sent"):
            continue
        result["model_calls"] += 1
        actual = usage(row.get("usage"))
        if actual is None:
            result["model_calls_without_usage"] += 1
        else:
            for key in actual:
                result[key] += actual[key]
    return result


def combined(work, names):
    attempts = {}
    for name in names:
        path = run_path(work,name)/"attempts.json"
        if not path.is_file():
            continue
        record = read_json(path,LIMIT)
        if record["run_id"]!=name:
            raise ValueError("Attempt ledger belongs to another task")
        for item in record["entries"]:
            identity = item["attempt_id"]
            if (not isinstance(identity,str) or re.fullmatch(r"[0-9a-f]{32}",identity) is None
                    or identity in attempts or item["run_id"]!=name):
                raise ValueError("Reused or inconsistent request attempt identity")
            attempts[identity] = item
    return totals(attempts.values())


class Journal:
    def __init__(self,folder,plan,rows,prior):
        self.folder,self.plan,self.prior = folder,plan,prior
        self.entries = []
        self.batch = None
        self.persisted = {k:{key:fingerprint(target) for key,target in values.items()} for k,values in rows.items()}
        self.flush_attempts()
        self.checkpoint()

    def flush_attempts(self):
        atomic_json(self.folder/"attempts.json",{"schema":1,"run_id":self.folder.name,"entries":self.entries})

    def checkpoint(self):
        tally = totals(self.entries)
        current = self.entries[-1] if self.entries else None
        atomic_json(self.folder/"checkpoint.json",{"schema":1,"plan_id":self.plan["plan_id"],
                    "ordered_keys":self.plan["keys"],"batches":self.plan["batches"],"batch":self.batch,
                    "persisted":self.persisted,"current":current,"usage":tally,
                    "chain_usage":{k:self.prior[k]+v for k,v in tally.items()}})

    def start(self,stage,keys):
        row = {"run_id":self.folder.name,"attempt_id":uuid4().hex,"batch":self.batch,
               "stage":stage,"keys":keys,"state":"prepared"}
        effort = self.plan.get("identity",{}).get("reasoning_effort")
        if effort is not None:
            row["requested_reasoning_effort"] = effort
        self.entries.append(row)
        self.flush_attempts()
        self.checkpoint()
        return row

    def sending(self,row):
        if row["state"]!="prepared":
            raise ValueError("A request attempt cannot be dispatched twice")
        row["state"] = "in_flight"
        self.flush_attempts()
        self.checkpoint()

    def finish(self,row,detail,*,failed):
        row["state"] = ("not_sent" if row["state"]=="prepared" else
                        "provider_failed" if failed else "provider_completed")
        row["usage"] = usage(detail.get("usage")) if row["state"]!="not_sent" else None
        row["diagnostic"] = {k:v for k,v in detail.items() if k!="usage"}
        self.flush_attempts()
        self.checkpoint()

    def candidate(self,stage,key,value,*,rejected=False):
        if rejected and self.entries:
            row = self.entries[-1]
            row.setdefault("rejected_keys",[]).append(key)
            self.flush_attempts()
        if value is not None:
            self.persisted[stage][key] = fingerprint(value)
        self.checkpoint()


def worker_status(folder,state,*,previous=None):
    checkpoint = optional_record(folder/"checkpoint.json",LIMIT)
    totals_now = combined(folder.parent,[folder.name])
    persisted = checkpoint.get("persisted",{})
    preflight = optional_record(folder/"recovery-preflight.json")
    drafts = len(set(persisted.get("drafts",{})) | set(persisted.get("reviewed",{})))
    reviewed = len(persisted.get("reviewed",{}))
    result = {"schema":1,"run_id":folder.name,"status":state,
              "plan_id":checkpoint.get("plan_id") or preflight.get("plan_id"),
              "drafts":drafts if persisted else preflight.get("drafts"),
              "reviewed":reviewed if persisted else preflight.get("reviewed"),
              "prior_chain_usage":previous if preflight else None,
              "usage":totals_now if (folder/"attempts.json").is_file() else None,
              "chain_usage":{k:(previous or ZERO)[k]+v for k,v in totals_now.items()}
                            if (folder/"attempts.json").is_file() else None}
    atomic_json(folder/"status.json",result)


@contextmanager
def loopback_only():
    """Deny network access by the offline Python layout process."""
    connect, connect_ex, resolve = socket.socket.connect,socket.socket.connect_ex,socket.getaddrinfo

    def check(host):
        if host == "localhost":
            return "127.0.0.1"
        try:
            if ipaddress.ip_address(host).is_loopback:
                return host
        except ValueError:
            pass
        raise OSError("Offline layout permits only the local translation endpoint")

    def local_connect(original):
        def invoke(sock,address):
            return original(sock,(check(address[0]),*address[1:]))
        return invoke

    def local_resolve(host,*args,**kwargs):
        return resolve(check(host),*args,**kwargs)

    socket.socket.connect,socket.socket.connect_ex,socket.getaddrinfo = (
        local_connect(connect),local_connect(connect_ex),local_resolve)
    try:
        yield
    finally:
        socket.socket.connect,socket.socket.connect_ex,socket.getaddrinfo = connect,connect_ex,resolve
