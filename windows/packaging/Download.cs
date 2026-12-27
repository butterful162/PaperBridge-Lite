using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using Microsoft.Win32.SafeHandles;

static partial class Windows {
    static readonly CancellationTokenSource Stop=new CancellationTokenSource();
    static readonly object TransferLock=new object();
    static volatile bool committing;
    static long readyBytes;
    static int readyFiles;
    const int Attempts=3;
    static string CacheRoot {get{return Path.Combine(Local,Name+"-Setup","downloads-v1");}}

    sealed class Input {
        public readonly string Kind,Digest,FileName;
        public readonly long Length;
        public readonly Uri Url;
        public Input(object[] row){
            Kind=(string)row[0];Url=new Uri((string)row[1]);Digest=(string)row[2];
            Length=Convert.ToInt64(row[3]);FileName=Path.GetFileName(Url.LocalPath);
            Need(Allowed(Url,Url)&&Length>0&&FileName!=""&&FileName.IndexOfAny(Path.GetInvalidFileNameChars())<0
                &&System.Text.RegularExpressions.Regex.IsMatch(Digest,"^[a-f0-9]{64}$"),Broken);
        }
        public string LocalFile(string roots){
            foreach(string root in roots.Split(';'))
                foreach(string name in new[]{Digest,FileName}){
                    string file=Path.Combine(root,name);
                    if(File.Exists(file)){
                        Need(Valid(file),"文件校验失败。请重新取得 "+FileName);
                        return file;
                    }
                }
            throw new IOException("缺少文件 "+FileName);
        }
        public bool Valid(string file){
            return File.Exists(file)&&(File.GetAttributes(file)&FileAttributes.ReparsePoint)==0
                &&new FileInfo(file).Length==Length&&Hash(file)==Digest;
        }
    }
    static Input[] Inputs(string path){
        var rows=new JavaScriptSerializer().Deserialize<object[][]>(File.ReadAllText(path));
        var items=rows.Select(row=>new Input(row)).ToArray();
        Need(items.Select(x=>x.Digest).Distinct().Count()==items.Length&&items.Count(x=>x.Kind=="python")==1,Broken);
        return items;
    }
    static bool Allowed(Uri origin,Uri uri){
        if(uri.Scheme!="https"||!uri.IsDefaultPort||uri.UserInfo!="")return false;
        switch(origin.Host){
            case "api.nuget.org":return new[]{"api.nuget.org","globalcdn.nuget.org","nuget.azure.cn"}.Contains(uri.Host);
            case "huggingface.co":return uri.Host==origin.Host||uri.Host=="cas-bridge.xethub.hf.co"
                ||uri.Host.EndsWith(".cdn.hf.co",StringComparison.Ordinal)||uri.Host=="cdn-lfs.hf.co";
            case "files.pythonhosted.org":
            case "conda.anaconda.org":
            case "raw.githubusercontent.com":return uri.Host==origin.Host;
            default:return false;
        }
    }
    // Never append to a junction, symbolic link or hard-linked user file.
    [StructLayout(LayoutKind.Sequential)]
    struct FileInfoByHandle {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Created,Accessed,Written;
        public uint Volume,SizeHi,SizeLo,Links,IndexHi,IndexLo;
    }
    [DllImport("kernel32.dll",SetLastError=true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle handle,out FileInfoByHandle info);
    static void SafeCacheFile(string path){
        if(File.Exists(path))Need((File.GetAttributes(path)&FileAttributes.ReparsePoint)==0,"下载缓存不可重定向。");
    }
    sealed class Interrupted:IOException {
        public readonly int Delay;
        public Interrupted(string detail,int delay=0):base(detail){Delay=delay;}
    }
    static bool Transient(int code){
        return code==408||code==429||code==500||code==502||code==503||code==504;
    }
    static void StreamPart(Stream src,FileStream dst,long length,int code,string range,long contentLength,CancellationToken token){
        long offset=dst.Length;
        if(code==206){
            Need(offset>0,"无断点时服务器返回了分段数据。");
            if(range!="bytes "+offset+"-"+(length-1)+"/"+length||
                (contentLength>=0&&contentLength!=length-offset)){
                // Do not append a misaligned response or get stuck reusing the same offset.
                dst.SetLength(0);
                throw new Interrupted("分段范围不匹配，已舍弃断点");
            }
        }else{
            Need(code==200,"下载响应错误。");
            offset=0;
        }
        Need(contentLength<0||contentLength==length-offset,"下载长度与锁定值不一致。");
        if(offset==0)dst.SetLength(0);
        dst.Position=offset;
        var block=new byte[131072];
        while(true){
            token.ThrowIfCancellationRequested();
            int n;
            try{n=src.Read(block,0,block.Length);}
            catch(IOException){throw new Interrupted("连接中断");}
            if(n==0)break;
            Need(dst.Position+n<=length,"超过文件长度限制。");
            dst.Write(block,0,n);
        }
        if(dst.Length!=length)throw new Interrupted("文件未传完");
    }
    static void Transfer(Input item,FileStream dst,CancellationToken token){
        Uri uri=item.Url;
        for(int hop=0;hop<=5;hop++){
            token.ThrowIfCancellationRequested();
            Need(Allowed(item.Url,uri),"未批准的下载重定向。");
            var request=(HttpWebRequest)WebRequest.Create(uri);
            request.AllowAutoRedirect=false;request.Timeout=45000;request.ReadWriteTimeout=45000;
            request.UserAgent="PaperBridge-Lite/"+Build.Version;
            request.UseDefaultCredentials=false;
            request.AutomaticDecompression=DecompressionMethods.None;
            request.Headers[HttpRequestHeader.AcceptEncoding]="identity";
            if(dst.Length>0)request.AddRange(dst.Length);
            using(token.Register(request.Abort)){
                HttpWebResponse response;
                try{response=(HttpWebResponse)request.GetResponse();}
                catch(WebException e){
                    token.ThrowIfCancellationRequested();
                    using(var err=e.Response as HttpWebResponse){
                        if(err==null){
                            if(e.Status==WebExceptionStatus.TrustFailure||e.Status==WebExceptionStatus.SecureChannelFailure)
                                throw new IOException("无法验证 HTTPS 连接。");
                            throw new Interrupted(e.Status.ToString());
                        }
                        int code=(int)err.StatusCode;
                        if(code==416&&dst.Length>0){dst.SetLength(0);throw new Interrupted("服务器不支持当前断点");}
                        if(Transient(code)){
                            int seconds;
                            string after=err.Headers["Retry-After"];
                            if(!String.IsNullOrEmpty(after)&&(!Int32.TryParse(after,out seconds)||seconds>30||seconds<0))
                                throw new IOException("HTTP "+code+"，服务器要求稍后重试。");
                            throw new Interrupted("HTTP "+code,Int32.TryParse(after,out seconds)?seconds:0);
                        }
                        throw new IOException("HTTP "+code);
                    }
                }
                using(response){
                    int code=(int)response.StatusCode;
                    if(new[]{301,302,303,307,308}.Contains(code)){
                        uri=new Uri(uri,response.Headers["Location"]);continue;
                    }
                    Need(String.IsNullOrEmpty(response.ContentEncoding)||response.ContentEncoding=="identity","意外的内容编码。");
                    using(var input=response.GetResponseStream())
                        StreamPart(input,dst,item.Length,code,response.Headers["Content-Range"],response.ContentLength,token);
                    return;
                }
            }
        }
        throw new IOException("重定向次数过多。");
    }
    static bool Fetch(Input item,string dir,CancellationToken token,Action<Input,FileStream,CancellationToken> receive){
        string file=Path.Combine(dir,item.Digest),part=file+".part";
        SafeCacheFile(file);SafeCacheFile(part);
        if(item.Valid(file))return true;
        if(File.Exists(file))File.Delete(file);
        for(int attempt=1;attempt<=Attempts;attempt++){
            token.ThrowIfCancellationRequested();
            try{
                using(var dst=new FileStream(part,FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None)){
                    FileInfoByHandle info;
                    Need(GetFileInformationByHandle(dst.SafeFileHandle,out info)&&info.Links==1,"下载缓存文件非独立文件。");
                    if(dst.Length>item.Length)dst.SetLength(0);
                    if(dst.Length<item.Length)receive(item,dst,token);
                }
                token.ThrowIfCancellationRequested();
                if(!item.Valid(part)){
                    File.Delete(part);
                    throw new Interrupted("SHA-256 校验失败");
                }
                File.Move(part,file);
                return false;
            }catch(Interrupted error){
                if(attempt==Attempts)throw;
                status="第 "+(attempt+1)+" 次尝试 · "+item.Url.Host;
                if(token.WaitHandle.WaitOne(1000*Math.Max(error.Delay,attempt)))token.ThrowIfCancellationRequested();
            }
        }
        throw new IOException("重试次数已用完。");
    }
    static void DownloadAll(Input[] items,string dir,string stage){
        ServicePointManager.SecurityProtocol=SecurityProtocolType.Tls12;
        ServicePointManager.DefaultConnectionLimit=4;
        SafeDirectory(dir);
        Directory.CreateDirectory(dir);
        SafeDirectory(dir);
        long total=items.Sum(i=>i.Length);
        long missing=items.Where(i=>!i.Valid(Path.Combine(dir,i.Digest))).Sum(i=>i.Length);
        CheckSpace(dir,missing+64L*1048576+(Same(Path.GetPathRoot(stage),Path.GetPathRoot(dir))?Build.Expanded:0));
        status="正在检查下载缓存…";
        using(var group=CancellationTokenSource.CreateLinkedTokenSource(Stop.Token)){
            string failure=null;
            Parallel.ForEach(items.OrderByDescending(i=>i.Length),new ParallelOptions{MaxDegreeOfParallelism=4},item=>{
                if(group.IsCancellationRequested)return;
                try{
                    bool hit=Fetch(item,dir,group.Token,Transfer);
                    lock(TransferLock){
                        readyBytes+=item.Length;readyFiles++;
                        status=String.Format("已校验 {0}/{1}   ·   {2:F1} / {3:F1} MiB",readyFiles,items.Length,readyBytes/1048576.0,total/1048576.0);
                        if(quiet)Console.WriteLine("{0} {1} {2}",hit?"CACHED":"FETCHED",readyFiles,item.FileName);
                    }
                }catch(Exception e){
                    if(Interlocked.CompareExchange(ref failure,item.Url.Host+" / "+item.FileName+"\n"+e.Message,null)==null)
                        group.Cancel();
                }
            });
            Stop.Token.ThrowIfCancellationRequested();
            Need(failure==null,"获取依赖失败，已保留下载进度。请检查网络或稍后重新运行安装器。\n"+failure);
        }
    }
    static void ClearCache(Input[] items){
        // Only our locked, verified archives. Never recursively delete a cache directory.
        foreach(var item in items){
            string path=Path.Combine(CacheRoot,item.Digest);
            try{if(item.Valid(path))File.Delete(path);}
            catch(IOException){}catch(UnauthorizedAccessException){}
        }
    }
}
