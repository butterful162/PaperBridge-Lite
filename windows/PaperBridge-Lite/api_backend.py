"""Offline, single-attempt Chat Completions adapter. Injection is mandatory."""
import json
import math
import re

from adapter import AdapterError
from api_plan import batch_plan, capability, configuration, identity
from api_transport import Route, MAX_REQUEST, exchange, check_deadline
from diagnostics import classify, count as counter, safe_api_detail, usage
from service import candidate_payload, fingerprint

ECHO = re.compile(r"\bsk-[a-z0-9_-]{8,}|\bauthorization\s*:\s*\S+|"
                  r"\bbearer\s+(?:eyJ[\w.-]{8,}|[a-z0-9._~+/-]{20,}|"
                  r"(?=[a-z0-9._~+/-]{10,})[a-z]*(?:[0-9_~+/]|[.-][a-z0-9]))|"
                  r"-----BEGIN [A-Z ]*PRIVATE KEY-----", re.I | re.ASCII)
MAX_UNIT = 65536


def require(condition):
    if not condition:
        raise ValueError("Invalid API protocol")


class DuplicateField(ValueError):
    pass


class ProtocolError(ValueError):
    def __init__(self,stage,**counts):
        super().__init__("Invalid API protocol")
        self.detail = dict(protocol_stage=stage,**counts)


def unique(pairs):
    obj = dict(pairs)
    if len(obj)!=len(pairs):
        raise DuplicateField("Invalid API protocol")
    return obj


def finite(value):
    number = float(value)
    require(math.isfinite(number))
    return number


def strict_json(text):
    obj = json.loads(text,object_pairs_hook=unique,parse_constant=finite,parse_float=finite)
    require(type(obj) is dict)
    return obj


def encode(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))


def check_echo(value, marker):
    # Inspect decoded JSON strings, including escaped field names and context.
    if type(value) is str:
        require(marker not in value and not ECHO.search(value))
    elif type(value) is dict:
        for key, item in value.items():
            require(key.lower() not in ("authorization","proxy-authorization"))
            check_echo(key,marker)
            check_echo(item,marker)
    elif type(value) is list:
        for item in value:
            check_echo(item,marker)


def policy_digest(policy):
    terms = policy.document_terms
    return fingerprint([policy.fingerprint,policy.entries,[(p.pattern,p.flags) for p in policy.patterns],
                        policy.wire_identifiers,policy.wire_spacing,policy.caption_literals,
                        [terms.entries,terms.by_source] if terms else None])


def instructions(policy):
    """Keep domain instructions and document constraints without mutating the CLI template."""
    lines = policy.instructions.splitlines()
    require(sum(line.startswith("严格按输出 schema") for line in lines)==1)
    lines = [line.replace("translations 必须","items 必须") for line in lines
             if not line.startswith("严格按输出 schema")]
    lines.append('仅输出 JSON，例如 {"items":[{"id":0,"translation":"译文"}]}。'
                 'id 必须与 unit_ids 逐项相同，从 0 起，严格保持顺序。'
                 'translation 只含最终译文或应保留的专名，不加分析、说明、标题或代码围栏。'
                 '按本批下标对照 draft 与 validation_feedback，返回所有单元的完整译文。')
    return "\n".join(lines)


def response_format(n):
    item = dict(type="object",additionalProperties=False,required=["id","translation"],
                properties=dict(id=dict(type="integer"),translation=dict(type="string")))
    schema = dict(type="object",required=["items"],additionalProperties=False,
                  properties=dict(items=dict(type="array",minItems=n,maxItems=n,items=item)))
    return dict(type="json_schema",json_schema=dict(name="ordered_items",strict=True,schema=schema))


