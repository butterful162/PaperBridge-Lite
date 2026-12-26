"""One-way, versioned API plan records. No secrets or authorization side effects."""
from copy import deepcopy
from typing import NamedTuple
import re

from service import candidate_payload, fingerprint, POLICY_VERSION

BACKEND = "api-chat-v1"
ENDPOINTS = {"openai": "https://api.openai.com/v1/chat/completions",
             "deepseek": "https://api.deepseek.com/chat/completions"}
CACHE_NAME = "api-v1.sqlite3"
DIGEST = re.compile("[0-9a-f]{64}")
NAME = re.compile("[A-Za-z0-9_-]{1,50}")


LOCAL_MAX_OUTPUT = 65536


class Profile(NamedTuple):
    thinking: tuple[str, ...]
    responses: tuple[str, ...]
    format: str
    max_output: int = LOCAL_MAX_OUTPUT


MINI_SNAPSHOT = "gpt-5-mini-2025-08-07"
MINI_EFFORT = ("low", "medium", "high")
# Official DeepSeek max_tokens is 393216. Profile.max_output is our stricter
# desktop response/memory bound, kept stable for existing plan identities.
DEEPSEEK_MAX_TOKENS = 393216
REQUEST_SECONDS = 180
SAMPLE_SECONDS = 900
CAPABILITIES = {
    ("openai","gpt-5-mini"): Profile(MINI_EFFORT, ("gpt-5-mini",MINI_SNAPSHOT), "json_schema"),
    ("openai",MINI_SNAPSHOT): Profile(MINI_EFFORT, (MINI_SNAPSHOT,), "json_schema"),
    **{("deepseek",name): Profile(("enabled","disabled"), (name,), "json_object",
                                  min(LOCAL_MAX_OUTPUT,DEEPSEEK_MAX_TOKENS))
       for name in ("deepseek-flash","deepseek-v4-pro")},
}


def capability(config):
    provider, model = config.get("provider"), config.get("model")
    if type(provider) is not str or type(model) is not str:
        raise ValueError("Invalid API model")
    profile = CAPABILITIES.get((provider,model))
    limit = config.get("output_limit")
    if (not profile or config.get("thinking") not in profile.thinking
            or type(limit) is not int or not 1 <= limit <= profile.max_output
            or config.get("endpoint") != ENDPOINTS[provider] or config.get("backend") != BACKEND
            or config.get("capabilities") != "chat-2:"+fingerprint(profile)):
        raise ValueError("Invalid API configuration")
    return profile


def validate_binding(runtime, transport, currency):
    if (type(runtime) is not str or not runtime.strip()
            or type(currency) is not str or currency not in ("USD","CNY")):
        raise ValueError("Invalid API runtime or currency")
    if type(transport) is str and transport == "direct":
        return
    if type(transport) is not dict or set(transport) != {"connect"}:
        raise ValueError("Invalid API transport")
    validate_proxy(transport["connect"], list)


def validate_proxy(proxy, container):
    if (type(proxy) is not container or len(proxy) != 2 or type(proxy[0]) is not str
            or proxy[0] != "127.0.0.1"
            or type(proxy[1]) is not int or not 1 <= proxy[1] <= 65535):
        raise ValueError("Invalid local CONNECT address")


def is_api(identity):
    return str(identity.get("backend", "")).startswith("api")


def artifact(source_sha256, working_sha256, scope, layout, wire, occurrences, logical, context, terms):
    """Freeze raw order before plan_id and the final chain-bound wire witness exist."""
    if (not all(DIGEST.fullmatch(x) for x in (source_sha256, working_sha256))
            or not wire or len(set(wire)) != len(wire) or set(wire) != set(occurrences)
            or any(type(n) is not int or n < 1 for n in occurrences.values())
            or not logical or len(set(logical)) != len(logical)
            or any(not isinstance(s, str) or not s.strip() for s in [*logical, *wire])):
        raise ValueError("Invalid API source or order")
    return dict(source_sha256=source_sha256, working_sha256=working_sha256,
                scope_sha256=fingerprint(scope), layout_sha256=fingerprint(layout),
                wire=list(wire), occurrences=[occurrences[s] for s in wire],
                logical=list(logical), context=deepcopy(context), terms_sha256=fingerprint(terms))


