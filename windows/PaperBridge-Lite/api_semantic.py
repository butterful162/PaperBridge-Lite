"""Independent page witnesses and per-occurrence human review for segmented repairs."""
from collections import Counter
from contextlib import ExitStack
import json
import os
import re
import unicodedata
import product_paths as _pb
from pathlib import Path
from uuid import uuid4

from api_budget import check, once, read
from api_console import console
from api_plan import DIGEST
from api_segments import JOIN
from delivery import hash_file, hold_path, ordinary, reviewed_layout, verify_pdf
from recovery import exclusive
from service import fingerprint

AXES = ("公式/变量/数值分别对应","比较/否定/单位","因果/条件/方向","图形/上下标/跨栏/裁切","中文自然度")


def manifest(state):
    folder,seal = state.history[0]
    record = read(folder/"api-source.json",seal["api-source.json"])
    counts = dict(zip(record["wire"],record["occurrences"],strict=True))
    reviews = {}
    for folder,seal in state.history[1:]:
        grant = read(folder/"api-approval.json",seal["api-approval.json"])
        for k in grant.get("quality",{}).get("redo",[]):
            reviews.pop(k,None)
        for row in read(folder/"attempts.json",seal["attempts.json"])["entries"]:
            for k,item in row.get("saved",{}).items():
                if item["table"]=="reviewed" and k in state.affected:
                    check(k not in reviews)
                    reviews[k] = row["attempt_id"]
    result = []
    for i,k in enumerate(state.plan["keys"]):
        if k in state.affected:
            source,target = state.plan["logical"][i],state.rows["reviewed"][k]
            result.append(dict(unit=i+1,key=k,source=fingerprint(source),target=fingerprint(target),
                               evidence=state.affected[k],review=reviews[k],
                               occurrences=[counts.get(s) for s in source.split(JOIN)]))
    check(len(result)==len(state.affected))
    return result


def normalized(text):
    return "".join(c.casefold() for c in text if c.isalnum())


def locate(page,text):
    # Search only prose. A non-unique anchor or insufficient extraction stops the review.
    fragments = re.split(r"\{[^{}]+\}",text)
    anchor = max(map(normalized,fragments),key=len)
    check(len(anchor)>=2)
    # Fold only fullwidth Latin prose letters, never mathematical styles or digits.
    def fold(s):
        return "".join(unicodedata.normalize("NFKC",c) if "ａ"<=c<="ｚ" else c for c in s)
    raw = normalized(page)
    needle = fold(anchor)
    matches = list(re.finditer(re.escape(needle),fold(raw)))
    check(len({raw[m.start():m.end()] for m in matches})<=1)
    return len(matches)


def physical(folder):
    # Unchanged collection text can trigger a second, paragraph-mode pass.
    from api_backend import strict_json
    modes,final = {},Counter()
    for name in ("collect","endpoint"):
        with (folder/(name+".jsonl")).open(encoding="utf8") as stream:
            for line in stream:
                row = strict_json(line)
                bucket = modes.setdefault(row["mode"],Counter()) if name=="collect" else final
                bucket.update(s for i,s in enumerate(row["input"]) if i not in row["protected_indices"])
    return modes,final


def expected_count(witness,text,n):
    modes,final = witness
    counts = {k:v[text] for k,v in modes.items() if v[text]}
    check(sum(counts.values())==(n or 0))
    if counts:
        check(final[text]==n or (set(counts)=={"babeldoc_batch","babeldoc_paragraph"}
              and final[text]==counts["babeldoc_batch"]>=counts["babeldoc_paragraph"]))
    else:
        check(not final[text])
    return final[text]


