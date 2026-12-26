using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Windows;
using System.Windows.Controls;

namespace PaperBridge;

record Capability(bool Api,string Model,string[] Efforts,int Output);
record Catalog(Capability[] Models,string Model,string Effort);
record Evidence(string Id,string Sha256);
record LocalItem(string Path,string Digest,long Bytes,int Pages,string Title,string Author,string Thumbnail)
{
    public ReviewProgress Progress=new();
    [JsonIgnore] public ReviewPacket? Packet;
    public Options? Custom;
    public int Revision;
    public List<Evidence> History=[];
    public Evidence? Active;
    public string Problem="";
    [JsonIgnore] public JsonElement? Report;
    [JsonIgnore] public Job? Job;
    public string Status=>Job is {State:"review"}?"正式计划待确认":Job is {State:not ("review" or "expired")} j?j.Label:Problem!=""?"预检失败":Report is not {} r?Revision>0?"需重新预检":"待预检":
        r.GetProperty("state").GetString() switch{"auth"=>"待本人授权","unbound"=>"仅预检 · 未绑定",_=>"预检失败"};
    public bool Matches(string q)=>$"{Title} {Author} {Path} {Digest} {Active?.Id}".Contains(q.Trim(),StringComparison.OrdinalIgnoreCase);
    public object Request(Options batch)
    {
        var c=Custom??batch;
        return new {Path,Digest,c.Api,c.Model,c.Effort,c.Strategy,c.Timeout,c.Retries,c.Limit,c.Tokens,c.Output,c.Requests,c.Optimize,Revision=Math.Max(1,Revision)};
    }
}

record LocalStore(List<LocalItem> Items,Options Batch,List<Options> Presets,int DefaultPreset,bool Dark)
{
    public List<ExportEntry> Exports {get;init;}=[];
    public string ExportFolder {get;init;}="";
    public static readonly string Desktop=Path.GetFullPath(Path.Combine(AppContext.BaseDirectory,@"..\..\.."));
    public static bool TestBuild=>false;
    public static readonly string Data=Path.Combine(Environment.GetEnvironmentVariable("PAPERBRIDGE_USER_ROOT")??Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"PaperBridge-Lite"),"desktop");
    static readonly JsonSerializerOptions Json=new(){IncludeFields=true,IgnoreReadOnlyProperties=true,PropertyNamingPolicy=JsonNamingPolicy.CamelCase};
    public static string FileName(string? folder)
    {
        string name=folder==null?"workspace":Path.GetFileName(Path.GetFileName(folder)=="restore"?Path.GetDirectoryName(folder):folder)!;
        return Path.Combine(Data,name+".json");
    }
    public static LocalStore? Read(string file)
    {
        if(!File.Exists(file))return null;
        if(File.GetAttributes(file).HasFlag(FileAttributes.ReparsePoint))throw new IOException();
        return JsonSerializer.Deserialize<LocalStore>(File.ReadAllBytes(file),Json)??throw new InvalidDataException();
    }
    public void Write(string file)
    {
        if(File.GetAttributes(Data).HasFlag(FileAttributes.ReparsePoint))throw new IOException();
        string temp=file+"."+Guid.NewGuid().ToString("N");
        using(var stream=new FileStream(temp,FileMode.CreateNew))JsonSerializer.Serialize(stream,this,Json);
        File.Move(temp,file,true);
    }
    public static async Task<T> Call<T>(object request,Action<string>? stage=null,bool business=false,bool fixture=false)
    {
        var start=new ProcessStartInfo(PdfPage.Python){
            UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=Desktop,RedirectStandardInput=true,
            RedirectStandardOutput=true,RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,
            StandardInputEncoding=new UTF8Encoding(false),ArgumentList={"-I","-B","-X","utf8",Path.Combine(Desktop,"g1_preflight.py")}
        };
        if(business){
            start.ArgumentList.RemoveAt(start.ArgumentList.Count-1);
            if(TestBuild)start.ArgumentList.Add(Path.Combine(Desktop,fixture?"tests/g4_fixture.py":"g2_offline.py"));
            else{
                var root=Path.GetFullPath(Path.Combine(AppContext.BaseDirectory,@"..\..\..\.."));
                start.WorkingDirectory=root;
                start.ArgumentList.Add(Path.Combine(root,@"skills\paperbridge-lite\scripts\entry.py"));
                start.ArgumentList.Add("gui");
            }
        }
        foreach(var key in start.Environment.Keys.ToArray()){
            if(key.ToUpperInvariant() is "SYSTEMROOT" or "WINDIR" or "TEMP" or "TMP" or "SYSTEMDRIVE")continue;
            if(business && !TestBuild && key.ToUpperInvariant() is "PATH" or "USERPROFILE" or "LOCALAPPDATA" or "APPDATA" or "PROGRAMDATA" or "PROGRAMFILES")continue;
            start.Environment.Remove(key);
        }
        start.Environment["PAPERBRIDGE_SUPERVISED_RESOURCE_MODE"]="low-memory";
        start.Environment["PAPERBRIDGE_GUI_TREE_MIB"]=MemoryMode.Session.Active.ToString();
        // Reapply the supervisor's single-worker policy after clearing inherited variables.
        if(business){
            start.Environment["OMP_NUM_THREADS"]="1";
            start.Environment["OPENBLAS_NUM_THREADS"]="1";
        }else{
        start.Environment["PATH"]=Environment.SystemDirectory;
        start.Environment["TEMP"]=start.Environment["TMP"]=Data;
        start.Environment["HOME"]=start.Environment["USERPROFILE"]=Data;
        }
        using var p=Process.Start(start)??throw new IOException();
        var errors=p.StandardError.BaseStream.CopyToAsync(Stream.Null);
        await p.StandardInput.WriteAsync(JsonSerializer.Serialize(request,new JsonSerializerOptions(Json){IgnoreReadOnlyProperties=false}));
        p.StandardInput.Close();
        string? result=null,error=null;
        while(await p.StandardOutput.ReadLineAsync() is {} line){
            if(line.StartsWith("STAGE "))stage?.Invoke(line[6..]);
            if(line.StartsWith("RESULT "))result=line[7..];
            if(line.StartsWith("ERROR "))error=line[6..];
        }
        await Task.WhenAll(errors,p.WaitForExitAsync());
        if(p.ExitCode!=0 || result==null)throw new InvalidDataException(error??"本地预检进程未完成。");
        return JsonSerializer.Deserialize<T>(result,Json)??throw new InvalidDataException();
    }
}

