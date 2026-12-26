"""Credential-free PDF collection and layout. Inputs are plain document data only."""
from pathlib import Path
import os
import sys

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path[:0] = [str(HERE), str(HERE.parent)]
    from personal_runtime import packages
    sys.path.append(str(packages()))

from api_plan import BACKEND, artifact
from diagnostics import atomic_json, read_json
from recovery import LIMIT, ZERO, hash_file, loopback_only, scope_identity
from service import fingerprint, validate, FORMULA_POLICIES, formula_pairs


def capture(folder, working, scope, layout, wire, counts, logical, terms, job):
    title = layout["title"]
    context = [{"role":"user","content":"Paper title for context: "+title}] if title else []
    current = artifact(layout["source_sha256"], hash_file(working), scope_identity(scope),
                       layout, wire, counts, logical, context, terms)
    current.update(terms=terms, pages=layout["selected_pages"], regions=job["regions"])
    if frozen := job.get("witness"):
        # PyMuPDF reassigns trailer IDs. Keep both hashes. Compare effective scope,
        # geometry, captions, term policy, every wire occurrence and logical order.
        if fingerprint(dict(current,working_sha256=frozen["working_sha256"])) != fingerprint(frozen):
            raise ValueError("API document recollection differs from the approved scope")
    atomic_json(folder/"collection.json",current)


def reviewed(folder, job, logical, policy):
    values = job["reviewed"]
    if (list(values)!=logical or fingerprint(values)!=job["binding"]["reviewed_sha256"]
            or not (folder/"collection.json").is_file()):
        raise ValueError("Reviewed API snapshot is incomplete or changed")
    check_values(values,job["binding"],policy)
    usage = dict(ZERO,backend=BACKEND,reused_reviewed=len(values))
    if "offline_edit" in job["binding"]:
        count = len(job["binding"]["offline_edit"]["spec"]["unit_edits"])
        usage.update(reused_reviewed=len(values)-count,offline_repair_edits=count)
    if "manual_review" in job["binding"]:
        count = len(job["binding"]["manual_review"]["origins"])
        usage.update(reused_reviewed=len(values)-count,manual_units=count)
    atomic_json(folder/"reviewed.json",values)
    atomic_json(folder/"translation-usage.json",usage)
    return values,usage


def check_values(values,binding,policy):
    formula_pairs(binding,values)
    formula = binding.get("formula_policy")
    if formula not in FORMULA_POLICIES.values():
        formula = False
    for source,target in values.items():
        validate(source,target,formula=formula)
        if formula:
            policy.formula_indices(source,target,formula)
        if not policy.identifiers_match(source,target):
            raise ValueError("Identifier changed in API layout input")
        policy.validate_reviewed_terms(source,target)


def fixed_assets():
    from personal_runtime import LOCAL_ASSETS, assets
    from setup_local import verify_layout_assets
    from api_authorization import PROFILE_SHA256
    from api_release import verify
    verify(HERE,PROFILE_SHA256)
    verify_layout_assets()
    tokens = LOCAL_ASSETS/"tiktoken"/"fb374d419588a4632f3f557e76b4b70aebbca790"
    if (assets()==LOCAL_ASSETS or
            hash_file(tokens)!="446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"):
        raise ValueError("Missing pinned offline API layout assets")


def main(folder,digest):
    def deny_credentials(event,args):
        if event=="open" and isinstance(args[0],(str,bytes)):
            if ".api-slots" in Path(os.fsdecode(args[0]).lower()).parts:
                raise PermissionError("No API vault in the layout process")
    sys.addaudithook(deny_credentials)
    from paperbridge.daily.resources import MODE_ENV, RESOURCE_MODES
    from run import run
    import multiprocessing
    path = folder/"layout-input.json"
    job = read_json(path,LIMIT)
    source = Path(job["source"])
    if (hash_file(path)!=digest or hash_file(source)!=job["source_sha256"]
            or os.environ[MODE_ENV]!=job["resource"] or (folder/"scope.json").exists()):
        raise ValueError("Layout job binding changed")
    multiprocessing.set_executable(str(Path(sys.executable).with_name("pythonw.exe")))
    with loopback_only():
        fixed_assets()
        run(source,None,folder,live=True,collect_plan="reviewed" not in job,
            bound_regions=job["regions"],resource=RESOURCE_MODES[job["resource"]],
            recovery={"api_job":job,"document_term_schema":1},optimize_pdf=job.get("optimize",False))
        if hash_file(source)!=job["source_sha256"] or hash_file(path)!=digest:
            raise ValueError("Layout source changed during execution")


if __name__=="__main__":
    main(Path(sys.argv[1]),sys.argv[2])
