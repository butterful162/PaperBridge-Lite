using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Windows.Forms;

static partial class Windows {
    const string PyFile="python.3.12.10.nupkg";
    const string PyHash="0eb85c2dfccccf1b17352de4c397f69194035b7d37149eacc16f1147d93de3b8";
    static void Prerequisites(){
        string ucrt=Path.Combine(Environment.SystemDirectory,"ucrtbase.dll");
        Need(File.Exists(ucrt)&&FileVersionInfo.GetVersionInfo(ucrt).FileBuildPart>=20348,
             "当前系统 UCRT 版本不足。需要系统 ucrtbase.dll 10.0.20348.0 或更新版，请使用受支持的 Windows 并通过 Windows 更新维护。");
        foreach(var name in new[]{"msvcp140.dll","vcruntime140.dll","vcruntime140_1.dll","concrt140.dll","vcomp140.dll"}){
            string file=Path.Combine(Environment.SystemDirectory,name);
            Version version;
            Need(File.Exists(file)&&Version.TryParse(FileVersionInfo.GetVersionInfo(file).ProductVersion,out version)
                &&version>=new Version(14,44,35208),
                "请先从微软安装或更新 Visual C++ v14 x64 运行库，然后重新启动安装器。\nhttps://aka.ms/vc14/vc_redist.x64.exe");
        }
    }
    static void Obtain(string stage,string cache){
        var temp=Path.Combine(stage,".obtain");
        var pkg=Path.Combine(temp,PyFile);
        status="正在获取并验证 Python 3.12.10…";
        if(cache!=""){
            File.Copy(Path.Combine(cache.Split(';')[0],PyFile),pkg);
        }else{
            var uri=new Uri("https://api.nuget.org/v3-flatcontainer/python/3.12.10/"+PyFile);
            ServicePointManager.SecurityProtocol=SecurityProtocolType.Tls12;
            for(int hop=0;;hop++){
                Need(hop<=3&&uri.Scheme=="https"&&uri.IsDefaultPort&&uri.UserInfo==""&&
                    new[]{"api.nuget.org","globalcdn.nuget.org","nuget.azure.cn"}.Contains(uri.Host),"NuGet 重定向异常。");
                var req=(HttpWebRequest)WebRequest.Create(uri);
                req.AllowAutoRedirect=false;
                using(var r=(HttpWebResponse)req.GetResponse()){
                    if(new[]{301,302,303,307,308}.Contains((int)r.StatusCode)){
                        uri=new Uri(uri,r.Headers["Location"]);continue;
                    }
                    Need(r.StatusCode==HttpStatusCode.OK&&(r.ContentLength<0||r.ContentLength==14515433),"NuGet 响应异常。");
                    using(var dst=File.Open(pkg,FileMode.CreateNew)){
                        var input=r.GetResponseStream();
                        byte[] block=new byte[131072];int n;
                        while((n=input.Read(block,0,block.Length))>0){
                            Need(dst.Length+n<=14515433,"NuGet 文件过大。");
                            dst.Write(block,0,n);
                        }
                        Need(dst.Length==14515433,"NuGet 文件不完整。");
                    }
                    break;
                }
            }
        }
        Need(Hash(pkg)==PyHash,"Python 下载校验失败。");
        using(var z=ZipFile.OpenRead(pkg)){
            foreach(var ent in z.Entries){
                if(!ent.FullName.StartsWith("tools/",StringComparison.Ordinal)||ent.Name==""||
                   ent.FullName.StartsWith("tools/Lib/site-packages/",StringComparison.OrdinalIgnoreCase))continue;
                var file=Path.GetFullPath(Path.Combine(temp,ent.FullName));
                Need(file.StartsWith(temp+"\\tools\\",StringComparison.OrdinalIgnoreCase),Broken);
                Directory.CreateDirectory(Path.GetDirectoryName(file));
                ent.ExtractToFile(file);
            }
        }
        status="正在获取并核验依赖…";
        var start=new ProcessStartInfo(Path.Combine(temp,@"tools\python.exe"),
            "-I -S -B -X utf8 "+Quote(Path.Combine(temp,"obtain.py"))+" "+Quote(cache)){
            UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=temp,RedirectStandardOutput=true,
            StandardOutputEncoding=System.Text.Encoding.UTF8};
        string error="请检查网络、磁盘空间和依赖版本。";
        using(var proc=Process.Start(start)){
            string line;
            while((line=proc.StandardOutput.ReadLine())!=null){
                if(quiet)Console.WriteLine(line);
                if(line.StartsWith("ERROR "))error=line.Substring(6);
                else status=line=="VERIFY"?"正在核验安装文件…":"已处理依赖 "+line;
            }
            proc.WaitForExit();
            Need(proc.ExitCode==0,"未能组装完整运行环境，安装未生效。\n"+error);
        }
        Directory.Delete(temp,true);
    }
    static void Terms(){
        MessageBox.Show("从 NuGet、PyPI、微软、conda-forge、GitHub、Hugging Face 和 OpenAI 获取锁定文件。各站点可见网络请求。不会发送论文或密钥。\n\nhttps://www.anaconda.com/legal\nhttps://www.nuget.org/policies/Terms\nhttps://dotnet.microsoft.com/platform/legal\nhttps://huggingface.co/terms-of-service\n\n详见同版源码 windows/packaging/THIRD_PARTY.md。不同意可关闭安装器。",Name);
    }
}
