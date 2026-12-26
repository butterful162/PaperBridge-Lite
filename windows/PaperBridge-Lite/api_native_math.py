"""Offline API layout derivative. Parent approval is evidence, never an export grant."""
import re
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

HERE = Path(__file__).resolve().parent
if __name__=="__main__":
    import json
    base = HERE.parent/Path(json.loads((HERE/"release-c40.json").read_bytes())["app"]) if sys.argv[1]=="--parent" else HERE
    sys.path[:0] = [str(base),str(base.parent)]
    from personal_runtime import packages
    sys.path.append(str(packages()))

import pymupdf as pdf

import product_paths as _pb
from api_budget import check, read
from api_plan import BACKEND
import api_trial as trial
from diagnostics import atomic_json
from paperbridge.daily.resources import LOW_MEMORY, supervise
from personal_runtime import python
from recovery import Chain, hash_file, run_path, loopback_only
from service import fingerprint, formula_pairs
from pdf_readback import render_view
from preserve import matches_glyphs, occurrences, paint

COPY = ("collection.json","translation-plan.json","scope.json","reviewed.json",
        "validated-wire.json","document-term-audit.json","collect.jsonl","endpoint.jsonl")
TEST = HERE!=trial.APP


def parent_evidence(parent, audit):
    # Resolve the signed root in its own release domain, including for an isolated
    # TEST_ONLY rehearsal. No input can select an executable, module or work root.
    from api_authorization import PROFILE_SHA256
    from api_release import verify
    from delivery import reviewed_layout
    import api_semantic
    verify(trial.APP,PROFILE_SHA256)
    layout,_,binding = reviewed_layout(parent,audit)
    if layout["api_binding"].get("segment_review"):
        api_semantic.evidence(parent,parent/audit,layout,binding)
    return fingerprint(binding)


def checked_parent(spec):
    check(set(spec)=={"schema","parent","audit","source_sha256","plan_id","reviewed_sha256",
                      "parent_pdf_sha256","repairs"} and type(spec["schema"]) is int and spec["schema"]==1
          and re.fullmatch("api-layout-[a-f0-9]{16}",spec["parent"])
          and re.fullmatch("skill-readback-[a-f0-9]{10}",spec["audit"]))
    parent = run_path(trial.WORK,spec["parent"])
    layout = read(parent/"result.json")
    check(layout["status"]=="REAL_LAYOUT_PRODUCED" and layout["backend"]==BACKEND
          and layout["api_binding"]["test_only"] is False and "native_inline_math_sha256" not in layout
          and "pdf_optimization" not in layout["task_options"] and layout["resource_mode"]==LOW_MEMORY.name)
    if TEST:
        # Import the deployed verifier in a separate interpreter. Never substitute
        # development modules for either of the deployed release checks.
        digest = subprocess.check_output([str(python()),"-I","-B","-X","utf8",str(Path(__file__)),
                                          "--parent",parent.name,spec["audit"]],stdin=subprocess.DEVNULL,
                                         timeout=120,creationflags=subprocess.CREATE_NO_WINDOW).decode().strip()
    else:
        digest = parent_evidence(parent,spec["audit"])
    receipt = read(parent/spec["audit"]/"readback-binding.json")
    check(digest==fingerprint(receipt) and receipt["inputs"]["result.json"]==hash_file(parent/"result.json")
          and layout==read(parent/"result.json") and spec["source_sha256"]==layout["source_sha256"]
          and spec["plan_id"]==layout["api_binding"]["plan_id"]
          and spec["reviewed_sha256"]==hash_file(parent/"reviewed.json")
          and spec["parent_pdf_sha256"]==receipt["pdfs"])
    return parent,layout,digest


def prepare(spec):
    from live import original_units
    parent,layout,digest = checked_parent(spec)
    collection = read(parent/"collection.json")
    plan = read(parent/"translation-plan.json")
    sources = collection["logical"]
    values = read(parent/"reviewed.json")
    check(list(values)==sources and len(set(sources))==len(sources))
    wire = original_units(collection["wire"],plan)
    counts = dict(zip(collection["wire"],collection["occurrences"],strict=True))
    binding = layout["api_binding"]
    reviews = list(binding.get("segment_review",[]))
    seen, pages = set(),set()
    check(type(spec["repairs"]) is list and spec["repairs"])
    for item in spec["repairs"]:
        n,u = item["page"],item["unit"]
        check(type(n) is int and n>0 and n not in pages and type(u) is int
              and 1<=u<=len(sources) and u not in seen)
        pages.add(n)
        seen.add(u)
        source,raw = sources[u-1],wire[u-1]
        check(item["source_candidate_sha256"]==fingerprint([source,values[source]]))
        if not any(row["unit"]==u for row in reviews):
            reviews.append(dict(unit=u,source=fingerprint(source),target=fingerprint(values[source]),
                                origin="native-fraction",wire_source=raw,occurrences=[counts[raw]]))
    provenance = dict(parent=parent.name,readback=digest,result=hash_file(parent/"result.json"),
                      inputs={k:hash_file(parent/k) for k in COPY},request=fingerprint(spec))
    # The signed manual decision stays in the parent. Only carry the reviewed
    # identity and semantic obligations, with no new formula reordering permission.
    derived = {k:binding[k] for k in ("root","chain","plan_id","tail","usage","reviewed_sha256","formula_policy")
               if k in binding}
    derived.update(test_only=TEST,native_parent=provenance,segment_review=reviews)
    check(formula_pairs(binding,values)==formula_pairs(derived,values))
    config = read(parent/"chain.json")["config"]
    return parent,layout,dict(config,api_binding=derived,online=False)


