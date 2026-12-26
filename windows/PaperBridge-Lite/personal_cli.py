"""Native Codex CLI translation and document approval for the isolated personal edition."""
from dataclasses import asdict, dataclass
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, sha256
import json
import os
import re
import product_paths as _pb
from pathlib import Path
import sys

from adapter import AdapterError, CodexBackend, Config, CLI_FAILURE_CODES
from delivery import canonical_directory, hold_path
from diagnostics import count as safe_count, provider_code, usage as complete_usage
from service import fingerprint

HERE = Path(__file__).resolve().parent
BACKEND = "codex-cli-personal-v1"
APPROVAL_ENV = "PAPERBRIDGE_PERSONAL_NEXT_APPROVAL"
CACHE = _pb.DATA_ROOT/"cache"/"personal-cli.sqlite3"
EFFORTS = ("low", "medium", "high", "xhigh")
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "high"
INSTRUCTION_TRANSPORT = "effective-policy-file-v1"
TRIAL_DISPATCH_LIMIT = 4
ERROR_CATEGORIES = {
    "codex_quota": "quota", "codex_timeout": "request_deadline",
    "codex_failed": "response_failed", "codex_start_failed": "response_failed",
    "codex_paused": "response_failed", "codex_dispatch_budget": "permission",
    "tool_use_rejected": "protocol", "invalid_codex_output": "protocol",
    "approval_does_not_match_request": "authentication",
}
KNOWN_PROVIDER_CODES = {
    "rate_limit_exceeded", "usage_limit_reached", "insufficient_quota", "quota_exceeded",
    "model_not_found", "model_not_available_for_account", "model_unavailable",
}


def root_settings(model=None, effort=None, *, runtime=None):
    config = Config(model_alias="paperbridge-personal-next", timeout_seconds=240,
                    codex_model=DEFAULT_MODEL, reasoning_effort=DEFAULT_EFFORT,
                    runtime_dir=str((runtime or _pb.HOME/"cli-preflight")))
    if model is not None:
        config.codex_model = model
    if effort not in (None, "default"):
        if effort not in EFFORTS:
            raise ValueError("Unsupported personal Codex CLI reasoning effort")
        config.reasoning_effort = effort
    config.validate()
    return config


def codex_home(env):
    path = Path(env["CODEX_HOME"]) if "CODEX_HOME" in env else Path.home()/".codex"
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("CODEX_HOME must resolve to an existing absolute directory")
    return path.resolve(strict=True)


def path_digest(path):
    return sha256(os.path.normcase(str(path)).encode("utf-8")).hexdigest()