def configuration(root, provider, model, output_limit, thinking, instructions, policy, *, segmented=False, deep=False):
    if (type(root) is not str or not NAME.fullmatch(root) or type(provider) is not str
            or type(model) is not str or (provider,model) not in CAPABILITIES):
        raise ValueError("Invalid API configuration")
    config = dict(edition="personal", backend=BACKEND, root_run_id=root, provider=provider,
                endpoint=ENDPOINTS[provider], model=model, output_limit=output_limit, thinking=thinking,
                instructions_sha256=fingerprint(instructions), policy_sha256=policy.fingerprint,
                stages_sha256=fingerprint([candidate_payload(policy,[],[],stage)[1]["instructions"]
                                           for stage in ("drafts","reviewed")]),
                quality=POLICY_VERSION, capabilities="chat-2:"+fingerprint(CAPABILITIES[provider,model]),
                template="ordered-items-1",
                masking="lite-1", review="draft-review-one-repair-1")
    if deep:
        config["deep_review"]=True
    if segmented:
        from api_segments import CURRENT, LEGACY, version, system, formula_system, FORMULA_TEMPLATE, FORMULA_POLICIES
        template = FORMULA_TEMPLATE if segmented is True else segmented
        if provider!="deepseek" or template not in (LEGACY,CURRENT,*FORMULA_POLICIES):
            raise ValueError("Unsupported structured profile")
        if template in FORMULA_POLICIES:
            config.update(masking=FORMULA_POLICIES[template],instructions_sha256=fingerprint(formula_system(instructions)))
        config.update(template=template,segments=version(instructions,template),
                      segment_system=fingerprint(system(instructions,template)))
    capability(config)
    return config


def identity(source, config):
    return dict(backend=BACKEND, root_run_id=config["root_run_id"], source_sha256=source["source_sha256"],
                artifact_sha256=fingerprint(source), config_sha256=fingerprint(config))


def unit_key(text, context, policy, bound):
    hashes = {"source_sha256", "artifact_sha256", "config_sha256"}
    if (set(bound) != hashes | {"backend", "root_run_id"} or bound["backend"] != BACKEND
            or not NAME.fullmatch(bound["root_run_id"]) or not all(DIGEST.fullmatch(bound[k]) for k in hashes)):
        raise ValueError("Invalid API cache identity")
    return fingerprint(dict(namespace=BACKEND, identity=bound, source=text, context=context, target="zh",
                            glossary_policy=policy.fingerprint, policy=POLICY_VERSION))


def batch_plan(source, config, policy, batches):
    """Ordered partitions from the offline planner. Unit keys never depend on the partition."""
    capability(config)
    logical = source["logical"]
    if (config["policy_sha256"] != policy.fingerprint or not batches or not all(batches)
            or any(len(batch)>24 for batch in batches)
            or [s for batch in batches for s in batch] != logical):
        raise ValueError("API batch or policy drift")
    bound = identity(source, config)
    keyed = {s: unit_key(s, source["context"], policy, bound) for s in logical}
    return dict(identity=bound, keys=list(keyed.values()), logical=list(logical), context=deepcopy(source["context"]),
                batches=[[keyed[s] for s in batch] for batch in batches])


SAMPLE_TEXT = ("The first box contains 3 blue circles.", "The second box contains 5 green squares.")


def request_limit(partition,unit_mode):
    if not unit_mode:
        return 4*len(partition["batches"])
    from api_paid import groups
    keys = partition["keys"]
    return 4*sum(1 for _ in groups(dict(partition,unit_mode=True),dict(drafts=keys,reviewed=keys),None))


