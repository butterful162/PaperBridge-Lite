"""Windows job-scoped memory accounting and fail-closed supervision."""
import ctypes
from ctypes import wintypes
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
for dll, name, parameters, result in (
    (kernel, 'GlobalMemoryStatusEx', [ctypes.POINTER(Memory)], wintypes.BOOL),
    (kernel, 'GetCurrentProcess', [], wintypes.HANDLE),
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


def budget(folder, phase, *, target=None):
    commit, physical = BUDGETS[phase]
    reserve = available()
    required = {'system_commit': int(commit * GIB), 'caller_commit': int(commit * GIB),
                'physical': int(physical * GIB)}
    if phase == 'startup':
        # Compact controls, one public asset set and the actual two formats.
        reserve.update(task_disk=shutil.disk_usage(folder).free, output_disk=shutil.disk_usage(target).free)
        required.update(task_disk=8 * GIB, output_disk=8 * GIB)
    passed = all(reserve[name] >= size for name, size in required.items())
    with (folder / 'stages.jsonl').open('a', encoding='utf-8') as stream:
        append(stream, {'stage': phase, 'utc_ns': time.time_ns(), 'available_bytes': reserve,
                        'required_bytes': required, 'passed': passed})
    if not passed:
        raise RuntimeError(f'RESOURCE_BLOCKED at {phase}; see stages.jsonl')


def process_memory(handle):
    info = ProcessMemory()
    info.cb = ctypes.sizeof(info)
    if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(info), info.cb):
        return None
    return {'PrivateUsage': info.private, 'WorkingSet': info.ws,
            'OS_PeakWorkingSet': info.peak_ws, 'OS_PeakPagefileUsage': info.peak_pagefile}


def supervise(folder, command, *, target, deadline=7200, start_stage='startup'):
    """Track the owned root, all Job members and this monitor in each batch."""
    start = time.monotonic()
    budget(folder, start_stage, target=target)
    temp = folder / 'temp'
    temp.mkdir()
    job, root = OwnedJob(), None
    handles, peaks = {}, {}
    maximum = {'PrivateUsage': 0, 'WorkingSet': 0}
    minimum = {}
    error, leftover, count, races = None, None, 0, 0

    def measure(key, handle):
        memory = process_memory(handle)
        if memory:
            old = peaks.setdefault(key, {})
            old.update({kind: max(old.get(kind, 0), value) for kind, value in memory.items()})
        return memory

    try:
        with (folder / 'run.log').open('xb') as log, (folder / 'samples.jsonl').open('x', encoding='utf-8') as samples:
            environment = dict(os.environ, PYTHONIOENCODING='utf-8', TEMP=str(temp), TMP=str(temp))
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
                if min(reserve.values()) < FLOOR or max(totals.values()) > LIMIT:
                    raise RuntimeError('Daily process tree crossed the 8 GiB limit or the system crossed the 2 GiB reserve')
                try:
                    root.wait(timeout=INTERVAL)
                except subprocess.TimeoutExpired:
                    pass
            leftover = job.ids()
            if leftover:
                raise RuntimeError(f'Child processes remained after root exit: {leftover}')
    except BaseException as exc:
        error = f'{type(exc).__name__}: {exc}'
        if job.assigned:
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
            remaining = job.ids() if job.assigned else []
        finally:
            job.close()
        receipt = {'seconds': time.monotonic() - start, 'error': error, 'samples': count,
                   'exit_code': root.returncode if root else None, 'sample_target_seconds': INTERVAL,
                   'sampled_tree_peak_bytes': maximum, 'minimum_available_bytes': minimum,
                   'members_after_root_exit': leftover, 'remaining_at_job_close': remaining,
                   'observed_member_exit_races': races, 'observed_process_peaks_bytes': peaks}
        save(folder / 'run-receipt.json', receipt)
    print(f'Run evidence: {folder}', flush=True)
    return error is None and root.returncode == 0 and remaining == []
