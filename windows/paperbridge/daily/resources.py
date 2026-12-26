"""Windows job-scoped memory accounting and fail-closed supervision."""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from paperbridge.common import ROOT, save
from paperbridge.mathdev.capture_runtime import OwnedJob

GIB = 1024 ** 3
FLOOR = 2 * GIB
LIMIT = 8 * GIB
INTERVAL = 0.15
MODE_ENV = 'PAPERBRIDGE_SUPERVISED_RESOURCE_MODE'

# First-pass envelopes include the 2 GiB live reserve. The 6.023 GiB
# strict preflight and 3.952/3.057 GiB compact control are partial observations.
# Allow roughly 6.5 GiB for source controls/planning, 5.5 for isolated capture,
# and as much as the full acceptance envelope where no matching task exists.
BUDGETS = {
    'startup': (8.5, 7.5), 'assets': (8.5, 7.5), 'capture': (8.5, 7.5),
    'source_controls': (9, 8), 'planning': (9, 8),
    'codex_translation': (10.5, 10), 'candidate_validation': (9, 8),
    'layout': (10.5, 10), 'premerge_checks': (10.5, 10),
    'zh_export': (10.5, 10), 'bilingual_export': (10.5, 10),
    'zh_font_subset': (10.5, 10), 'bilingual_font_subset': (10.5, 10),
    'zh_final_readback': (10.5, 10), 'bilingual_final_readback': (10.5, 10),
    'publish': (8.5, 7.5), 'actual_file_receipt': (8.5, 7.5),
}


@dataclass(frozen=True)
class ResourceMode:
    name: str
    budgets_gib: dict
    physical_floor: int
    peak_limit: int
    workers: int

    @property
    def floors(self):
        return {'physical': self.physical_floor, 'caller_commit': FLOOR, 'system_commit': FLOOR}

    def evidence(self):
        return {
            'resource_mode': self.name,
            'stage_budgets_gib': {
                phase: {'system_commit': commit, 'caller_commit': commit, 'physical': physical}
                for phase, (commit, physical) in self.budgets_gib.items()
            },
            'runtime_floor_bytes': self.floors,
            'tree_limits_bytes': dict.fromkeys(('PrivateUsage', 'WorkingSet'), self.peak_limit),
            'startup_disk_bytes': dict.fromkeys(('task_disk', 'output_disk'), 8 * GIB),
            'pool_max_workers': self.workers,
        }


DEFAULT = ResourceMode('default', BUDGETS, FLOOR, LIMIT, 2)
LOW_MEMORY = ResourceMode('low-memory', {
    'startup': (4, 3),
    'model_load': (3.75, 2.75),
    'planning': (2.75, 1.75),
    'codex_translation': (2.5, 1.5),
    'layout_precheck': (3, 2),
    'layout': (3, 2),
    'actual_file_receipt': (3, 2),
}, GIB, 3 * GIB, 1)

# Keep the serial execution policy independent of the GUI tree budget.
TREE_ENV = 'PAPERBRIDGE_GUI_TREE_MIB'
TREE_MIB = (3072, 6144, 8192)


def gui_resource(mib):
    if type(mib) is not int or mib not in TREE_MIB:
        raise ValueError("Invalid GUI memory mode")
    return replace(LOW_MEMORY, peak_limit=mib * 1024**2)


# A standalone --low-memory invocation retains its original 3 GiB limit.
if os.environ.get(MODE_ENV) == LOW_MEMORY.name and TREE_ENV in os.environ:
    LOW_MEMORY = gui_resource(int(os.environ[TREE_ENV]))


RESOURCE_MODES = {mode.name: mode for mode in (DEFAULT, LOW_MEMORY)}


class Memory(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in
        ('total_phys', 'avail_phys', 'total_page', 'avail_page', 'total_virtual', 'avail_virtual', 'avail_extended')]


class Performance(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD)] + [(name, ctypes.c_size_t) for name in (
        'CommitTotal', 'CommitLimit', 'CommitPeak', 'PhysicalTotal', 'PhysicalAvailable',
        'SystemCache', 'KernelTotal', 'KernelPaged', 'KernelNonpaged', 'PageSize')] + [
        (name, wintypes.DWORD) for name in ('HandleCount', 'ProcessCount', 'ThreadCount')]


class ProcessMemory(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD), ('faults', wintypes.DWORD)] + [(name, ctypes.c_size_t) for name in (
        'peak_ws', 'ws', 'peak_paged', 'paged', 'peak_nonpaged', 'nonpaged',
        'pagefile', 'peak_pagefile', 'private')]


