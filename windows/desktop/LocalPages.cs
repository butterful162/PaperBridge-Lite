using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media.Imaging;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

partial class Shell
{
    void Maintenance()
    {
        if(MemoryLocked||busy||changing||pumping)return;
        if(MessageBox.Show(this,"关闭主窗口后进入数据维护。继续吗？","备份与恢复",MessageBoxButton.OKCancel)!=MessageBoxResult.OK)return;
        var launcher=Path.GetFullPath(Path.Combine(LocalStore.Desktop,@"..\..\PaperBridge-Lite.exe"));
        System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(launcher,"/data"){UseShellExecute=true});
        Close();
    }
    void LocalHelp()=>Modal(ModeLabel,V(14,Note("本地预检不发送内容。逐篇确认后将消耗所选后端的账户额度或余额。"),
        Pair("首次使用","设置 → 后端与凭据，检查 Codex 登录或添加 DeepSeek 密钥。"),Pair("导入","Ctrl + N 或拖入 PDF"),Pair("搜索","Ctrl + K"),Pair("原文","← / → 翻页，拖选文字后 Ctrl + C"),
        Pair("预检证据",LocalStore.Data),Note("预检保留本篇输入副本和原始证据。移出列表不删除来源或预检目录。")));
    void LocalGo(string route)
    {
        if(!ready||busy||changing)return;
        if(route=="export"){Act(()=>LoadExports());return;}
        if(route=="reader"){
            if(view=="reader")return;
            if(current==null){Info("请先导入一篇本地 PDF。");return;}
            OpenDocument(current);return;
        }
        renderCancel?.Cancel();origin=null;panes=[];local=[];query="";collapsed=null;
        view=route;Draw();
    }
    void ReadLocal(LocalItem d,int at=1,string format="原文")
    {
        Dismiss();current=d;
        if(view!="reader")origin=new(view,null,tab,issue,contentScroll?.VerticalOffset??0,(Keyboard.FocusedElement as Button)?.Tag,collapsed);
        local=d.Packet is {Files.Count:2} p?[d.Path,p.Files["zh"].Path,p.Files["en-zh"].Path]:[d.Path];
        total=d.Pages;page=at;mode=local.Length==3?format:"原文";fraction=0;fit=true;thumbs=false;zoom=100;
        collapsed=null;view="reader";Draw();
    }
    F LocalPage()
    {
        if(!ready)return Note(saveError,"orange");
        F body=view switch{
            "new"=>LocalNew(),"pre" when current!=null=>Plans(current),
            "review"=>SemanticPage(),
            "export"=>ExportPage(),
            "settings"=>V(18,Header("设置"),Heading("外观与本地数据","settings"),
                Between(T("界面主题"),Btn(dark?"浅色":"深色",()=>{dark=!dark;Draw(true);},"moon")),
                Pair("默认预设",vm.Presets[vm.DefaultPreset].Name),MemorySettings(),BackendSettings(),
                Pair("工作区",stateFile),Pair("预检记录",LocalStore.Data+@"\plans"),
                Note("卸载保留任务和设置。备份不含密钥、派发授权或外部导出。旧备份可恢复为只读资料。"),Right(Wrap(Btn("备份与恢复",Maintenance,"folder","",!MemoryLocked),Btn("管理预设",()=>Go("presets"),"sliders")))),
            "presets"=>Presets(),_=>LocalQueue()};
        return saveError==""?body:V(12,Note(saveError,"orange"),body);
    }
    F Thumbnail(LocalItem d,int width=46)
    {
        using var input=new MemoryStream(Convert.FromBase64String(d.Thumbnail));
        var image=BitmapFrame.Create(input,BitmapCreateOptions.None,BitmapCacheOption.OnLoad);
        var box=Box(new Image{Width=width,Height=width*1.33,Source=image},"white",1,1,"input",3);
        box.HorizontalAlignment=HorizontalAlignment.Left;box.VerticalAlignment=VerticalAlignment.Center;
        return box;
    }
    Button Original(LocalItem d)
    {
        var button=Btn("阅读原文",()=>ReadLocal(d),"book","link");
        button.Tag=d.Digest;return button;
    }
    Button LocalRow(LocalItem d)
    {
        bool active=view=="pre"&&current==d;
        var row=Clickable(Cols((49,Thumbnail(d,35)),(-1,V(3,T(d.Title,14,"title",true,true),
            T($"{d.Pages} 页 · {d.Digest[..10]}",12,"muted"),T(d.Status,12,active?"blue":"orange")))),
            ()=>{current=d;Go("pre");},d.Title,active?"hint":"clear",active?"selected":"clear",9,86);
        row.HorizontalContentAlignment=HorizontalAlignment.Stretch;return row;
    }
    void RemoveLocal(LocalItem d)
    {
        if(Locked(d)){Info("执行中、等待或未决任务不可移出。");return;}
        items.Remove(d);if(current==d)current=items.FirstOrDefault();
        SaveLocal();Draw(true);
    }
    F LocalQueue()
    {
        var rows=V(12);
        void Filter(string text)
        {
            query=text;rows.Children.Clear();
            foreach(var d in items.Where(x=>x.Matches(query)&&(x.Job?.Terminal==true)==(view=="history")).OrderBy(x=>x.Job?.Order??long.MaxValue)){
                var c=d.Custom??vm.Batch;
                var details=V(4,T(d.Title,15,"title",true,true),T($"{d.Pages} 页 · {d.Digest[..12]}  ·  {c.Model} / {c.Effort}",12,"muted"),
                    T(d.Status+(d.Active==null?"":"  ·  P"+d.Revision),13,d.Problem!=""?"red":"blue"));
                rows.Children.Add(Box(V(6,Cols((64,Thumbnail(d)),(-1,details),(0,H(5,Original(d),
                    Btn("查看预检",()=>{current=d;Go("pre");},"shield"),
                    Ic("x","移出列表",()=>Modal("移出本篇",V(14,T(d.Title),Note("只移出本地任务列表，原文件和预检证据保留。"),
                        Right(Btn("确认移出",()=>RemoveLocal(d),"trash")))))))),JobSummary(d)),"bg",16,13,"line",10));
            }
            if(rows.Children.Count==0)rows.Children.Add(T("没有匹配的本地记录",14,"muted"));
        }
        Filter(query);
        return V(9,Header(routes[view].name,Btn("新建翻译",()=>Go("new"),"plus","primary"),
            items.Count(x=>(x.Job?.Terminal==true)==(view=="history"))+" 篇"),
            SessionNotice(),items.Count==0?V(12,
                Between(T("首次使用  ·  "+MemoryMode.Current,14,"title",true),Btn("后端设置",()=>Go("settings"),"settings")),
                Note(accounts?.Path==""?"没有找到 Codex CLI。前往后端设置查看安装指引，或添加自己的 DeepSeek 密钥。":
                    "导入 PDF 后先检查版面和预计用量。只有逐篇确认后才会调用所选后端。"),
                Upload(true)):V(15,view=="history"?H(10,Wide(Field("搜索论文、路径或计划编号",Input(query,Filter)),360),
                Space(Btn("重置",()=>Go("history"),"","plain"),0,25)):null,rows));
    }
    F LocalNew()
    {
        var drafts=items.Where(d=>d.Revision==0).ToArray();
        fixedActions=Right(Btn("预检全部 · "+drafts.Length,()=>pending=PrepareLocal(drafts),"shield","primary",drafts.Length>0));
        var files=V(13,Upload(false),importNote==""?null:Note(importNote,"orange"),T("已选论文 "+drafts.Length,15,"title",true));
        void Move(LocalItem d,int offset)
        {
            int n=Array.IndexOf(drafts,d)+offset;
            if(n<0||n>=drafts.Length)return;
            int a=items.IndexOf(d),b=items.IndexOf(drafts[n]);(items[a],items[b])=(items[b],items[a]);SaveLocal();Draw(true);
        }
        foreach(var d in drafts){
            var c=d.Custom??vm.Batch;
            var controls=H(0,Ic("up","上移",()=>Move(d,-1)),Ic("down","下移",()=>Move(d,1)),
                Ic("sliders","本篇独立配置",()=>EditLocal(d),d.Custom!=null),Ic("x","移出列表",()=>RemoveLocal(d)));
            files.Children.Add(Cols((68,Thumbnail(d,51)),(-1,V(4,Between(T(d.Title,15,"title",true,true),controls),
                T(d.Path,12,"muted",false,true),T($"{d.Pages} 页 · {d.Bytes:N0} 字节 · {d.Digest[..12]} · {d.Author}",12,"muted"),
                Between(T($"{c.Model} · {c.Effort}"+(c.Optimize?" · 优化":""),13,"blue"),Original(d)),
                d.Problem==""?null:Note(d.Problem,"orange")))));
            files.Children.Add(Rule());
        }
        void Preset(int i){vm.Batch=vm.Presets[i] with {};SaveLocal();Draw(true);}
        var setup=Box(V(14,Between(T("本次配置",17,"title",true),Btn("恢复默认",()=>Preset(vm.DefaultPreset),"repeat","link")),Rule(),
            Field("翻译预设",Choice(vm.Presets.Select(p=>p.Name).ToArray(),vm.Presets.FindIndex(p=>p.Name==vm.Batch.Name),Preset)),
            Form(vm.Batch,()=>Draw(true),false),
            CapabilityFor(vm.Batch)==null?Note("当前模型不可用。请在设置中检查 Codex 登录，或切换到 DeepSeek。","orange"):null,

            Center(T("单篇独立配置优先 · 不发送内容",12,"muted"))),"bg",18,18,"line",12);
        setup.VerticalAlignment=VerticalAlignment.Top;
        return V(20,Header("新建翻译",Btn("返回队列",()=>Go("queue"),"back","plain")),
            Area<870?V(20,files,setup):Cols((-1,Space(files,0,0,26)),(Area<1050?340:396,setup)));
    }
    void EditLocal(LocalItem d)
    {
        if(Locked(d)){Info("请先撤销本篇排队或等待后端返回。");return;}
        var c=(d.Custom??vm.Batch) with {};
        void FormDialog()
        {
            var warning=T("",13,"red");
            void Apply()
            {
                if(!ValidLocal(c)){warning.Text="请检查模型、推理档位和预算，单次输出不得超过本地能力上限。";return;}
                if(c!=(d.Custom??vm.Batch)){d.Packet=null;d.Progress=new();d.Job=null;d.Report=null;d.Active=null;d.Problem="";}
                d.Custom=c;SaveLocal();Draw(true);
            }
            Modal("本篇独立配置",V(12,T(d.Title,15,"title",true),Note("配置变化后，旧计划仅供追溯，须重新预检。"),
                Form(c,FormDialog,true),warning,Right(Wrap(d.Revision>0?null:Btn("恢复批量配置",()=>{d.Custom=null;SaveLocal();Draw(true);},"repeat"),
                    Btn("取消",Dismiss),Btn("应用到本篇",Apply,"check","primary")))));
        }
        FormDialog();
    }
    F Plans(LocalItem d)
    {
        var c=d.Custom??vm.Batch;
        var left=V(7,T("论文 · "+items.Count,13,"muted"));
        foreach(var item in items)left.Children.Add(LocalRow(item));
        var right=V(11,Cols((76,Thumbnail(d,57)),(-1,V(4,T(d.Title,18,"title",true),
            T($"{d.Author}   {d.Pages} 页 · {d.Bytes:N0} 字节",13,"muted"),T(d.Path,12,"muted")))),
            Pair("SHA-256",d.Digest),Between(Engine(c),Original(d)),
            Pair("模型与参数",$"{c.Model} / {c.Effort} · {c.ReviewLabel} · PDF 优化{(c.Optimize?"开":"关")}"),
            Pair("当前内存模式",MemoryMode.Current),
            c.Api?Pair("本篇上限",$"¥{c.Limit}  ·  {c.Tokens} Token  ·  {(c.Requests==""?"自动":c.Requests)} 次  ·  {c.Output} / 次"):null,

            d.Report is {} preview && preview.TryGetProperty("retained",out var kept) && kept.GetArrayLength()>0?
                Note(Job.Partial(kept.Deserialize<int[]>()!),"orange"):null,
            SessionNotice(),JobSummary(d),
            d.Problem!=""?Note(d.Problem,"orange"):d.Report==null?Note(d.Status+" · 当前没有有效预检计划。"):null);
        if(!Locked(d)){
            fixedActions=Right(Wrap(Btn("调整本篇配置",()=>EditLocal(d),"sliders"),
                Btn(d.Revision>0?"重新预检":"开始预检",()=>pending=PrepareLocal([d]),"shield",fixedActions==null?"primary":""),fixedActions));
        }
        if(d.Report is {} r){
            string Value(string key)=>r.TryGetProperty(key,out var v)?v.ToString():"未取得";
            void Add(F f)=>right.Children.Add(Space(f,0,7));
            if(d.Job==null||d.Job.State=="review")Add(Note(d.Status+"  ·  "+Value("reason"),Value("state")=="auth"?"green":"orange"));
            Add(Pair("预检时内存模式",MemoryMode.Label(r.GetProperty("treeLimitMiB").GetInt32())));
            Add(Pair("计划编号",$"{Value("id")}   ·   P{d.Revision} / v{Value("version")}"));
            if(r.TryGetProperty("paper",out var paper)){
                Add(Rule());Add(Heading("范围与保护区域","shield"));
                if(r.TryGetProperty("precision",out var precision)&&precision.GetArrayLength()>0)
                    Add(Note($"第 {string.Join("、",precision.EnumerateArray())} 页 · 已核对字形与图表，框外渲染差异来自原文字距舍入。"));
                Add(Pair("翻译范围",$"页码 {Value("pages")}  ·  {(paper.GetProperty("status").GetString()=="SCOPE_SAFE"?"范围已核验":"范围待核对")}  ·  题注 {Value("captions")}"));
                Add(Pair("翻译单元",$"{Value("units")} 个  ·  批次 {r.GetProperty("batches").GetArrayLength()}  ·  每批 {string.Join("、",r.GetProperty("batches").EnumerateArray())}"));
                var regions=r.GetProperty("regions").EnumerateObject().SelectMany(p=>p.Value.EnumerateArray()
                    .Select(a=>$"第 {p.Name} 页 {a.GetProperty("role")} {a.GetProperty("rect")}")).ToList();
                Add(Pair("保护区域",$"{regions.Count} 处 · 保护单元 {Value("protected")}  "+string.Join("  ",regions.Take(2))));
                Add(Btn("查看范围与风险明细",()=>Modal("后端范围与风险",V(12,Pair("页码",Value("pages")),
                    Pair("保护区域",regions.Count==0?"无":string.Join("\n",regions)),Pair("参考文献页",Value("bibliography")),
                    Pair("附录起始",Value("appendix")),Pair("拒绝项",Value("refused")),Pair("安全检查",Value("safety")),
                    Pair("标识符",paper.GetProperty("identifier_review").ToString())),730),"info","link"));
                Add(Rule());Add(Heading("预算与凭据","lock"));
                if(!c.Api){
                    Add(Pair("调用规划",$"预计 {Value("expected_dispatches")} 次  ·  最多 {Value("max_dispatches")} 次"));
                    Add(Pair("费用与价表","CLI 不适用 API 计价"));
                }else{
                    string Amount(string key)
                    {
                        if(!r.TryGetProperty(key,out var v))return "未知";
                        return $"¥{v.GetProperty("cost_micros").GetDecimal()/1000000:0.000000}  ·  {v.GetProperty("requests")} 次  ·  输入 {v.GetProperty("input_tokens")} / 输出 {v.GetProperty("output_tokens")}";
                    }
                    Add(Pair("预计费用",Amount("regular")));Add(Pair("最大理论工作量",Amount("maximum")));
                    Add(Pair("请求上限",$"{Value("requested")} 次 · 后端允许 {Value("requestCap")} 次，预算与 Token 上限同时生效"));
                    Add(Pair("价表",r.TryGetProperty("price",out var price)?price.GetProperty("version").ToString()+
                        "  ·  有效至 "+DateTimeOffset.FromUnixTimeSeconds(price.GetProperty("expires").GetInt64()).ToLocalTime().ToString("g"):"无有效快照"));
                    Add(T("最大理论工作量包含补译和定修，可能高于单篇上限。未实际扣款或预留。",12,"muted"));
                }
                Add(Pair("隔离预检凭据",Value("credential")));Add(Pair("隔离预检调用",r.GetProperty("usage").GetProperty("model_calls")+" 次"));
            }
        }
        if(d.History.Count>0)right.Children.Add(Space(Pair("预检记录",string.Join("\n",d.History.Select(x=>x.Id))),0,7));
        return V(18,Header("预检与授权",Btn("添加论文",()=>Go("new"),"plus"),ModeLabel),Split(left,right));
    }
}
