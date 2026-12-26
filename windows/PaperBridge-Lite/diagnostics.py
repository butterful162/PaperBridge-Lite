# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded, data-only diagnostics for local tasks and official Responses calls."""
import json
import os
import re
import tempfile
from pathlib import Path


MAX_COUNTER = 10**12
STAGES = {"drafts", "reviewed", "repair_drafts", "repair_reviewed", "planning", "layout", "worker"}
CATEGORIES = {
    "http_admission", "network", "connection_timeout", "opening_timeout", "read_timeout",
    "request_deadline", "response_failed", "response_incomplete", "response_error", "stream_truncated",
    "protocol", "authentication", "permission", "quota", "rate_limit", "model_unavailable",
    "candidate_validation", "recovery_plan", "resource_gate", "cancelled", "unknown", "local", "cli_arguments",
}
TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
AUTH = {"invalid_grant", "invalid_token", "invalid_refresh_token", "token_expired", "refresh_token_expired",
        "refresh_token_invalidated", "refresh_token_reused", "invalid_client", "unknown_registration",
        "sign_in_required", "authorization_rejected", "subscription_sharing_invalid_user",
        "registration_identity_mismatch", "registration_changed_during_login", "wrong_chatgpt_account",
        "approval_does_not_match_request"}
PERMISSION = {"permission_denied", "plan_permission_required", "subscription_sharing_user_not_eligible",
              "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context",
              "interactive_document_approval_required"}


def count(value):
    return value if type(value) is int and 0 <= value <= MAX_COUNTER else None


def usage(value):
    if not isinstance(value, dict):
        return None
    a, b = (count(value.get(key)) for key in TOKEN_FIELDS[:2])
    if a is None or b is None or a+b > MAX_COUNTER:
        return None
    total = value.get("total_tokens", a+b)
    if type(total) is not int or total != a+b:
        return None
    return dict(zip(TOKEN_FIELDS, (a, b, total), strict=True))


def identifier(value, pattern, secrets=()):
    if (not isinstance(value, str) or len(value) > 96 or not re.fullmatch(pattern, value)
            or re.search(r"(?:^|[_-])(?:sk|sess|eyj|bearer|password|secret|credential|oaiapp)[_-]", value, re.I)
            or any(isinstance(item, str) and item and item in value for item in secrets)):
        return None
    return value


def provider_code(value, secrets=()):
    # Symbolic codes only. Single words are admitted, but credential-shaped
    # alphanumeric segments and long opaque strings are excluded.
    return identifier(value, r"[a-z][a-z0-9]{0,23}(?:[_-][a-z0-9]{1,23}){0,7}", secrets)


def opaque_id(value, prefix, secrets=()):
    return identifier(value, prefix + r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", secrets)


def retry_after(headers):
    if headers is None:
        return None
    value = headers.get("Retry-After")
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,7}", value):
        return int(value)
    if isinstance(value, str) and len(value) <= 32:
        import email.utils
        if re.fullmatch(r"[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9:]{8} GMT", value):
            try:
                parsed = email.utils.parsedate_to_datetime(value)
                if parsed is not None:
                    return parsed.isoformat()
            except (TypeError, ValueError):
                pass
    return None


def classify(code, status=None, fallback="unknown"):
    if code in AUTH or status == 401:
        return "authentication"
    if code in PERMISSION or status == 403:
        return "permission"
    if code in {"subscription_sharing_usage_limit_exceeded", "insufficient_quota", "quota_exceeded"}:
        return "quota"
    if code in {"model_not_found", "model_not_available_for_account", "model_unavailable"}:
        return "model_unavailable"
    if code in {"rate_limit_exceeded", "rate_limited", "too_many_requests"} or status == 429:
        return "rate_limit"
    if code in {"document_submission_not_authorized", "authorization_denied", "user_cancelled"}:
        return "cancelled"
    return fallback


def recommendation(category):
    if category in {"authentication", "permission", "model_unavailable", "quota", "rate_limit", "resource_gate"}:
        return "resolve_blocker_then_continue"
    if category == "candidate_validation":
        return "review_rejected_candidates"
    return "explicit_continue"


