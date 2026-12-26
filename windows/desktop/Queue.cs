using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Shapes;
using F=System.Windows.FrameworkElement;
using static PaperBridge.WorkspaceViewModel;

namespace PaperBridge;

partial class Shell
{
    F Cover(int seed)
    {
        var c=new Canvas{Width=80,Height=106,Background=Brushes.White};
        void Rect(double x,double y,double w,double h,string color)
        {
            var rect=new Rectangle{Width=w,Height=h,Fill=Solid(color)};
            Canvas.SetLeft(rect,x);Canvas.SetTop(rect,y);c.Children.Add(rect);
        }
        string[] colors=["#4c79c0","#2da68f","#ed9a51","#8767a9","#e37663","#35a5c3"];
        string hue=colors[seed%6];
        Rect(8,8,64,2.7,"#343d54");Rect(16,13,48,2,"#434e65");Rect(25,19,30,1.4,hue);
        for(int col=0;col<2;col++)for(int j=0;j<24;j++)
            Rect(7+col*34,26+j*3,31-((seed*j+j+3*col)%7),1.3,j%9!=0?"#9ba5b0":"#57677d");
        int y=29+seed%3*9;
        Rect(5,y,70,26,"#ffffff");
        if(seed%3==1) for(int i=0;i<8;i++){
            int h=i*7%13+8;Rect(8+i*8,y+23-h,3.8,h,i%2!=0?hue:"#8fb9ee");Rect(12+i*8,y+23-h/2,2,h/2,"#efa05f");
        } else for(int i=0;i<4;i++){
            Rect(7+17*i,y+2,14,18,seed%3==2?colors[(seed+i)%6]:i%2!=0?"#bdd6ef":hue);
            Rect(9+17*i,y+6,10,8,"#f1ddb2");
        }
        var cover=Box(new Viewbox{Width=38,Height=50,Child=c},"white",0,0,"input",3);
        cover.HorizontalAlignment=HorizontalAlignment.Left;cover.VerticalAlignment=VerticalAlignment.Center;
        return cover;
    }
    F Identity(Paper p,bool compact=false)=>Cols((compact?49:55,Cover(p.Id-2408)),(-1,V(4,
        T(p.Title,compact?13:14,"title",true,!compact),T(compact?$"{p.Ref} · P{p.Plan.Revision}":$"{p.Pages} 页  ·  {p.Size} MB  ·  {p.Ref}",12,"muted",cut:true),
        compact?State(p):null)));
    Button RowButton(Paper p,Action action,bool active)
    {
        var b=Clickable(Box(Identity(p,true),"clear",0,8),action,p.Ref,active?"hint":"clear",active?"selected":"clear",10);
        b.HorizontalContentAlignment=HorizontalAlignment.Stretch;
        return b;
    }
    F Snapshot(Paper p)=>V(6,T(p.Title,19,"title",true),Wrap(Engine(p.Config),T("·  "+p.Config.Summary+"  ·  "+p.Pages+" 页",13,"muted")),
        T($"{p.Batch}  ·  {p.Ref}  ·  P{p.Plan.Revision}     "+(p.Config.Api?$"上限 ¥{p.Config.Limit} · {p.Config.Tokens} Token · {p.Config.Requests} 次":"Codex CLI")+"  ·  "+(p.Config.Optimize?"已启用优化":"未启用优化"),12,"muted"));
    static Geometry? mesh;
    F Landscape()
    {
        if(mesh==null)
        {
            Point At(int i,int j)
            {
                double Hill(double a,double b)=>Math.Exp(-a*a-b*b);
                return new(i*6+j*1.6,151+j*2.6+Math.Cos(i*.105+j*.04)*13
                    -152*Hill((i-65+j*.46)/13,(j-18)/17.0)-110*Hill((i-94+j*.18)/14,(j-27)/21.0)-55*Hill((i-38-j*.14)/12,(j-6)/20.0));
            }
            var g=new StreamGeometry();
            using(var dc=g.Open()){
                for(int j=0;j<43;j++){dc.BeginFigure(At(0,j),false,false);for(int i=1;i<109;i++) dc.LineTo(At(i,j),true,false);}
                for(int i=0;i<108;i++){dc.BeginFigure(At(i,0),false,false);for(int j=1;j<43;j++) dc.LineTo(At(i,j),true,false);}
            }
            g.Freeze();mesh=g;
        }
        var canvas=new Canvas{Width=630,Height=218,ClipToBounds=true};
        canvas.Children.Add(new Path{Data=mesh,Stroke=Solid(dark?"#79A5FF":"#3C73FC"),StrokeThickness=.85,Opacity=.38});
        return new Viewbox{Child=canvas,Stretch=Stretch.Fill,OpacityMask=new LinearGradientBrush(Colors.Transparent,Colors.White,0)};
    }
    F Progress(Paper p)
    {
        double ratio=p.Finished/(double)p.Units;
        var bar=new Grid{Height=6,Background=B("line"),VerticalAlignment=VerticalAlignment.Center};
        bar.Children.Add(new Border{Background=B("brand"),CornerRadius=new(3),RenderTransform=new ScaleTransform(ratio,1)});
        return V(5,Between(bar,Space(T($"{ratio:P0}",13,"blue",true),12)),H(14,T($"已译 {p.Finished} / {p.Units} 单元",13),Icon("clock","muted",14),T("08:42   示例快照",12,"muted")));
    }
    F Hero(Paper p)
    {
        var g=new Grid{ClipToBounds=true};
        var art=Cols((-48,new Border()),(-52,Landscape()));
        art.IsHitTestVisible=false;
        var info=V(12,H(18,State(p),Engine(p.Config),T($"{p.Pages} 页    ·    {p.Ref}",13,"muted")),
            T(p.Title,Area>1000?21:18,"title",true,true),Cols((-58,Progress(p)),(-42,new Border())),
            H(10,Btn("任务详情",()=>Detail(p),"right"),p.State=="run"?Btn("取消任务",()=>CancelDialog(p),"","plain"):null));
        g.Children.Add(art);
        g.Children.Add(Space(info,24,20,24,20));
        var frame=Box(g,"hint",edge:"selected",radius:12);
        frame.Background=new LinearGradientBrush((Color)ColorConverter.ConvertFromString(dark?"#1A2436":"#F3F7FF"),
            (Color)ColorConverter.ConvertFromString(dark?"#20345A":"#E3EDFF"),0);
        return frame;
    }
    F Queue()
    {
        bool history=view=="history";
        if(empty) return V(20,Header("空白队列预览",Btn("返回全部任务",()=>Go("queue"),"back")),Upload(true));
        var header=Header(routes[view].name,history?Btn("缓存管理",CacheDialog,"trash"):Btn("导入 PDF",ChooseFiles,"export"),
            history?"":$"串行执行  ·  共 {vm.Tasks.Count} 篇");
        var table=new ContentControl{HorizontalContentAlignment=HorizontalAlignment.Stretch};
        void Refresh()
        {
            var all=vm.Find(query,provider).ToArray();
            var list=all.Where(t=>filter==""||filter==t.State).OrderBy(t=>!history&&t.State=="queued"?t.Rank:int.MaxValue)
                .ThenByDescending(t=>t.Updated).ToArray();
            int CountOf(string s)=>all.Count(t=>s==""||t.State==s);
            string Label(string s)=>(s==""?"全部":States[s].Name)+"  "+CountOf(s);
            string[] states=["",..States.Keys];
            var tabs=Wrap(new[]{"","queued","auth","review","ready","fail","done"}.Where(s=>CountOf(s)>0||filter==s||s=="")
                .Select(s=>Tab(Label(s),s==filter,()=>{filter=s;Refresh();})).ToArray());
            var tools=H(8,Wide(Choice(states.Select(s=>s==""?"所有状态 · "+all.Length:Label(s)).ToArray(),
                Array.IndexOf(states,filter),i=>{filter=states[i];Refresh();}),136),
                Wide(Choice(["后端","Codex CLI","DeepSeek API"],provider,i=>{provider=i;Refresh();}),provider==0?86:134));
            var active=list.FirstOrDefault(t=>t.Active);
            var rows=V(0,!history && active!=null?Space(Hero(active),0,0,0,12):null,
                Area<850?V(3,tabs,Right(tools)):Between(tabs,tools),Rule());
            F LabelCell(string label)=>T(label,12,"muted",true);
            F Row(F name,F engine,F state,F time,F action)=>Cols((-1,Space(name,0,0,12)),(Area<875?137:174,Narrow?null:engine),
                (Area<875?92:128,state),(Area<875?0:100,Area<875?null:time),(133,Right(action)));
            rows.Children.Add(Space(Row(LabelCell("论文名称"),LabelCell("翻译后端"),LabelCell("状态"),LabelCell("更新时间"),Space(LabelCell("操作"),0,0,42)),4,10,0,10));
            rows.Children.Add(Rule());
            foreach(var p in list){
                var act=H(3,Btn(States[p.State].Action,()=>OpenTask(p)),Ic("more","更多 · "+p.Ref,()=>More(p)));
                var row=Row(Identity(p),Engine(p.Config),State(p),T(p.Time,13,"muted"),act);
                row.Tag=p.Ref;
                rows.Children.Add(Space(row,4,13,0,13));rows.Children.Add(Rule());
            }
            rows.Children.Add(Space(T($"共 {list.Length} 篇论文",13,"muted"),0,16));
            table.Content=rows;
        }
        Refresh();
        var q=Input(query,s=>{query=s;Refresh();});
        return V(18,header,history?H(10,Wide(Field("搜索论文名称、批次或任务编号",q),400),Space(Btn("重置",()=>Go("history"),"","plain"),0,25)):null,table);
    }
    void More(Paper p)=>Modal(p.Title,V(10,State(p),Btn("任务详情",()=>Detail(p),"info"),
        Btn("打开阅读器",()=>Read(p),"book"),Btn(States[p.State].Action,()=>OpenTask(p),States[p.State].Icon),
        p.Pre?Btn("调整本篇",()=>EditOne(null,p),"sliders"):null));

