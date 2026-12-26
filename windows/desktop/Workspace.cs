using System.Globalization;
using System.Text.RegularExpressions;

namespace PaperBridge;

enum Backend { Codex, DeepSeek, Free }
// Reserved for G1+. No process, credential, authorization or export implementation in G0.
interface IBackendAdapter
{
    Backend Kind { get; }
    Task<IReadOnlyList<string>> ModelsAsync(CancellationToken token);
    Task<BackendSnapshot> ReadAsync(string backendId, CancellationToken token);
}
record BackendSnapshot(string BackendId, string Status, string Scope, string Budget,
    string? AuthorizationId, string? ReadbackId, string? DeliveryId, string[] AllowedActions);

record Options
{
    public string Name="日常精读", Model="gpt-6.2-sol", Effort="medium", Limit="2.00",
        Tokens="120000", Requests="36", Output="8192", Path="";
    public int Timeout=360,Retries;
    public string Strategy="full";
    public string ReviewLabel=>Strategy switch {"focused"=>"异常重点审校","deep"=>"精审及定修",_=>"全量模型审校"};
    public bool Api, Optimize;
    public int Dest;
    public string Engine=>Api?"DeepSeek API":"Codex CLI";
    public string Summary=>Model+" · "+(Api ? Effort=="enabled"?"思考开启 / high":"思考关闭" : Effort);
    public void Switch(bool api)
    {
        if(api==Api) return;
        Api=api;
        Model=api?"deepseek-flash":"gpt-6.2-sol";
        Effort=api?"disabled":"medium";
    }
    public static bool ValidPath(string path)=>Regex.IsMatch(path,@"^[A-Za-z]:[\\/]") &&
        !path[2..].Any(c=>c<' ' || "<>\"|?*:".Contains(c)) &&
        !path[3..].Split('/','\\').Any(x=>x==".."||x==".");
    public bool Valid=>(Dest!=2 || ValidPath(Path)) && (!Api ||
        (decimal.TryParse(Limit,NumberStyles.AllowDecimalPoint,CultureInfo.InvariantCulture,out var money) && money>0 &&
        int.TryParse(Tokens,out int t) && t>0 && int.TryParse(Requests,out int r) && r>0 &&
        int.TryParse(Output,out int o) && o is >0 and <=65536));
}

record Draft(int Id,string Title,string Size)
{
    public Options? Custom;
}
record Plan(Options Config,int Revision,int Epoch,int Batches,string Folder,decimal? Estimate,decimal? Reserve);
class Audit
{
    public HashSet<int> Pages=[], Flags=[];
    public string[] Notes=["","",""];
    public string? Confirmed;
}
class Paper(int id,string title,string size,int pages,int units,string batch)
{
    public readonly int Id=id, Pages=pages, Units=units;
    public readonly string Title=title, Size=size, Batch=batch;
    public string Ref=>"DEMO-"+Id;
    public Plan Plan=null!;
    public Options Config=>Plan.Config;
    public Plan? DemoConsent;
    public int Cycle=1, Finished, Rank, Updated, Destination;
    public string State="auth", Error="", Time="刚刚", CustomFolder="";
    public string Readback=>$"SIM-RB-{Id-2408}-{Plan.Revision}-{Cycle}";
    public string Target=>(Destination switch {1=>"原文件所在目录",2=>CustomFolder,_=>Plan.Folder}).TrimEnd('\\','/')+@"\"+Ref+@"\";
    public bool Candidates, HasSegmentEvidence;
    public Audit Audit=new();
    public List<string> Events=[], Deliveries=[];
    public List<Plan> Previous=[];
    public bool Active=>State is "run" or "layout" or "check" or "stop";
    public bool Pre=>State is "auth" or "fail" or "unbound";
    public bool Exportable=>State is "ready" or "done";
    public bool CanExport=>Exportable && Candidates && Audit.Confirmed==Readback && Audit.Flags.Count==0
        && (Destination!=2 || Options.ValidPath(CustomFolder));
}