def provider_fields(body, *, status=None, headers=None, terminal=None, response=None, secrets=()):
    response = response if isinstance(response, dict) else {}
    body = body if isinstance(body, dict) else {}
    error = body.get("error")
    fields = error if isinstance(error, dict) else body
    raw_code = fields.get("code") if not isinstance(error, str) else error
    code = provider_code(raw_code, secrets)
    state = response.get("status")
    incomplete = response.get("incomplete_details")
    reason = incomplete.get("reason") if isinstance(incomplete, dict) else None
    param = identifier(fields.get("param"),
                       r"(?:input|model|stream|store|instructions|max_output_tokens|text|reasoning)(?:\.[a-z_]{1,20}|\[[0-9]{1,5}\])*",
                       secrets)
    category = classify(code, status, {"response.failed":"response_failed", "response.incomplete":"response_incomplete",
                                       "error":"response_error"}.get(terminal, "http_admission"))
    return {k:v for k,v in {
        "error_category": category, "provider_error_code": code, "http_status": status,
        "provider_shape": "error_object" if isinstance(error, dict) else "error_code" if isinstance(error, str)
                          else "flat_code" if "code" in body else "admission_detail" if "detail" in body else "other",
        "parameter": param, "request_id": opaque_id(headers.get("x-request-id"), "req_", secrets) if headers else None,
        "response_id": opaque_id(response.get("id"), "resp_", secrets), "terminal_event": terminal,
        "response_status": state if state in ("failed", "completed", "incomplete", "in_progress", "queued", "cancelled") else None,
        "incomplete_reason": provider_code(reason,secrets), "retry_after": retry_after(headers),
        "usage": usage(response.get("usage")), "suggestion": recommendation(category),
    }.items() if v is not None}


def atomic_json(path, value):
    # Same-volume replace keeps a complete prior checkpoint visible until commit.
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".state-", delete=False) as stream:
        scratch = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            scratch.unlink(missing_ok=True)
            raise
    try:
        os.replace(scratch,path)
    finally:
        scratch.unlink(missing_ok=True)


def read_json(path, limit=64*1024):
    with Path(path).open("rb") as stream:
        raw = stream.read(limit+1)
    if len(raw)>limit:
        raise ValueError("Recovery record exceeds size limit")
    value = json.loads(raw)
    if not isinstance(value,dict):
        raise ValueError("Recovery record must be an object")
    return value


PROTOCOL_STAGES = frozenset({
    "outer_json","usage","envelope_model","envelope_shape","choice_shape","choice_finish",
    "message_shape","message_empty","message_refusal","content_json","content_duplicate",
    "items_shape","candidate_shape","segments_item","segments_count","segments_size",
    "segments_pair","segments_index","segments_marker","segments_text","echo_block",
    "commitment","local"
})


def safe_api_detail(detail):
    """Project untrusted provider data to the same closed envelope at every sink."""
    detail = detail if isinstance(detail, dict) else {}
    out = {"backend": "api-chat-v1"}
    category = detail.get("error_category")
    if isinstance(category, str) and category in CATEGORIES:
        out["error_category"] = category
    gap = detail.get("gap_mask")
    issue = detail.get("format_issue")
    if type(gap) is int and 0<gap<1<<24 and type(issue) is str and issue in (
            "content_json","content_duplicate","items_shape","message_empty","item_gaps"):
        out.update(gap_mask=gap,format_issue=issue)
    stage = detail.get("protocol_stage")
    if category=="protocol" and type(stage) is str and stage in PROTOCOL_STAGES:
        out["protocol_stage"] = stage
        reason = detail.get("candidate_reason")
        if stage=="candidate_shape" and type(reason) is str and reason in (
                "item_type","missing_id","missing_translation","extra_field","id_type","id_order",
                "translation_type","blank","too_long","nul"):
            out["candidate_reason"] = reason
        for name in ("expected_count","observed_count","first_index"):
            value = count(detail.get(name))
            if value is not None and value<=65536:
                out[name] = value
    status = count(detail.get("http_status"))
    if status is not None and 100 <= status <= 599:
        out["http_status"] = status
    if measured := usage(detail.get("usage")):
        out["usage"] = measured
        hit = count(detail.get("cache_hit"))
        if hit is not None and hit <= measured["input_tokens"]:
            out["cache_hit"] = hit
    return out