def derive(work, spec):
    from api_workflow import worker_env
    if not TEST:
        from api_authorization import require_release
        require_release()
    check(work==_pb.WORK)
    _,_,config = prepare(spec)
    folder = run_path(work,"api-layout-"+uuid4().hex[:16])
    chain = Chain(work,folder.name)
    with chain.locked(create=True):
        folder.mkdir()
        index = chain.begin(folder,config)
        try:
            atomic_json(folder/"layout-input.json",spec)
            cmd = [sys._base_executable,"-I","-B","-X","utf8",str(Path(__file__)),
                   "--derive",folder.name,fingerprint(spec)]
            check(supervise(folder,cmd,target=HERE,resource=LOW_MEMORY,deadline=900,worker_env=worker_env()))
        finally:
            chain.finish(index,folder)
    validate(folder,read(folder/"result.json"),chain.verify(sealed_run=folder.name))
    return folder


def result_for(folder, layout, binding):
    files = {}
    for side,old in layout["files"].items():
        name = Path(old["path"]).name
        path = folder/"pdf"/("TEST_ONLY-"+name if TEST else name)
        check(path.resolve(strict=True)==path)
        files[side] = dict(path=str(path),sha256=hash_file(path),bytes=path.stat().st_size)
    return dict(layout,files=files,api_binding=binding,real_model_calls=0,
                transform="API offline native fraction derivative",
                status="TEST_ONLY_LAYOUT_PRODUCED" if TEST else "REAL_LAYOUT_PRODUCED",
                finishing_sha256=hash_file(folder/"finishing.json"),
                native_inline_math_sha256=hash_file(folder/"native-inline-math.json"))


def validate(folder,result,node):
    check(folder.parent==_pb.WORK and node["outcome"]=="layout_ready")
    spec = read(folder/"layout-input.json")
    parent,layout,config = prepare(spec)
    binding = config["api_binding"]
    check(node["identity"]["config"]==config and node["identity"]["root_run_id"]==folder.name
          and not (folder/"manual-review.json").exists()
          and result==result_for(folder,layout,binding))
    for name,digest in binding["native_parent"]["inputs"].items():
        check(hash_file(folder/name)==digest)
    check(read(folder/"translation-usage.json")==usage(parent))
    report = read(folder/"native-inline-math.json")
    check(report["binding"]==spec and report["parent"]==binding["native_parent"]
          and len(report["proofs"])==len(spec["repairs"]))
    return {k:node["seal"][k] for k in ("chain.json","collection.json","layout-input.json",
                                        "validated-wire.json","translation-usage.json","native-inline-math.json")}


def usage(parent):
    from recovery import ZERO
    return dict(ZERO,backend=BACKEND,reused_reviewed=len(read(parent/"reviewed.json")),native_derivative=True)