class WorkspaceViewModel
{
    public static readonly Dictionary<string,(string Name,string Icon,string Color,string Action)> States=new(){
        ["queued"]=("排队中","serial","blue","查看队列"),["run"]=("翻译中","run","blue","任务详情"),
        ["layout"]=("排版中","file","blue","查看排版"),["check"]=("回读中","eye","blue","查看回读"),
        ["auth"]=("待授权","shield","orange","查看范围"),["unbound"]=("仅预检","lock","orange","查看范围"),
        ["review"]=("待审核","review","purple","去审核"),["ready"]=("待导出","download","blue","去导出"),
        ["hold"]=("费用未决","lock","orange","查看预算"),["stop"]=("取消中","clock","orange","查看详情"),
        ["recover"]=("可恢复","repeat","blue","离线继续"),["fail"]=("失败","alert","red","查看原因"),
        ["cancel"]=("已取消","stop","muted","查看详情"),["done"]=("已完成","ok","green","查看文件")
    };
    public List<Paper> Tasks {get;}=[];
    public List<Draft> Drafts {get;}=[];
    public List<Options> Presets {get;}=[new(),new(){Name="DeepSeek · 严格预算",Api=true,Model="deepseek-flash",
        Effort="disabled",Limit="1.00",Tokens="80000",Requests="24"}];
    public Options Batch=new();
    public int DefaultPreset, DefaultDest;
    public string DefaultPath="";
    public string Credential="已绑定";
    public int Epoch=1;
    int nextId=2408, update, batchNo, rank;
    public int PreCount=>ListFor("pre").Length;
    public int ReviewCount=>ListFor("review").Length;
    public int ReadyCount=>Tasks.Count(t=>t.State=="ready");
    public Paper? Active=>Tasks.SingleOrDefault(t=>t.Active);
    public Paper[] Queued=>Tasks.Where(t=>t.State=="queued").OrderBy(t=>t.Rank).ToArray();
    public Paper[] ListFor(string view)=>Tasks.Where(t=>view switch{
        "pre"=>t.Pre,"review"=>t.State=="review","export"=>t.Exportable,_=>true}).ToArray();
    public IEnumerable<Paper> Find(string q,int provider=0)=>Tasks.Where(t=>
        (provider==0 || t.Config.Api==(provider==2)) &&
        $"{t.Title} {t.Ref} {t.Batch}".Contains(q.Trim(),StringComparison.OrdinalIgnoreCase));