def approved_plan(partition, *, runtime, resource, optimize, transport, price_sha256, currency,
                  max_requests, max_tokens, max_cost_micros, deadline, request_seconds=None, first_sample=False, sample_start=None, retries=0, unit_mode=False):
    validate_binding(runtime,transport,currency)
    if (any(type(n) is not int or n < 1 for n in (max_requests, max_tokens, max_cost_micros, deadline))
            or max_requests > request_limit(partition,unit_mode) or type(optimize) is not bool
            or resource not in ("low-memory", "default") or type(price_sha256) is not str
            or not DIGEST.fullmatch(price_sha256)):
        raise ValueError("Invalid API plan limits")
    record = dict(schema=2, **deepcopy(partition), runtime=runtime, resource=resource, optimize=optimize,
                  transport=deepcopy(transport), currency=currency, price_sha256=price_sha256, max_requests=max_requests,
                  max_tokens=max_tokens, max_cost_micros=max_cost_micros, deadline=deadline, retries=retries)
    if request_seconds is not None:
        if first_sample or type(request_seconds)!=int or request_seconds not in (240,360,600):
            raise ValueError("Invalid GUI request deadline")
        record["request_seconds"]=request_seconds
    if type(retries) is not int or retries not in (0,1) or (retries and (first_sample or
            any(len(b)>10 for b in partition["batches"]))):
        raise ValueError("Invalid format retry policy")
    if type(unit_mode) is not bool or (unit_mode and not retries):
        raise ValueError("Invalid unit mode")
    if unit_mode:
        record["unit_mode"] = True
    if retries:
        record["candidate_policy"] = "sparse-id-v1"
    if type(first_sample) is not bool:
        raise ValueError("Invalid sample flag")
    if first_sample:
        if (record["logical"] != list(SAMPLE_TEXT) or record["context"] != [] or len(set(record["keys"])) != 2
                or record["batches"] != [record["keys"]] or resource != "low-memory" or optimize
                or (currency,max_requests,max_tokens,max_cost_micros) != ("CNY",2,30000,50000)):
            raise ValueError("Invalid first sample plan")
        # Omit the optional field for regular plans to preserve existing plan IDs.
        record["first_sample"] = True
    if sample_start is not None:
        if not first_sample or type(sample_start) is not int or deadline-sample_start!=SAMPLE_SECONDS:
            raise ValueError("Invalid sample window")
        record["sample_start"] = sample_start
    return {**record, "plan_id": fingerprint(record)}


def validate_plan(plan):
    fields = ("runtime","resource","optimize","transport","price_sha256","currency",
              "max_requests","max_tokens","max_cost_micros","deadline")
    partition = ("identity","keys","logical","context","batches")
    if (not set(fields+partition) <= plan.keys() or type(plan.get("retries")) is not int
            or plan["retries"] not in (0,1) or not plan["batches"]
            or any(type(b) is not list or not 0 < len(b) <= 24 for b in plan["batches"])):
        raise ValueError("Invalid API approval")
    if "predecessor" in plan:
        prev = plan["predecessor"]
        if (plan.get("first_sample") or set(prev)!={"root","chain","close","spent"}
                or not re.fullmatch(r"api-[a-f0-9]{16}",prev["root"]) or not DIGEST.fullmatch(prev["close"])
                or not re.fullmatch("[a-f0-9]{32}",prev["chain"]) or len(prev["spent"])!=3
                or not all(type(n) is int and n>=0 for n in prev["spent"])):
            raise ValueError("Invalid predecessor evidence")
    rebuilt = approved_plan({k:plan[k] for k in (*partition,"estimated_request_bytes","predecessor") if k in plan},
                            request_seconds=plan.get("request_seconds"),unit_mode=plan.get("unit_mode",False),retries=plan["retries"],sample_start=plan.get("sample_start"),first_sample=plan.get("first_sample",False),**{k:plan[k] for k in fields})
    if fingerprint(rebuilt) != fingerprint(plan):
        raise ValueError("API approval binding changed")


def approval_digest(plan, *, chain, parent_seal, run, slot, epoch, pending, balance, expires, claim):
    """Binding only. This digest cannot authorize a dispatch or acquire a credential."""
    return fingerprint(dict(plan_id=plan["plan_id"], chain=chain, parent_seal=parent_seal,
                            run=run, slot=slot, epoch=epoch, pending=pending, balance=balance,
                            expires=expires, claim=claim))