def require_local_model(model, effort, *, catalog=None):
    if catalog is None:
        catalog = codex_home(os.environ)/"models_cache.json"
    if not catalog.is_file() or catalog.stat().st_size > 4*1024*1024:
        raise ValueError("No usable local Codex model catalog. Use the existing personal Codex session to refresh it separately")
    record = json.loads(catalog.read_bytes())
    rows = record.get("models") if isinstance(record, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Invalid local Codex model catalog")
    for row in rows:
        if isinstance(row, dict) and row.get("slug")==model and row.get("visibility")=="list":
            levels = row.get("supported_reasoning_levels")
            if isinstance(levels, list) and any(isinstance(item, dict) and item.get("effort")==effort for item in levels):
                return
            break
    raise ValueError("The local Codex catalog does not list the requested model/effort")


def request_identity(backend, source_sha256, run_id, *, single_batch=False, paper_contract=None):
    executable = Path(backend.executable).resolve(strict=True)
    with executable.open("rb") as stream:
        binary = file_digest(stream,"sha256").hexdigest()
    config = backend.config
    identity = {"backend":BACKEND,"source_sha256":source_sha256,"root_run_id":run_id,
            "cli_exe_sha256":binary,"cli_exe_path_sha256":path_digest(executable),
            "codex_home_sha256":path_digest(codex_home(backend.environment())),
            "instruction_transport":INSTRUCTION_TRANSPORT,"single_batch":single_batch,
            "model":config.codex_model,"reasoning_effort":config.reasoning_effort,"deadline_seconds":config.timeout_seconds}
    if paper_contract:
        identity.update(paper_contract_sha256=fingerprint(paper_contract),
                        paper_batch_count=len(paper_contract["scope"]["batches"]))
    return identity


def bind_policy_identity(policy, identity):
    if identity.get("instruction_transport") == INSTRUCTION_TRANSPORT:
        policy.fingerprint = fingerprint([policy.fingerprint, INSTRUCTION_TRANSPORT, instructions_digest(policy)])
    return policy


def instructions_digest(policy):
    return sha256(policy.instructions.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Approval:
    identity: dict
    run_id: str

    def check(self, identity, run_id):
        if self.identity != identity or self.run_id != run_id:
            raise ValueError("Native Codex CLI approval does not cover this request")


def check_local_session(backend,identity):
    env = backend.environment()
    home = codex_home(env)
    if path_digest(home) != identity["codex_home_sha256"]:
        raise ValueError("CODEX_HOME changed before native approval")
    require_local_model(identity["model"],identity["reasoning_effort"],catalog=home/"models_cache.json")
    backend.preflight(env=env)


def request_approval(backend, identity, run_id, source, *, stdin=None):
    stream = sys.stdin if stdin is None else stdin
    if not stream.isatty():
        raise ValueError("User-entered native terminal approval is required")
    check_local_session(backend,identity)
    approval = Approval(identity,run_id)
    print(f"Source: {source} | SHA-256: {identity['source_sha256']}")
    print(f"Backend: authenticated Codex CLI ChatGPT | {identity['model']} | effort: {identity['reasoning_effort']}")
    print("Send selected text, context, term recommendations and draft/review feedback through Codex CLI.")
    if identity.get("single_batch"):
        print(f"Single batch | at most {TRIAL_DISPATCH_LIMIT} native Codex CLI dispatches, including repairs.")
    if batches := identity.get("paper_batch_count"):
        print(f"Prepared paper: {batches} batches | normally {2*batches}, at most {4*batches} native CLI dispatches.")
    phrase = f"SEND {identity['source_sha256'][:12]} {run_id} {fingerprint(asdict(approval))[:12]}"
    print(f"Type {phrase} to approve, or press Enter to stop: ",end="",flush=True)
    if stream.readline().rstrip("\r\n")!=phrase:
        raise ValueError("document_submission_not_authorized")
    return approval


class PersonalCodexBackend(CodexBackend):
    def parse_result(self, returncode, stdout, stderr, count):
        try:
            return super().parse_result(returncode,stdout,stderr,count)
        except AdapterError as error:
            # Only expose switches we actually supplied, never argument values or model text.
            args = self.command(self.work/"response.json")
            keys = {args[i+1].split("=",1)[0] for i,v in enumerate(args) if v=="-c"}
            messages = stderr[:8192].decode("utf8","replace").splitlines()
            for line in stdout[:16384].splitlines():
                try:
                    event = json.loads(line)
                except (ValueError,RecursionError):
                    continue
                if isinstance(event,dict) and event.get("type") in ("turn.failed","error"):
                    failure = event.get("error",event)
                    msg = failure.get("message") if isinstance(failure,dict) else failure
                    if isinstance(msg,str):
                        messages.append(msg)
            prefixes = ("error sending request for url","connection refused","dns error",
                        "tls handshake failed","failed to refresh token","not logged in")
            detail = None
            for text in messages:
                text = text.strip().removeprefix("Error: ").removeprefix("error: ")
                field = re.match(r"unknown configuration field [`']([a-z_.]+)[`'] for -c/--config\b",text)
                flag = re.match(r"unexpected argument [`'](--[a-z-]+)[`']",text)
                status = re.match(r"unexpected status ([45][0-9]{2})\b",text)
                if field and field[1] in keys:
                    detail = "CLI 不支持配置字段 "+field[1]
                elif flag and flag[1] in args:
                    detail = "CLI 不接受参数 "+flag[1]
                elif status:
                    detail = "CLI 返回 HTTP "+status[1]
                else:
                    detail = next((s for s in prefixes if text.startswith(s)),None)
                if detail:
                    break
            if not detail:
                detail = ("stdout 有内容" if stdout else "stdout 为空") + ("，stderr 有内容" if stderr else "，stderr 为空")
            error.diagnostic["cli_detail"] = detail
            if detail.startswith("CLI 不") and error.code=="codex_failed":
                error.diagnostic["cli_failure"]="cli_arguments"
            raise

    def environment(self):
        env = super().environment()
        env["CODEX_HOME"] = str(codex_home(env))
        return env

    @contextmanager
    def launch_environment(self):
        with ExitStack() as stack:
            try:
                env = self.environment()
                executable = Path(self.executable).resolve(strict=True)
                if os.name == "nt":
                    held = stack.enter_context(hold_path(executable))
                    if canonical_directory(held) != executable:
                        raise ValueError("Executable pathname changed")
                with executable.open("rb") as stream:
                    digest = file_digest(stream, "sha256").hexdigest()
                identity = self.cache_identity
                if (path_digest(executable) != identity["cli_exe_path_sha256"]
                        or digest != identity["cli_exe_sha256"]
                        or path_digest(Path(env["CODEX_HOME"])) != identity["codex_home_sha256"]):
                    raise ValueError("Executable or CODEX_HOME identity changed")
            except (OSError, ValueError):
                raise AdapterError("approval_does_not_match_request",
                                   "Cannot verify the approved executable and CODEX_HOME before launch",422) from None
            if getattr(self,"gui_ticket",None):
                from gui_production import cli_launch
                stack.enter_context(cli_launch(*self.gui_ticket,identity))
            yield env

    def bind(self, approval, identity, policy):
        approval.check(identity,identity["root_run_id"])
        limit = TRIAL_DISPATCH_LIMIT if identity.get("single_batch") else None
        if "paper_contract_sha256" in identity or "paper_batch_count" in identity:
            batches = identity.get("paper_batch_count")
            if (not identity.get("paper_contract_sha256") or type(batches) is not int or batches <= 0
                    or identity.get("single_batch")):
                raise ValueError("Invalid approved paper dispatch budget")
            limit = TRIAL_DISPATCH_LIMIT * batches
        self.dispatch_limit = limit
        self.approval = approval
        self.approved_identity_digest = fingerprint(identity)
        self.cache_identity = identity
        self.policy = policy
        self.instructions_sha256 = instructions_digest(policy)
        self.requests = self.requests_without_usage = 0
        self.last_response = {}
        self.blocked = False

    def translate(self, prompt, count, *, before_send=None):
        self.last_response = {"backend":BACKEND,"returned_effort_status":"not_exposed_by_cli"}
        if self.cache_identity.get("reasoning_effort") in EFFORTS:
            self.last_response["requested_reasoning_effort"] = self.cache_identity["reasoning_effort"]
        self.last_exit_code = None
        sent = False

        def sending():
            nonlocal sent
            if before_send is not None:
                before_send()
            sent = True
            self.requests += 1

        try:
            if self.blocked:
                raise AdapterError("codex_paused","Resolve the earlier Codex CLI failure first",503)
            identity = self.cache_identity
            try:
                self.approval.check(identity, identity["root_run_id"])
                if fingerprint(identity) != self.approved_identity_digest:
                    raise ValueError("Bound request identity changed")
                if (self.config.codex_model,self.config.reasoning_effort,self.config.timeout_seconds) != (
                        identity["model"],identity["reasoning_effort"],identity["deadline_seconds"]):
                    raise ValueError("CLI settings changed")
            except ValueError:
                raise AdapterError("approval_does_not_match_request","Codex CLI request settings changed after approval",422) from None
            if self.dispatch_limit is not None and self.requests >= self.dispatch_limit:
                raise AdapterError("codex_dispatch_budget","Approved CLI dispatch budget exhausted",422)
            self.policy.assert_current()
            if instructions_digest(self.policy) != self.instructions_sha256:
                raise AdapterError("approval_does_not_match_request","Effective instructions changed after planning",422)
            self.last_response["instructions_sha256"] = self.instructions_sha256
            outputs, usage = super().translate(prompt,count,before_send=sending,instructions_text=self.policy.instructions)
        except AdapterError as error:
            self.blocked = True
            detail = getattr(error,"diagnostic",{})
            if "cli_detail" in detail:
                self.last_response["cli_detail"] = detail["cli_detail"]
            reported = detail.get("usage",{})
            usage = complete_usage(reported) if sent else None
            self.requests_without_usage += int(sent and usage is None)
            category = ERROR_CATEGORIES.get(error.code,"unknown")
            if error.code=="codex_failed" and "cli_failure" in detail:
                reason=detail["cli_failure"]
                category=reason if isinstance(reason,str) and reason in CLI_FAILURE_CODES else "unknown"
            upstream_code = provider_code(detail.get("provider_error_code"))
            self.last_response.update(error_category=category,exit_code=safe_count(self.last_exit_code))
            if upstream_code in KNOWN_PROVIDER_CODES:
                self.last_response["provider_error_code"] = upstream_code
            elif error.code in ERROR_CATEGORIES:
                self.last_response["provider_error_code"] = error.code
            if usage:
                self.last_response["usage"] = usage
            if sent:
                measured = usage_details(reported)
                if measured:
                    self.last_response["cli_usage_fields"] = measured
            error.diagnostic = dict(self.last_response)
            raise
        self.last_response["exit_code"] = self.last_exit_code
        measured = usage_details(usage)
        if measured:
            self.last_response["cli_usage_fields"] = measured
        accounted = complete_usage(usage)
        self.requests_without_usage += int(accounted is None)
        return outputs, accounted or {}


def usage_details(reported):
    if not isinstance(reported, dict):
        return {}
    keys = ("input_tokens","output_tokens","total_tokens","cached_input_tokens","reasoning_tokens")
    return {key:value for key in keys if (value:=safe_count(reported.get(key))) is not None}
