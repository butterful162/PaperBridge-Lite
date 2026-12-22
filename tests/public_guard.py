"""Offline candidate check. Run against the Git index, including staged additions."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", ROOT, *args])


def validate(policy, files):
    if not set(policy["baseline"]) <= files.keys() <= set(policy["baseline"]) | set(policy["additions"]):
        raise ValueError("File outside public allowlist or missing baseline file")
    for name, data in files.items():
        original = policy["baseline"].get(name)
        if original == hashlib.sha256(data).hexdigest():
            continue
        if original and name not in policy["editable"]:
            raise ValueError("Changed frozen public contract: "+name)
        source = data.decode("utf-8")
        if "\x00" in source or re.search(
            r"(?i)(?:[a-z]:[\\/]+(?:users|[^\s/\\]+-adapter)[\\/]|"
            r"\b(?:api-layout-|skill-readback-)[0-9a-f]{10,}\b|\bapi-[0-9a-f]{16}\b|"
            r"(?:sk-|github_pat_|ghp_)[a-z0-9_-]{18,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
            r"(?:from|import)\s+(?:api_\w+|personal_\w+)|"
            r"(?:profile_sha256|api_key|access_token|refresh_token|client_secret)\s*=\s*['" + '"' + r"][^'\" \n]{12,})",source
        ):
            raise ValueError("Review non-public content: "+name)


def main():
    policy = json.loads((ROOT/"tests/public-files.json").read_bytes())
    files = {}
    for item in git("ls-files","--stage","-z").split(b"\0"):
        if not item:
            continue
        fields, path = item.split(b"\t",1)
        mode, oid, stage = fields.split()
        if stage != b"0" or mode not in (b"100644", b"100755"):
            raise ValueError("Non-regular or conflicted entry")
        files[path.decode()] = git("cat-file","blob",oid.decode())
    validate(policy, files)
    print("Public candidate index checked:",len(files))


if __name__ == "__main__":
    main()