def build(audit,layout,sources,targets,lines,original,zh,dual):
    import pymupdf as pdf
    from PIL import Image
    rows,images = [],{}
    witness = physical(audit.parent)
    for item in layout["api_binding"]["segment_review"]:
        source = sources[item["unit"]-1]
        target = targets[source]
        check(item["source"]==fingerprint(source) and item["target"]==fingerprint(target))
        for side,(a,b,n) in enumerate(zip(source.split(JOIN),target.split(JOIN),item["occurrences"],strict=True)):
            local = [l["page"] for l in lines if l["source"]==a]
            hits = []
            for i in range(len(original)):
                pages = original[i],zh[i],dual[i]
                width = pages[0].rect.width
                left,right = pdf.Rect(pages[2].rect),pdf.Rect(pages[2].rect)
                left.x1 = right.x0 = width
                views = [(pages[0],None,a),(pages[2],left,a),(pages[1],None,b),(pages[2],right,b)]
                numbers = [locate(page.get_text(clip=box),text) for page,box,text in views]
                if not any(numbers):
                    continue
                check(len(set(numbers))==1)
                hits.extend([i+1]*numbers[0])
                name = f"semantic-{i+1}.png"
                if name not in images:
                    with Image.new("RGB",(3600,1350),"white") as sheet:
                        for j,(page,box,_) in enumerate(views):
                            area = box or page.rect
                            scale = min(900/area.width,1350/area.height)
                            pix = page.get_pixmap(matrix=pdf.Matrix(scale,scale),clip=area,alpha=False)
                            with Image.frombytes("RGB",(pix.width,pix.height),pix.samples) as image:
                                sheet.paste(image,(900*j,0))
                        with (audit/name).open("xb") as stream:
                            sheet.save(stream,format="PNG")
                    images[name] = hash_file(audit/name)
            check(hits and len(hits)==expected_count(witness,item.get("wire_source",a),n)+len(local)
                  and not (Counter(local)-Counter(hits)))
            for j,page in enumerate(hits):
                rows.append(dict(unit=item["unit"],side=side,occurrence=j+1,page=page,source=a,target=b))
    check(rows)
    return dict(rows=rows,images=images,layout=fingerprint(layout),collection=hash_file(audit.parent/"collect.jsonl"))


def evidence(folder,audit,layout,binding):
    report = read(audit/"review-checks.json",binding["checks_sha256"])["segment_review"]
    check(report["layout"]==fingerprint(layout) and report["rows"])
    check(set(report["images"])=={f'semantic-{r["page"]}.png' for r in report["rows"]})
    for name,digest in report["images"].items():
        check(re.fullmatch(r"semantic-[1-9][0-9]*\.png",name))
        ordinary(audit/name)
        check(hash_file(audit/name)==digest)
    expected = layout["api_binding"]["segment_review"]
    counts = Counter()
    for row in report["rows"]:
        key = (row["unit"],row["side"])
        counts[key] += 1
        check(counts[key]==row["occurrence"])
    check(set(counts)=={(m["unit"],i) for m in expected for i in range(len(m["occurrences"]))})
    targets = read(folder/"reviewed.json")
    local = Counter(line["source"] for line in read(folder/"translation-plan.json")["local_lines"])
    witness = physical(folder)
    check(hash_file(folder/"collect.jsonl")==report["collection"])
    for item in expected:
        match = [s for s in targets if fingerprint(s)==item["source"]]
        check(len(match)==1 and fingerprint(targets[match[0]])==item["target"])
        for i,n in enumerate(item["occurrences"]):
            text = match[0].split(JOIN)[i]
            check(counts[item["unit"],i]==expected_count(witness,item.get("wire_source",text),n)+local[text])
            for row in report["rows"]:
                if (row["unit"],row["side"])==(item["unit"],i):
                    check(row["source"]==match[0].split(JOIN)[i] and row["target"]==targets[match[0]].split(JOIN)[i])
    return fingerprint(["semantic-v1",folder.name,audit.name,binding,report]),report["rows"]


def valid(text):
    return type(text) is str and 3<=len(text.strip())<=300 and text.isprintable()


def validate_decisions(rows,decisions):
    check(type(decisions) is list and rows)
    for row,item in zip(rows,decisions,strict=True):
        check(type(item) is dict and set(item)=={"row","source_roles","position","axes"}
              and type(item["axes"]) is list)
        check(item["row"]==fingerprint(row) and valid(item["source_roles"]) and valid(item["position"]))
        for axis,decision in zip(AXES,item["axes"],strict=True):
            check(type(decision) is dict and set(decision)=={"axis","reason","result"}
                  and decision["axis"]==axis and valid(decision["reason"]) and
                  (decision["result"]=="吻合" or (axis in AXES[1:3] and decision["result"]=="不适用")))


def draft_header(folder,audit,layout,digest):
    return dict(schema="api-semantic-draft-v1",prepared_by="Codex",layout=folder.name,
                readback=audit.name,evidence_sha256=digest,source_sha256=layout["source_sha256"],
                readback_sha256=hash_file(audit/"readback-binding.json"),
                pdf_sha256={k:layout["files"][k]["sha256"] for k in ("zh","en-zh")})


def draft_decisions(path,sha,header,rows):
    check(DIGEST.fullmatch(sha))
    data = read(path,sha)
    items = data.pop("items",None)
    check(data==header and type(items) is list)
    decisions = []
    for row,item in zip(rows,items,strict=True):
        check(type(item) is dict)
        for key in ("unit","page","side","occurrence"):
            check(type(item.get(key)) is int and item.pop(key)==row[key])
        decisions.append(item)
    validate_decisions(rows,decisions)
    return decisions


