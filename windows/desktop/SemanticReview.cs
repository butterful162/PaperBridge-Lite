using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Text.Json;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

record ReadingFile(string Path,string Digest);
record ReviewUnit(int Number,string Key,int Page,string Source,string Target,string Label,string Hint="")
{
    public string Name=>$"核对点 {Number} · "+(Page>0?$"第 {Page} 页":"页码待定位")+" · "+Label+(string.IsNullOrEmpty(Hint)?"":" · "+Hint);
}
record ReviewPacket(string Binding,string Audit,Dictionary<string,ReadingFile> Files,ReviewUnit[] Units,bool Partial);
record ReviewProgress
{
    public string Binding="",Audit="";
    public HashSet<int> Pages=[],Checked=[];
    public bool Approved;
}
// G4 can consume a bound review decision. This is not a signature or export permission.
record ReviewDecision(string Source,string Job,string Binding,string Readback,bool Partial,bool Approved);

partial class Shell
{
    static bool Reviewable(LocalItem d)=>d.Job is {State:"complete"} or {PartialReading:not null} or {Assessment:not null};
    ReviewDecision? Decision(LocalItem d)=>d.Packet is {Audit.Length:>0} packet && d.Progress.Binding==packet.Binding
        &&d.Job is {} job ? new(d.Digest,job.Id,packet.Binding,packet.Audit,packet.Partial,d.Progress.Approved):null;
    int unitIndex;

