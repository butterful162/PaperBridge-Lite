"""User-bound API slots. No default directory, discovery, environment key or plaintext getter."""
from contextlib import contextmanager, ExitStack
from base64 import b64encode
import ctypes as c
from ctypes import wintypes as w
import os
import re
from uuid import uuid4

from api_budget import UID, check, read, slot_lock
from api_plan import ENDPOINTS
from diagnostics import atomic_json

K = c.WinDLL("kernel32",use_last_error=True)
A = c.WinDLL("advapi32",use_last_error=True)
P = c.c_void_p
K.LocalFree.argtypes = [P]
K.LocalFree.restype = P
K.CloseHandle.argtypes = [w.HANDLE]
K.GetCurrentProcess.restype = w.HANDLE
A.GetTokenInformation.argtypes = [w.HANDLE,w.DWORD,P,w.DWORD,P]
A.OpenProcessToken.argtypes = [w.HANDLE,w.DWORD,P]
A.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR,w.DWORD,P,P]
A.ConvertSidToStringSidW.argtypes = [P,P]
A.GetFileSecurityW.argtypes = [w.LPCWSTR,w.DWORD,P,w.DWORD,P]
A.GetSecurityDescriptorDacl.argtypes = [P,P,P,P]
A.GetAce.argtypes = [P,w.DWORD,P]
A.EqualSid.argtypes = [P,P]
K.CreateDirectoryW.argtypes = [w.LPCWSTR,P]


def win(ok):
    if not ok:
        raise OSError("API credential protection unavailable")


class Security(c.Structure):
    _fields_ = [("length",w.DWORD),("descriptor",P),("inherit",w.BOOL)]


@contextmanager
def user():
    handle, size = w.HANDLE(),w.DWORD()
    win(A.OpenProcessToken(K.GetCurrentProcess(),8,c.byref(handle)))
    try:
        A.GetTokenInformation(handle,1,None,0,c.byref(size))
        data = c.create_string_buffer(size.value)
        win(A.GetTokenInformation(handle,1,data,len(data),c.byref(size)))
        yield P.from_buffer(data)
    finally:
        K.CloseHandle(handle)


def create_private(path):
    with user() as sid:
        string, sd = w.LPWSTR(),P()
        win(A.ConvertSidToStringSidW(sid,c.byref(string)))
        try:
            sddl = "D:P(A;OICI;FA;;;"+string.value+")"
            win(A.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl,1,c.byref(sd),None))
            attributes = Security(c.sizeof(Security),sd,False)
            win(K.CreateDirectoryW(str(path),c.byref(attributes)))
        finally:
            K.LocalFree(sd)
            K.LocalFree(string)


def verify_acl(path, directory):
    size, acl, ace = w.DWORD(),P(),P()
    A.GetFileSecurityW(str(path),4,None,0,c.byref(size))
    data = c.create_string_buffer(size.value)
    win(A.GetFileSecurityW(str(path),4,data,len(data),c.byref(size)))
    present, default = w.BOOL(),w.BOOL()
    win(A.GetSecurityDescriptorDacl(data,c.byref(present),c.byref(acl),c.byref(default)))
    # Exactly one local-user full-control ACE. For the directory also require
    # SE_DACL_PROTECTED and both inheritance flags on that ACE.
    check(present and acl.value and c.c_ushort.from_address(acl.value+4).value==1)
    win(A.GetAce(acl,0,c.byref(ace)))
    with user() as sid:
        check(c.c_ubyte.from_address(ace.value).value==0
              and w.DWORD.from_address(ace.value+4).value==0x1f01ff
              and A.EqualSid(ace.value+8,sid))
        if directory:
            check(c.c_ushort.from_buffer(data,2).value & 0x1000
                  and c.c_ubyte.from_address(ace.value+1).value==3)


class Blob(c.Structure):
    _fields_ = [("size",w.DWORD),("data",P)]