partial class Shell
{
    const string Changed="来源已变更或丢失，请移出后重新导入。";
    readonly string stateFile;
    List<LocalItem> items=[];
    LocalItem? current;
    bool ready,busy;
    Task pending=Task.CompletedTask;
    Catalog catalog=new([],"","high");
    TextBlock stage=new();
    string saveError="";
    Capability? CapabilityFor(Options c)=>catalog.Models.FirstOrDefault(m=>m.Api==c.Api&&m.Model==c.Model);
    bool ValidLocal(Options c)=>CapabilityFor(c) is {} cap && cap.Efforts.Contains(c.Effort)
        && (c with {Requests=c.Requests==""?"1":c.Requests}).Valid;
    void SetBackend(Options c,bool api)
    {
        c.Api=api;
        var cap=catalog.Models.FirstOrDefault(m=>m.Api==api && (api||m.Model==catalog.Model))??catalog.Models.FirstOrDefault(m=>m.Api==api);
        c.Model=cap?.Model??"";
        if(api)c.Retries=0;
        if(api&&c.Strategy=="focused")c.Strategy="full";
        c.Effort=api?"enabled":catalog.Effort;
        if(cap!=null&&!cap.Efforts.Contains(c.Effort))c.Effort=cap.Efforts[0];
    }
    void SetPreset(int index)
    {
        if(demo){vm.SetDefault(index);return;}
        vm.DefaultPreset=index;
        if(!items.Any(d=>d.Revision==0))vm.Batch=vm.Presets[index] with {};
        SaveLocal();
    }
    void SaveLocal()
    {
        if(!ready)return;
        try{
            new LocalStore(items,vm.Batch,vm.Presets,vm.DefaultPreset,dark){Exports=exports,ExportFolder=exportFolder}.Write(stateFile);
            saveError="";
        }catch(Exception){saveError="本地配置保存失败，请检查用户目录可用空间和权限。";}
    }
    void ShowStage()
    {
        host.Children.Clear();
        stage=T(stage.Text,15,"title",true);
        var panel=Box(V(15,Heading("本地零模型预检","shield"),stage,Note(MemoryMode.Current + " · 串行处理，不发送论文。请等待当前操作结束后关闭窗口。")),"soft",25,25);
        panel.VerticalAlignment=VerticalAlignment.Center;
        host.Children.Add(Wide(Center(panel),540));
    }
    void BeginLocal(string text)
    {
        Dismiss();renderCancel?.Cancel();busy=true;Theme();stage=T(text,15,"title",true);ShowStage();
    }
    static string Explain(Exception e)=>e is InvalidDataException?e.Message:"本地读取失败，请检查文件和运行环境。";
    async Task Reload(LocalItem d)
    {
        try{
            var report=await LocalStore.Call<JsonElement>(new{action="restore",config=d.Request(vm.Batch),@ref=d.Active});
            if(d.Active!=null){d.Report=report;d.Problem="";}
        }catch(Exception e){d.Report=null;d.Problem=Explain(e);}
    }
    async Task RestoreLocal()
    {
        BeginLocal("正在读取本机能力表和已保存的来源引用…");
        try{
            catalog=await LocalStore.Call<Catalog>(new{action="catalog"});
            if(LocalStore.Read(stateFile) is {} saved){
                if(saved.Presets.Count<=saved.DefaultPreset||saved.DefaultPreset<0)throw new InvalidDataException();
                vm.Batch=saved.Batch;vm.DefaultPreset=saved.DefaultPreset;vm.Presets.AddRange(saved.Presets);
                dark=saved.Dark;items=saved.Items;
                exports=saved.Exports;
                if(saved.ExportFolder!="")exportFolder=saved.ExportFolder;
                foreach(var d in items){stage.Text="核对来源与证据 · "+d.Title;await Reload(d);}
            }else{
                vm.Batch=new(){Requests="",Path=""};
                SetBackend(vm.Batch,false);
                vm.Presets.Add(vm.Batch with {});
                var api=vm.Batch with {Name="DeepSeek · 单篇预算"};
                SetBackend(api,true);vm.Presets.Add(api);
            }
            edit=vm.Presets[0] with {};current=items.FirstOrDefault();ready=true;
            await RefreshJobs(true);
            if(!LocalStore.TestBuild){
                stage.Text="检测 Codex CLI 与本机账户…";
                try{await RefreshAccounts();}
                catch{accountNote="无法检测后端。请检查 CLI 路径或使用 DeepSeek，再点击检查状态。";}
            }
        }catch(Exception){saveError="无法读取本机能力表或本地工作区。原文件已保留，请检查环境后重新启动。";}
        busy=false;Draw();
    }
    void InvalidateSource(LocalItem d){d.Report=null;d.Problem=Changed;SaveLocal();}
    async Task ImportLocal(string[] files)
    {
        if(!ready||busy)return;
        BeginLocal("读取 PDF");
        List<string> errors=[];
        foreach(string path in files){
            stage.Text="读取文件信息及首页 · "+Path.GetFileName(path);
            try{
                var d=await LocalStore.Call<LocalItem>(new{action="inspect",path});
                if(items.FirstOrDefault(x=>x.Digest==d.Digest) is {} same){
                    errors.Add($"{Path.GetFileName(path)} 与《{same.Title}》内容重复 · {same.Digest[..12]}");continue;
                }
                foreach(var prior in items.Where(x=>x.Path.Equals(d.Path,StringComparison.OrdinalIgnoreCase)))InvalidateSource(prior);
                items.Add(d);current=d;
            }catch(Exception e){errors.Add(Path.GetFileName(path)+" · "+Explain(e));}
        }
        importNote=string.Join("\n",errors);busy=false;SaveLocal();Go("new");
    }
    async Task PrepareLocal(LocalItem[] batch)
    {
        if(!ready||busy||batch.Length==0)return;
        if(batch.Any(Locked)){Info("当前任务已锁定，请先核对执行状态。");return;}
        BeginLocal("核对本篇参数…");
        foreach(var d in batch){
            current=d;
            d.Custom=(d.Custom??vm.Batch) with {};
            d.Packet=null;d.Progress=new();d.Job=null;d.Revision++;d.Active=null;d.Report=null;d.Problem="";SaveLocal();
            string prefix=$"{Array.IndexOf(batch,d)+1} / {batch.Length} · {d.Title}\n";
            stage.Text=prefix+"核对来源、模型和配置";
            try{
                d.Active=await LocalStore.Call<Evidence>(new{action="prepare",config=d.Request(vm.Batch)},s=>stage.Text=prefix+s);
                d.History.Add(d.Active);
                await Reload(d);
            }catch(Exception e){d.Problem=Explain(e);}
            SaveLocal();
        }
        current=batch[0];busy=false;Go("pre");
    }
}
