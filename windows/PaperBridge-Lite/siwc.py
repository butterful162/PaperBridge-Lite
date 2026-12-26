# SPDX-License-Identifier: AGPL-3.0-only
"""Official Sign in with ChatGPT public-client flow for the Windows Beta."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
import uuid
import webbrowser

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from diagnostics import classify, provider_fields, recommendation


AUTH = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
DISCOVERY = AUTH + "/.well-known/openid-configuration"
TOKEN = AUTH + "/api/accounts/oauth/token"
USAGE_URL = "https://chatgpt.com/settings/usage"
CALLBACK = "/auth/callback"
DYNAMIC = "dynamic_agent_client"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPES = {"resource.invoke", "chatgpt.tokens.use.direct"}
TERMINAL_REFRESH = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}
PROVIDER_ERRORS = TERMINAL_REFRESH | {
    "invalid_client", "unknown_registration", "invalid_token", "subscription_sharing_user_not_eligible",
    "subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable",
    "subscription_sharing_unsupported_capability", "subscription_sharing_route_not_supported",
    "subscription_sharing_invalid_user", "subscription_sharing_user_unavailable",
    "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context",
    "model_not_found",
}
MAX_JSON = 1024 * 1024


class SIWCError(RuntimeError):
    def __init__(self, code, status=None, *, category="unknown", detail=None):
        self.code, self.status = code, status
        category = classify(code,status,category)
        self.diagnostic = {"error_category":category,"suggestion":recommendation(category),**(detail or {})}
        hint = {
            "subscription_sharing_usage_limit_exceeded": f" Check ChatGPT usage at {USAGE_URL}.",
            "sign_in_required": " Use sign-in or select a saved registration with account-select PROFILE.",
            "plan_permission_required": " The verified registration has no ChatGPT plan permission. Use sign-in --profile PROFILE --enable-plan if you want to grant it.",
            "unknown_registration": " Check accounts. For an existing registration, use sign-in --profile PROFILE. Add a registration only if you intend to create one.",
            "registration_identity_mismatch": " The local registration identity is inconsistent. Select a verified registration or explicitly add one.",
            "invalid_client": " The service rejected the registered client. Check the connection in ChatGPT Settings.",
            "model_not_available_for_account": " Run models and explicitly select an eligible model with --model MODEL.",
            "siwc_preview_unavailable": " Check eligibility and try again later.",
            "vault_busy": " Another Beta command is using the credential store.",
        }.get(code, "")
        if code in TERMINAL_REFRESH:
            hint = " The renewable session is unusable. Run sign-in --profile PROFILE for the saved registration."
        if category in {"network","connection_timeout","opening_timeout","read_timeout"}:
            hint = " Connection could not be verified. Try again when the connection is available."
        super().__init__(f"Sign in with ChatGPT: {code}{f' (HTTP {status})' if status else ''}.{hint}")


def strict_json(value):
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = item
        return result

    return json.loads(value, object_pairs_hook=unique)


def provider_error(body, status=None, **fields):
    detail = provider_fields(body,status=status,**fields)
    code = detail.get("provider_error_code")
    # Keep compatibility codes for session consumers. The distinct provider
    # value survives even when there is no local policy for it.
    if code not in PROVIDER_ERRORS:
        code = {401:"authorization_rejected",403:"permission_denied",429:"rate_limited",
                503:"siwc_preview_unavailable"}.get(status,"provider_request_failed")
    return SIWCError(code,status,detail=detail)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ConnectTimeout(TimeoutError):
    pass


class BoundedHTTPSConnection(HTTPSConnection):
    def connect(self):
        try:
            return super().connect()
        except TimeoutError:
            raise ConnectTimeout from None


class PhaseAwareHTTPS(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(BoundedHTTPSConnection,request,context=self._context)


class OfficialHTTP:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}), NoRedirects(), PhaseAwareHTTPS())

    @contextmanager
    def open(self, url, *, form=None, body=None, token=None, timeout=25):
        if not (url == DISCOVERY or url.startswith(AUTH + "/") or url.startswith(RESOURCE + "/")):
            raise SIWCError("untrusted_endpoint")
        headers = {"Accept": "text/event-stream" if body is not None else "application/json"}
        data = None
        if form is not None:
            data = urlencode(form).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        sensitive = (token, *(v for k,v in (form or {}).items()
                              if k in {"refresh_token","code","code_verifier","token","client_secret"}))
        received = False
        try:
            with self.opener.open(Request(url, data, headers), timeout=timeout) as result:
                received = True
                if result.status != 200:
                    raise provider_error({},result.status,headers=result.headers,secrets=sensitive)
                yield result
        except HTTPError as exc:
            try:
                raw = exc.read(65537)
                body = strict_json(raw) if len(raw) <= 65536 else {}
            except (ValueError, OSError, HTTPException, RecursionError):
                body = {}
            finally:
                exc.close()
            raise provider_error(body,exc.code,headers=exc.headers,secrets=sensitive) from None
        except (URLError, TimeoutError) as exc:
            reason = exc.reason if isinstance(exc,URLError) else exc
            if isinstance(reason,ConnectTimeout):
                category = "connection_timeout"
            elif isinstance(reason,TimeoutError):
                category = "read_timeout" if received else "opening_timeout"
            else:
                category = "network"
            raise SIWCError("network_or_protocol_error",category=category) from None
        except OSError:
            raise SIWCError("network_or_protocol_error",category="network") from None
        except (ValueError, HTTPException):
            raise SIWCError("network_or_protocol_error",category="protocol") from None

    def json(self, url, **kwargs):
        with self.open(url, **kwargs) as stream:
            raw = stream.read(MAX_JSON + 1)
        try:
            result = strict_json(raw) if len(raw) <= MAX_JSON else None
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise SIWCError("invalid_provider_json")
        return result


def dpapi(data, protect):
    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    library = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [ctypes.c_void_p], ctypes.c_void_p
    fn = library.CryptProtectData if protect else library.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(data)
    source, target = Blob(len(data), ctypes.addressof(buffer)), Blob()
    # CRYPTPROTECT_UI_FORBIDDEN, current user (no machine-wide flag).
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise SIWCError("windows_credential_protection_failed")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel.LocalFree(target.data)


class Vault:
    def __init__(self, directory=None):
        if directory is None:
            directory = Path(os.environ["LOCALAPPDATA"]) / "PaperBridge-Lite-Beta" / "siwc"
        self.directory = directory
        self.file = directory / "profiles.dpapi"

    @contextmanager
    def locked(self):
        import msvcrt

        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "profiles.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            except OSError:
                raise SIWCError("vault_busy") from None
            try:
                yield self.load()
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def load(self):
        if not self.file.exists():
            return {"host": f"urn:uuid:{uuid.uuid4()}", "active": None, "profiles": {}}
        try:
            return strict_json(dpapi(self.file.read_bytes(), False))
        except ValueError:
            raise SIWCError("invalid_credential_store") from None

    def save(self, data):
        encrypted = dpapi(json.dumps(data).encode("utf-8"), True)
        with tempfile.NamedTemporaryFile(prefix="profile-", dir=self.directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, self.file)
        finally:
            temporary.unlink(missing_ok=True)


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def unb64(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid base64url")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def auth_metadata(http, name):
    metadata = http.json(DISCOVERY)
    address = metadata.get(name)
    if metadata.get("issuer") != AUTH or not isinstance(address, str):
        raise SIWCError("invalid_discovery_metadata")
    parsed = urlsplit(address)
    if not address.startswith(AUTH + "/") or parsed.query or parsed.fragment:
        raise SIWCError("invalid_discovery_metadata")
    return address


def verify_id_token(http, token, client, nonce, now):
    try:
        header, claims, signature = token.split(".")
        algorithm = strict_json(unb64(header))
        if algorithm.get("alg") != "RS256" or not isinstance(algorithm.get("kid"), str):
            raise ValueError
        keys = http.json(auth_metadata(http, "jwks_uri"))["keys"]
        key, = [k for k in keys if k.get("kid") == algorithm["kid"] and k.get("kty") == "RSA"
                and k.get("use", "sig") == "sig" and k.get("alg", "RS256") == "RS256"]
        public_key = rsa.RSAPublicNumbers(int.from_bytes(unb64(key["e"])),
                                           int.from_bytes(unb64(key["n"]))).public_key()
        public_key.verify(unb64(signature), f"{header}.{claims}".encode("ascii"),
                          padding.PKCS1v15(), hashes.SHA256())
        info = strict_json(unb64(claims))
        audience = info["aud"]
        audience_ok = audience == client or (isinstance(audience, list) and client in audience
                      and (len(audience) == 1 or info.get("azp") == client))
        if (not audience_ok or info["iss"] != AUTH or info["nonce"] != nonce
                or type(info["exp"]) is not int or info["exp"] <= now
                or not isinstance(info["sub"], str) or not info["sub"]):
            raise ValueError
        return info
    except (AttributeError, InvalidSignature, TypeError, KeyError, ValueError):
        raise SIWCError("invalid_id_token") from None


def loopback(callback, *, timeout=180):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def do_GET(self):
            url = urlsplit(self.path)
            valid = (not url.netloc and url.path == CALLBACK
                     and self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}")
            if valid:
                self.server.received = url.query
            message = (b"Return to PaperBridge-Lite to check the sign-in result."
                       if valid else b"Not found.")
            self.send_response(200 if valid else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)

    class CallbackServer(HTTPServer):
        def handle_error(self, request, address):
            pass  # Never expose callback URLs or browser details.

    with CallbackServer(("127.0.0.1", 0), Handler) as server:
        server.received = None
        address = f"http://127.0.0.1:{server.server_port}{CALLBACK}"
        if not webbrowser.open(callback(address)):
            raise SIWCError("browser_unavailable")
        deadline = time.monotonic() + timeout
        while server.received is None and time.monotonic() < deadline:
            server.timeout = min(1, max(0, deadline - time.monotonic()))
            server.handle_request()
        if server.received is None:
            raise SIWCError("authorization_timed_out")
        return server.received, address


def callback_code(query, state, saved_client):
    try:
        values = parse_qs(query, strict_parsing=True, max_num_fields=20)
        if any(len(value) != 1 for value in values.values()):
            raise ValueError
        fields = {key: value[0] for key, value in values.items()}
        if not secrets.compare_digest(fields["state"].encode(), state.encode()):
            raise ValueError
    except (KeyError, ValueError):
        raise SIWCError("invalid_callback_state") from None
    if "error" in fields:
        code = {"access_denied":"authorization_denied", "unknown_registration":"unknown_registration",
                "invalid_client":"invalid_client"}.get(fields["error"],"siwc_preview_unavailable")
        raise SIWCError(code)
    client = fields.get("client_id", saved_client)
    if (not client or not re.fullmatch(r"[A-Za-z0-9_.-]{1,250}", client)
            or client == DYNAMIC or (saved_client and client != saved_client) or not fields.get("code")):
        raise SIWCError("invalid_callback_client")
    return fields["code"], client


def grant(reply, now, previous=None):
    previous = previous or {}
    scopes = reply.get("scope", " ".join(previous.get("scopes", ())))
    expires = reply.get("expires_in")
    access = reply.get("access_token")
    refresh = reply.get("refresh_token")
    if (not isinstance(scopes, str) or type(expires) is not int or expires <= 0
            or not isinstance(access, str) or not re.fullmatch(r"[\x21-\x7e]+", access)
            or not isinstance(refresh, str) or not refresh
            or str(reply.get("token_type", "")).casefold() != "bearer"):
        raise SIWCError("invalid_token_response")
    return {"access": access, "refresh": refresh, "expires": now + expires, "scopes": scopes.split()}


def registration_label(client, subject):
    # The issuer is pinned to AUTH; retain the established labels for existing vaults.
    return hashlib.sha256(json.dumps([client,subject]).encode()).hexdigest()[:24]


def registration(data, selected):
    profile = data["profiles"].get(selected)
    if profile is None:
        raise SIWCError("unknown_registration" if selected else "sign_in_required")
    if not isinstance(profile,dict):
        raise SIWCError("registration_identity_mismatch")
    client, subject = profile.get("client"),profile.get("subject")
    if (profile.get("issuer",AUTH)!=AUTH or not isinstance(client,str) or client==DYNAMIC
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,250}",client)
            or not isinstance(subject,str) or not subject or registration_label(client,subject)!=selected):
        raise SIWCError("registration_identity_mismatch")
    return profile


def profile_binding(profile):
    fields = [profile.get(key) for key in ("client","subject","id")]
    if not profile.get("refresh") or not all(isinstance(item,str) and item for item in fields):
        raise SIWCError("sign_in_required")
    return hashlib.sha256(json.dumps(fields,separators=(",",":")).encode()).hexdigest()


class Sessions:
    def __init__(self, vault=None, http=None, browser=loopback, clock=time.time):
        self.vault = vault or Vault()
        self.http = http or OfficialHTTP()
        self.browser, self.clock = browser, clock

    def login(self, selected=None, *, enable_plan=False):
        if enable_plan and not selected:
            raise SIWCError("unknown_registration")
        with self.vault.locked() as data:
            old = registration(data,selected) if selected else None
            previous_active = data["active"]
            host = data["host"]
            self.vault.save(data)  # Persist the host ID before its first registration.
        state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))

        def authorize(redirect):
            params = {"client_id": old["client"] if old else DYNAMIC, "ext_agent_host_id": host,
                      "response_type": "code", "redirect_uri": redirect, "scope": SCOPES,
                      "resource": RESOURCE, "state": state, "nonce": nonce,
                      "code_challenge_method": "S256",
                      "code_challenge": b64(hashlib.sha256(verifier.encode()).digest())}
            if not old:
                params["agent_name_hint"] = "PaperBridge-Lite"
            elif old.get("id"):
                params["id_token_hint"] = old["id"]
            elif old.get("email"):
                params["login_hint"] = old["email"]
            if enable_plan:
                params["prompt"] = "consent"
            return AUTH + "/api/accounts/authorize?" + urlencode(params)

        query, redirect = self.browser(authorize)
        code, client = callback_code(query, state, old["client"] if old else None)
        reply = self.http.json(TOKEN, form={"grant_type": "authorization_code", "code": code,
                               "client_id": client, "code_verifier": verifier,
                               "redirect_uri": redirect, "resource": RESOURCE})
        now = self.clock()
        id_token = reply.get("id_token")
        if not isinstance(id_token, str):
            raise SIWCError("invalid_id_token")
        info = verify_id_token(self.http, id_token, client, nonce, now)
        if old and old["subject"] != info["sub"]:
            raise SIWCError("wrong_chatgpt_account")
        scopes = reply.get("scope","")
        if not isinstance(scopes,str):
            raise SIWCError("invalid_token_response")
        enabled = PLAN_SCOPES <= set(scopes.split())
        credentials = grant(reply,now) if enabled else {"scopes":scopes.split(),"plan_disabled":True}
        label = registration_label(client,info["sub"])
        with self.vault.locked() as data:
            prior = data["profiles"].get(label)
            if prior != old or data["host"] != host or data["active"] != previous_active:
                raise SIWCError("registration_changed_during_login")
            email = info.get("email", "")
            email = email if isinstance(email, str) and re.fullmatch(r"[\x21-\x7e]{1,254}", email) else ""
            data["profiles"][label] = {"client": client, "subject": info["sub"], "issuer":info["iss"],
                                       "email": email, "id": id_token, **credentials}
            if old and old.get("preferred_model"):
                data["profiles"][label]["preferred_model"] = old["preferred_model"]
            data["active"] = label
            self.vault.save(data)
        if not enabled:
            raise SIWCError("plan_permission_required")
        return label

    def accounts(self):
        with self.vault.locked() as data:
            accounts = []
            for key,value in data["profiles"].items():
                try:
                    registration(data,key)
                    if value.get("plan_disabled"):
                        state = "plan_permission_required"
                    elif not value.get("refresh") or not value.get("id"):
                        state = ("revoked_or_invalid" if value.get("session_end")=="revoked_or_invalid"
                                 else "reauthorization_required")
                    elif not PLAN_SCOPES <= set(value.get("scopes",())):
                        state = "plan_permission_required"
                    elif not isinstance(value.get("expires"),(float,int)):
                        state = "reauthorization_required"
                    elif value["expires"] <= self.clock()+90:
                        state = "refresh_due"
                    else:
                        state = "local_session_available"
                except SIWCError:
                    state = "registration_identity_mismatch"
                value = value if isinstance(value,dict) else {}
                accounts.append({"profile":key,"email":value.get("email",""),"active":data["active"]==key,
                                 "locally_signed_in":bool(value.get("refresh")),"session_status":state})
            return accounts

    def select(self, selected):
        with self.vault.locked() as data:
            profile = registration(data,selected)
            if not PLAN_SCOPES <= set(profile.get("scopes",())):
                if not profile.get("plan_disabled") and not profile.get("refresh"):
                    raise SIWCError("sign_in_required")
                raise SIWCError("plan_permission_required")
            profile_binding(profile)
            data["active"] = selected
            self.vault.save(data)

    def selected(self):
        with self.vault.locked() as data:
            selected = data["active"]
            profile = registration(data,selected)
            if profile.get("plan_disabled"):
                raise SIWCError("plan_permission_required")
            if not profile.get("refresh"):
                raise SIWCError("sign_in_required")
            return selected, profile["email"]

    def binding(self, selected):
        """Fingerprint the pinned grant without exposing its signed ID hint."""
        with self.vault.locked() as data:
            if data["active"]!=selected:
                raise SIWCError("sign_in_required")
            return profile_binding(registration(data,selected))

    def model_preference(self, selected, binding, model=None):
        with self.vault.locked() as data:
            if data["active"]!=selected or profile_binding(registration(data,selected))!=binding:
                raise SIWCError("approval_does_not_match_request")
            profile = data["profiles"][selected]
            if model is not None and model!=profile.get("preferred_model"):
                profile["preferred_model"] = model
                self.vault.save(data)
            return profile.get("preferred_model")

    def clear(self, data, selected, *, reason="signed_out"):
        profile = data["profiles"][selected]
        for name in ("access", "refresh", "id", "expires", "scopes", "plan_disabled"):
            profile.pop(name, None)
        profile["session_end"] = reason
        if data["active"] == selected:
            data["active"] = None
        self.vault.save(data)

    def refresh(self, profile):
        reply = self.http.json(TOKEN, form={"grant_type": "refresh_token", "client_id": profile["client"],
                               "refresh_token": profile["refresh"], "resource": RESOURCE})
        # Refresh may issue new opaque access/refresh credentials. Keep the
        # retained, previously validated ID hint from the interactive login.
        profile.update(grant(reply, self.clock(), profile))

    @contextmanager
    def bearer(self, selected, *, redactions=None, binding=None):
        with self.vault.locked() as data:
            if data["active"] != selected:
                if binding is not None:
                    raise SIWCError("approval_does_not_match_request")
                raise SIWCError("sign_in_required")
            profile = registration(data,selected)
            if profile.get("plan_disabled"):
                raise SIWCError("plan_permission_required")
            if binding is not None and profile_binding(profile)!=binding:
                raise SIWCError("approval_does_not_match_request")
            if not profile.get("refresh"):
                raise SIWCError("sign_in_required")
            if profile["expires"] <= self.clock() + 90:
                try:
                    self.refresh(profile)
                except SIWCError as error:
                    if error.code in TERMINAL_REFRESH:
                        self.clear(data, selected, reason="revoked_or_invalid")
                    raise
                self.vault.save(data)
            if not PLAN_SCOPES <= set(profile["scopes"]):
                raise SIWCError("plan_permission_required")
            if redactions is not None:
                redactions.extend(profile.get(key) for key in ("access","refresh","id","client","subject"))
            try:
                yield profile["access"]
            except SIWCError as error:
                if error.code in {"subscription_sharing_invalid_user", "invalid_token"}:
                    self.clear(data, selected, reason="revoked_or_invalid")
                raise

    def models(self, selected, *, binding=None):
        with self.bearer(selected,binding=binding) as access:
            models = self.http.json(RESOURCE + "/models", token=access).get("models")
        if not isinstance(models, list):
            raise SIWCError("invalid_model_catalog")
        return {item["slug"]: item["display_name"] for item in models if isinstance(item, dict)
                and item.get("visibility") == "list" and isinstance(item.get("slug"), str)
                and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}",item["slug"])
                and isinstance(item.get("display_name"), str) and len(item["display_name"])<=150
                and item["display_name"].isprintable()}

    def logout(self, selected=None):
        with self.vault.locked() as data:
            selected = selected or data["active"]
            profile = registration(data,selected)
            if profile.get("plan_disabled"):
                self.clear(data,selected)
                return None  # An identity-only registration has no renewable session to revoke.
            if not profile.get("refresh"):
                raise SIWCError("sign_in_required")
            revoked = False
            for delay in (0, 1, 2):
                time.sleep(delay)
                try:
                    address = auth_metadata(self.http, "revocation_endpoint")
                    form = {"token": profile["refresh"], "token_type_hint": "refresh_token",
                            "client_id": profile["client"]}
                    with self.http.open(address, form=form, timeout=8):
                        revoked = True
                    break
                except SIWCError as error:
                    if error.code != "network_or_protocol_error" and (error.status or 0) < 500:
                        break
            self.clear(data, selected)
            return revoked
