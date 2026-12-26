# SPDX-License-Identifier: AGPL-3.0-only
"""Durable, linear continuation of supervised SIWC tasks."""
from contextlib import closing, contextmanager
from collections import Counter
from hashlib import file_digest, sha256
import ipaddress
import json
import msvcrt
from pathlib import Path
import re
import socket
import sqlite3
from uuid import uuid4

from adapter import AdapterError
from diagnostics import atomic_json, optional_record, read_json, safe_api_detail, usage
from api_plan import CACHE_NAME, is_api, unit_key, validate_plan
from service import formula_mode, POLICY_VERSION, PROTOCOL_VERSION, fingerprint, validate


LIMIT = 16*1024*1024
PARENT_FILES = ("chain.json","approved-plan.json","checkpoint.json","attempts.json","error-summary.json",
                "status.json","run.log","run-receipt.json","samples.jsonl","stages.jsonl","reviewed.json",
                "rejected.json","translation-usage.json","translation-plan.json","scope.json","result.json",
                "collect.jsonl","model-events.jsonl","validated-wire.json","recovery-preflight.json",
                "offline-wire-order.json","wire-order.json","document-terms.json","document-term-audit.json",
                "candidate-layout-normalizations.jsonl","native-inline-math.json","choice.json","retained-units.json")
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
    files = PARENT_FILES
    if (folder/"layout-input.json").is_file():
        files += ("layout-input.json","collection.json")
        if (folder/"manual-review.json").is_file():
            files += ("manual-review.json",)
    if (folder/"api-approval.json").is_file():
        files += ("api-approval.json","api-source.json","api-profile.json","api-price.json","paid-primary.json")
        files += tuple(f.name for f in folder.glob("repair-evidence-*.json"))
    return {name:hash_file(folder/name) for name in files if (folder/name).is_file()}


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

    def verify(self, *, active=None, sealed_run=None, inspect_tail=False):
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
                if inspect_tail or (active is not None and path==active):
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

    def head(self,index,name,*,layout_repair=False):
        node = index["nodes"][-1]
        if node["run_id"]!=name:
            raise ValueError("Only the latest recovery task can be continued")
        if (node["outcome"] == "layout_ready") != layout_repair:
            if layout_repair:
                raise ValueError("A native layout repair requires a completed parent layout")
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


def outcome(folder):
    receipt = optional_record(folder/"run-receipt.json")
    if (receipt.get("exit_code")==0 and not receipt.get("error") and not receipt.get("remaining_at_job_close")
            and (folder/"result.json").is_file()):
        return "layout_ready"
    return "interrupted"