    async Task OpenPacket(LocalItem d,bool read=false,object? correction=null)
    {
        var job=d.Job!;
        BeginLocal(correction==null?"正在核对论文和阅读版…":"正在校验修正并重新排版、回读，原文件保留…");
        try{
            var packet=await Command<ReviewPacket>(correction==null?"review":"correct",d,job,edit:correction);
            if(correction!=null)await RefreshJobs();
            if(d.Job?.Id!=job.Id||packet.Units.Length==0)throw new InvalidDataException("任务已变化，请重新打开。");
            d.Packet=packet;
            if(d.Progress.Binding!=packet.Binding){
                d.Progress=new(){Binding=packet.Binding,Audit=packet.Audit};
                SaveLocal();
            }
            current=d;
            if(correction==null)unitIndex=0;
            if(!read)view="review";
        }finally{busy=false;Draw(true);}
        if(read)ReadLocal(d,format:d.Packet.Files.Count>0?"对照":"原文");
    }
    void OpenDocument(LocalItem d)
    {
        if(Reviewable(d)&&!LocalStore.TestBuild)Act(()=>OpenPacket(d,true));
        else ReadLocal(d);
    }
    F SemanticPage()
    {
        var papers=items.Where(Reviewable).ToArray();
        if(papers.Length==0)return V(18,Header("语义审核"),Note("有可审核的译文后，可在这里对照原文、修正单元并记录人工判断。"));
        var d=current!=null&&papers.Contains(current)?current:papers[0];
        var selector=Choice(papers.Select(x=>x.Title).ToArray(),Array.IndexOf(papers,d),i=>Act(()=>OpenPacket(papers[i])));
        var heading=V(14,Header("语义审核"),Field("选择论文",selector));
        if(d.Packet is not {} packet||d!=current)
            return V(18,heading,Btn("载入核对点",()=>Act(()=>OpenPacket(d)),"review","primary",!LocalStore.TestBuild));
        var progress=d.Progress;
        unitIndex=Math.Clamp(unitIndex,0,packet.Units.Length-1);
        var u=packet.Units[unitIndex];
        int remaining=packet.Units.Count(x=>x.Target==""&&x.Key!=u.Key);
        bool pair=packet.Files.Count>0;
        bool marked=progress.Checked.Contains(u.Number);
        void Jump(int i){unitIndex=i;Draw();}
        void Mark(){
            if(marked)progress.Checked.Remove(u.Number);else progress.Checked.Add(u.Number);
            progress.Approved=false;SaveLocal();Draw(true);
        }
        void Correct(){
            string value=u.Target;
            var editor=Input(value,x=>value=x);
            editor.MaxLength=30000;editor.MinHeight=90;editor.MaxHeight=260;editor.TextWrapping=TextWrapping.Wrap;
            editor.VerticalScrollBarVisibility=ScrollBarVisibility.Auto;
            var hint=T("",13,"red");
            Modal("修正译文 · "+u.Name,V(10,T(u.Source,14),Field("中文译文 · 保留数字和花括号标记",editor),hint,
                Note($"仅替换这一单元，重新排版并回读双版，不调用模型。新版本需重新审核。"+
                    (remaining>0?$"另有 {remaining} 个单元将保留英文。":"")),
                Right(Wrap(Btn("取消",Dismiss),Btn("确认修正并排版",()=>{
                    if(string.IsNullOrWhiteSpace(value)||value.Trim()==u.Target){hint.Text="请输入修改后的译文。";return;}
                    Act(()=>OpenPacket(d,correction:new{packet.Binding,u.Key,target=value.Trim()}));
                },"check","primary")))),760,focus:editor);
        }
        void Decide(){
            if(progress.Approved){progress.Approved=false;SaveLocal();Draw(true);return;}
            Modal("记录人工语义审核",V(13,Note("请依据自己的核对结果判断译文是否通过。"+(packet.Partial?"本版包含保留英文，仅确认已译部分。":"")+"此操作不签署、不导出。"),
                Right(Wrap(Btn("返回",Dismiss),Btn("人工审核通过",()=>{progress.Approved=true;SaveLocal();Draw(true);},"check","primary")))));
        }
        fixedActions=Right(Wrap(pair?Btn("导出阅读版",()=>Act(()=>LoadExports(d)),"download"):null,Btn("修正译文",Correct,"sliders","",!Occupied&&!LocalStore.TestBuild),
            Btn(marked?"撤销已核对":"记为已核对",Mark,"check","",u.Target!=""),
            Btn(progress.Approved?"撤销审核通过":"确认语义审核",Decide,"review","primary",pair&&!LocalStore.TestBuild)));
        return V(15,heading,
            Note((pair?"双版自动回读通过":"翻译待恢复")+(packet.Partial?" · 部分翻译":"")+
                (Decision(d)?.Approved==true?" · 人工语义审核通过":" · 尚未通过人工语义审核"),progress.Approved?"green":"blue"),
            Between(T($"已查看 {progress.Pages.Count} / {d.Pages} 页   ·   已核对 {progress.Checked.Count} / {packet.Units.Length} 处",13,"muted"),
                Btn(u.Page>0?"定位到本页":"打开阅读器",()=>ReadLocal(d,Math.Max(1,u.Page),pair?"对照":"原文"),"book","link")),
            Cols((42,Ic("left","上一处",()=>Jump(Math.Max(0,unitIndex-1)))),
                (-1,Choice(packet.Units.Select(x=>(progress.Checked.Contains(x.Number)?"✓  ":"")+x.Name).ToArray(),unitIndex,Jump)),
                (42,Ic("right","下一处",()=>Jump(Math.Min(packet.Units.Length-1,unitIndex+1))))),
            Box(V(10,Heading("英文原文","file"),T(u.Source,15)),"bg",20,16,"line"),
            Box(V(10,Heading("中文译文","book"),T(u.Target==""?"本单元暂无合格译文。":u.Target,16)),"soft",20,16),
            T("核对记录可选。查看页面不会自动标为已审核。",12,"muted"));
    }
    void ReaderPoints(){
        if(current?.Packet is not {} p)return;
        var list=V(5);
        foreach(var u in p.Units)
            list.Children.Add(Btn(u.Name,()=>{Dismiss();unitIndex=u.Number-1;if(u.Page>0)Turn(u.Page);else{view="review";Draw();}},"flag","plain"));
        Modal("核对点",list);
    }
    string PageDigest(string path)=>path==current!.Path?current.Digest:current.Packet!.Files.Values.Single(x=>x.Path==path).Digest;
}