def preview(audit,header,rows,decisions,sha):
    print("Codex 辅助语义审核草稿 · 尚未签署",header["layout"],audit.name)
    print("原件",header["source_sha256"],"双版",header["pdf_sha256"])
    print("回读绑定",header["readback_sha256"],"语义证据",header["evidence_sha256"],"草稿 SHA-256",sha)
    counts = Counter()
    for i,(row,item) in enumerate(zip(rows,decisions,strict=True),1):
        print(f'[{i}/{len(rows)}] 单元 {row["unit"]} 分界段 {row["side"]+1} 第 {row["occurrence"]} 次，第 {row["page"]} 页')
        print(audit/f'semantic-{row["page"]}.png',"从左到右为原页、双语左、中文版、双语右。")
        print("原文",repr(row["source"]),"终稿",repr(row["target"]))
        print("位置",item["position"],"原文角色",item["source_roles"],"条目摘要",item["row"])
        for axis in item["axes"]:
            print(axis["axis"],axis["result"],axis["reason"])
            counts[axis["result"]] += 1
    print("审核项",len(rows),"字段",len(rows)*(2+2*len(AXES)),"结论",dict(counts),flush=True)


def manual(audit,rows):
    decisions = []
    for row in rows:
        print(f'单元 {row["unit"]} 分界段 {row["side"]+1} 第 {row["occurrence"]} 次，第 {row["page"]} 页',
              audit/f'semantic-{row["page"]}.png',"从左到右为原页、双语左、中文版、双语右。",repr(row["source"]))
        position = input("记录栏位、公式位置和定位词 > ")
        roles = input("依据原文独立记录角色、数值和方向 > ")
        check(valid(position) and valid(roles))
        print("终稿",repr(row["target"]))
        axes = []
        for axis in AXES:
            result = input(axis+"〔吻合 / 不适用 / 不符 / 无法判断 / 需改写〕> ")
            reason = input("对应短语、图块证据或理由 > ")
            check(valid(reason) and result in ("吻合","不适用","不符","无法判断","需改写"))
            axes.append(dict(axis=axis,result=result,reason=reason))
        decisions.append(dict(row=fingerprint(row),position=position,source_roles=roles,axes=axes))
    validate_decisions(rows,decisions)
    return decisions


def confirmation_path(folder,audit):
    return folder.parent/".recovery"/f"semantic-{folder.name}-{audit.name}.confirmed"


def legacy_allowed(folder,layout,sha):
    # A stripped v2 record must never become a new v1 production approval, even
    # if both local sidecars disappear. Only pre-upgrade hashes pinned by F04.
    import api_trial
    if (folder.parent==api_trial.WORK or layout.get("status")=="REAL_LAYOUT_PRODUCED"
            or folder.name.startswith("api-layout-")):
        from api_authorization import PROFILE_SHA256
        profile = read(api_trial.APP/"release-c40.json",PROFILE_SHA256)
        legacy = profile.get("legacy_semantic_sha256",[])
        check(type(legacy) is list and sha in legacy)


def authorization(data,layout,sha):
    check(set(data)=={"schema","binding","answers","mode","draft_sha256","confirmation","test_only","readback_sha256"}
          and data["schema"]=="api-semantic-review-v2"
          and type(data["test_only"]) is bool and data["test_only"] is layout["api_binding"]["test_only"]
          and layout["status"]==("TEST_ONLY_LAYOUT_PRODUCED" if data["test_only"] else "REAL_LAYOUT_PRODUCED"))
    if data["mode"]=="codex-assisted":
        check(type(data["draft_sha256"]) is str and DIGEST.fullmatch(data["draft_sha256"]))
        expected = "native-user"
    else:
        check(data["mode"]=="manual" and data["draft_sha256"] is None)
        expected = "native-per-item"
    check(data["confirmation"]==("TEST_ONLY" if data["test_only"] else expected))
    return dict(kind="semantic-confirmation-v2",binding=data["binding"],mode=data["mode"],
                receipt_sha256=sha,confirmation=data["confirmation"],test_only=data["test_only"])


def approved(folder,audit,layout,binding):
    digest,rows = evidence(folder,audit,layout,binding)
    return verify_receipt(folder,audit,layout,digest,rows,confirmation_path(folder,audit))


