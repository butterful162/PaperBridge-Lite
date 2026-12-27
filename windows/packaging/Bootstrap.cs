using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Windows.Forms;

static partial class Windows {
    static bool keepDownloads;
    static Input[] acquired;

    static void ExtractPython(Input input,string stage,string roots){
        status="正在校验 Python 和标准库…";
        const string prefix="app/runtime/python/";
        var files=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        foreach(var line in File.ReadLines(Path.Combine(stage,Index))){
            var path=line.Substring(65);
            if(path.StartsWith(prefix,StringComparison.Ordinal)&&!path.StartsWith(prefix+"Lib/site-packages/",StringComparison.OrdinalIgnoreCase))
                files.Add("tools/"+path.Substring(prefix.Length),line.Substring(0,64));
        }
        string dir=Path.Combine(stage,@"app\runtime\python");
        using(var z=ZipFile.OpenRead(input.LocalFile(roots))){
            foreach(var ent in z.Entries){
                Stop.Token.ThrowIfCancellationRequested();
                string expected;
                if(!files.TryGetValue(ent.FullName,out expected))continue;
                string file=Path.GetFullPath(Path.Combine(dir,ent.FullName.Substring(6)));
                Need(file.StartsWith(dir+"\\",StringComparison.OrdinalIgnoreCase),Broken);
                Directory.CreateDirectory(Path.GetDirectoryName(file));
                ent.ExtractToFile(file);
                Need(Hash(file)==expected,Broken);
                files.Remove(ent.FullName);
            }
        }
        Need(files.Count==0,"Python 组件不完整。");
    }
    static void Obtain(string stage,string cache){
        var temp=Path.Combine(stage,".obtain");
        var inputs=Inputs(Path.Combine(temp,"online.lock.json"));
        if(cache==""){
            DownloadAll(inputs,CacheRoot,stage);
            cache=CacheRoot;
            acquired=inputs;
        }
        Stop.Token.ThrowIfCancellationRequested();
        ExtractPython(inputs.Single(x=>x.Kind=="python"),stage,cache);
        status="正在本机组装桌面依赖…";
        var start=new ProcessStartInfo(Path.Combine(stage,@"app\runtime\python\python.exe"),
            "-I -S -B -X utf8 "+Quote(Path.Combine(temp,"obtain.py"))+" "+Quote(cache)){
            UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=temp,RedirectStandardOutput=true,
            StandardOutputEncoding=System.Text.Encoding.UTF8};
        string error="请检查本地文件、磁盘空间和运行库版本。";
        using(var proc=Process.Start(start)){
            using(Stop.Token.Register(delegate{
                try{if(!proc.HasExited)proc.Kill();}
                catch(InvalidOperationException){}catch(System.ComponentModel.Win32Exception){}
            })){
                string line;
                while((line=proc.StandardOutput.ReadLine())!=null){
                    if(quiet)Console.WriteLine(line);
                    if(line.StartsWith("ERROR "))error=line.Substring(6);
                    else if(line=="RESOURCES")status="正在解压字体和字符映射…";
                    else status=line=="VERIFY"?"正在核验全部安装文件…":"正在组装 "+line;
                }
                proc.WaitForExit();
            }
            Stop.Token.ThrowIfCancellationRequested();
            Need(proc.ExitCode==0,"未能组装完整运行环境。安装未生效。\n"+error);
        }
        Directory.Delete(temp,true);
    }
    static void Terms(){
        MessageBox.Show("选择联网时由本机从 NuGet、PyPI、conda-forge、GitHub 和 Hugging Face 获取依赖。各站点可见网络请求。不会向站点发送论文、账户或密钥。也可选择已有完整输入目录。\n\n"
            +"https://www.nuget.org/policies/Terms\nhttps://policies.python.org/pypi.org/Terms-of-Service/\nhttps://www.anaconda.com/legal\nhttps://docs.github.com/site-policy\nhttps://huggingface.co/terms-of-service\n\n"
            +"依赖分别适用 AGPL、GPL、FTL、OFL 等。版面模型的模型卡和文件内许可声明不一致，按 AGPL 路线审查中。请先阅读同版源码 windows/packaging/THIRD_PARTY.md，确认有权使用。系统运行库由你独立安装和更新。不同意请取消。",Name);
    }
}