def request(config, system, prompt, n, *, marker=None, on_wire=False):
    profile = capability(config)
    p = strict_json(prompt)
    if marker is not None:
        check_echo(system,marker)
        check_echo(p,marker)
    required = {"source_texts","request_messages","term_recommendations","instructions"}
    if "protocol_mode" in p:
        from api_segments import check_prompt, version
        require(config["provider"]=="deepseek" and config.get("segments")
                and (on_wire or config["segments"]==version(system,config["template"])))
        required.update(("protocol_mode","segment_counts","join_after"))
        check_prompt(p,n)
    require(required <= set(p) <= required | {"draft","validation_feedback"})
    require(type(n) is int and 0<n<=24 and type(p["request_messages"]) is list
            and type(p["instructions"]) is str and type(p["term_recommendations"]) is list)
    for k in ("source_texts","draft","validation_feedback"):
        if k in p:
            require(type(p[k]) is list and len(p[k])==n)
            if k == "validation_feedback":
                require(all(type(x) is dict for x in p[k]))
            else:
                require(all(type(x) is str and x.strip() for x in p[k]))
    for term in p["term_recommendations"]:
        require(type(term) is dict)
        for k in ("source_units","constraint_units"):
            indices = term.get(k,[])
            require(type(indices) is list and all(type(i) is int and 0<=i<n for i in indices)
                    and sorted(set(indices))==indices)
        require(set(term.get("constraint_units",())) <= set(term.get("source_units",())))
    p["unit_ids"] = list(range(n))
    from api_segments import system as segmented_system, formula_system, FORMULA_POLICIES
    if not on_wire and "protocol_mode" not in p and config["template"] in FORMULA_POLICIES:
        system = formula_system(system)
    messages = [dict(role="system",content=segmented_system(system,config["template"]) if "protocol_mode" in p and not on_wire else system),dict(role="user",content=encode(p))]
    body = dict(model=config["model"],messages=messages,stream=False)
    require(fingerprint(messages[0]["content"])==config["segment_system" if "protocol_mode" in p else "instructions_sha256"])
    if profile.format == "json_schema":
        body.update(max_completion_tokens=config["output_limit"],reasoning_effort=config["thinking"],
                    response_format=response_format(n),store=False)
    else:
        body.update(max_tokens=config["output_limit"],thinking={"type":config["thinking"]},
                    response_format={"type":profile.format})
        if config["thinking"]=="enabled":
            body["reasoning_effort"]="high"
    wire = encode(body).encode("utf-8")
    if len(wire)>MAX_REQUEST:
        raise RequestTooLarge("API request exceeds the byte limit")
    return wire


class RequestTooLarge(ValueError):
    pass


