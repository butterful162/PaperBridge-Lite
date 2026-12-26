"""Read the preference once, before starting the supervised WPF session."""
import ctypes
import json
from paperbridge.daily.resources import GIB, TREE_MIB, Memory, available, kernel


def recommend(total, physical, commit):
    # Leave the existing physical and commit floors available even at the cap.
    return 6144 if total >= 12*GIB and physical >= 7*GIB and commit >= 8*GIB else 3072


def preference(path, suggested):
    try:
        with path.open("x", encoding="ascii") as stream:
            json.dump(suggested, stream)
        return suggested, "first"
    except FileExistsError:
        try:
            value = json.loads(path.read_bytes())
            if type(value) is int and value in TREE_MIB:
                return value, "saved"
        except (OSError, ValueError):
            pass
        return 3072, "invalid"


def startup(path):
    memory = Memory()
    memory.length = ctypes.sizeof(memory)
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise ctypes.WinError(ctypes.get_last_error())
    reserve = available()
    commit = min(reserve["caller_commit"], reserve["system_commit"])
    suggested = recommend(memory.total_phys, reserve["physical"], commit)
    cap, source = preference(path, suggested)
    return dict(total=memory.total_phys//1048576, physical=reserve["physical"]//1048576,
                commit=commit//1048576, recommended=suggested, active=cap, source=source)