kernel = ctypes.WinDLL('kernel32', use_last_error=True)
psapi = ctypes.WinDLL('psapi', use_last_error=True)
ntdll = ctypes.WinDLL('ntdll', use_last_error=True)
for dll, name, parameters, result in (
    (kernel, 'GlobalMemoryStatusEx', [ctypes.POINTER(Memory)], wintypes.BOOL),
    (kernel, 'GetCurrentProcess', [], wintypes.HANDLE),
    (kernel, 'QueryFullProcessImageNameW',
     [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
    (ntdll, 'NtQueryInformationProcess',
     [wintypes.HANDLE, wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG, wintypes.LPVOID], wintypes.LONG),
    (kernel, 'OpenProcess', [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
    (kernel, 'IsProcessInJob', [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
    (kernel, 'WaitForSingleObject', [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
    (kernel, 'CloseHandle', [wintypes.HANDLE], wintypes.BOOL),
    (psapi, 'GetPerformanceInfo', [ctypes.POINTER(Performance), wintypes.DWORD], wintypes.BOOL),
    (psapi, 'GetProcessMemoryInfo',
     [wintypes.HANDLE, ctypes.POINTER(ProcessMemory), wintypes.DWORD], wintypes.BOOL),
):
    function = getattr(dll, name)
    function.argtypes, function.restype = parameters, result


def available():
    memory, perf = Memory(), Performance()
    memory.length, perf.cb = ctypes.sizeof(memory), ctypes.sizeof(perf)
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(memory)) or not psapi.GetPerformanceInfo(ctypes.byref(perf), perf.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {'physical': memory.avail_phys, 'caller_commit': memory.avail_page,
            'system_commit': (perf.CommitLimit - perf.CommitTotal) * perf.PageSize}


def append(stream, value):
    stream.write(json.dumps(value) + '\n')
    stream.flush()


def budget(folder, phase, *, target=None, resource=DEFAULT, record=True):
    commit, physical = resource.budgets_gib[phase]
    reserve = available()
    required = {'system_commit': int(commit * GIB), 'caller_commit': int(commit * GIB),
                'physical': int(physical * GIB)}
    if phase == 'startup':
        # Compact controls, one public asset set and the actual two formats.
        reserve.update(task_disk=shutil.disk_usage(folder).free, output_disk=shutil.disk_usage(target).free)
        required.update(task_disk=8 * GIB, output_disk=8 * GIB)
    passed = all(reserve[name] >= size for name, size in required.items())
    if record:
        with (folder / 'stages.jsonl').open('a', encoding='utf-8') as stream:
            append(stream, {'stage': phase, 'resource_mode': resource.name,
                            'utc_ns': time.time_ns(), 'available_bytes': reserve,
                            'required_bytes': required, 'passed': passed})
    if not passed:
        hint = 'see stages.jsonl' if record else 'run the local doctor to inspect available resources'
        raise RuntimeError(f'RESOURCE_BLOCKED at {phase}; {hint}')


def process_identity(pid, handle):
    # ProcessBasicInformation ends with UniqueProcessId and InheritedFromUniqueProcessId.
    basic = (ctypes.c_size_t * 6)()
    status = ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic), None)
    path = ctypes.create_unicode_buffer(32768)
    length = wintypes.DWORD(len(path))
    found = kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length))
    return {'pid': pid, 'ppid': basic[5] if status == 0 and basic[4] == pid else None,
            'name': Path(path.value).name if found else None}


def process_memory(handle):
    info = ProcessMemory()
    info.cb = ctypes.sizeof(info)
    if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(info), info.cb):
        return None
    return {'PrivateUsage': info.private, 'WorkingSet': info.ws,
            'OS_PeakWorkingSet': info.peak_ws, 'OS_PeakPagefileUsage': info.peak_pagefile}


def supervise(folder, command, *, target, deadline=7200, start_stage='startup', resource=DEFAULT, worker_env=None):
    """Track the owned root, all Job members and this monitor in each batch."""
    start = time.monotonic()
    job, root = None, None
    handles, peaks = {}, {}
    maximum = {'PrivateUsage': 0, 'WorkingSet': 0}
    minimum = {}
    error, leftover, count, races = None, None, 0, 0

    def measure(key, handle):
        memory = process_memory(handle)
        if memory:
            if key not in peaks:
                peaks[key] = process_identity(int(key.split(':')[1]), handle)
            old = peaks[key]
            old.update({kind: max(old.get(kind, 0), value) for kind, value in memory.items()})
            memory.update({field: old[field] for field in ('pid', 'ppid', 'name')})
        return memory

    try:
        budget(folder, start_stage, target=target, resource=resource)
        temp = folder / 'temp'
        temp.mkdir()
        job = OwnedJob()
        with (folder / 'run.log').open('xb') as log, (folder / 'samples.jsonl').open('x', encoding='utf-8') as samples:
            environment = dict(os.environ if worker_env is None else worker_env, PYTHONIOENCODING='utf-8', TEMP=str(temp), TMP=str(temp))
            environment[MODE_ENV] = resource.name
            if resource.name == LOW_MEMORY.name:
                environment[TREE_ENV] = str(resource.peak_limit // 1024**2)
            else:
                environment.pop(TREE_ENV, None)
            for variable in ('LOKY_MAX_CPU_COUNT', 'RAYON_NUM_THREADS', 'OMP_NUM_THREADS'):
                environment[variable] = str(resource.workers)
            root = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    creationflags=subprocess.DETACHED_PROCESS | 4, env=environment)
            job.assign_and_resume(root)
            while root.poll() is None:
                if time.monotonic() - start >= deadline:
                    raise TimeoutError('Daily execution reached its deadline')
                observed_at = time.time_ns()
                reserve = available()
                own = measure(f'supervisor:{os.getpid()}', kernel.GetCurrentProcess())
                if own is None:
                    raise RuntimeError('Supervisor memory observation unavailable')
                pids = job.ids()
                members, missed = {}, []
                for pid in pids:
                    if pid == root.pid:
                        handle, key = int(root._handle), f'root:{pid}'
                    else:
                        handle, key = handles.get(pid, (None, None))
                        if handle and kernel.WaitForSingleObject(handle, 0) == 0:
                            measure(key, handle)
                            kernel.CloseHandle(handle)
                            del handles[pid]
                            handle = None
                        if not handle:
                            # QUERY_INFORMATION | VM_READ | SYNCHRONIZE.
                            handle = kernel.OpenProcess(0x100410, False, pid)
                            if handle:
                                key = f'child:{pid}:{observed_at}'
                                handles[pid] = handle, key
                    member = wintypes.BOOL()
                    memory = (measure(key, handle) if handle and
                              kernel.IsProcessInJob(handle, job.h, ctypes.byref(member)) and member.value else None)
                    if memory is None:
                        missed.append(pid)
                    else:
                        members[key] = memory
                if missed and set(missed) & set(job.ids()):
                    raise RuntimeError(f'Could not account for active Job members {missed}')
                races += len(missed)
                totals = {kind: own[kind] + sum(values[kind] for values in members.values()) for kind in maximum}
                maximum = {kind: max(maximum[kind], value) for kind, value in totals.items()}
                minimum = {kind: min(minimum.get(kind, value), value) for kind, value in reserve.items()}
                count += 1
                append(samples, {'utc_ns': observed_at, 'sample_end_ns': time.time_ns(), 'available_bytes': reserve,
                                 'tree_bytes': totals, 'supervisor': own, 'processes': members, 'exited_during_sample': missed})
                crossed = [name for name, floor in resource.floors.items() if reserve[name] < floor]
                crossed.extend(name for name, value in totals.items() if value > resource.peak_limit)
                if crossed:
                    raise RuntimeError(f'RESOURCE_BLOCKED during {resource.name} supervision: {", ".join(crossed)}')
                try:
                    root.wait(timeout=INTERVAL)
                except subprocess.TimeoutExpired:
                    pass
            leftover = job.ids()
            if leftover:
                raise RuntimeError(f'Child processes remained after root exit: {leftover}')
    except BaseException as exc:
        error = f'{type(exc).__name__}: {exc}'
        if job is not None and job.assigned:
            job.terminate(125)
        elif root is not None and root.poll() is None:
            root.kill()
        if root is not None:
            root.wait(timeout=10)
    finally:
        try:
            if root is not None:
                measure(f'root:{root.pid}', int(root._handle))
            for handle, key in handles.values():
                measure(key, handle)
                kernel.CloseHandle(handle)
            remaining = job.ids() if job is not None and job.assigned else []
        finally:
            if job is not None:
                job.close()
        receipt = {'seconds': time.monotonic() - start, 'error': error, 'samples': count,
                   'exit_code': root.returncode if root else None, 'sample_target_seconds': INTERVAL,
                   'sampled_tree_peak_bytes': maximum, 'minimum_available_bytes': minimum,
                   'members_after_root_exit': leftover, 'remaining_at_job_close': remaining,
                   'observed_member_exit_races': races, 'observed_process_peaks_bytes': peaks,
                   **resource.evidence()}
        save(folder / 'run-receipt.json', receipt)
    print(f'Run evidence: {folder}', flush=True)
    return error is None and root is not None and root.returncode == 0 and remaining == []