def scope_identity(scope):
    # Temporary carrier names and staged PDF serialization IDs vary between
    # independent collection runs. Bind the effective geometry and decisions.
    keep = ("regions","bibliography_only_pages","retained_pages","appendix_starts","bibliography_ambiguous",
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
    precision = [{"page":r["page"],"rect":r["rect"],"witness":r["rendering_witness"]}
                 for r in scope.get("region_protection",{}).get("regions",()) if "rendering_witness" in r]
    if precision:
        result["rendering_witnesses"] = precision
    if recovered:
        result["recovered_regions"] = recovered
    if scope.get("source_bound_captions"):
        result["source_bound_captions"] = scope["source_bound_captions"]
    return result


def cache_key(source,context,policy,identity):
    if is_api(identity):
        return unit_key(source, context, policy, identity)
    if set(identity) & {"source","context","target","glossary_policy","policy","protocol",
                        "artifact_sha256","config_sha256"}:
        raise ValueError("Cache identity overrides a reserved field")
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


def _check_tally(value, expected):
    if type(value) is not dict or value != expected or any(type(n) is not int for n in value.values()):
        raise ValueError("Inconsistent API usage")


def _check_stage(row, previous, persisted):
    stage = row["stage"].removeprefix("repair_")
    keys = row["keys"]
    repair = stage != row["stage"]
    if row["stage"]=="extra_drafts":
        key, = keys
        if (previous or not row.get("repair_of") or key in persisted["drafts"] or key in persisted["reviewed"]
                or persisted["rejected"].get(key)!=fingerprint([["drafts","marker_mismatch"]])):
            raise ValueError("Extra draft must follow one sealed KEEP rejection")
        return "drafts",False
    if stage not in ("drafts","reviewed") or any(k in persisted[stage] or
            (k in persisted["rejected"] and not (stage=="reviewed" and k in persisted["drafts"]
             and persisted["rejected"][k]==fingerprint([["drafts","marker_mismatch"]]))) for k in keys):
        raise ValueError("Unexpected or already final API stage")
    if repair:
        if (not previous or previous["stage"] != stage or previous["state"] != "provider_completed"
                or previous["batch"] != row["batch"] or row.get("repair_of") != previous["attempt_id"]
                or keys != previous.get("rejected_keys")):
            raise ValueError("API repair does not match the primary rejection subset")
    elif "repair_of" in row:
        raise ValueError("Unexpected API repair reference")
    drafts = persisted["drafts"]
    if stage == "reviewed" and (any(k not in drafts for k in keys)
                               or row.get("drafts") != {k:drafts[k] for k in keys}):
        raise ValueError("API review missing matching drafts")
    return stage, repair


def _replay_attempt(row, previous, persisted, terminal):
    stage, repair = _check_stage(row,previous,persisted)
    drafts, keys = persisted["drafts"], row["keys"]
    saved, rejected = row.get("saved",{}), row.get("rejected_keys",[])
    if type(saved) is not dict or type(rejected) is not list or rejected != [k for k in keys if k in rejected]:
        raise ValueError("Invalid API candidate evidence")
    if row["state"] != "provider_completed":
        if saved or rejected:
            raise ValueError("Candidate on incomplete API attempt")
        return
    missing = row.get("missing_keys",[])
    mask = row["diagnostic"].get("gap_mask",0)
    if (type(mask) is not int or not 0<=mask<1<<len(keys)
            or missing!=[k for i,k in enumerate(keys) if mask & (1<<i)]
            or set(missing).intersection(rejected) or (missing and not row["usage"])):
        raise ValueError("Unverified format gaps")
    if set(saved) != set(keys)-set(missing)-(set() if repair else set(rejected)):
        raise ValueError("Incomplete or contradictory API candidate set")
    for key,item in saved.items():
        table = "rejected" if key in rejected else stage
        if item["table"] != table or (stage=="reviewed" and item.get("draft") != drafts[key]):
            raise ValueError("API candidate lacks a matching attempt")
        if table == "rejected":
            terminal.setdefault(key,[]).append(stage)
        persisted[table][key] = item["digest"]


def supersede(rows,q):
    # A new view only. The sealed prefix and original SQLite rows remain immutable.
    for k in q["redo"]:
        rows["drafts"].pop(k)
        rows["reviewed"].pop(k,None)
    rows["rejected"].clear()


def _api_history(plan, history, rows,policy,formula):
    """Replay trusted ancestor seals, never self-attest rows from the current database."""
    persisted = {"drafts":{}, "reviewed":{}, "rejected":{}}
    terminal = {}
    running = dict(ZERO)
    seen = set()
    if history and (history[0][0].name != plan["identity"]["root_run_id"]
                    or len({folder.name for folder,_ in history}) != len(history)):
        raise ValueError("API history has missing root or duplicate nodes")
    carried = None
    overlay = False
    texts = dict(zip(plan["keys"],plan["logical"],strict=True))
    for folder, trusted in history:
        files = {}
        for name in ("checkpoint.json", "attempts.json"):
            path = folder/name
            with path.open("rb") as stream:
                raw = stream.read(LIMIT+1)
            if len(raw)>LIMIT or sha256(raw).hexdigest() != trusted.get(name):
                raise ValueError("Unsealed API recovery evidence")
            files[name] = json.loads(raw)
        cp, ledger = files["checkpoint.json"], files["attempts.json"]
        if (cp["plan_id"] != plan["plan_id"] or cp["ordered_keys"] != plan["keys"]
                or cp["batches"] != plan["batches"] or ledger["run_id"] != folder.name
                or cp["schema"] != 2 or ledger["schema"] != 2 or ledger["plan_id"] != plan["plan_id"]):
            raise ValueError("API recovery scope changed")
        from api_budget import read,check,local
        grant = read(folder/"api-approval.json",trusted["api-approval.json"]) if "api-approval.json" in trusted else {}
        q = grant.get("quality")
        if local(q):
            check(_digests(rows)==persisted and q["retained"]==fingerprint(persisted))
            supersede(persisted,q)
            supersede(rows,q)
            terminal.clear()
            overlay = True
        elif overlay:
            raise ValueError("Missing continuation record")
        previous = None
        entries = ledger["entries"]
        if carried and entries and entries[0]["stage"].startswith("repair_"):
            previous = carried
        primary = previous
        carried = None
        for row in entries:
            uid = row["attempt_id"]
            if (uid in seen or not re.fullmatch("[0-9a-f]{32}",uid) or row["run_id"] != folder.name
                    or row["state"] not in ATTEMPT_STATES):
                raise ValueError("API attempt identity mismatch")
            seen.add(uid)
            _api_subset(plan,row["batch"],row["keys"])
            if row["state"] in ("provider_completed","provider_failed") and "usage" not in row:
                raise ValueError("Missing API attempt usage record")
            if row.get("usage") is not None:
                actual = usage(row["usage"])
                if (not actual or not actual["input_tokens"] or actual != row["usage"]
                        or (not actual["output_tokens"] and row["state"]=="provider_completed")
                        or row["state"] not in ("provider_completed","provider_failed")):
                    raise ValueError("Invalid API attempt usage")
            if row["stage"] in ("drafts","reviewed"):
                primary = row
            if row.get("unit_mode") and row["stage"].startswith("repair_"):
                check(primary and len(row["keys"])==1 and row["keys"][0] in primary["rejected_keys"])
                previous = dict(primary,rejected_keys=row["keys"])
            _replay_attempt(row,previous,persisted,terminal)
            if overlay:
                for key,item in row.get("saved",{}).items():
                    value,table = item["value"],item["table"]
                    check(fingerprint(value)==item["digest"])
                    if table!="rejected":
                        source = texts[key]
                        validate(source,value,formula=formula)
                        if formula:
                            policy.formula_indices(source,value,formula)
                        check(policy.identifiers_match(source,value))
                        if table=="reviewed":
                            policy.validate_reviewed_terms(source,value)
                    rows[table][key] = value
            previous = row
        if (entries and previous["stage"].startswith("repair_") and previous.get("usage")
                and ("paid-primary.json" in trusted or previous.get("missing_keys"))):
            unresolved = previous.get("missing_keys",previous["keys"])
            carried = dict(primary,rejected_keys=unresolved)
        node = totals(ledger["entries"])
        running = {k:running[k]+v for k,v in node.items()}
        _check_tally(cp.get("usage"),node)
        _check_tally(cp.get("chain_usage"),running)
        if cp["persisted"] != persisted or cp["current"] != previous:
            raise ValueError("API checkpoint and attempt evidence disagree")
    return persisted, terminal, running


def _api_subset(plan, batch, keys):
    if type(batch) is not int or not 1 <= batch <= len(plan["batches"]) or not keys:
        raise ValueError("Invalid API batch")
    if keys != [key for key in plan["batches"][batch-1] if key in keys]:
        raise ValueError("Invalid API subset or order")


def _digests(rows):
    return {k:{key:fingerprint(v) for key,v in values.items()} for k,values in rows.items()}


def _formula_profile(history,plan):
    if not history or "api-profile.json" not in history[0][1]:
        return False
    folder,proof = history[0]
    with (folder/"api-profile.json").open("rb") as stream:
        raw = stream.read(LIMIT+1)
    if len(raw)>LIMIT or sha256(raw).hexdigest()!=proof["api-profile.json"]:
        raise ValueError("Cache profile mismatch")
    profile = json.loads(raw)
    if not isinstance(profile,dict) or fingerprint(profile)!=plan["identity"]["config_sha256"]:
        raise ValueError("Unbound cache profile")
    return formula_mode(profile)


def inventory(database,plan,policy,*,checkpoints=(),history=(),prior=...):
    if (plan.get("schema")==2 or database.name==CACHE_NAME or history) and not is_api(plan.get("identity",{})):
        raise ValueError("Cannot downgrade API recovery")
    if is_api(plan.get("identity",{})):
        validate_plan(plan)
        if (database.name != CACHE_NAME or checkpoints or plan.get("schema") != 2
                or fingerprint({k:v for k,v in plan.items() if k!="plan_id"}) != plan["plan_id"]
                or len(set(plan["keys"])) != len(plan["keys"])
                or plan["keys"] != [unit_key(s,plan["context"],policy,plan["identity"]) for s in plan["logical"]]
                or [k for batch in plan["batches"] for k in batch] != plan["keys"]):
            raise ValueError("Invalid API recovery plan or cache")
        formula = _formula_profile(history,plan)
        rows = _read_rows(database,plan,policy,formula=formula)
        expected, terminal, running = _api_history(plan,history,rows,policy,formula)
        if prior is not ...:
            _check_tally(prior,running)
        if (expected != _digests(rows) or any([v[0] for v in values]!=terminal[key]
                                             or not all(v[1] for v in values) for key,values in rows["rejected"].items())):
            raise ValueError("API cache and sealed evidence differ")
        return rows
    return _read_rows(database,plan,policy,checkpoints=checkpoints)


def _read_rows(database,plan,policy,*,checkpoints=(),formula=False):
    """Read and revalidate exact SQLite rows. No auth store is required."""
    rows = {"drafts":{},"reviewed":{},"rejected":{}}
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            for source,key in zip(plan["logical"],plan["keys"],strict=True):
                for stage in ("drafts","reviewed"):
                    found = db.execute(f"SELECT target FROM {stage} WHERE key=?",(key,)).fetchone()
                    if found is not None:
                        target, = found
                        validate(source,target,formula=formula)
                        if formula:
                            policy.formula_indices(source,target,formula)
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
    def __init__(self,folder,plan,rows,prior,*,database=None,policy=None,history=()):
        self.api = is_api(plan.get("identity",{}))
        if not self.api and (plan.get("schema")==2 or database is not None or history):
            raise ValueError("Cannot downgrade API journal")
        if self.api:
            root = plan["identity"]["root_run_id"]
            if (rows is not None or database is None or policy is None
                    or (history[0][0].name if history else folder.name) != root
                    or folder.name in {p.name for p,_ in history}
                    or any((folder/name).exists() for name in ("attempts.json","checkpoint.json"))):
                raise ValueError("API journal needs a new node and verified history")
            if type(prior) is not dict:
                raise ValueError("Missing API prior")
            prior = dict(prior)
            rows = inventory(database,plan,policy,history=history,prior=prior)
            self._formula = _formula_profile(history,plan)
            self._plan_id = plan["plan_id"]
            if getattr(self,"overlay",False):
                self.base_rows = _read_rows(database,plan,policy,formula=self._formula)
                supersede(rows,self.grant["quality"])
            self.rows, self.database = rows, database.resolve()
        self.folder,self.plan,self.prior = folder,plan,prior
        self.entries = []
        self.batch = None
        self.persisted = _digests(rows)
        self.flush_attempts()
        self.checkpoint()

    def check_subset(self,keys):
        _api_subset(self.plan,self.batch,keys)

    def verify_cache(self,database,policy):
        if (database.resolve()!=self.database or _digests(self.rows)!=self.persisted
                or self.plan["plan_id"] != self._plan_id
                or fingerprint({k:v for k,v in self.plan.items() if k!="plan_id"}) != self._plan_id
                or _read_rows(database,self.plan,policy,formula=self._formula)!=getattr(self,"base_rows",self.rows)):
            raise ValueError("API cache changed after verification")

    def flush_attempts(self):
        binding = {"schema":2,"plan_id":self.plan["plan_id"]} if self.api else {"schema":1}
        atomic_json(self.folder/"attempts.json",{**binding,"run_id":self.folder.name,"entries":self.entries})

    def checkpoint(self):
        tally = totals(self.entries)
        current = self.entries[-1] if self.entries else None
        atomic_json(self.folder/"checkpoint.json",{"schema":2 if self.api else 1,"plan_id":self.plan["plan_id"],
                    "ordered_keys":self.plan["keys"],"batches":self.plan["batches"],"batch":self.batch,
                    "persisted":self.persisted,"current":current,"usage":tally,
                    "chain_usage":{k:self.prior[k]+v for k,v in tally.items()}})

    def start(self,stage,keys):
        row = {"run_id":self.folder.name,"attempt_id":uuid4().hex,"batch":self.batch,
               "stage":stage,"keys":keys,"state":"prepared"}
        if self.api:
            self.check_subset(keys)
            if "predecessor" in self.plan:
                row["successor"] = self.grant["successor"]
            previous = self.entries[-1] if self.entries else getattr(self,"previous",None)
            if getattr(self,"unit_mode",False):
                row["unit_mode"] = True
                if stage.startswith("repair_"):
                    previous = self.primary_row
                    if len(keys)!=1 or keys[0] not in previous["rejected_keys"]:
                        raise ValueError("Unexpected individual repair")
                    previous = dict(previous,rejected_keys=keys)
                else:
                    self.primary_row = row
            if stage=="extra_drafts":
                if not self.grant.get("extra") or self.entries:
                    raise ValueError("Unapproved extra draft")
                row["repair_of"] = self.grant["quality"]["rejection"]
            if stage.startswith("repair_") and previous:
                row["repair_of"] = previous["attempt_id"]
            if stage.endswith("reviewed"):
                row["drafts"] = {k:self.persisted["drafts"].get(k) for k in keys}
            if stage.startswith("repair_") and not self.entries and previous:
                approved = self.grant["quality"]
                if approved.get("kind")=="paid-replacement-v2" and approved["keys"]==keys:
                    previous = dict(previous,rejected_keys=keys)
            _check_stage(row,previous,self.persisted)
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
        if self.api:
            detail = safe_api_detail(detail)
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
            if self.api:
                row = self.entries[-1]
                if row["state"]!="provider_completed" or key not in row["keys"]:
                    raise ValueError("Unbound API candidate")
                saved = {"table":stage,"digest":fingerprint(value)}
                if getattr(self,"overlay",False):
                    saved["value"] = value
                if row["stage"].endswith("reviewed"):
                    saved["draft"] = self.persisted["drafts"][key]
                row.setdefault("saved",{})[key] = saved
                self.flush_attempts()
                self.rows[stage][key] = value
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
def loopback_only(*, port=None):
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
            if port is not None and (address[0]!="127.0.0.1" or address[1]!=port):
                raise OSError("Unexpected layout endpoint")
            return original(sock,(check(address[0]),*address[1:]))
        return invoke

    def local_resolve(host,*args,**kwargs):
        return resolve(check(host),*args,**kwargs)

    # Windows asyncio builds its wakeup pipe using TCP. Only pair sockets
    # created here can reach this ephemeral listener. Never unpin other threads.
    pair = socket.socketpair
    def self_pipe(family=socket.AF_INET, type=socket.SOCK_STREAM, proto=0):
        if (family,type,proto)!=(socket.AF_INET,socket.SOCK_STREAM,0):
            raise ValueError("Only IPv4 wakeup pipes are available")
        from contextlib import ExitStack
        with socket.socket() as listener, ExitStack() as sockets:
            listener.bind(("127.0.0.1",0))
            listener.listen(1)
            listener.settimeout(3)
            client = sockets.enter_context(socket.socket())
            client.settimeout(3)
            connect(client,listener.getsockname())
            server = sockets.enter_context(listener.accept()[0])
            if server.getpeername()!=client.getsockname() or client.getpeername()!=server.getsockname():
                raise ConnectionError("Unrelated wakeup pipe peer")
            client.settimeout(None)
            server.settimeout(None)
            sockets.pop_all()
            return server,client

    if port is not None:
        socket.socketpair = self_pipe
    socket.socket.connect,socket.socket.connect_ex,socket.getaddrinfo = (
        local_connect(connect),local_connect(connect_ex),local_resolve)
    try:
        yield
    finally:
        socket.socket.connect,socket.socket.connect_ex,socket.getaddrinfo = connect,connect_ex,resolve
        socket.socketpair = pair