def worker(folder,digest):
    from api_fraction import account_spaces, repair
    from pdf_text_mapping import repair_text_mapping
    spec = read(folder/"layout-input.json")
    check(fingerprint(spec)==digest and folder.parent==_pb.WORK)
    check(not any((folder/name).exists() for name in (*COPY,"result.json","pdf","run-receipt.json")))
    identity = Chain(folder.parent,folder.name).verify(active=folder)["nodes"][-1]
    check(identity["seal"] is None and identity["run_id"]==folder.name)
    parent,layout,config = prepare(spec)
    check(config==read(folder/"chain.json")["config"])
    binding = config["api_binding"]
    for name in COPY:
        shutil.copyfile(parent/name,folder/name)
    atomic_json(folder/"translation-usage.json",usage(parent))
    out = folder/"pdf"
    out.mkdir()
    proofs = []
    sources = read(folder/"collection.json")["logical"]
    values = read(folder/"reviewed.json")
    finish = read(parent/"finishing.json")
    with (pdf.open(layout["source"]) as original, pdf.open(layout["files"]["zh"]["path"]) as mono,
          pdf.open() as dual):
        check(len(original)==len(mono) and not any(p.get_links() or p.first_annot for doc in (original,mono) for p in doc))
        for item in spec["repairs"]:
            source = sources[item["unit"]-1]
            page = mono[item["page"]-1]
            removed = account_spaces(page,item,finish["text_mapping"]["mono_right"])
            proof = repair(original,page,source,values[source],item)
            if removed:
                proof["mapped_separators"] = removed
            proofs.append(proof)
        check(fingerprint(repair_text_mapping(original))==fingerprint(finish["text_mapping"]["left"]))
        for left,right in zip(original,mono,strict=True):
            w,h = left.rect.width,left.rect.height
            page = dual.new_page(width=2*w,height=h)
            page.show_pdf_page(left.rect,original,left.number)
            page.show_pdf_page(pdf.Rect(w,0,2*w,h),mono,right.number)
        for name,doc,key in (("zh",mono,"mono"),("en-zh",dual,"dual")):
            label = "TEST_ONLY" if TEST else "Academic translation"
            doc.set_metadata(dict(producer="PaperBridge-Lite/3",title=f"{label} {name}"))
            filename = Path(layout["files"][name]["path"]).name
            doc.save(out/("TEST_ONLY-"+filename if TEST else filename),garbage=4,deflate=True)
            finish[key]["compression"] = {"method":"native derivative / deflate"}
    atomic_json(folder/"finishing.json",finish)
    atomic_json(folder/"native-inline-math.json",dict(binding=spec,parent=binding["native_parent"],proofs=proofs))
    atomic_json(folder/"result.json",result_for(folder,layout,binding))

def verify_pages(folder, layout, original, mono, dual):
    from api_fraction import account_spaces, compare_page, isolate, box
    from preserve import delta
    spec = read(folder/"layout-input.json")
    parent = run_path(trial.WORK,spec["parent"])
    binding = layout["api_binding"]["native_parent"]
    check(binding["request"]==fingerprint(spec))
    old = read(parent/"result.json",binding["result"])
    mapping = read(parent/"finishing.json",old["finishing_sha256"])["text_mapping"]
    sources = read(folder/"collection.json")["logical"]
    values = read(folder/"reviewed.json")
    repairs = {row["page"]:row for row in spec["repairs"]}
    receipt = read(folder/"native-inline-math.json",layout["native_inline_math_sha256"])
    proofs = dict(zip(repairs,receipt["proofs"],strict=True))
    with pdf.open(layout["source"]) as fresh:
        for n,item in repairs.items():
            _,proof = isolate(fresh,fresh[n-1],box(item["source_box"]))
            check(proof==proofs[n]["isolation"])
    checks = []
    with pdf.open(old["files"]["zh"]["path"]) as previous:
        for n,(src,oldpage,page,sheet) in enumerate(zip(original,previous,mono,dual,strict=True),1):
            check(src.rect==page.rect==oldpage.rect and sheet.rect.width==2*src.rect.width)
            left = occurrences(src)
            check(matches_glyphs(left,occurrences(sheet)[:len(left)]))
            check(matches_glyphs(occurrences(page),occurrences(sheet,dx=src.rect.width)[len(left):]))
            with render_view(src,sheet,src.rect.width) as right:
                for scale in (1,2,3):
                    check(delta(paint(src,scale=scale),paint(sheet,src.rect,scale=scale))==0)
                    check(delta(paint(page,scale=scale),paint(right,scale=scale))==0)
                    if n not in repairs:
                        check(delta(paint(oldpage,scale=scale),paint(page,scale=scale))==0)
                if n not in repairs:
                    check(matches_glyphs(occurrences(oldpage),occurrences(page)))
                    continue
                item = repairs[n]
                removed = account_spaces(oldpage,item,mapping["mono_right"])
                check(removed==proofs[n].get("mapped_separators",[]))
                source = sources[item["unit"]-1]
                checks.append(dict(page=n,unit=item["unit"],
                                   mono=compare_page(src,oldpage,page,source,values[source],item),
                                   dual=compare_page(src,oldpage,right,source,values[source],item,left_count=len(left))))
                check(checks[-1]["mono"]["placed"]==proofs[n]["placed"])
    check(mapping==read(folder/"finishing.json",layout["finishing_sha256"])["text_mapping"])
    check(len(checks)==len(spec["repairs"])>0)
    return dict(repairs=checks,exact_pages=len(original),scales=[1,2,3])


if __name__=="__main__":
    mode,name,arg = sys.argv[1:]
    with loopback_only():
        if mode=="--parent":
            check(TEST and base==trial.APP)
            print(parent_evidence(run_path(trial.WORK,name),arg))
        else:
            check(mode=="--derive" and re.fullmatch("api-layout-[a-f0-9]{16}",name))
            worker(run_path(_pb.WORK,name),arg)
