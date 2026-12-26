"""Exercise original entry scripts with a process-local empty LocalAppData fixture."""
import ctypes
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory

app=Path(sys.executable).resolve().parents[2]
if len(sys.argv)==3:
    local,role=sys.argv[1:]
    shell=ctypes.windll.shell32
    original=shell.SHGetFolderPathW
    def known(hwnd,csidl,token,flags,buffer):
        if csidl==28:
            buffer.value=local
            return 0
        return original(hwnd,csidl,token,flags,buffer)
    shell.SHGetFolderPathW=known
    script=app/"PaperBridge-Lite"/(role+".py")
    sys.argv=[str(script),"--check-release"]
    runpy.run_path(str(script),run_name="__main__")
    raise AssertionError("release command returned unexpectedly")

for role,flags in (("api_workflow",[]),("api_worker",["-S"])):
    with TemporaryDirectory() as temp:
        profile=Path(temp)/"PaperBridge-Lite"
        assert not profile.exists()
        cmd=[sys.executable,"-I","-B",*flags,"-X","utf8",str(Path(__file__).resolve()),temp,role]
        result=subprocess.run(cmd,capture_output=True)
        assert result.returncode==0 and result.stdout.count(b"verified")==2,(result.stdout,result.stderr)
        assert sorted(p.name for p in profile.iterdir())==["home","work"]
        assert not list((profile/"work").iterdir())
        print("PASS first use before GUI",role,flags,"both locks, empty work and home")
        (profile/"home").rmdir()
        (profile/"home").write_text("invalid")
        result=subprocess.run(cmd,capture_output=True)
        assert result.returncode and result.stdout.count(b"rejected")==2,(result.stdout,result.stderr)
        print("PASS invalid home rejected by both locks",role)
