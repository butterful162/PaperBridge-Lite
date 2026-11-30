# SPDX-License-Identifier: AGPL-3.0-only
"""Bound PaperBridge requests to the official ChatGPT-plan Responses API."""
from dataclasses import asdict, dataclass
import json
import re
import sys
import time

from adapter import AdapterError
from siwc import RESOURCE, SIWCError, USAGE_URL, provider_error, strict_json


BACKEND = "siwc-responses-text-v1"
APPROVAL_ENV = "PAPERBRIDGE_INTERNAL_SIWC_APPROVAL"
SMOKE_TEXT = "The synthetic model has 2 layers."
STREAM_LIMIT = 4 * 1024 * 1024
OPENING_LIMIT = 64 * 1024


@dataclass(frozen=True)
class Approval:
    profile: str
    model: str
    source_sha256: str
    run_id: str

    def check(self, sessions, source_sha256, run_id):
        if (not re.fullmatch(r"[0-9a-f]{24}", self.profile)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", self.model)
                or self.source_sha256 != source_sha256 or self.run_id != run_id
                or not (re.fullmatch(r"[0-9a-f]{64}", source_sha256)
                        or (source_sha256 == "synthetic" and run_id == "siwc-smoke"))
                or self.profile != sessions.selected()[0]):
            raise SIWCError("approval_does_not_match_request")


def request_approval(sessions, model, source_sha256, run_id, source_label, *, stdin=None):
    input_stream = sys.stdin if stdin is None else stdin
    if not input_stream.isatty():
        raise SIWCError("interactive_document_approval_required")
    profile, email = sessions.selected()
    approval = Approval(profile, model, source_sha256, run_id)
    approval.check(sessions, source_sha256, run_id)
    if model not in sessions.models(profile):
        raise SIWCError("model_not_available_for_account")
    print(f"Selected ChatGPT registration: {profile} {email}")
    print(f"Source: {source_label} | SHA-256: {source_sha256}")
    scope = (f"Only this fixed synthetic sentence will be sent: {SMOKE_TEXT}"
             if source_sha256 == "synthetic" else
             "Send extracted text selected for translation, title/context, matching terms and draft "
             "candidates or validation feedback for review. The PDF file itself is not uploaded.")
    print(scope)
    print(f"Destination: {RESOURCE}/responses | Model: {model}")
    print(f"Uses this account/workspace's ChatGPT plan and limits. Usage: {USAGE_URL}")
    phrase = "SEND " + source_sha256[:12]
    print(f"Type {phrase} to approve this operation: ", end="", flush=True)
    if input_stream.readline().rstrip("\r\n") != phrase:
        raise SIWCError("document_submission_not_authorized")
    return approval


def encode_approval(approval):
    return json.dumps(asdict(approval), separators=(",", ":"))


def decode_approval(raw):
    try:
        return Approval(**strict_json(raw))
    except (TypeError, ValueError):
        raise SIWCError("interactive_document_approval_required") from None


def events(stream, *, verify_opening=False):
    """Read complete SSE events. Only the terminal provider event can succeed."""
    seen = 0
    fields = []
    deadline = time.monotonic() + 240
    while True:
        limit = OPENING_LIMIT if verify_opening else STREAM_LIMIT
        line = stream.readline(limit - seen + 1)
        seen += len(line)
        if seen > limit or time.monotonic() > deadline:
            raise SIWCError("responses_stream_limit")
        if not line:
            return
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            fields.append(line[5:].lstrip(b" "))
        elif not line and fields:
            try:
                value = strict_json(b"\n".join(fields))
                if not isinstance(value, dict):
                    raise ValueError
            except ValueError:
                raise SIWCError("invalid_responses_event") from None
            verify_opening = False
            yield value
            fields.clear()
        elif verify_opening and line and not line.startswith((b":", b"event:", b"id:", b"retry:")):
            raise SIWCError("invalid_responses_content_type")


def read_translations(stream, count, *, missing_content_type=False):
    response_id = None
    for event in events(stream, verify_opening=missing_content_type):
        kind = event.get("type")
        if kind in {"response.failed", "error"}:
            raise provider_error(event.get("response", event))
        if kind in {"response.incomplete", "response.output_text.refusal.delta",
                    "response.refusal.delta", "response.refusal.done"}:
            raise SIWCError("responses_incomplete")
        if missing_content_type and response_id is None:
            response = event.get("response")
            if (kind not in {"response.created", "response.in_progress"}
                    or not isinstance(response, dict) or response.get("object") != "response"
                    or not isinstance(response.get("id"), str)
                    or not re.fullmatch(r"resp_[A-Za-z0-9_-]{1,128}", response["id"])):
                raise SIWCError("invalid_responses_content_type")
            response_id = response["id"]
        if kind in {"response.output_item.added", "response.output_item.done"}:
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in {"message", "reasoning"}:
                raise SIWCError("responses_tool_action_rejected")
        if kind != "response.completed":
            continue
        try:
            response = event["response"]
            if not isinstance(response, dict):
                raise ValueError
            if response_id is not None and response.get("id") != response_id:
                raise SIWCError("responses_stream_identity_mismatch")
            if response["status"] != "completed":
                raise ValueError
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
            usage = {key: response["usage"][key] for key in ("input_tokens", "output_tokens")}
            if any(type(value) is not int or value < 0 for value in usage.values()):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise SIWCError("invalid_responses_output") from None
        return values, usage
    raise SIWCError("responses_stream_interrupted")


class SubscriptionBackend:
    def __init__(self, sessions, approval, policy):
        self.sessions, self.approval, self.policy = sessions, approval, policy
        self.cache_identity = {"backend": BACKEND, "registration": approval.profile,
                               "model": approval.model, "source_sha256": approval.source_sha256}
        self.blocked = False
        self.requests = 0
        self.requests_without_usage = 0

    def translate(self, prompt, count):
        approved = self.approval
        if self.blocked:
            raise AdapterError("subscription_paused", "Start a new authorized run after resolving the previous error", 503)
        attempted = False
        try:
            approved.check(self.sessions, approved.source_sha256, approved.run_id)
            self.policy.assert_current()
            body = {"model": approved.model, "store": False, "stream": True,
                    "instructions": self.policy.instructions +
                    "\nIf a draft array is present, review each draft against the corresponding source and "
                    "correct every defect before returning the full translations. Use validation feedback only "
                    "to diagnose the candidate. Return only one JSON object with a translations array of exactly "
                    + str(count) + " nonempty strings. Copy protected markers literally.",
                    "input": [{"role": "user", "content": prompt}]}
            with self.sessions.bearer(approved.profile) as access:
                self.requests += 1
                attempted = True
                endpoint = RESOURCE + "/responses"
                with self.sessions.http.open(endpoint, body=body, token=access, timeout=35) as stream:
                    missing = stream.headers.get("Content-Type") is None
                    # Python reports a default text/plain for an absent header.
                    # Only the exact official response may use the verified SSE opening.
                    if missing:
                        encoding = stream.headers.get("Content-Encoding", "identity").strip().lower()
                        if stream.geturl() != endpoint or encoding != "identity":
                            raise SIWCError("invalid_responses_content_type")
                    elif stream.headers.get_content_type() != "text/event-stream":
                        raise SIWCError("invalid_responses_content_type")
                    return read_translations(stream, count, missing_content_type=missing)
        except SIWCError as error:
            self.blocked = True
            self.requests_without_usage += int(attempted)
            raise AdapterError(error.code, str(error), error.status or 502) from None
