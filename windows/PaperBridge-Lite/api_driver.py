"""Single-use Windows transport for the isolated child. No ambient proxy or CA policy."""
from hashlib import sha256
from ipaddress import ip_address
from queue import Empty, Queue
import re
import product_paths as _pb
import socket
import ssl
from threading import Thread
import time
from urllib.parse import urlsplit

from api_plan import ENDPOINTS
from api_transport import MAX_BODY, MAX_REQUEST, Peer, Route, check_deadline, exchange, public_address

HEADER_LIMIT = 32768
CHUNK_LIMIT = 16384
# Populated only in the staged payload by packaging/build.py.
PROFILE_SHA256 = "0000000000000000000000000000000000000000000000000000000000000000"


def require_standard_transport():
    """Only the reviewed checkout, interpreter and isolated entry points."""
    import api_trial as trial
    import sys
    from pathlib import Path
    app = trial.APP
    scripts = {
        app/"api_worker.py": "88ff5bf82e53a464568796c478e3cb9067d7823a42ee747217b64e58897c5704",
        app/"api_workflow.py": "f7c38213b8ee7ced83228ed5d9667e2db6efb9e953e4c7437d555bab3d3dbb66",
    }
    script = Path(sys.argv[0]).resolve()
    main = getattr(sys.modules["__main__"],"__file__",None)
    from api_release import verify
    verify(app,PROFILE_SHA256)
    if (Path(__file__).resolve()!=app/"api_driver.py" or trial.WORK!=_pb.WORK
            or not sys.flags.isolated or not sys.dont_write_bytecode
            or not main or Path(main).absolute()!=script or Path(sys.argv[0]).absolute()!=script or script not in scripts
            or sys.flags.no_site!=(script==app/"api_worker.py")
            or Path(sys.executable).resolve()!=Path(sys._base_executable).resolve()
            or trial.hash_file(app/"local-runtime.json")!="a715ca8d858e6d3ac3f342178904d5596d350b442e354babd3941990f44c02c3"
            or trial.hash_file(trial.python())!="0b471133e110cfb53a061cad528ce8e517d7b9ac41a0a396c39ad795a487fc14"
            or trial.hash_file(sys._base_executable)!="4d6f5f81a4bca11191c4c7c6b43632694d0a4ce74e068619d8fdc161d469859a"
            or trial.hash_file(script)!=scripts[script]):
        raise PermissionError("Unapproved API release")
    return "deepseek-windows-tls-v1"


def require_isolation(permit=None):
    if permit is not None:
        from api_trial import Permit
        from api_authorization import StandardPermit
        if type(permit) is StandardPermit:
            require_standard_transport()
            permit.recheck()
            return
        if (type(permit) is Permit and permit.used and not permit.closed and time.time()<permit.ticket["expires"]
                and time.monotonic_ns()<permit.ticket["end_ns"]):
            return
    # The layout worker and its descendants cannot yet be confined by Windows.
    # No runtime override, including environment or task options.
    raise PermissionError("API networking is not qualified")


def ensure(value):
    if not value:
        raise ValueError("Invalid API transport")


def remaining(end):
    check_deadline(time.monotonic,end)
    seconds = end-time.monotonic()
    if seconds<=0:
        raise TimeoutError
    return seconds


def system_context():
    # load_default_certs also consults environment-dependent OpenSSL paths.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.hostname_checks_common_name = False
    context.set_alpn_protocols(["http/1.1"])
    ensure(ssl.HAS_SNI)
    for cert,encoding,trust in ssl.enum_certificates("ROOT"):
        if encoding=="x509_asn" and (trust is True or ssl.Purpose.SERVER_AUTH.oid in trust):
            context.load_verify_locations(cadata=cert)
    ensure(context.cert_store_stats()["x509_ca"]>0)
    return context


def resolve_all(host,end,permit=None):
    # getaddrinfo is synchronous on Windows. Bound our wait, and leave the
    # isolated one-shot process to the independent parent watchdog on a stall.
    require_isolation(permit)
    if permit is not None:
        ensure(host=="api.deepseek.com" and end==permit.ticket["end_ns"]/1e9)
    ensure(host in {urlsplit(value).hostname for value in ENDPOINTS.values()})
    result = Queue(maxsize=1)
    def lookup():
        try:
            answers = socket.getaddrinfo(host,443,socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP)
        except OSError:
            answers = []
        result.put(answers)
    remaining(end)
    Thread(target=lookup,daemon=True).start()
    try:
        answers = result.get(timeout=remaining(end))
    except Empty:
        raise TimeoutError from None
    remaining(end)
    if not answers:
        raise ConnectionError
    addresses = []
    for family,_,_,_,address in answers:
        ensure(family == socket.AF_INET and len(address)==2 and address[1]==443)
        addresses.append(public_address(address[0]))
    return addresses


