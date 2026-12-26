"""Shared in-memory and isolated child transport contract. No default driver."""
from dataclasses import dataclass
import ipaddress
import math
import re
import ssl
from urllib.parse import urlsplit

from api_plan import ENDPOINTS, validate_proxy

MAX_BODY = 2 * 1024 * 1024
MAX_REQUEST = 512 * 1024
JSON_TYPE = re.compile(r'[ \t]*application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:"utf-8"|utf-8))?[ \t]*',
                       re.ASCII | re.I)


@dataclass(frozen=True)
class Route:
    endpoint: str
    proxy: tuple[str, int] | None = None

    def __post_init__(self):
        if self.endpoint not in ENDPOINTS.values():
            raise ValueError("Unofficial API endpoint")
        if self.proxy is not None:
            validate_proxy(self.proxy, tuple)

    @property
    def binding(self):
        return "direct" if self.proxy is None else {"connect":list(self.proxy)}


@dataclass(frozen=True)
class Peer:
    address: str
    server_name: str
    version: ssl.TLSVersion
    chain_valid: bool
    hostname_valid: bool
    system_roots: bool


def public_address(address):
    ip = ipaddress.ip_address(address)
    if ip.version != 4:
        raise ValueError("IPv4 required")
    # Also exclude transition mechanisms and protocol assignments whose
    # classification differs between Python maintenance releases.
    denied = ("192.0.0.0/24","192.88.99.0/24","198.18.0.0/15","100.64.0.0/10",
              "64:ff9b::/96","64:ff9b:1::/48","2001::/23","2002::/16","3fff::/20")
    if (any(ip in ipaddress.ip_network(block) for block in denied)
            or not isinstance(address,str) or "%" in address or not ip.is_global or ip.is_multicast
            or ip.is_reserved or ip.is_loopback or ip.is_link_local or ip.is_unspecified):
        raise ValueError("Non-public API address")
    return str(ip)


def check_deadline(clock, deadline):
    now = clock()
    if (any(type(v) not in (int,float) or (type(v) is float and not math.isfinite(v))
            for v in (now,deadline)) or now >= deadline):
        raise TimeoutError


def exchange(driver, route, body, clock, deadline, *, on_status=None):
    """Driver operations must observe the same absolute deadline, including a stalled read.
    No authentication is supplied by the caller. The controlled child owns that boundary.
    """
    if type(route) is not Route or type(body) is not bytes or not 0 < len(body) <= MAX_REQUEST:
        raise ValueError("Invalid request")
    target = urlsplit(route.endpoint)
    host = target.hostname
    check_deadline(clock,deadline)
    if route.proxy:
        address, port = route.proxy
        code = driver.tunnel(address,port,host,443,deadline)
        if type(code) is not int or code != 200:
            raise ConnectionError
    else:
        answers = [public_address(value) for value in driver.resolve(host,deadline)]
        if not answers:
            raise ConnectionError
        address, port = answers[0], 443
    check_deadline(clock,deadline)
    peer = driver.tls(address,port,host,deadline)
    if (type(peer) is not Peer or peer.address != address or peer.server_name != host
            or peer.version not in (ssl.TLSVersion.TLSv1_2,ssl.TLSVersion.TLSv1_3)
            or peer.chain_valid is not True or peer.hostname_valid is not True or peer.system_roots is not True):
        raise ConnectionError
    check_deadline(clock,deadline)
    # Exactly one POST, no redirect, retry or compression negotiation.
    status, mime, length, chunks = driver.post(host,target.path,body,deadline)
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("Invalid HTTP status")
    if on_status is not None:
        on_status(status)
    check_deadline(clock,deadline)
    if (type(mime) is not str or not JSON_TYPE.fullmatch(mime)
            or (length is not None and (type(length) is not int or not 0 < length <= MAX_BODY))):
        raise ValueError("Invalid HTTP envelope")
    data = bytearray()
    for block in chunks:
        check_deadline(clock,deadline)
        if type(block) is not bytes or not block or len(block) > MAX_BODY-len(data):
            raise ValueError("Invalid response block")
        data.extend(block)
    check_deadline(clock,deadline)
    if length is not None and length != len(data):
        raise ValueError("Incomplete HTTP body")
    return status, data.decode("utf-8",errors="strict")
