# SPDX-License-Identifier: AGPL-3.0-only
"""Bound PaperBridge requests to the official ChatGPT-plan Responses API."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from http.client import HTTPException, HTTPResponse
import json
import re
import sys
import time

from adapter import AdapterError
from diagnostics import count as checked_count, opaque_id, usage as checked_usage
from siwc import RESOURCE, SIWCError, TERMINAL_REFRESH, USAGE_URL, provider_error, strict_json


BACKEND = "siwc-responses-text-v1"
APPROVAL_ENV = "PAPERBRIDGE_INTERNAL_SIWC_APPROVAL"
SMOKE_TEXT = "The synthetic model has 2 layers."
STREAM_LIMIT = 4 * 1024 * 1024
OPENING_LIMIT = 64 * 1024
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# SIWC catalog visibility alone does not qualify a model/effort combination.
QUALIFIED_EFFORTS = {(RESOURCE + "/responses", "gpt-6.2-sol"): frozenset({"low", "high"})}


def production_effort(model, effort):
    if effort is not None and effort not in QUALIFIED_EFFORTS.get((RESOURCE + "/responses", model), ()):
        raise SIWCError("reasoning_effort_not_qualified", category="permission")


def responses_body(model, instructions, prompt, effort):
    body = {"model": model, "store": False, "stream": True, "instructions": instructions,
            "input": [{"role": "user", "content": prompt}]}
    if effort is not None:
        if effort not in EFFORTS:
            raise SIWCError("invalid_reasoning_effort", category="permission")
        body["reasoning"] = {"effort": effort}
    return body


class RecoveryAuthorizationMismatch(SIWCError):
    def __init__(self, *, wrong_registration, reviewed, draft_pending):
        super().__init__("approval_does_not_match_request")
        if wrong_registration:
            reason = ("The active registration differs from the sealed task. Select the original saved registration "
                      "if its original authorization session is still usable, then continue with a new SEND.")
        else:
            reason = ("The authorization session for this registration changed. The sealed task requires its original "
                      "grant. Re-signing in cannot transfer this task to a new grant. Use a new authorized task if "
                      "the original session was replaced.")
        self.args = (f"{self.args[0]} {reason} The original task and its validated candidates were retained "
                     f"({reviewed} reviewed, {draft_pending} awaiting review). This attempt sent no document data.",)


@dataclass(frozen=True)
class Approval:
    profile: str
    model: str
    source_sha256: str
    run_id: str
    binding: str | None = None
    plan_id: str | None = None
    reasoning_effort: str | None = None

    def cache_identity(self):
        identity = {"backend": BACKEND, "registration": self.profile, "model": self.model,
                    "source_sha256": self.source_sha256}
        if self.binding:
            identity["grant"] = self.binding
        if self.reasoning_effort is not None:
            identity["reasoning_effort"] = self.reasoning_effort
        return identity

    def check(self, sessions, source_sha256, run_id):
        production_effort(self.model, self.reasoning_effort)
        if (not re.fullmatch(r"[0-9a-f]{24}", self.profile)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", self.model)
                or self.source_sha256 != source_sha256 or self.run_id != run_id
                or not (re.fullmatch(r"[0-9a-f]{64}", source_sha256)
                        or (source_sha256 == "synthetic" and run_id == "siwc-smoke"))
                or self.profile != sessions.selected()[0]
                or (self.binding is not None and self.binding != sessions.binding(self.profile))
                or (self.reasoning_effort is not None and (not self.binding or source_sha256 == "synthetic"))):
            raise SIWCError("approval_does_not_match_request")


def sign_in(sessions, profile=None, *, enable_plan=False):
    first = not sessions.accounts()
    print("Continue with ChatGPT in your browser. Document submission requires a separate SEND.")
    active = sessions.login(profile,enable_plan=enable_plan)
    if first:
        print(f"Eligible requests use your ChatGPT plan. Manage usage: {USAGE_URL}")
    return active


def select_account(sessions, input_stream):
    accounts = {account["profile"]:account for account in sessions.accounts()}
    for label, account in accounts.items():
        print(f"{label}  {account['email']}  {account['session_status']}")
    choices = "Type ADD to register."
    if accounts:
        choices += " Type USE PROFILE to switch, RENEW PROFILE to reconnect, or ENABLE PROFILE to grant plan use."
    print(choices+" Enter cancels: ",end="",flush=True)
    choice = input_stream.readline().split()
    if choice == ["ADD"]:
        selected = sign_in(sessions)
    elif len(choice)==2 and choice[0] in {"USE","RENEW","ENABLE"} and choice[1] in accounts:
        selected = choice[1]
        if choice[0]=="USE":
            sessions.select(selected)
        else:
            sign_in(sessions,selected,enable_plan=choice[0]=="ENABLE")
    else:
        raise SIWCError("authorization_denied")
    account = sessions.selected()
    if account[0]!=selected:
        raise SIWCError("approval_does_not_match_request")
    return account


def request_approval(sessions, model, source_sha256, run_id, source_label, *, stdin=None, recovery=None,
                     setup=False, reasoning_effort=None):
    input_stream = sys.stdin if stdin is None else stdin
    profile, email, binding, model = approval_session(sessions, model, input_stream, recovery, setup)
    plan_id = recovery["plan_id"] if recovery else None
    if recovery and reasoning_effort != recovery.get("reasoning_effort"):
        raise SIWCError("approval_does_not_match_request")
    approval = Approval(profile,model,source_sha256,run_id,binding,plan_id,reasoning_effort)
    approval.check(sessions, source_sha256, run_id)
    print(f"Selected ChatGPT registration: {profile} {email}")
    print(f"Source: {source_label} | SHA-256: {source_sha256}")
    scope = (f"Only this fixed synthetic sentence will be sent: {SMOKE_TEXT}"
             if source_sha256 == "synthetic" else
             "Send extracted text selected for translation, title/context, matching terms and draft "
             "candidates or validation feedback for review. The PDF file itself is not uploaded.")
    print(scope)
    print(f"Destination: {RESOURCE}/responses | Model: {model}")
    print(f"Reasoning effort: {reasoning_effort or 'Default (service setting)'}")
    print(f"Uses this account/workspace's ChatGPT plan and limits. Usage: {USAGE_URL}")
    if recovery:
        print(f"Resume reviewed {recovery['reviewed']}, drafted pending review {recovery['draft_pending']}, "
              f"no reviewed candidate {recovery['missing']}.")
        print(f"Chain known input/output {recovery['usage']['input_tokens']}/{recovery['usage']['output_tokens']}, "
              f"attempts with unknown usage {recovery['usage']['model_calls_without_usage']}. "
              f"Units in unresolved dispatches {recovery['uncertain_units']}.")
    phrase = "SEND " + source_sha256[:12] + (f" {run_id} {plan_id[:12]}" if recovery else "")
    if reasoning_effort is not None:
        phrase += " " + sha256(encode_approval(approval).encode("utf-8")).hexdigest()[:12]
    confirm_send(input_stream, phrase)
    approval.check(sessions,source_sha256,run_id)
    if setup:
        sessions.model_preference(profile,binding,model)
    return approval


def confirm_send(input_stream, phrase):
    if not input_stream.isatty():
        raise SIWCError("interactive_document_approval_required")
    print(f"Type {phrase} to approve this operation: ", end="", flush=True)
    if input_stream.readline().rstrip("\r\n") != phrase:
        raise SIWCError("document_submission_not_authorized")


def approval_session(sessions, model, input_stream, recovery=None, setup=False):
    if not input_stream.isatty():
        raise SIWCError("interactive_document_approval_required")
    try:
        profile, email = sessions.selected()
    except SIWCError as error:
        if not setup or error.code not in {"sign_in_required","unknown_registration","registration_identity_mismatch",
                                           "plan_permission_required"}:
            raise
        print(error)
        profile, email = select_account(sessions,input_stream)
    binding = sessions.binding(profile)
    if recovery and (profile,binding)!=(recovery["registration"],recovery["binding"]):
        raise RecoveryAuthorizationMismatch(wrong_registration=profile!=recovery["registration"],
                                            reviewed=recovery["reviewed"],draft_pending=recovery["draft_pending"])
    try:
        catalog = sessions.models(profile,binding=binding)
    except SIWCError as error:
        if not setup or error.code not in (TERMINAL_REFRESH | {"invalid_token","plan_permission_required"}):
            raise
        print(error)
        enable = error.code=="plan_permission_required"
        action = "ENABLE" if enable else "RENEW"
        print(f"Type {action} {profile} to authorize this registration, or press Enter to stop: ",end="",flush=True)
        if input_stream.readline().strip()!=f"{action} {profile}":
            raise SIWCError("authorization_denied") from None
        sign_in(sessions,profile,enable_plan=enable)
        current, email = sessions.selected()
        if current!=profile:
            raise SIWCError("approval_does_not_match_request")
        binding = sessions.binding(profile)
        catalog = sessions.models(profile,binding=binding)
    if not model:
        model = sessions.model_preference(profile,binding)
        if model:
            print(f"Saved model: {model}")
        elif catalog:
            for slug, name in catalog.items():
                print(f"{slug}  {name}")
            print("Type an eligible model ID, or press Enter to cancel: ",end="",flush=True)
            model = input_stream.readline().strip()
            if not model:
                raise SIWCError("authorization_denied")
    if model not in catalog:
        raise SIWCError("model_not_available_for_account")
    return profile, email, binding, model


def encode_approval(approval):
    fields = asdict(approval)
    if approval.reasoning_effort is None:
        fields.pop("reasoning_effort")
    return json.dumps(fields, separators=(",", ":"))


def decode_approval(raw):
    try:
        return Approval(**strict_json(raw))
    except (TypeError, ValueError):
        raise SIWCError("interactive_document_approval_required") from None


def lines(stream, deadline):
    buffer = b""
    consumed = 0
    while True:
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise SIWCError("responses_request_deadline",category="request_deadline")
        try:
            # HTTPResponse.read1 avoids waiting for a full buffer and bounds
            # each raw socket operation by the remaining request deadline.
            if isinstance(stream,HTTPResponse):
                raw = getattr(stream.fp,"raw",None)
                sock = getattr(raw,"_sock",None)
                if sock is not None:
                    sock.settimeout(min(35,remaining))
            chunk = stream.read1(8192)
        except TimeoutError:
            category = "request_deadline" if time.monotonic()>=deadline else "read_timeout"
            raise SIWCError("responses_read_timed_out",category=category) from None
        except (OSError,HTTPException):
            raise SIWCError("responses_stream_interrupted",category="stream_truncated") from None
        if time.monotonic() >= deadline:
            raise SIWCError("responses_request_deadline",category="request_deadline")
        if not chunk:
            if buffer:
                yield buffer
            return
        consumed += len(chunk)
        if consumed>STREAM_LIMIT:
            raise SIWCError("responses_stream_limit",category="protocol")
        *complete, buffer = (buffer+chunk).split(b"\n")
        for line in complete:
            yield line+b"\n"


def events(stream, *, verify_opening=False, deadline=None):
    """Read complete SSE events. Only the terminal provider event can succeed."""
    seen = 0
    fields = []
    deadline = time.monotonic()+240 if deadline is None else deadline
    for line in lines(stream,deadline):
        limit = OPENING_LIMIT if verify_opening else STREAM_LIMIT
        seen += len(line)
        if seen > limit:
            raise SIWCError("responses_stream_limit",category="protocol")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            fields.append(line[5:].lstrip(b" "))
        elif not line and fields:
            try:
                value = strict_json(b"\n".join(fields))
                if not isinstance(value, dict):
                    raise ValueError
            except (ValueError,RecursionError):
                raise SIWCError("invalid_responses_event",category="protocol") from None
            verify_opening = False
            yield value
            fields.clear()
        elif verify_opening and line and not line.startswith((b":", b"event:", b"id:", b"retry:")):
            raise SIWCError("invalid_responses_content_type",category="protocol")


def record_reasoning(response, expected, evidence, secrets=()):
    actual_usage = response.get("usage")
    details = actual_usage.get("output_tokens_details") if isinstance(actual_usage, dict) else None
    tokens = checked_count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    output = checked_count(actual_usage.get("output_tokens")) if isinstance(actual_usage, dict) else None
    if tokens is not None and (output is None or tokens <= output):
        evidence["reasoning_tokens"] = tokens
    if expected is None:
        return
    reasoning = response.get("reasoning")
    returned = reasoning.get("effort") if isinstance(reasoning, dict) else None
    evidence["returned_effort_status"] = "unverified"
    if returned is not None:
        if returned in ("none", "minimal", *EFFORTS) and not any(
                isinstance(secret, str) and secret and secret in returned for secret in secrets):
            evidence["returned_reasoning_effort"] = returned
        evidence["returned_effort_status"] = "matched" if returned == expected else "mismatch"
        if returned != expected:
            raise SIWCError("responses_reasoning_effort_mismatch", category="protocol")


def read_translations(stream, count, *, missing_content_type=False, evidence=None, secrets=(), deadline=None,
                      reasoning_effort=None):
    evidence = {} if evidence is None else evidence
    headers = getattr(stream,"headers",None)
    request_id = opaque_id(headers.get("x-request-id"),"req_",secrets) if headers else None
    if request_id:
        evidence["request_id"] = request_id
    response_id = None
    for event in events(stream,verify_opening=missing_content_type,deadline=deadline):
        kind = event.get("type")
        if not isinstance(kind,str):
            raise SIWCError("invalid_responses_event",category="protocol")
        response = event.get("response")
        received = opaque_id(response.get("id"),"resp_",secrets) if isinstance(response,dict) else None
        if received is not None and response_id is not None and response_id != received:
            raise SIWCError("responses_stream_identity_mismatch",category="protocol")
        if kind in ("response.failed","response.incomplete","error"):
            terminal = provider_error(response if isinstance(response,dict) else event,headers=headers,
                                      terminal=kind,response=response,secrets=secrets)
            if received is None:
                terminal.diagnostic.pop("usage",None)
            else:
                # Preserve the provider error as the terminal cause.
                try:
                    record_reasoning(response, reasoning_effort, terminal.diagnostic, secrets)
                except SIWCError:
                    pass
            if kind == "response.incomplete":
                terminal = SIWCError("responses_incomplete",detail=terminal.diagnostic)
            raise terminal
        if kind in {"response.output_text.refusal.delta","response.refusal.delta","response.refusal.done"}:
            raise SIWCError("responses_incomplete",category="response_incomplete")
        if missing_content_type and response_id is None:
            response = event.get("response")
            if (kind not in {"response.created", "response.in_progress"}
                    or not isinstance(response, dict) or response.get("object") != "response"
                    or received is None):
                raise SIWCError("invalid_responses_content_type",category="protocol")
        if kind in ("response.created","response.in_progress") and received is None:
            raise SIWCError("responses_stream_identity_mismatch",category="protocol")
        if received:
            response_id = received
            evidence["response_id"] = received
        if kind in {"response.output_item.added", "response.output_item.done"}:
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in {"message", "reasoning"}:
                raise SIWCError("responses_tool_action_rejected",category="protocol")
        if kind != "response.completed":
            continue
        try:
            response = event["response"]
            if not isinstance(response, dict) or received is None:
                raise ValueError
            if response["status"] != "completed" or response.get("error") is not None:
                raise ValueError
            evidence.update(terminal_event=kind,response_status="completed")
            observed_usage = checked_usage(response.get("usage"))
            if observed_usage:
                evidence["usage"] = observed_usage
            record_reasoning(response, reasoning_effort, evidence, secrets)
            chunks = []
            for item in response["output"]:
                if item["type"] == "reasoning":
                    continue
                if item["type"] != "message" or item["role"] != "assistant":
                    raise ValueError
                for part in item["content"]:
                    if part["type"] != "output_text":
                        raise ValueError
                    chunks.append(part["text"])
            if len(chunks) != 1:
                raise ValueError
            parsed = strict_json(chunks[0])
            values = parsed["translations"]
            if (set(parsed) != {"translations"} or not isinstance(values, list) or len(values) != count
                    or any(not isinstance(value, str) or not value.strip() for value in values)):
                raise ValueError
            usage = {key: observed_usage[key] for key in ("input_tokens","output_tokens")} if observed_usage else {}
        except (KeyError, TypeError, ValueError, RecursionError):
            raise SIWCError("invalid_responses_output",category="protocol") from None
        return values, usage
    raise SIWCError("responses_stream_interrupted",category="stream_truncated")


def send_translations(http, body, access, count, evidence, secrets):
    deadline = time.monotonic()+240
    endpoint = RESOURCE + "/responses"
    with http.open(endpoint,body=body,token=access,timeout=35) as stream:
        evidence["http_status"] = getattr(stream,"status",200)
        request_id = opaque_id(stream.headers.get("x-request-id"),"req_",secrets)
        if request_id:
            evidence["request_id"] = request_id
        missing = stream.headers.get("Content-Type") is None
        # An absent header is allowed only with an exact endpoint and verified SSE opening.
        if missing:
            encoding = stream.headers.get("Content-Encoding","identity").strip().lower()
            if stream.geturl() != endpoint or encoding != "identity":
                raise SIWCError("invalid_responses_content_type",category="protocol")
        elif stream.headers.get_content_type() != "text/event-stream":
            raise SIWCError("invalid_responses_content_type",category="protocol")
        return read_translations(stream,count,missing_content_type=missing,evidence=evidence,
                                 secrets=secrets,deadline=deadline,
                                 reasoning_effort=body.get("reasoning",{}).get("effort"))


class SubscriptionBackend:
    def __init__(self, sessions, approval, policy):
        self.sessions, self.approval, self.policy = sessions, approval, policy
        self.cache_identity = approval.cache_identity()
        self.blocked = False
        self.requests = 0
        self.requests_without_usage = 0
        self.last_response = {}

    def translate(self, prompt, count, *, before_send=None):
        approved = self.approval
        self.last_response = {}
        if self.blocked:
            raise AdapterError("subscription_paused", "Start a new authorized run after resolving the previous error", 503)
        attempted = False
        redactions = []
        try:
            approved.check(self.sessions, approved.source_sha256, approved.run_id)
            if approved.cache_identity() != self.cache_identity:
                raise SIWCError("approval_does_not_match_request")
            self.policy.assert_current()
            body = responses_body(approved.model, self.policy.instructions +
                    "\nIf a draft array is present, review each draft against the corresponding source and "
                    "correct every defect before returning the full translations. Use validation feedback only "
                    "to diagnose the candidate. Return only one JSON object with a translations array of exactly "
                    + str(count) + " nonempty strings. Copy protected markers literally.", prompt,
                    approved.reasoning_effort)
            if approved.reasoning_effort is not None:
                self.last_response["requested_reasoning_effort"] = approved.reasoning_effort
                self.last_response["returned_effort_status"] = "unverified"
            with self.sessions.bearer(approved.profile,redactions=redactions,binding=approved.binding) as access:
                if before_send is not None:
                    before_send()
                self.requests += 1
                attempted = True
                result, usage = send_translations(self.sessions.http,body,access,count,self.last_response,redactions)
                self.requests_without_usage += int(not usage)
                return result, usage
        except SIWCError as error:
            self.blocked = True
            self.last_response.update({k:v for k,v in error.diagnostic.items()
                                       if not isinstance(v,str) or not any(
                                           isinstance(secret,str) and secret and secret in v for secret in redactions)})
            self.requests_without_usage += int(attempted and "usage" not in self.last_response)
            wrapped = AdapterError(error.code,str(error),error.status or 502)
            wrapped.diagnostic = self.last_response
            raise wrapped from None
