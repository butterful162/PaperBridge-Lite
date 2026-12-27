"""Build the Windows installer with OFL fonts and Adobe CMap data."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from zipfile import ZipFile,ZipInfo,ZIP_DEFLATED
from xml.etree import ElementTree
sys.path.insert(0,str(Path(__file__).resolve().parent))
from runtime import digest,copy
from make_resources import verify as verify_resources

root=Path(__file__).resolve().parents[1]
out=Path(sys.argv[1]).resolve()
resources=Path(sys.argv[2]).resolve()
stage=out/"stage"
app=stage/"app"
lite=app/"PaperBridge-Lite"
version=ElementTree.parse(root/"desktop/PaperBridge.G0.csproj").findtext(".//Version")
name="PaperBridge-Lite-"+version+"-x64"
lic="THIRD_PARTY.md"
runtimeIndex=root/"packaging/runtime.sha256"
runtime={line[65:]:line[:64] for line in runtimeIndex.read_text(encoding="utf8").splitlines()}

def seal():
    sources=[*root.glob("*.py"),root/"translation-instructions.txt",root/"cv-glossary.json",
             *(root/"paperbridge").rglob("*.py"),*(root/"PaperBridge-Lite").glob("*.py"),
             *(root/"skills/paperbridge-lite/scripts").glob("*.py")]
    sources.extend(root/"desktop"/(n+".py") for n in ("g1_paths","g1_collect","g1_preflight","maintenance","memory_modes","supervise_gui"))
    sources.extend(f for f in (root/"desktop/bin/Release/net10.0-windows").iterdir() if f.suffix in (".json",".dll") or f.name=="pdf_page.py")
    for f in sorted(sources):
        copy(f,app/f.relative_to(root))
    copy(root/"packaging"/lic,app/lic)
    indexes=("assets.csv","conda.csv","python.csv","online.lock.json","sources.csv","recipes.csv",
             "rust.csv","RUST_NOTICES.txt","SOURCES.md","get_sources.py")
    for n in indexes:
        copy(root/"packaging"/n,app/"sources"/n)
    copy(root/"LICENSE",app/"LICENSE")
    copy(root/"THIRD_PARTY_NOTICES.md",app/"THIRD_PARTY_NOTICES.md")
    copy(root/"packaging/NOTICES.txt",app/"NOTICES.txt")
    copy(root/"packaging/SUPPLEMENT.txt",app/"SUPPLEMENT.txt")
    def put(file,value):
        file.write_text(json.dumps(value,indent=2)+"\n",encoding="utf8",newline="\n")
    py="runtime/python/python.exe"
    entry="skills/paperbridge-lite/scripts/entry.py"
    put(lite/"local-runtime.json",dict(python=py,layout_assets="runtime/babeldoc"))
    put(lite/"local-tools.json",dict(pdftoppm_explicit="runtime/poppler/pdftoppm.exe"))
    locks=[lite/("api_"+n+".py") for n in ("authorization","driver")]
    for lock in locks:
        data=lock.read_text(encoding="utf8")
        for key,path in [('app/"api_worker.py"',lite/"api_worker.py"),('app/"api_workflow.py"',lite/"api_workflow.py")]+([('app.parent/"'+entry+'"',app/entry)] if lock==locks[0] else []):
            data,n=re.subn(re.escape(key)+': "[a-f0-9]{64}"',key+': "'+digest(path)+'"',data)
            assert n==1
        for code,path in [('app/"local-runtime.json"',lite/"local-runtime.json"),('trial.python()',app/py),('sys._base_executable',app/py)]:
            pattern=re.escape('trial.hash_file('+code+')!="')+'[a-f0-9]{64}'
            data,n=re.subn(pattern,'trial.hash_file('+code+')!="'+(runtime['app/'+py] if path==app/py else digest(path)),data)
            assert n==1
        data,n=re.subn('PROFILE_SHA256 = "[a-f0-9]{64}"','PROFILE_SHA256 = "'+'0'*64+'"',data)
        assert n==1
        lock.write_text(data,encoding="utf8",newline="\n")
    manifest=lite/"release-c40.json"
    files={k[4:]:v for k,v in runtime.items() if k.startswith(("app/runtime/babeldoc/","app/runtime/share/fonts/")) or k.endswith(("/python.exe","/pythonw.exe","/python312.dll","/pdftotext.exe","/pdftoppm.exe"))}
    extra=[p for folder in app.iterdir() if folder.name!="runtime" for p in ([folder] if folder.is_file() else folder.rglob("*")) if p.is_file() and p!=manifest]
    allowed={app/f.relative_to(root) for f in sources}|{app/lic,app/"LICENSE",app/"THIRD_PARTY_NOTICES.md",app/"NOTICES.txt",lite/"local-runtime.json",lite/"local-tools.json"}
    allowed.add(app/"SUPPLEMENT.txt")
    allowed.update(app/"sources"/n for n in indexes)
    assert set(extra)==allowed,set(extra)^allowed
    for f in sorted(extra):
        files[f.relative_to(app).as_posix()]=digest(f)
    template=json.loads((root/"PaperBridge-Lite/release-c40.json").read_bytes())
    assert template["version"]==version and template["mode"]=="unsealed"
    put(manifest,dict(template,mode="candidate-lite",files=files))
    pin=digest(manifest)
    for f in locks:
        f.write_bytes(f.read_bytes().replace(b"0"*64,pin.encode()))
    print("release",pin,len(files),flush=True)
    return sorted(extra+[manifest])

def compile_stub(target,mode,pin,length=0,expanded=0):
    constants=out/"Build.cs"
    constants.write_text('''using System.Reflection;
[assembly:AssemblyTitle("PaperBridge-Lite")]
[assembly:AssemblyProduct("PaperBridge-Lite")]
[assembly:AssemblyVersion("5.0.0.0")]
[assembly:AssemblyInformationalVersion("%s")]
class Build {public const int MiB=%d; public const string Version="%s", Pin="%s"; public const long Size=%dL, Expanded=%dL;}
'''%(version,(sum(r[3] for r in json.loads((root/"packaging/online.lock.json").read_bytes()))+1048575)//1048576,version,pin,length,expanded),encoding="utf8")
    # Use the Roslyn compiler in the same SDK as the WPF build, targeting
    # Windows' built-in .NET Framework. No private signing key or NuGet restore.
    import os
    dot=Path(os.environ["ProgramFiles"])/"dotnet"
    env=dict(os.environ,DOTNET_CLI_HOME=str(root/"desktop/.dotnet"),DOTNET_CLI_TELEMETRY_OPTOUT="1",
             DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE="1",DOTNET_NOLOGO="1")
    sdk=subprocess.check_output([dot/"dotnet.exe","--version"],cwd=root/"desktop",text=True,env=env).strip()
    compiler=dot/"sdk"/sdk/"Roslyn/bincore/csc.dll"
    fx=Path(os.environ["SystemRoot"])/"Microsoft.NET/Framework64/v4.0.30319"
    libs="mscorlib System System.Core System.Drawing System.Windows.Forms Microsoft.CSharp System.IO.Compression System.IO.Compression.FileSystem System.Web.Extensions"
    sources=[constants,root/"packaging/Windows.cs"]
    if mode=="SETUP":
        sources.extend(root/"packaging"/f for f in ("Bootstrap.cs","Download.cs"))
    subprocess.run([dot/"dotnet.exe",compiler,"/noconfig","/nostdlib+","/deterministic+","/utf8output","/nologo",
        "/target:winexe","/platform:x64","/optimize+","/codepage:65001","/langversion:5","/warnaserror+",
        "/win32icon:"+str(root/"desktop/assets/PaperBridge.ico"),"/win32manifest:"+str(root/"desktop/app.manifest"),
        "/define:"+mode,"/out:"+str(target),*("/r:"+str(fx/(n+".dll")) for n in libs.split()),*sources],env=env,check=True)

def package(files):
    launcher=stage/"PaperBridge-Lite.exe"
    listing=stage/"files.sha256"
    listing.write_text(runtimeIndex.read_text(encoding="utf8")+"".join(digest(p)+" "+p.relative_to(stage).as_posix()+"\n" for p in files),encoding="utf8",newline="\n")
    compile_stub(launcher,"CLIENT",digest(listing))
    archive=out/"project.zip"
    with ZipFile(archive,"x",ZIP_DEFLATED) as z:
        def include(p,name):
            info=ZipInfo(name)
            info.create_system=0
            info.external_attr=0x20
            z.writestr(info,p.read_bytes(),compress_type=ZIP_DEFLATED,compresslevel=9)
        for p in [launcher,listing,*files]:
            include(p,p.relative_to(stage).as_posix())
        for item in ("obtain.py","online.lock.json"):
            include(root/"packaging"/item,".obtain/"+item)
        info=ZipInfo(".obtain/resources.zip")
        info.create_system=0
        info.external_attr=0x20
        with resources.open("rb") as src,z.open(info,"w") as dst:
            shutil.copyfileobj(src,dst)
    setup=out/(name+"-web-setup.exe")
    compile_stub(setup,"SETUP",digest(archive),archive.stat().st_size,1024*1024**2)
    with setup.open("ab") as stream,archive.open("rb") as payload:
        shutil.copyfileobj(payload,stream)
    (out/"SHA256SUMS.txt").write_text(digest(setup)+"  "+setup.name+"\n",encoding="utf8")

if __name__=="__main__":
    if not __debug__:
        raise SystemExit("Optimized Python disables required build checks")
    if out.exists() and any(out.iterdir()):
        raise SystemExit("Use an empty output directory")
    verify_resources(resources)
    package(seal())