class Reader:
    """Bounded HTTP/1.1 framing. Every socket read resets to the remaining absolute time."""
    def __init__(self, sock, end):
        self.sock, self.end, self.buffer = sock,end,bytearray()

    def more(self):
        self.sock.settimeout(remaining(self.end))
        data = self.sock.recv(16384)
        remaining(self.end)
        if not data:
            raise ConnectionError
        self.buffer.extend(data)

    def take(self, length):
        while len(self.buffer)<length:
            self.more()
        result = bytes(self.buffer[:length])
        del self.buffer[:length]
        return result

    def until(self, delimiter, limit):
        while (index:=self.buffer.find(delimiter))<0:
            ensure(len(self.buffer)<limit)
            self.more()
        ensure(index+len(delimiter)<=limit)
        return self.take(index+len(delimiter))[:index]

    def headers(self):
        lines = self.until(b"\r\n\r\n",HEADER_LIMIT).split(b"\r\n")
        match = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [\t\x20-\x7e]*)?",lines[0])
        ensure(match and len(lines)<=128)
        fields = {}
        for line in lines[1:]:
            pair = re.fullmatch(rb"([!#$%&'*+.^_\x60|~A-Za-z0-9-]+):([\t\x20-\x7e\x80-\xff]*)",line)
            ensure(pair)
            name,value = pair[1].lower(),pair[2].strip(b" \t")
            if name in (b"content-length",b"transfer-encoding",b"content-encoding",b"content-type"):
                ensure(name not in fields)
                fields[name] = value
        return int(match[1]),fields

    def chunks(self, length):
        if length is not None:
            while length:
                size = min(length,16384)
                yield self.take(size)
                length -= size
        else:
            total = 0
            for _ in range(CHUNK_LIMIT):
                line = self.until(b"\r\n",32)
                ensure(re.fullmatch(b"[0-9a-fA-F]{1,8}",line))
                size = int(line,16)
                if not size:
                    ensure(self.take(2)==b"\r\n")  # no unsolicited trailers
                    break
                total += size
                ensure(total<=MAX_BODY)
                yield self.take(size)
                ensure(self.take(2)==b"\r\n")
            else:
                raise ValueError("API chunk count exceeded")
        ensure(not self.buffer)