def chunks(items,width=10):
    """Balance contiguous units without changing the sealed order."""
    n = len(items)
    groups = (n+width-1)//width
    return [items[i*n//groups:(i+1)*n//groups] for i in range(groups)]


def plan_batches(source, config, policy, *, compact=False, groups_override=None,unit_mode=False):
    """Size all four serialized shapes. Draft/feedback reserves are estimates, never token guarantees."""
    from live import make_batches
    system = instructions(policy)
    groups, sizes = [], []

    def measure(batch):
        lengths = {}
        for stage in ("drafts","reviewed"):
            units, p = candidate_payload(policy,batch,source["context"],stage,config)
            if unit_mode:
                from api_segments import target_only
                target_only(p,source["logical"],batch)
            reserve = ["x"*max(1024,2*len(s.encode("utf-8"))) for s in p["source_texts"]]
            if stage=="reviewed":
                p["draft"] = reserve
            lengths[stage] = len(request(config,system,encode(p),len(batch)))
            p["validation_feedback"] = [
                dict(reason="numbers_changed",candidate=value,expected_numbers=[],draft=value if stage=="reviewed" else None)
                for value in reserve]
            if "segments" in config:
                from api_segments import CURRENT, FORMULA_POLICIES
                if config["template"] in (CURRENT,*FORMULA_POLICIES):
                    from service import numeric_feedback
                    for u,item in zip(units,p["validation_feedback"],strict=True):
                        item.update(numeric_feedback(u.original,""))
            size = len(request(config,system,encode(p),len(batch)))
            if "segments" in config and any(u.values for u in units):
                from api_segments import decorate
                decorate(p,units,config)
                if unit_mode:
                    target_only(p,source["logical"],batch)
                size = max(size,len(request(config,system,encode(p),len(batch))))
            lengths["repair_"+stage] = size
        return lengths

    def fit(batch):
        try:
            lengths = measure(batch)
        except RequestTooLarge:
            if len(batch)==1:
                raise
            middle = len(batch)//2
            fit(batch[:middle])
            fit(batch[middle:])
        else:
            groups.append(batch)
            sizes.append(lengths)

    for batch in (make_batches(source["logical"]) if groups_override is None else groups_override):
        for part in chunks(batch) if compact else [batch]:
            fit(part)
    if groups_override is not None:
        return sizes
    return {**batch_plan(source,config,policy,groups),"estimated_request_bytes":sizes}


def measured(raw):
    """Keep the core total only if all supplied accounting fields are consistent."""
    if not isinstance(raw,dict) or "total_tokens" not in raw:
        return None
    result = usage(dict(input_tokens=raw.get("prompt_tokens"),output_tokens=raw.get("completion_tokens"),
                        total_tokens=raw["total_tokens"]))
    if not result or not result["input_tokens"]:
        return None
    # Optional null details carry no information. A top-level reasoning count
    # is only a cross-check, never additional tokens.
    for field,part,alias,cap in (("prompt_tokens_details","cached_tokens","prompt_cache_hit_tokens","input_tokens"),
                                 ("completion_tokens_details","reasoning_tokens","reasoning_tokens","output_tokens")):
        block = raw.get(field)
        if block is not None and type(block) is not dict:
            return None
        counts = [v for v in ((block or {}).get(part),raw.get(alias)) if v is not None]
        if any(counter(v) is None or v>result[cap] for v in counts) or len(set(counts))>1:
            return None
    hit, miss = "prompt_cache_hit_tokens","prompt_cache_miss_tokens"
    if hit in raw or miss in raw:
        if (counter(raw.get(hit)) is None or counter(raw.get(miss)) is None
                or raw[hit]+raw[miss]!=result["input_tokens"]):
            return None
    details = raw.get("completion_tokens_details") or {}
    if details.get("safety_tokens") is not None:
        safety = counter(details["safety_tokens"])
        if safety is None or safety>result["output_tokens"]:
            return None
    return result


def response_echo(value,marker):
    try:
        check_echo(value,marker)
    except ValueError:
        raise ProtocolError("echo_block") from None


def by_id(items,n,marker,counts):
    """Discard unbound items. Any second occurrence invalidates the whole ID."""
    from api_segments import parse
    slots,seen = [None]*n,set()
    for item in items:
        if type(item) is not dict:
            continue
        i = item.get("id")
        if type(i) is not int or not 0<=i<n:
            continue
        if i in seen:
            slots[i] = None
            continue
        seen.add(i)
        if counts is not None:
            parts = item.get("segments")
            try:
                parse([dict(id=0,segments=parts)],[counts[i]])
            except (ProtocolError,UnicodeError):
                continue
            response_echo(parts,marker)
            slots[i] = dict(id=i,segments=parts)
        else:
            text = item.get("translation")
            if type(text) is not str or not text.strip() or "\x00" in text:
                continue
            try:
                if len(text.encode())>MAX_UNIT:
                    continue
            except UnicodeError:
                continue
            response_echo(text,marker)
            slots[i] = text
    return slots


def translations(envelope, config, n, marker, counts=None, *, flexible=False):
    if envelope.get("model") not in capability(config).responses:
        raise ProtocolError("envelope_model")
    choices = envelope.get("choices")
    if envelope.get("object")!="chat.completion" or "error" in envelope or type(choices) is not list or len(choices)!=1:
        raise ProtocolError("envelope_shape")
    choice = choices[0]
    if type(choice) is not dict or type(choice.get("index")) is not int or choice["index"]!=0 or "error" in choice:
        raise ProtocolError("choice_shape")
    if choice.get("finish_reason")!="stop":
        raise ProtocolError("choice_finish")
    msg = choice.get("message")
    if not (type(msg) is dict and msg.get("role")=="assistant"
            and msg.get("tool_calls") is None and msg.get("function_call") is None
            and (flexible or not set(msg)-{"role","content","refusal","tool_calls","function_call","reasoning_content",
                              "annotations","audio"})
            and msg.get("annotations",[])==[] and msg.get("audio") is None):
        raise ProtocolError("message_shape")
    if msg.get("refusal") is not None:
        raise ProtocolError("message_refusal")
    if type(msg.get("content")) is not str or not msg["content"].strip():
        raise ProtocolError("message_empty")
    try:
        parsed = strict_json(msg["content"])
    except DuplicateField:
        raise ProtocolError("content_duplicate") from None
    except (ValueError,RecursionError):
        raise ProtocolError("content_json") from None
    if flexible and type(parsed.get("items")) is list:
        response_echo(parsed,marker)
        return by_id(parsed["items"],n,marker,counts)
    if set(parsed)!={"items"} or type(parsed["items"]) is not list or len(parsed["items"])!=n:
        raise ProtocolError("items_shape")
    if counts is not None:
        response_echo(parsed,marker)
        from api_segments import parse
        return parse(parsed["items"],counts)
    outputs = []
    for i,item in enumerate(parsed["items"]):
        def invalid(reason):
            raise ProtocolError("candidate_shape",first_index=i,candidate_reason=reason)
        if type(item) is not dict:
            invalid("item_type")
        if "id" not in item:
            invalid("missing_id")
        if "translation" not in item:
            invalid("missing_translation")
        if len(item)!=2:
            invalid("extra_field")
        if type(item["id"]) is not int:
            invalid("id_type")
        if item["id"]!=i:
            invalid("id_order")
        if type(item["translation"]) is not str:
            invalid("translation_type")
        if not item["translation"].strip():
            invalid("blank")
        if len(item["translation"].encode("utf-8"))>MAX_UNIT:
            invalid("too_long")
        if "\x00" in item["translation"]:
            invalid("nul")
        response_echo(item["translation"],marker)
        outputs.append(item["translation"])
    return outputs


def decode_response(status,text,config,count,marker,detail,counts=None,*,flexible=False):
    try:
        return _decode(status,text,config,count,marker,detail,counts,flexible)
    except ProtocolError as exc:
        detail.update(exc.detail)
        raise


def _decode(status,text,config,count,marker,detail,counts,flexible):
    try:
        outer = strict_json(text)
    except (ValueError,RecursionError):
        raise ProtocolError("outer_json") from None
    actual = measured(outer.get("usage"))
    choices = outer.get("choices")
    if actual and not actual["output_tokens"] and status==200 and type(choices) is list and any(
            isinstance(c,dict) and isinstance(c.get("message"),dict) and c["message"].get("content")
            for c in choices):
        actual = None
    if actual:
        detail["usage"] = actual
        if config["provider"]=="deepseek" and "prompt_cache_hit_tokens" in outer["usage"]:
            detail["cache_hit"] = outer["usage"]["prompt_cache_hit_tokens"]
        if actual["output_tokens"]>config["output_limit"]:
            raise ProtocolError("usage")
    require(status==200)
    try:
        values = translations(outer,config,count,marker,counts,flexible=flexible)
    except ProtocolError as exc:
        # Only format failures with trustworthy usage may consume the finite gap retry.
        reason = exc.detail["protocol_stage"]
        if not (flexible and actual and actual["output_tokens"] and reason in ("content_json","content_duplicate","items_shape","message_empty")):
            raise
        values = [None]*count
        detail["format_issue"] = reason
    if flexible and None in values:
        require(actual)
        detail.setdefault("format_issue","item_gaps")
        detail["gap_mask"] = sum(1<<i for i,v in enumerate(values) if v is None)
    return values,actual or {}


class ApiBackend:
    """No default sender, implicit environment, credential access, redirects or fallback."""
    def __init__(self, source, config, policy, *, driver, clock, deadline, echo_marker, proxy=None):
        self.system = instructions(policy)
        expected = configuration(config["root_run_id"],config["provider"],config["model"],
                                 config["output_limit"],config["thinking"],self.system,policy,deep=config.get("deep_review",False),segmented=config["template"] if "segments" in config else False)
        require(expected==config and type(echo_marker) is str and bool(echo_marker))
        self.policy = policy
        self._policy_digest = policy_digest(policy)
        self.config = expected
        self.cache_identity = identity(source,expected)
        self._expected_identity = dict(self.cache_identity)
        self.route = Route(expected["endpoint"],proxy)
        self._expected_route = self.route
        self.driver, self.clock, self.deadline = driver, clock, deadline
        self.marker = echo_marker  # synthetic sentinel only, never an API credential
        self.requests = self.requests_without_usage = 0
        self.blocked = False
        self.last_response = {}

    def verify_binding(self):
        require(not self.blocked and type(self.route) is Route and self.route.endpoint==self.config["endpoint"])
        check_deadline(self.clock,self.deadline)
        self.policy.assert_current()
        require(self.cache_identity==self._expected_identity and self.route==self._expected_route
                and fingerprint(self.config)==self._expected_identity["config_sha256"]
                and instructions(self.policy)==self.system and policy_digest(self.policy)==self._policy_digest)

    def check_dispatch(self, work, plan, grant):
        self.verify_binding()
        require(self.route.binding==plan["transport"] and self.cache_identity==plan["identity"])

    def _invoke(self,wire,count,permit):
        permit()
        status,text = exchange(self.driver,self.route,wire,self.clock,self.deadline,
                               on_status=lambda code:self.last_response.update(http_status=code))
        prompt = strict_json(strict_json(wire.decode())["messages"][1]["content"])
        return decode_response(status,text,self.config,count,self.marker,self.last_response,prompt.get("segment_counts"),
                               flexible=getattr(getattr(self,"journal",None),"flexible",False))

    def translate(self, prompt, count, *, before_send):
        self.last_response = {}
        sent = False
        category = "protocol"
        try:
            require(not self.blocked)
            check_deadline(self.clock,self.deadline)
            wire = request(self.config,self.system,prompt,count,marker=self.marker)
            require(self.marker not in wire.decode("utf-8"))
            self.verify_binding()
            check_deadline(self.clock,self.deadline)
            def permit():
                nonlocal sent, category
                require(not sent)
                self.verify_binding()
                try:
                    if hasattr(self,"journal"):
                        self.journal.bind(wire)
                    before_send()
                except Exception:
                    category = "local"
                    raise
                sent = True
                self.requests += 1
            values,usage = self._invoke(wire,count,permit)
            check_deadline(self.clock,self.deadline)
            if hasattr(self,"journal"):
                j = self.journal
                row = j.entries[-1]
                if getattr(j,"flexible",False):
                    gaps = [k for k,v in zip(row["keys"],values,strict=True) if v is None]
                    if gaps:
                        row["missing_keys"] = gaps
                if "protocol_mode" not in row:
                    require(row.setdefault("response_sha256",fingerprint(values))==fingerprint(values))
                if "segments" in self.config and row["stage"].startswith("repair_"):
                    import api_segments as segments
                    units = j.wire_candidate[1]
                    returned = values
                    if "protocol_mode" in row:
                        require(row["response_sha256"]==segments.commitment(values,row["content_sha256"]))
                        values = segments.assemble(units,values,gaps=bool(row.get("missing_keys")))
                    else:
                        require(row["response_sha256"]==fingerprint(values))
                    segments.record(j,row,units,returned)
            return values,usage
        except Exception as exc:
            # Never forward raw provider, transport or parser exceptions to the journal.
            status = self.last_response.get("http_status")
            if status is not None and status != 200:
                category = classify(None,status,"http_admission")
            elif "error_category" in self.last_response:
                category = self.last_response["error_category"]
            elif category != "local" and isinstance(exc,TimeoutError):
                category = "request_deadline"
            elif category != "local" and isinstance(exc,OSError):
                category = "network" if sent else "local"
        finally:
            if sent and "usage" not in self.last_response:
                self.requests_without_usage += 1
                self.blocked = True
        self.blocked = True
        if category=="protocol":
            self.last_response.setdefault("protocol_stage","local")
        error = AdapterError(category,"API request blocked")
        error.diagnostic = safe_api_detail({**self.last_response,"error_category":category})
        raise error
