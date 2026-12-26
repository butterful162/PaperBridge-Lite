"""Windows Job Object lifecycle used by the Lite supervisor."""
import ctypes
import sys
import time


class OwnedJob:
    """A suspended owned Windows process enters a kill-on-close Job before running."""
    def __init__(self):
        from ctypes import wintypes as w
        self.k=ctypes.WinDLL('kernel32',use_last_error=True);self.h=None;self.assigned=False;self.first_query=None;self.query_site='external'
        U=ctypes.c_size_t;Q=ctypes.c_longlong
        class Basic(ctypes.Structure):_fields_=[('ProcessTime',Q),('JobTime',Q),('Flags',w.DWORD),('Min',U),('Max',U),('Processes',w.DWORD),('Affinity',U),('Priority',w.DWORD),('Scheduling',w.DWORD)]
        class IO(ctypes.Structure):_fields_=[(n,ctypes.c_ulonglong) for n in ('ReadOps','WriteOps','OtherOps','ReadBytes','WriteBytes','OtherBytes')]
        class Limits(ctypes.Structure):_fields_=[('Basic',Basic),('IO',IO),('ProcessMemory',U),('JobMemory',U),('PeakProcess',U),('PeakJob',U)]
        class Thread(ctypes.Structure):_fields_=[('size',w.DWORD),('usage',w.DWORD),('tid',w.DWORD),('pid',w.DWORD),('priority',w.LONG),('delta',w.LONG),('flags',w.DWORD)]
        self.Thread=Thread
        for name,args,ret in [('CreateJobObjectW',[w.LPVOID,w.LPCWSTR],w.HANDLE),('SetInformationJobObject',[w.HANDLE,ctypes.c_int,w.LPVOID,w.DWORD],w.BOOL),('AssignProcessToJobObject',[w.HANDLE,w.HANDLE],w.BOOL),('TerminateJobObject',[w.HANDLE,w.UINT],w.BOOL),('QueryInformationJobObject',[w.HANDLE,ctypes.c_int,w.LPVOID,w.DWORD,w.LPVOID],w.BOOL),('CloseHandle',[w.HANDLE],w.BOOL),('CreateToolhelp32Snapshot',[w.DWORD,w.DWORD],w.HANDLE),('Thread32First',[w.HANDLE,ctypes.POINTER(Thread)],w.BOOL),('Thread32Next',[w.HANDLE,ctypes.POINTER(Thread)],w.BOOL),('OpenThread',[w.DWORD,w.BOOL,w.DWORD],w.HANDLE),('GetProcessIdOfThread',[w.HANDLE],w.DWORD),('ResumeThread',[w.HANDLE],w.DWORD)]:
            f=getattr(self.k,name);f.argtypes=args;f.restype=ret
        self.h=self.k.CreateJobObjectW(None,None)
        if not self.h:raise ctypes.WinError(ctypes.get_last_error())
        limits=Limits();limits.Basic.Flags=0x2000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.k.SetInformationJobObject(self.h,9,ctypes.byref(limits),ctypes.sizeof(limits)):
            error=ctypes.WinError(ctypes.get_last_error());self.close();raise error
    def assign_and_resume(self,proc):
        if not self.k.AssignProcessToJobObject(self.h,int(proc._handle)):raise ctypes.WinError(ctypes.get_last_error())
        self.assigned=True
        snapshot=self.k.CreateToolhelp32Snapshot(4,0);entry=self.Thread();entry.size=ctypes.sizeof(entry);found=[]
        if snapshot==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
        try:
            ok=self.k.Thread32First(snapshot,ctypes.byref(entry))
            while ok:
                if entry.pid==proc.pid:found.append(entry.tid)
                ok=self.k.Thread32Next(snapshot,ctypes.byref(entry))
            if len(found)!=1:raise RuntimeError('Suspended worker has no unique initial thread')
            h=self.k.OpenThread(0x0002|0x0800,False,found[0]) # resume + query-limited
            if not h:raise ctypes.WinError(ctypes.get_last_error())
            try:
                if self.k.GetProcessIdOfThread(h)!=proc.pid:raise RuntimeError('Initial thread owner changed')
                if self.k.ResumeThread(h)==0xFFFFFFFF:raise ctypes.WinError(ctypes.get_last_error())
            finally:self.k.CloseHandle(h)
        finally:self.k.CloseHandle(snapshot)
    def ids(self):
        buf=ctypes.create_string_buffer(8+ctypes.sizeof(ctypes.c_size_t)*256)
        started=time.time_ns();tick=time.perf_counter_ns()
        ok=self.k.QueryInformationJobObject(self.h,3,buf,len(buf),None);error=0 if ok else ctypes.get_last_error()
        ended=time.time_ns();elapsed=time.perf_counter_ns()-tick
        # Keep the authoritative value in memory; no second query or I/O here.
        if self.first_query is None:
            frame=sys._getframe(1)
            self.first_query={'site':self.query_site,'call':{'file':frame.f_code.co_filename,'function':frame.f_code.co_name,'line':frame.f_lineno},
                'query_ok':bool(ok),'winerror':error,'started_utc_ns':started,'returned_utc_ns':ended,'api_elapsed_ns':elapsed,
                'assigned_count':ctypes.c_uint32.from_buffer(buf,0).value,'returned_count':ctypes.c_uint32.from_buffer(buf,4).value,'pids':None}
        if not ok:raise ctypes.WinError(error)
        n=ctypes.c_uint32.from_buffer(buf,4).value
        values=list((ctypes.c_size_t*n).from_buffer(buf,8))
        if self.first_query['pids'] is None and self.first_query['query_ok']:self.first_query['pids']=list(values)
        return values
    def observe_first(self,proc):
        """Post-decision diagnostics only. Never consulted to authorize success.

        Full first-query PID list is kept. At most eight non-root handles, zero
        timeout waits, and a 10ms best-effort work budget; no job requery/sleep.
        This is a later observation, not an atomic snapshot with the Job query.
        """
        value={'schema':'paperbridge.first-job-membership/1','first_query':self.first_query,'observed_utc_ns':time.time_ns(),
               'root_pid':proc.pid,'Popen_returncode':proc.returncode,'members':[],'observation_phase':'after_decision_before_cleanup_termination'}
        start=time.perf_counter_ns()
        try:
            from ctypes import wintypes as w
            for name,args,ret in [('WaitForSingleObject',[w.HANDLE,w.DWORD],w.DWORD),('GetExitCodeProcess',[w.HANDLE,ctypes.POINTER(w.DWORD)],w.BOOL),('OpenProcess',[w.DWORD,w.BOOL,w.DWORD],w.HANDLE),('IsProcessInJob',[w.HANDLE,w.HANDLE,ctypes.POINTER(w.BOOL)],w.BOOL),('GetProcessTimes',[w.HANDLE,*([ctypes.POINTER(w.FILETIME)]*4)],w.BOOL)]:
                f=getattr(self.k,name);f.argtypes=args;f.restype=ret
            def state(handle):
                wait=self.k.WaitForSingleObject(handle,0);error=ctypes.get_last_error() if wait==0xFFFFFFFF else 0;code=w.DWORD()
                ok=self.k.GetExitCodeProcess(handle,ctypes.byref(code));code_error=0 if ok else ctypes.get_last_error()
                return {'wait_zero':wait,'wait_winerror':error,'exit_code':code.value if ok else None,'exit_code_winerror':code_error,
                        'state':'EXITED' if wait==0 else 'RUNNING' if wait==258 else 'UNKNOWN','observed_utc_ns':time.time_ns()}
            value['root']={'role':'ROOT_HELD_HANDLE','assigned_to_Job':self.assigned,**state(int(proc._handle))}
            pids=(self.first_query or {}).get('pids') or []
            for i,pid in enumerate(pids):
                item={'pid':pid,'role':'ROOT' if pid==proc.pid else 'OTHER','state':'UNKNOWN'};value['members'].append(item)
                if pid==proc.pid:item.update(value['root']);continue
                if i>=8 or time.perf_counter_ns()-start>10_000_000:item['reason']='OBSERVATION_BUDGET';continue
                handle=self.k.OpenProcess(0x100000|0x1000,False,pid) # SYNCHRONIZE | QUERY_LIMITED_INFORMATION, never terminate.
                if not handle:item.update(reason='OPEN_UNAVAILABLE',winerror=ctypes.get_last_error());continue
                try:
                    member=w.BOOL()
                    if not self.k.IsProcessInJob(handle,self.h,ctypes.byref(member)) or not member.value:
                        item['reason']='CURRENT_JOB_MEMBERSHIP_UNCONFIRMED';continue
                    times=[w.FILETIME() for _ in range(4)]
                    if not self.k.GetProcessTimes(handle,*[ctypes.byref(t) for t in times]):item['reason']='CREATION_TIME_UNAVAILABLE';continue
                    created=((times[0].dwHighDateTime<<32)|times[0].dwLowDateTime)-116444736000000000;item['created_utc_ns']=created*100
                    if item['created_utc_ns']>self.first_query['returned_utc_ns']:item['reason']='PID_CREATED_AFTER_QUERY';continue
                    item.update(state(handle))
                finally:self.k.CloseHandle(handle)
            value['status']='OBSERVED' if self.first_query and self.first_query['query_ok'] and value['root']['state']!='UNKNOWN' and value['root']['exit_code'] is not None and all(m['state']!='UNKNOWN' and m.get('exit_code') is not None for m in value['members']) else 'PARTIAL_UNKNOWN'
        except Exception as exc:value.update(status='UNKNOWN',exception_type=type(exc).__name__)
        value['observation_elapsed_ns']=time.perf_counter_ns()-start
        return value
    def terminate(self,code):
        if not self.k.TerminateJobObject(self.h,code):raise ctypes.WinError(ctypes.get_last_error())
    def close(self):
        if self.h:self.k.CloseHandle(self.h);self.h=None