class _Driver:
    def __init__(self, route, key, end, permit=None):
        require_isolation(permit)
        self.permit = permit
        if permit is not None:
            from api_authorization import StandardPermit
            ensure(route.endpoint==permit.config["endpoint"] and end==permit.ticket["end_ns"]/1e9)
            if type(permit) is StandardPermit:
                with permit.lock:
                    ensure(permit.driver is None and (list(route.proxy) if route.proxy else None)==permit.ticket["proxy"])
                    permit.driver = self
            else:
                ensure(route.proxy is None)
        ensure(type(route) is Route and route.endpoint in ENDPOINTS.values())
        from api_vault import valid
        valid(key)
        self.route, self.key, self.end = route,key,end
        self.target = urlsplit(route.endpoint)
        self.sock = self.address = None
        self.ready = self.used = False
        self.status = None

    def check(self, host, end):
        ensure(host==self.target.hostname and end==self.end and not self.used)
        remaining(end)

    def resolve(self,host,end):
        self.check(host,end)
        ensure(not self.route.proxy and self.address is None)
        answers = resolve_all(host,end,self.permit)
        self.address = answers[0]
        return answers

    def connect(self,address,port):
        ensure(self.sock is None)
        ip = ip_address(address)
        ensure(ip.version==4)
        if self.route.proxy:
            ensure((address,port)==self.route.proxy and address=="127.0.0.1")
        else:
            ensure(address==public_address(address) and port==443)
        require_isolation(self.permit)
        self.sock = socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        self.sock.settimeout(remaining(self.end))
        self.sock.connect((str(ip),port))
        peer = self.sock.getpeername()
        ensure(ip_address(peer[0])==ip and peer[1]==port)
        remaining(self.end)

    def tunnel(self,address,port,host,destination,end):
        self.check(host,end)
        ensure((address,port)==self.route.proxy and destination==443)
        self.connect(address,port)
        self.sock.settimeout(remaining(end))
        require_isolation(self.permit)
        self.sock.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii"))
        reader = Reader(self.sock,end)
        code,fields = reader.headers()
        if code != 200:
            return code  # Never treat a proxy error body as tunnel traffic.
        ensure(not reader.buffer and b"transfer-encoding" not in fields and fields.get(b"content-length",b"0")==b"0")
        self.address = address
        return code

    def tls(self,address,port,host,end):
        self.check(host,end)
        ensure(address==self.address and not self.ready)
        if self.route.proxy:
            ensure(self.route.proxy==(address,port) and self.sock is not None)
        else:
            ensure(port==443 and address==public_address(address))
            self.connect(address,port)
        context = system_context()
        require_isolation(self.permit)
        self.sock.settimeout(remaining(end))
        self.sock = context.wrap_socket(self.sock,server_hostname=host,do_handshake_on_connect=False,
                                        suppress_ragged_eofs=False)
        self.sock.settimeout(remaining(end))
        self.sock.do_handshake()
        remaining(end)
        version = {"TLSv1.2":ssl.TLSVersion.TLSv1_2,"TLSv1.3":ssl.TLSVersion.TLSv1_3}[self.sock.version()]
        ensure(self.sock.server_hostname==host and self.sock.getpeercert()
               and self.sock.selected_alpn_protocol() in (None,"http/1.1")
               and context.verify_mode==ssl.CERT_REQUIRED and context.check_hostname)
        if self.permit is not None:
            from api_authorization import StandardPermit
            if type(self.permit) is StandardPermit:
                self.permit.peer = sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        self.ready = True
        return Peer(self.sock.getpeername()[0],host,version,True,True,True)

    def post(self,host,path,body,end):
        self.check(host,end)
        ensure(self.ready and path==self.target.path and type(body) is bytes and 0<len(body)<=MAX_REQUEST)
        if self.permit is not None:
            from api_trial import Permit, verify
            require_isolation(self.permit)
            ensure(sha256(body).hexdigest()==self.permit.ticket["request"])
            if type(self.permit) is Permit:
                verify(self.permit.ticket,self.permit.config,released=True)
            else:
                ensure(self.permit.driver is self)
        self.used = True
        header = bytearray(f"POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
                           f"Accept: application/json\r\nAccept-Encoding: identity\r\nConnection: close\r\nContent-Length: {len(body)}\r\n"
                           "Authorization: Bearer ","ascii")
        try:
            header.extend(self.key)
            header.extend(b"\r\n\r\n")
            self.sock.settimeout(remaining(end))
            self.sock.sendall(header)
        finally:
            header[:] = bytes(len(header))
        self.sock.settimeout(remaining(end))
        self.sock.sendall(body)
        reader = Reader(self.sock,end)
        status,fields = reader.headers()
        self.status = status
        size,encoding = fields.get(b"content-length"),fields.get(b"transfer-encoding")
        ensure(fields.get(b"content-encoding",b"identity").lower()==b"identity")
        if size is not None:
            ensure(encoding is None and re.fullmatch(b"[0-9]{1,10}",size) and 0<int(size)<=MAX_BODY)
            size = int(size)
        else:
            ensure(encoding and encoding.lower()==b"chunked")
        return status,fields.get(b"content-type",b"").decode("ascii"),size,reader.chunks(size)


def official(route,wire,key,deadline,detail,*,permit=None):
    if permit is not None:
        from api_trial import Permit
        from api_authorization import StandardPermit
        ensure(type(permit) in (Permit,StandardPermit))
    driver = None
    try:
        if permit is not None:
            permit.take(route,wire,deadline)
        driver = _Driver(route,key,deadline,permit)
        result = exchange(driver,route,wire,time.monotonic,deadline,
                          on_status=lambda code:detail.update(http_status=code))
        if permit is not None and type(permit) is StandardPermit and driver.status==200:
            ensure(driver.used and driver.ready and permit.peer)
            permit.origin = require_standard_transport()
        return result
    finally:
        if permit is not None:
            permit.closed = True
        if driver is not None and driver.status is not None:
            detail["http_status"] = driver.status
        if driver is not None and driver.sock is not None:
            driver.sock.close()
