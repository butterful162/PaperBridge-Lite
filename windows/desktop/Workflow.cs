using System.Windows;
using System.Windows.Controls;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

partial class Shell
{
    static string Money(decimal? amount)=>amount.HasValue?$"¥{amount:0.00####}":"未知";
    F Split(F left,F right)
    {
        var list=Scroll(left);
        list.MaxHeight=Narrow?220:Math.Max(375,host.ActualHeight-200);
        list.VerticalAlignment=VerticalAlignment.Top;
        return Narrow?V(16,list,Rule(),right):Cols((Math.Clamp(Area*.28,244,355),Space(list,0,0,16)),
            (1,new Border{Background=B("line")}),(-1,Space(right,Area<960?20:32)));
    }
    F Master()
    {
        var list=vm.ListFor(view);
        var header=Header(routes[view].name,view switch{
            "pre"=>Btn("添加论文",()=>Go("new"),"plus"),
            "review" when list.Length>0=>Btn("逐页核对双版",()=>ReviewTab("逐页审核"),"book"),
            "export"=>Btn("历史记录",()=>Go("history"),"history"),_=>null},
            view=="pre"?"零模型预检":view=="review"?list.Length+" 篇待处理":"");
        if(list.Length==0) return V(20,header,Note("当前没有可处理的论文。"),Center(Btn("返回队列",()=>Go("queue"),"list")));
        if(!list.Contains(selected)) selected=list[0];
        var p=selected!;
        var left=V(5,Between(T(view=="pre"?"待处理论文 · 全部批次":view=="review"?"审核队列":"可导出与已导出",13,"muted"),T(list.Length+" 篇",13,"muted")));
        foreach(var t in list) left.Children.Add(RowButton(t,()=>Go(view,t),p==t));
        if(view=="review"){
            left.Children.Add(Space(T("本篇核对位置                     3 处",13,"muted"),0,15,0,7));
            for(int k=0;k<3;k++){
                int n=k;var item=Issues[n];
                var btn=Clickable(Cols((34,Center(Box(T((n+1).ToString(),13,"blue"),"selected",7,1,radius:13))),
                    (-1,V(4,T(item.Name,13,"title",true),T($"第 {item.Page} 页 · "+(p.Audit.Flags.Contains(n)?"已标记异常":n==1?"重点核对":"建议通过"),12,"muted")))),
                    ()=>Evidence(n),item.Name,tab=="逐项证据"&&issue==n?"hint":"clear",height:64);
                btn.HorizontalContentAlignment=HorizontalAlignment.Stretch;left.Children.Add(btn);
            }
        }
        return V(20,header,Split(left,view=="pre"?Preflight(p):view=="review"?ReviewPage(p):ExportPage(p)));
    }
    F Scope(Paper p)=>V(12,Pair("翻译范围",$"第 1–{p.Pages-2} 页正文、图表题注及必要上下文"),
        Pair("翻译单元",$"{p.Units} 单元 · {p.Plan.Batches} 批 · 10 处题注（示例）"),
        Pair("保护区域",$"公式、表格主体、插图和参考文献（第 {p.Pages-1}–{p.Pages} 页）"),
        Pair("本篇估算",p.Config.Api?$"{Money(p.Plan.Estimate)} / 最大预留 {Money(p.Plan.Reserve)}":
            $"预计 {2*p.Plan.Batches} 次派发 · 最多 {4*p.Plan.Batches} 次"),
        p.Config.Api?Pair("单次输出 / 凭据",$"{p.Config.Output} Token · 模拟槽 02 / 第 {p.Plan.Epoch} 代"):null,
        Pair("资源与输出","LOW_MEMORY · "+p.Plan.Folder));
    F Preflight(Paper p)
    {
        var batch=vm.Tasks.Where(t=>t.Batch==p.Batch).ToArray();
        var api=batch.Where(t=>t.Config.Api).ToList();
        string Sum(Func<Paper,decimal?> field)=>api.Count==0?"不适用":(api.Any(t=>field(t)==null)?"未知 · 已知 ":"")+Money(api.Sum(field));
        var summary=Box(V(6,T($"批次 {p.Batch}   ·   {batch.Length} 篇",14,"title",true),
            T($"DeepSeek {api.Count} 篇   ·   Codex CLI {batch.Length-api.Count} 篇（派发单列）",12,"muted"),
            T("预计费用   "+Sum(t=>t.Plan.Estimate)+"       最大预留   "+Sum(t=>t.Plan.Reserve),14,"blue",true)),"hint",15,12);
        return V(16,summary,T("按各篇最新计划汇总，含已进入后续阶段的任务。仅为演示金额。",12,"muted"),
            Between(Snapshot(p),State(p)),Rule(),Heading("范围边界","book"),Scope(p),Rule(),Heading("预算与派发限制","shield"),
            Pair("凭据与用量",p.Config.Api?vm.Credential+" · "+p.Config.Requests+" 次请求上限":"本地 CLI 会话 · 无人民币估算"),
            Note(p.Error==""?"预检不会派发翻译。修改配置或重新预检后，旧确认失效。":p.Error,p.Error==""?"blue":"orange"),
            Right(Wrap(ReaderLink(p,"查看原文",p.Id==2413?6:1,"原文","book"),
                Btn("调整配置",()=>EditOne(null,p),"sliders"),
                p.Config.Api?Btn(p.Plan.Estimate==null?"恢复演示价表":"模拟缺少价表",()=>{vm.Recheck(p,p.Config,p.Plan.Estimate!=null);Draw();},"","plain"):null,
                p.State=="auth"?Btn("核对并授权",()=>Authorize(p),"shield","primary"):
                Btn("重新预检",()=>{vm.Recheck(p,p.Config);Draw();},"repeat","primary"))));
    }
    void Authorize(Paper p)
    {
        var plan=p.Plan;
        Modal("本人授权 · 仅当前论文",V(15,Snapshot(p),Rule(),Scope(p),Note("仅模拟本篇确认，不发送内容，不产生费用。"),
            Right(H(8,Btn("返回核对",Dismiss),Btn(vm.ConfirmLabel,()=>{
                if(p==selected && p.State=="auth"){vm.Confirm(p,plan);Step(p);}
            },"check","primary")))));
    }

