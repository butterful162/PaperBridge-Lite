"""Local G4 reading copies. Never grant or dispatch a translation."""
from collections import Counter
from pathlib import Path
import json
import os
import re
from uuid import uuid4

import delivery
import gui_review
from gui_queue import need, slot, Refused, PRODUCTION
from api_budget import read
from recovery import hash_file


def describe(j,n,current):
    packet=gui_review.packet(j)
    need(set(packet["files"])=={"zh","en-zh"} and packet["audit"],"双版回读尚未完成。")
    units=packet["units"]
    counts=Counter(u["label"] for u in units)
    retained=[u["number"] for u in units if u["label"]=="保留英文"]
    pages=j["plan"].get("retained",[])
    translated=len(units)-len(retained)
    need(translated==counts["模型审校"]+counts["基础校验"]+counts["人工修正"] and translated>0)
    view=dict(number=n,current=current,binding=packet["binding"],audit=packet["audit"],
              partial=bool(packet["partial"] or retained or pages),retained=retained,pages=pages,
              total=len(units),translated=translated,model=counts["模型审校"],basic=counts["基础校验"],
              edited=counts["人工修正"])
    return view,packet


def publish(j,v,packet,request,production):
    import pdf_readback
    formats=request["formats"]
    need(formats in (["zh"],["en-zh"],["zh","en-zh"]))
    name=request["name"]
    need(isinstance(name,str) and re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,120}',name)
         and name==name.strip().rstrip(".") and not Path(name).is_reserved(),"请使用有效文件名，不含路径、末尾句点或保留名称。")
    approval=request.get("approval")
    if approval is not None:
        need(v["current"] and approval==dict(source=j["source"],job=j["id"],binding=v["binding"],
             readback=v["audit"],partial=packet["partial"],approved=True),"人工确认不属于当前译文，请重新核对。")
    base=f'{name} - V{v["number"]}'+(" - 部分翻译" if v["partial"] else "")
    info=packet["files"]
    folder=Path(info["zh"]["path"]).parents[1]
    layout=read(folder/"result.json")
    pages=len(read(folder/v["audit"]/"review-checks.json")["pages"])
    pdf_readback.require_fraction_geometry(layout)
    need(pages and set(layout["files"])==set(info))
    for key,item in layout["files"].items():
        delivery.verify_pdf(Path(info[key]["path"]),item,pages)
    need(Path(request["directory"]).is_absolute(),"请选择本机保存目录。")
    path=delivery.output_path(request["directory"])
    reserved=[gui_review.WORK]
    if production:
        project=Path(__file__).resolve().parents[1]
        reserved.extend([project,gui_review.WORK.parent])
    with delivery.output_directory(path,reserved,base,create=True) as (out,_,roots):
        final=out/base
        if os.path.lexists(final):
            if not request.get("numbered"):
                return dict(conflict=True,directory=str(final))
            i=2
            while os.path.lexists(out/f"{base} ({i})"):
                i+=1
            final=out/f"{base} ({i})"
            delivery.check_destination(out,final,roots)
        delivery.reserve(out,sum(layout["files"][k]["bytes"] for k in formats)+65536)
        stage=out/(".paperbridge-incomplete-"+uuid4().hex)
        stage.mkdir()
        identity=None
        names=[]
        paths={}
        receipt=dict(version=v,source=j["source"],job=j["id"],approval=approval,files={})
        try:
            with delivery.hold_directory(stage):
                identity=delivery.directory_identity(stage)
                for key in formats:
                    label="中文" if key=="zh" else "双语"
                    filename=base+f" - {label}.pdf"
                    names.append(filename)
                    delivery.copy_pdf(Path(info[key]["path"]),stage/filename)
                    delivery.verify_pdf(stage/filename,layout["files"][key],pages)
                    paths[key]=str(final/filename)
                    receipt["files"][filename]=info[key]["digest"]
                message=[
                    "PaperBridge-Lite · "+("部分翻译" if v["partial"] else "阅读版")+f' · V{v["number"]}',
                    "结构及文件完整性校验通过",
                    f'可译单元覆盖率 {v["translated"]}/{v["total"]}（{100*v["translated"]/v["total"]:.1f}%）',
                    f'模型审校 {v["model"]} · 仅基础校验 {v["basic"]} · 人工修正 {v["edited"]}',
                    ("人工语义审核通过（仅已译部分）" if v["partial"] else "人工语义审核通过") if approval else "尚未通过人工语义审核",
                    "保留英文单元编号 "+("、".join(map(str,v["retained"])) or "无"),
                    "整页保留原文（不计入可译单元） "+("、".join(map(str,v["pages"])) or "无"),
                    "",json.dumps(receipt,ensure_ascii=False,indent=2)]
                names.append("交付说明.txt")
                content="\n".join(message)+"\n"
                with (stage/names[-1]).open("x",encoding="utf-8-sig",newline="\n") as file:
                    file.write(content)
                # The selected pair and its source must still match before publication.
                need(gui_review.packet(j)["binding"]==v["binding"],"译文已变化，请重新选择版本。")
            need(delivery.directory_identity(stage)==identity)
            stage.rename(final)  # Windows refuses an existing destination.
        finally:
            delivery.clean_stage(stage,identity,names)
        with delivery.hold_directory(final):
            need(delivery.directory_identity(final)==identity and (final/names[-1]).read_text("utf-8-sig")==content)
            for key,filename in paths.items():
                delivery.verify_pdf(Path(filename),layout["files"][key],pages)
        return dict(conflict=False,directory=str(final),files=paths)


def export(queue,p):
    try:
        with slot(queue.lock) as free:
            need(free,"当前有任务正在处理，请在空闲后导出。")
            with queue.transaction() as jobs:
                j=queue.find(jobs,p["ticket"])
                need(j["config"]==p["config"] and j["origin"]==p["origin"] and not j.get("successor"))
            versions=[dict(j,**old) for old in j.get("older",[])]+[j]
            if p["op"]=="versions":
                result=[]
                for n,row in enumerate(versions,1):
                    try:
                        result.append(describe(row,n,n==len(versions))[0])
                    except (ValueError,OSError,KeyError,TypeError):
                        result.append(dict(number=n,invalid=True))
                return result
            req=p["edit"]
            n=req["number"]
            need(type(n) is int and 1<=n<=len(versions))
            row=versions[n-1]
            view,packet=describe(row,n,n==len(versions))
            need(req["binding"]==view["binding"] and req["current"]==view["current"],"版本已变化，请刷新后重试。")
            return publish(row,view,packet,req,queue.domain==PRODUCTION)
    except Refused:
        raise
    except FileExistsError:
        raise Refused("目标名称已存在，请改名后重新导出。") from None
    except OSError:
        raise Refused("读写失败，请检查源文件、保存目录、磁盘空间和文件占用。") from None
    except (ValueError,KeyError,TypeError,RuntimeError):
        raise Refused("原文、译文或回读证据不匹配，或保存路径不可用。请核对文件和版本。") from None
