"""Collect only. Launched by the existing LOW_MEMORY supervisor, never a business action."""
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from g1_paths import HOME, APP, DOMAIN, PLANS, fixed, setup, audit
    import hashlib
    import json
    import multiprocessing
    import os
    import re
    setup(worker=True)
    sys.addaudithook(audit)
    from paperbridge.daily.resources import MODE_ENV, LOW_MEMORY
    from recovery import loopback_only
    from personal_runtime import assets, LOCAL_ASSETS
    from g1_paths import HOME, RUNTIME
    from run import run, sha
    if len(sys.argv)!=2 or not re.fullmatch(r"g1-[a-f0-9]{32}",sys.argv[1]) or os.environ.get(MODE_ENV)!=LOW_MEMORY.name:
        raise SystemExit(2)
    folder = fixed(PLANS/sys.argv[1])
    job = json.loads(fixed(folder/"request.json").read_bytes())
    source = fixed(folder/"input.pdf")
    if (job["domain"]!=DOMAIN or source.stat().st_nlink!=1 or sha(source)!=job["digest"]
            or assets()!=RUNTIME/"babeldoc" or fixed(HOME)!=HOME
            or sha(fixed(LOCAL_ASSETS/"tiktoken/fb374d419588a4632f3f557e76b4b70aebbca790"))!=
            "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"):
        raise SystemExit("G1 binding error")
    scan=folder/"scan"
    scan.mkdir()
    multiprocessing.set_executable(str(Path(sys.executable).with_name("pythonw.exe")))
    with loopback_only():
        # No candidate or translation path is selectable. API collection also pins the local service port.
        run(source,None,scan,live=True,collect_plan=True,resource=LOW_MEMORY,
            recovery={"api_job":{"regions":[]},"document_term_schema":1} if job["api"] else None)
    from g1_paths import events
    with (folder/"worker-audit.json").open("x") as output:
        json.dump(dict(domain=DOMAIN,events=events,treeLimitMiB=LOW_MEMORY.peak_limit//1048576),output)
    if sha(source)!=job["digest"]:
        raise SystemExit("G1 source changed")