    static readonly (int Page,string Name,string En,string Zh,string Why,string[] Axes)[] Issues=[
        (4,"相对位置的指代","The context branch preserves the relative position of neighboring instances.",
        "上下文分支保留了相邻实例之间的相对位置。","主语为上下文分支，保留的是相邻实例的相对位置。",
        ["无数值替换，实例关系保留","不适用，原文不含比较或单位","preserves 对应“保留”，方向一致","两处标注均位于图上方，未见截断","相邻实例之间的相对位置指代清楚"]),
        (6,"归一化维度与否定关系","The weights are normalized across scales, not across spatial locations.",
        "权重沿尺度维度归一化，而非沿空间位置归一化。","跨尺度归一化，否定项为空间位置。",
        ["权重与下方公式对应","not across 保留为“而非”","归一化沿尺度维度，未倒置条件","否定短语完整","术语连贯"]),
        (8,"输出单元的对应范围","Each output cell corresponds to a small region in the original image.",
        "每个输出单元都对应于原图中的一个小区域。","每个输出单元对应原图中的一个小区域。",
        ["each 与“每个”对应","不适用，无比较级或计量单位","从输出单元指向原图","四处均未跨栏丢字","单元与上下文称谓一致"])];
    void ReviewTab(string value){Dismiss();tab=value;Draw();}
    void Evidence(int n){issue=n;ReviewTab("逐项证据");}
    F ReviewPage(Paper p)
    {
        var tabs=Wrap(new[]{"审核摘要","逐项证据","逐页审核","异常与提示"}.Select(s=>Tab(s,tab==s,()=>ReviewTab(s))).ToArray());
        var body=V(12,Snapshot(p),tabs,Rule());
        var a=p.Audit;
        bool blocked=a.Flags.Count>0;
        string heading=p.HasSegmentEvidence?"M03 · Codex 辅助审核草稿":"代理辅助核对摘要";
        var sign=Btn(blocked?"处理异常":"本人集中确认",()=>{if(blocked)ReviewTab("异常与提示");else Sign(p);},"shield","primary");
        if(tab=="逐页审核"){
            body.Children.Add(Note("逐页核对双版中的正文、公式、图表、题注、链接、可提取文本和双语对应。左侧为可选笔记。"));
            var count=T("",13,"muted");
            void Counter()=>count.Text=$"{a.Pages.Count} / {p.Pages} 页已记录";
            Counter();body.Children.Add(Between(T("逐页实物审核",15,"title",true),count));
            for(int k=1;k<=p.Pages;k++){
                int n=k;
                var check=new CheckBox{Content=$"第 {n} 页 · 核对笔记",Foreground=B("text"),IsChecked=a.Pages.Contains(n),VerticalAlignment=VerticalAlignment.Center};
                check.Checked+=(_,_)=>{a.Pages.Add(n);Counter();};
                check.Unchecked+=(_,_)=>{a.Pages.Remove(n);Counter();};
                Button Link(string label,string mode)=>ReaderLink(p,label,n,mode,mode=="对照"?"eye":"book","link");
                body.Children.Add(V(8,Between(check,H(6,Link("双语版","双语版"),Link("对照","对照"))),Rule()));
            }
            body.Children.Add(Right(sign));
        } else if(tab=="逐项证据"){
            int n=issue;
            var item=Issues[n];
            var marked=a.Flags.Contains(n);
            void Flag(){if(marked)a.Flags.Remove(n);else a.Flags.Add(n);Draw(true);}
            var axisLabels=new[]{"公式 / 数值","比较 / 否定","因果 / 方向","图形 / 版面","中文自然度"};
            body.Children.Add(V(12,T(item.Name+" · 第 "+item.Page+" 页",16,"title",true),Pair("原文",item.En),Pair("终稿",item.Zh),
                Pair("位置与角色","正文首段 · "+item.Why),Heading("五轴依据","review"),
                V(7,item.Axes.Select((s,i)=>Pair(axisLabels[i],s)).ToArray()),
                Wrap(ProofButton(p,n),ReaderLink(p,"定位第 "+item.Page+" 页",item.Page,"对照","book")),
                Field("人工补充（可选）",Input(a.Notes[n],s=>a.Notes[n]=s)),
                Right(Wrap(Btn(marked?"解除本人标记":"标记异常",()=>{
                    if(!marked) Flag();else Modal("核对本人标记",V(12,T(item.Zh),Note("仅解除个人标记，真实回读阻断由后端裁决。"),Btn("确认解除",Flag)));
                },"flag","danger"),Btn("返回审核摘要",()=>ReviewTab("审核摘要"),"back")))));
        } else {
            bool summary=tab=="审核摘要";
            if(summary) body.Children.Add(V(6,Between(T(heading,16,"title",true),T("尚未确认 · 模拟",12,"orange",true)),
                T("3 处 · 15 个维度    13 项吻合，2 项不适用。独立回读与术语报告齐备。",13,"muted")));
            body.Children.Add(Note(blocked?"有 "+a.Flags.Count+" 处本人标记的阻断项，请先处理。":"待确认提示 1 处 · 第 6 页“而非”保留了否定关系。请结合原页核对。","orange"));
            for(int i=0;i<3;i++){
                int n=i;var item=Issues[n];
                body.Children.Add(V(3,Between(T(item.Name+"   ·   第 "+item.Page+" 页",14,"title",true),ReaderLink(p,"对照",item.Page,"对照","book","link")),
                    summary?T(item.Why,13):null,Between(T(a.Flags.Contains(n)?"阻断 · 待处理":n==1?"5 项吻合":"4 项吻合 · 1 项不适用",12,a.Flags.Contains(n)?"red":"green"),
                    Btn("查看证据与五轴依据",()=>Evidence(n),"right","link")),Rule()));
            }
            body.Children.Add(Between(T("回读 "+p.Readback+" · 双版实物待核对",12,"muted"),summary?sign:Btn("返回审核摘要",()=>ReviewTab("审核摘要"))));
        }
        foreach(F element in body.Children.OfType<F>().Skip(5))element.Margin=new Thickness(0,12,0,0);
        return body;
    }
    Button ProofButton(Paper p,int n)
    {
        var b=Btn("四处实物对照",()=>Proof(p,n),"eye","link");
        b.Tag=p.Ref+"-proof-"+n;
        return b;
    }
    void Proof(Paper p,int n)
    {
        var item=Issues[n];
        F Snip(string heading,string text)=>Box(V(10,T(heading,13,"muted"),Box(T(text,14,"title"),"warn",8,8)),"bg",14,16,"line");
        Modal($"第 {item.Page} 页 · 四处实物对照",V(12,Snapshot(p),
            Cols((-1,Snip("原文",item.En)),(12,new Border()),(-1,Snip("双语版 · 左页",item.En))),
            Cols((-1,Snip("中文版",item.Zh)),(12,new Border()),(-1,Snip("双语版 · 右页",item.Zh))),
            Note("以上为模拟摘录。请在阅读器核对完整样本。"),Right(Btn("打开对照阅读",()=>Read(p,item.Page,"对照"),"book","primary"))),720);
    }
    void Sign(Paper p)
    {
        var rb=p.Readback;
        var check=new CheckBox{Foreground=B("text"),Content=T("我已逐页核对本篇双版实物，并核实以上全部结论、证据和提示。",13)};
        var confirm=Btn(p.HasSegmentEvidence?"本人集中确认并签署":"本人确认审核通过",()=>{
            if(selected!=p) return;
            vm.Review(p,rb,check.IsChecked==true);
            if(p.Exportable)Go("export",p);
        },"shield","primary",false);
        check.Checked+=(_,_)=>confirm.IsEnabled=selected==p && rb==p.Readback && p.State=="review" && p.Candidates && p.Audit.Flags.Count==0;
        check.Unchecked+=(_,_)=>confirm.IsEnabled=false;
        Modal("本人集中确认 · 仅本篇",V(14,Snapshot(p),Rule(),Pair("绑定回读",rb+" · 双版及术语报告齐备"),
            Pair("待确认提示","第 6 页 · “而非”对应原文否定，代理建议通过。"),
            Pair("分段审核",p.HasSegmentEvidence?"模拟 M03 证据已绑定":"本篇无分段签署要求，仍需本人实物核对。"),
            V(6,Issues.Select(x=>Box(T($"第 {x.Page} 页 · {x.Name}   {x.Why}",13),"soft",10,8)).ToArray()),
            Note("离线演示只记录本篇界面状态，不签发任何真实回执。"),check,
            Right(H(10,Btn("查看双版",()=>ReviewTab("逐页审核"),"book"),confirm))),720);
    }
    F ExportPage(Paper p)
    {
        var target=T(p.Target,13);
        F FileRow(string name,string mode)=>Between(Cols((54,Cover(p.Id-2408)),(-1,V(4,T(name,14,"title",true),T(p.Title+".pdf",12,"muted",cut:true)))),
            ReaderLink(p,"预览",1,mode,"eye"));
        return V(14,Between(Snapshot(p),State(p)),Note("本篇核对完成，双版和本次回读已模拟绑定。","green"),
            Heading("双版 PDF","file"),FileRow("中文单语版","中文版"),Rule(),FileRow("左英右中双语版","双语版"),Rule(),
            Heading("导出位置","folder"),Wrap(Destinations.Select((s,i)=>Btn(s,()=>{p.Destination=i;Draw(true);},"",p.Destination==i?"sel":"plain")).ToArray()),
            p.Destination==2?Input(p.CustomFolder,s=>{p.CustomFolder=s;target.Text=p.Target;}):null,Box(target,"soft",12,10),
            T("按任务建立子目录。仅对本篇生效，不修改全局默认目录。",12,"muted"),Rule(),
            Pair("绑定回读",p.Readback),Pair("PDF 优化",p.Config.Optimize?"本篇已启用（模拟）":"关闭 · 保留原始排版"),
            Pair("网络与费用","离线演示 · 不调用翻译后端"),
            Right(Wrap(p.State=="done"?Btn("交付记录",()=>Record(p),"history"):null,Btn("核对条件",()=>Detail(p),"shield"),
                Btn(p.State=="done"?"再次模拟导出":"立即导出双版",()=>ExportDialog(p),"download","primary"))));
    }
    void ExportDialog(Paper p)
    {
        if(!p.CanExport){Info("请核对本篇审核状态和本地绝对目录。");return;}
        string rb=p.Readback,target=p.Target;
        Modal("确认导出双版 PDF",V(15,Snapshot(p),Rule(),Pair("本次目录",target),Pair("交付内容","中文单语版 + 左英右中双语版"),
            Pair("绑定回读",rb),Note("仅改变本篇演示状态，不创建目录，不写出 PDF。"),
            Right(H(8,Btn("取消",Dismiss),Btn("确认模拟导出",()=>{
                if(selected!=p || !p.CanExport || p.Target!=target || p.Readback!=rb) return;
                vm.Deliver(p,rb,target);Draw(true);Record(p);
            },"check","primary")))));
    }
    void Record(Paper p)=>Modal("双版模拟交付记录",V(14,Snapshot(p),Rule(),Pair("绑定回读",p.Readback),
        V(7,p.Deliveries.Select((s,i)=>Pair("模拟目录 "+(i+1),s)).ToArray()),Note("仅保留在本次窗口会话中。未生成 PDF 或正式回执。"),Right(Btn("返回",Dismiss))));
}