def verify_receipt(folder,audit,layout,digest,rows,proof):
    path = audit/"semantic-review.json"
    anchor = audit/"semantic-review.sha256"
    ordinary(path)
    ordinary(anchor)
    sha = anchor.read_text("ascii")
    data = read(path,sha)
    check(data.get("binding")==digest)
    if set(data)=={"binding","decisions"}:
        check(not os.path.lexists(proof))
        legacy_allowed(folder,layout,sha)
        validate_decisions(rows,data["decisions"])
    else:
        ordinary(proof.parent,directory=True)
        ordinary(proof)
        check(data.get("readback_sha256")==hash_file(audit/"readback-binding.json"))
        check(fingerprint(read(proof))==fingerprint(authorization(data,layout,sha)))
        validate_decisions(rows,data["answers"])
    return sha


def snapshot(folder,audit):
    layout,pages,binding = reviewed_layout(folder,audit.name)
    digest,rows = evidence(folder,audit,layout,binding)
    check(hash_file(Path(layout["source"]))==layout["source_sha256"])
    for key in ("zh","en-zh"):
        item = layout["files"][key]
        verify_pdf(Path(item["path"]),item,pages)
    return layout,binding,digest,rows,hash_file(audit/"readback-binding.json")


def review(folder,audit_id,draft=None,draft_sha256=None):
    from api_authorization import require_release
    from api_trial import APP, WORK
    require_release()
    console()
    check(folder.parent==WORK and re.fullmatch("api-layout-[a-f0-9]{16}",folder.name)
          and re.fullmatch("skill-readback-[a-f0-9]{10}",audit_id)
          and (draft is None)==(draft_sha256 is None))
    audit = folder/audit_id
    proof = confirmation_path(folder,audit)
    ordinary(proof.parent,directory=True)
    with exclusive(proof.with_suffix(".lock")),ExitStack() as held:
        path = audit/"semantic-review.json"
        anchor = audit/"semantic-review.sha256"
        check(not any(os.path.lexists(p) for p in (path,anchor,proof)))
        before = snapshot(folder,audit)
        layout,_,digest,rows,readback_sha = before
        test = folder.parent!=_pb.WORK
        check(layout["api_binding"]["test_only"] is test and
              layout["status"]==("TEST_ONLY_LAYOUT_PRODUCED" if test else "REAL_LAYOUT_PRODUCED"))
        if draft is None:
            decisions = manual(audit,rows)
            mode,confirmation = "manual","native-per-item"
        else:
            from api_workflow import local_file
            draft = local_file(draft)
            check(draft.suffix.lower()==".json" and not draft.is_relative_to(WORK)
                  and ".api-slots" not in draft.as_posix().lower().split("/") and ordinary(draft).st_nlink==1)
            held.enter_context(hold_path(draft))
            header = draft_header(folder,audit,layout,digest)
            decisions = draft_decisions(draft,draft_sha256,header,rows)
            preview(audit,header,rows,decisions,draft_sha256)
            expected = "SEMANTIC "+fingerprint([header,draft_sha256,uuid4().hex])[:12]
            check(input(f"本人已核对上述全部内容并同意签署，请输入 {expected} ，其他输入取消 > ")==expected)
            mode,confirmation = "codex-assisted","native-user"
        console()
        require_release()
        for asset in [layout["source"],*(v["path"] for v in layout["files"].values()),
                      audit/"readback-binding.json",audit/"review-checks.json",
                      *(audit/f"semantic-{page}.png" for page in {r["page"] for r in rows})]:
            held.enter_context(hold_path(Path(asset)))
        check(snapshot(folder,audit)==before)
        if draft is not None:
            check(draft_decisions(local_file(draft),draft_sha256,header,rows)==decisions)
        data = dict(schema="api-semantic-review-v2",binding=digest,answers=decisions,
                    readback_sha256=readback_sha,
                    mode=mode,draft_sha256=draft_sha256,
                    confirmation="TEST_ONLY" if test else confirmation,test_only=test)
        once(path,json.dumps(data,ensure_ascii=True))
        held.enter_context(hold_path(path))
        sha = hash_file(path)
        check(fingerprint(read(path,sha))==fingerprint(data))
        once(anchor,sha)
        held.enter_context(hold_path(anchor))
        # Commit last. Windows rename never replaces an existing confirmation.
        pending = proof.with_suffix("."+uuid4().hex+".pending")
        once(pending,json.dumps(authorization(data,layout,sha)))
        check(verify_receipt(folder,audit,layout,digest,rows,pending)==sha)
        pending.rename(proof)
    print("逐项审核完成，仍须通过原导出门禁。")