def write_failure(folder, category, stage="worker", *, batch=None, detail=None):
    if (not isinstance(category,str) or category not in CATEGORIES
            or not isinstance(stage,str) or stage not in STAGES):
        category, stage = "unknown", "worker"
    summary = {"schema":1,"error_category":category,"stage":stage,"suggestion":recommendation(category)}
    if count(batch) is not None:
        summary["batch"] = batch
    if isinstance(detail,dict):
        if detail.get("backend")=="codex-cli-personal-v1":
            # CLI diagnostics are a deliberately small data-only envelope.
            summary["backend"] = detail["backend"]
            for key, value in {
                "provider_error_code": provider_code(detail.get("provider_error_code")),
                "exit_code": count(detail.get("exit_code")), "usage": usage(detail.get("usage")),
                "instructions_sha256": identifier(detail.get("instructions_sha256"),r"[0-9a-f]{64}"),
            }.items():
                if value is not None:
                    summary[key] = value
            for key, allowed in (("requested_reasoning_effort",("low","medium","high","xhigh")),
                                 ("returned_effort_status",("not_exposed_by_cli",))):
                if detail.get(key) in allowed:
                    summary[key] = detail[key]
            fields = detail.get("cli_usage_fields")
            if isinstance(fields,dict):
                partial = {key:value for key in (*TOKEN_FIELDS,"cached_input_tokens","reasoning_tokens")
                           if (value:=count(fields.get(key))) is not None}
                if partial:
                    summary["cli_usage_fields"] = partial
        elif detail.get("backend") == "api-chat-v1":
            summary.update({k:v for k,v in safe_api_detail(detail).items() if k not in summary})
        elif detail.get("quality_gate") == "final_document_terms":
            summary["quality_gate"] = "final_document_terms"
            if detail.get("audit_status") in ("AUDIT_FAILED","REVIEW_REQUIRED"):
                summary["audit_status"] = detail["audit_status"]
    atomic_json(folder/"error-summary.json",summary)


def optional_record(path, limit=64*1024):
    try:
        return read_json(path,limit)
    except (OSError, ValueError, RecursionError):
        return {}


def failure_lines(folder):
    info = optional_record(folder/"error-summary.json")
    receipt = optional_record(folder/"run-receipt.json")
    category = info.get("error_category")
    if not isinstance(category,str) or category not in CATEGORIES or info.get("schema") != 1:
        category = "unknown"
        reason = receipt.get("error")
        if isinstance(reason,str) and reason.startswith("RuntimeError: RESOURCE_BLOCKED"):
            category = "resource_gate"
        elif isinstance(reason,str) and reason.startswith("KeyboardInterrupt"):
            category = "cancelled"
    stage = info.get("stage","worker")
    if not isinstance(stage,str) or stage not in STAGES:
        stage = "worker"
    batch = count(info.get("batch"))
    lines = [f"BLOCKED: {category} | stage={stage}" + (f" | batch={batch}" if batch else "")]
    code = provider_code(info.get("provider_error_code"))
    status = count(info.get("http_status"))
    if code or (status is not None and 100<=status<=599):
        lines.append(" ".join(v for v in (f"provider={code}" if code else "",
                                           f"HTTP={status}" if status and 100<=status<=599 else "") if v))
    if info.get("backend")=="codex-cli-personal-v1" and count(info.get("exit_code")) is not None:
        lines.append(f"Codex CLI exit: {info['exit_code']}")
    output = optional_record(folder/"translation-usage.json")
    task = optional_record(folder/"status.json")
    if task.get("schema")==1 and task.get("run_id")==folder.name:
        tracked = task.get("usage")
        if isinstance(tracked,dict):
            output = tracked
    counters = ("drafts_saved","reviewed_hits","drafts_hits")
    draft = sum(count(output.get(key)) or 0 for key in counters) if "model_calls" in output else "unknown"
    reviewed = optional_record(folder/"reviewed.json",4*1024*1024)
    known = lambda key: count(output.get(key)) if count(output.get(key)) is not None else "unknown"
    reviews = count(task.get("reviewed"))
    drafted = count(task.get("drafts"))
    if drafted is not None and task.get("plan_id"):
        draft = drafted
    lines.append(f"Completed drafts: {draft} | completed reviews: "
                 f"{reviews if reviews is not None and task.get('plan_id') else len(reviewed) if reviewed else 'unknown'}")
    lines.append(f"Known input tokens: {known('input_tokens')} | known output tokens: {known('output_tokens')} "
                 f"| requests with unknown usage: {known('model_calls_without_usage')}")
    cumulative = task.get("chain_usage")
    earlier = task.get("prior_chain_usage")
    for label,tally in (("Chain",cumulative),("Prior chain",earlier if cumulative is None else None)):
        if isinstance(tally,dict) and all(count(tally.get(k)) is not None
                                         for k in (*TOKEN_FIELDS,"model_calls_without_usage")):
            lines.append(f"{label} known tokens: {tally['total_tokens']} | "
                         f"requests with unknown usage: {tally['model_calls_without_usage']}")
    return lines