    void CancelDialog(Paper p)=>Modal("取消本篇任务",V(15,Snapshot(p),Note("仅停止本篇后续派发。在途用量仍需核清。","orange"),
        Right(H(8,Btn("返回",Dismiss),Btn("确认取消",()=>{vm.Cancel(p);Step(p);},"stop","danger")))));
    void Step(Paper p)
    {
        if(p.State=="review") Go("review",p);
        else {Go("queue");Detail(p);}
    }
    void Detail(Paper p)
    {
        var parts=V(15,Snapshot(p),State(p),Rule());
        var actions=Wrap(Btn("阅读原文",()=>Read(p,1,"原文"),"book"));
        void Add(string name,Action action,string icon="arrow",string style="primary")=>
            actions.Children.Add(Space(Btn(name,action,icon,style),0,3,7,3));
        if(p.Pre){
            parts.Children.Add(Note(p.Error==""?"等待本人核对本篇计划。":p.Error,p.Error==""?"blue":"orange"));
            Add("查看本篇预检",()=>Go("pre",p));
        } else if(p.State=="queued"){
            var list=vm.Queued;int i=Array.IndexOf(list,p);
            parts.Children.Add(V(12,Pair("当前排位",$"{i+1} / {list.Length}"),Note("本篇已单独模拟确认。任务按顺序串行执行。"),
                Pair("占用执行位",vm.Active?.Title??"空闲"),Heading("等待执行","serial")));
            foreach(var item in list)
                parts.Children.Add(Between(T(item.Title,13,"text",false,true),item==p?
                    H(4,Ic("up","提前执行",()=>{vm.Move(p,-1);Detail(p);}),Ic("down","延后执行",()=>{vm.Move(p,1);Detail(p);})):
                    Btn("详情",()=>Detail(item),"","link")));
            Add("取消排队",()=>CancelDialog(p),"stop","danger");
            if(i==0 && vm.Active==null) Add("开始模拟翻译",()=>{vm.Start(p);Step(p);});
            else if(i==0 && vm.Active is {Id:2408,State:"run",Plan.Revision:1})
                Add("结束前序演示并启动本篇",()=>{vm.Start(p,true);Step(p);});
            else Add("查看前序任务",()=>Detail(vm.Active??list[0]),"list","");
        } else if(p.Active){
            parts.Children.Add(V(12,Progress(p),Box(p.Config.Api?
                T($"输入 21,480   ·   输出 9,720   ·   示例记账 ¥{p.Plan.Estimate*.51m:0.00####}",13):
                T($"预计 {2*p.Plan.Batches} 次派发   ·   上限 {4*p.Plan.Batches} 次",13),"soft",12,14),
                T("离线演示数据 · 非真实进度或账单",12,"muted")));
            if(p.State=="stop"){
                parts.Children.Add(Note("已请求停止后续派发，正在等待模拟回执。","orange"));
                Add("模拟收到取消回执",()=>{vm.Advance(p);Step(p);});
            } else {
                int stage=p.State=="run"?2:p.State=="layout"?3:4;
                parts.Children.Add(V(7,new[]{"预检与本人授权","排队","翻译与复核","双版排版","独立回读","人工审核与导出"}.Select((s,i)=>
                    H(7,Icon(i<stage?"ok":i==stage?"run":"clock",i<stage?"green":i==stage?"blue":"muted",15),T(s,13))).ToArray()));
                if(p.State=="run") Add("取消任务",()=>CancelDialog(p),"stop","danger");
                if(p.State=="layout"||p.State=="run"&&p.Config.Api)
                    Add(p.State=="run"?"模拟费用未决":"模拟排版失败",()=>{vm.Interrupt(p);Step(p);},"alert","");
                Add(p.State=="run"?"模拟完成翻译":p.State=="layout"?"完成排版并回读":"回读通过，进入审核",()=>{vm.Advance(p);Step(p);});
            }
        } else if(p.State=="hold"){
            parts.Children.Add(Note("费用未决 · 本篇所有派发均已冻结，不能重试或重新授权。","orange"));
            parts.Children.Add(Pair("原计划最大预留",Money(p.Plan.Reserve)));
            Add("模拟核账完成 · 候选齐备",()=>{vm.Settle(p);Step(p);});
        } else if(p.State=="recover"){
            parts.Children.Add(Note("候选齐备。离线继续将重新排版、回读并清除旧审核状态。"));
            if(vm.Busy){parts.Children.Add(Note("请先结束当前任务和前序排队任务。","orange"));Add("查看前序任务",()=>Detail(vm.Active??vm.Queued[0]));}
            else Add("离线继续",()=>Modal("离线继续 · 仅本篇",V(14,Snapshot(p),Note("沿用完整候选，保留原链。"),
                Right(Btn("确认离线继续",()=>{vm.Resume(p);Step(p);},"repeat","primary")))));
        } else if(p.State=="cancel") Add("重新预检",()=>{vm.Recheck(p,p.Config);Go("pre",p);},"repeat");
        else Add(p.Exportable?"查看导出":"去审核",()=>OpenTask(p));
        parts.Children.Add(Rule());
        parts.Children.Add(new Expander{Header="脱敏事件日志 · "+p.Ref,Foreground=B("text"),
            Content=V(6,p.Events.Select((s,i)=>T($"{i+1:D2}    "+s,13)).ToArray())});
        parts.Children.Add(Right(actions));
        foreach(F part in parts.Children.OfType<F>().Skip(5))part.Margin=new Thickness(0,14,0,0);
        Modal("任务详情",parts,540,true);
    }
}