    public WorkspaceViewModel(bool demo=true)
    {
        if(!demo){Presets.Clear();Credential="未检查";return;}
        foreach(var seed in Design.Seeds)
        {
            int id=nextId++;
            var t=new Paper(id,seed.Name,seed.Size,seed.Pages,seed.Units,
                id is 2409 or 2410 or 2413?"B01":id>=2420?"B02":"S"+id);
            var c=new Options();
            c.Switch(seed.Api);
            if(id==2420) c.Limit="0.10";
            Prepare(t,c);
            t.Time=seed.Time;
            t.State=seed.Status;
            t.HasSegmentEvidence=id is 2411 or 2418 or 2417;
            if(id==2413) t.Error="版面隔离失败 · 第 6 页表格边界与正文重叠。请先核对原页。";
            if(id==2421) t.Error="资源不足 · 请释放内存后重新预检，保留低内存模式。";
            if(t.State is "recover" or "review" || t.Exportable){t.Candidates=true;t.Finished=t.Units;}
            if(t.Active) t.Finished=68;
            if(t.Exportable) t.Audit.Confirmed=t.Readback;
            if(t.State=="done") t.Deliveries.Add(t.Target);
            t.Events.Add("示例快照 · "+States[t.State].Name);
            Tasks.Add(t);
        }
    }
    public void Add(string title,string size)=>Drafts.Add(new(nextId++,title,size));
    public void SetDefault(int index)
    {
        DefaultPreset=index;
        if(Drafts.Count==0) Batch=Presets[index] with {};
    }
    public Paper? Submit()
    {
        if(Drafts.Count==0 || Drafts.Any(f=>!(f.Custom??Batch).Valid)) return null;
        var batch="N"+(++batchNo).ToString("00");
        int index=0;
        foreach(var f in Drafts)
        {
            var t=new Paper(f.Id,f.Title,f.Size,12,96,batch);
            Prepare(t,f.Custom??Batch);
            t.Events.Add("离线预检 P1");
            Tasks.Insert(index++,t);
        }
        Drafts.Clear();
        Batch=Presets[DefaultPreset] with {};
        return Tasks[0];
    }
    void Prepare(Paper t, Options options, bool unknown=false)
    {
        if(t.Plan!=null) t.Previous.Add(t.Plan);
        var c=options with {};
        var n=(int)Math.Ceiling(t.Units/(c.Api?10.0:12.0));
        var factor=n*(c.Model=="deepseek-v4-pro"?3:1)*(c.Effort=="enabled"?1.5m:1);
        string folder=c.Dest==2?c.Path:c.Dest==1||DefaultDest==1?"原文件所在目录":DefaultPath;
        t.Plan=new(c,t.Previous.Count+1,Epoch,n,folder,c.Api&&!unknown?.024m*factor:null,c.Api&&!unknown?.05m*factor:null);
        t.Destination=c.Dest;
        t.CustomFolder=c.Path;
        t.DemoConsent=null;
        t.Audit=new();
        t.Cycle=1;
        t.Finished=0;
        t.Candidates=t.HasSegmentEvidence=false;
        t.State="auth";
        t.Error="";
        if(!c.Api) return;
        if(unknown) { t.State="unbound"; t.Error="缺少有效价表，费用未知。不能授权。"; }
        else if(decimal.Parse(c.Limit,CultureInfo.InvariantCulture)<t.Plan.Reserve || int.Parse(c.Tokens)<5500*n || int.Parse(c.Requests)<2*n)
        {
            t.State="fail";
            t.Error=$"预算不足 · 至少需 ¥{t.Plan.Reserve:0.00##}、{5500*n} Token 和 {2*n} 次请求。请调整上限。";
        }
        else if(Credential!="已绑定") {t.State="unbound"; t.Error="凭据"+Credential+"，请重新绑定并预检。";}
    }
    void Change(Paper t,string state,string? note=null)
    {
        t.State=state;
        t.Time="刚刚";
        t.Updated=++update;
        t.Events.Add(note??States[state].Name);
    }
    public void Recheck(Paper t,Options c,bool? unknown=null)
    {
        if(!(t.Pre||t.State=="cancel") || !c.Valid) return;
        Prepare(t,c,unknown??(t.Config.Api && t.Plan.Estimate==null));
        Change(t,t.State,"重新预检 P"+t.Plan.Revision+" · 旧授权失效");
    }
    public void SetCredential(string value)
    {
        if(Credential==value) return;
        Credential=value; Epoch++;
        foreach(var t in Tasks.Where(t=>t.Config.Api && t.State is "queued" or "auth" or "unbound"))
        {
            t.DemoConsent=null;
            t.Error="凭据状态或代次已改变。请重新预检。";
            Change(t,"unbound",t.Error);
        }
    }
    bool Fresh(Paper t)=>!t.Config.Api || (Credential=="已绑定" && t.Plan.Epoch==Epoch && t.Plan.Reserve!=null);
    public bool Busy=>Active!=null || Queued.Length!=0;
    public string ConfirmLabel=>Busy?"确认并加入队列":"确认并开始翻译";
    public void Confirm(Paper t,Plan plan)
    {
        if(t.State!="auth" || !ReferenceEquals(t.Plan,plan) || !Fresh(t)) return;
        bool wait=Busy;
        t.DemoConsent=plan;
        t.Rank=++rank;
        Change(t,"queued","本篇模拟确认 P"+plan.Revision);
        if(!wait) Start(t);
    }
    public void Move(Paper t,int delta)
    {
        var list=Queued;
        int i=Array.IndexOf(list,t), j=i+delta;
        if(i>=0 && j>=0 && j<list.Length) (t.Rank,list[j].Rank)=(list[j].Rank,t.Rank);
    }
    public void Start(Paper t,bool finishPlaceholder=false)
    {
        if(Queued.FirstOrDefault()!=t || !Fresh(t) || !ReferenceEquals(t.DemoConsent,t.Plan)) return;
        if(finishPlaceholder && Active is { Id:2408,State:"run" } seed && seed.Plan.Revision==1)
        { Advance(seed);Advance(seed);Advance(seed); }
        if(Active!=null) return;
        t.Finished=(int)(t.Units*.62);
        Change(t,"run");
    }
    public void Advance(Paper t)
    {
        switch(t.State)
        {
            case "run": t.Finished=t.Units; t.Candidates=true; Change(t,"layout"); break;
            case "layout" when t.Candidates: Change(t,"check");break;
            case "check" when t.Candidates: Change(t,"review","回读完成 · "+t.Readback);break;
            case "stop": Change(t,"cancel","已收到模拟取消回执");break;
        }
    }
    public void Cancel(Paper t)
    {
        if(t.State is not ("queued" or "run")) return;
        t.DemoConsent=null;
        Change(t,t.State=="queued"?"cancel":"stop");
    }
    public void Interrupt(Paper t)
    {
        if(t.State=="layout") Change(t,"recover","排版失败 · 候选齐备");
        else if(t.State=="run" && t.Config.Api) Change(t,"hold","费用未知，冻结派发");
    }
    public void Settle(Paper t)
    {
        if(t.State!="hold") return;
        t.Candidates=true;t.Finished=t.Units;
        Change(t,"recover","模拟核账完毕 · 候选齐备");
    }
    public void Resume(Paper t)
    {
        if(t.State!="recover" || !t.Candidates || Busy) return;
        t.Cycle++;
        t.Audit=new();
        Change(t,"layout","离线继续 · 第 "+t.Cycle+" 轮");
    }
    public void Review(Paper t,string readback,bool checkedByUser)
    {
        if(t.State!="review" || !checkedByUser || !t.Candidates || t.Audit.Flags.Count>0 || t.Readback!=readback) return;
        t.Audit.Confirmed=readback;
        Change(t,"ready","本篇集中确认 · "+readback);
    }
    public void Deliver(Paper t,string readback,string target)
    {
        if(!t.CanExport || t.Readback!=readback || target!=t.Target) return;
        t.Deliveries.Add(target);
        Change(t,"done","模拟交付 · "+readback);
    }
}