def _dpapi(data, identity, protect):
    from service import fingerprint
    entropy = bytearray.fromhex(fingerprint(["paperbridge-api-slot-1",identity]))
    def blob(buffer):
        return Blob(len(buffer),c.addressof(c.c_ubyte.from_buffer(buffer)))
    crypt = c.WinDLL("crypt32",use_last_error=True)
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    fn.argtypes = [P,P,P,P,P,w.DWORD,P]
    src, extra, result = blob(data),blob(entropy),Blob()
    # CRYPTPROTECT_UI_FORBIDDEN only, never CRYPTPROTECT_LOCAL_MACHINE.
    win(fn(c.byref(src),None,c.byref(extra),None,None,1,c.byref(result)))
    try:
        check(0 < result.size <= 8192)
        return bytearray((c.c_ubyte*result.size).from_address(result.data))
    finally:
        c.memset(result.data,0,result.size)
        K.LocalFree(result.data)


def valid(key):
    check(type(key) is bytearray and re.fullmatch(rb"[A-Za-z0-9._~+/-]{16,512}={0,2}",key))


def slot_identity(provider, slot, epoch):
    check(provider in ENDPOINTS and UID.fullmatch(slot) and type(epoch) is int and epoch>0)
    return dict(provider=provider,slot=slot,epoch=epoch)


class Vault:
    def __init__(self, work, output):
        from delivery import output_path
        self.work = output_path(work)
        self.folder = self.work/".api-slots"
        self.output = output_path(output)

    @contextmanager
    def _pin(self, *, create=False):
        from delivery import pinned_prefix, output_directory
        with ExitStack() as stack:
            base,tail = pinned_prefix(stack,self.work)
            check(not tail and base==self.work)
            stack.enter_context(output_directory(self.output,[self.work],"api",create=False))
            if create and not os.path.lexists(self.folder):
                create_private(self.folder)
            path,tail = pinned_prefix(stack,self.folder)
            check(not tail and path==self.folder)
            verify_acl(path,True)
            yield path

    def put(self, provider, key, *, slot=None, epoch=None):
        """Provision from a trusted input buffer, or compare-and-rotate. Consume the buffer."""
        try:
            valid(key)
            new = slot is None
            if new:
                check(epoch is None)
                slot = uuid4().hex
            identity = slot_identity(provider,slot,1 if new else epoch+1)
            with self._pin(create=new) as folder:
                domain = self.work/".recovery"
                domain.mkdir(exist_ok=True)
                from delivery import pinned_prefix
                with ExitStack() as held:
                    check(pinned_prefix(held,domain)==(domain,()))
                    held.enter_context(slot_lock(domain,slot))
                    dest = folder/(slot+".dpapi")
                    if new:
                        check(not os.path.lexists(dest))
                    else:
                        self.envelope(provider,slot,epoch)
                    sealed = _dpapi(key,identity,True)
                    atomic_json(dest,dict(identity=identity,blob=b64encode(sealed).decode("ascii")))
                    self.envelope(**identity)
                    return identity
        finally:
            if type(key) is bytearray:
                key[:] = bytes(len(key))

    def _record(self, path):
        from delivery import hold_path
        with hold_path(path):
            check(path.stat().st_nlink==1 and path.stat().st_size<=16384)
            verify_acl(path,False)
            record = read(path)
            identity = record["identity"]
            check(identity==slot_identity(**identity) and path.stem==identity["slot"])
            if "blob" in record:
                check(set(record)=={"identity","blob"} and type(record["blob"]) is str and record["blob"])
            else:
                check(set(record)=={"identity","revoked"} and record["revoked"] is True)
            return record

    def list_slots(self):
        if not os.path.lexists(self.folder):
            return []
        with self._pin() as folder:
            result = []
            for path in sorted(folder.glob("*.dpapi")):
                check(UID.fullmatch(path.stem))
                item = self._record(path)
                result.append(dict(**item["identity"],revoked="revoked" in item))
            return result

    def revoke(self, provider, slot, epoch):
        identity = slot_identity(provider,slot,epoch)
        with self._pin() as folder, ExitStack() as held:
            from delivery import pinned_prefix
            domain = self.work/".recovery"
            check(pinned_prefix(held,domain)==(domain,()))
            held.enter_context(slot_lock(domain,slot))
            self.envelope(**identity)
            dest = folder/(slot+".dpapi")
            atomic_json(dest,dict(identity=identity,revoked=True))
            check(self._record(dest).get("revoked") is True)

    def envelope(self, provider, slot, epoch):
        expected = slot_identity(provider,slot,epoch)
        with self._pin() as folder:
            record = self._record(folder/(slot+".dpapi"))
            check(record["identity"]==expected and "blob" in record)
            return record
