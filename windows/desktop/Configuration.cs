using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Microsoft.Win32;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

partial class Shell
{
    static readonly string[] Destinations=["默认目录","原文件所在目录","指定其他目录"];
    const string InvalidConfig="请核对本地绝对路径与正数预算。单次输出须在 1–65536 之间。";
    int presetIndex;
    Options edit=new();
    bool cleared;
    string importNote="";

    F Upload(bool large)
    {
        var art=new Grid{Width=100,Height=70};
        foreach(var (x,y,angle,fill) in new[]{(20,13,-16,"#DCE9FF"),(42,12,13,"#B3D2FF"),(29,5,0,"#FFFFFF")})
        {
            var b=new Border{Width=42,Height=54,CornerRadius=new(4),Background=Solid(fill),
                BorderBrush=Solid("#86AAFF"),BorderThickness=new(1),HorizontalAlignment=HorizontalAlignment.Left,
                VerticalAlignment=VerticalAlignment.Top,RenderTransformOrigin=new(.5,.5),RenderTransform=new RotateTransform(angle)};
            if(angle==0)b.Child=V(1,Center(T("☰",19,"blue")),Center(Box(T("PDF",10,"white",true),"brand",5,0,radius:3)));
            art.Children.Add(Space(b,x,y));
        }
        var area=Box(Center(V(9,art,Center(T(large?"将论文拖到这里":"拖放 PDF 到这里",18,"title",true)),
            Center(T("支持单篇或批量导入，按列表顺序串行执行",13,"muted")),
            Center(H(8,Btn("选择文件",ChooseFiles,"plus",large?"primary":""),large||!demo?null:Btn("使用示例论文",Samples,"","link"))))),
            "hint",12,large?115:24,"selected",12);
        return area;
    }
    void ChooseFiles()
    {
        var dialog=new OpenFileDialog{Filter="PDF 文档|*.pdf",Multiselect=true,Title=!demo?"导入本地 PDF":"离线演示 · 仅获取文件名和大小"};
        if(dialog.ShowDialog(this)==true) Import(dialog.FileNames);
    }
    void Import(string[] files)
    {
        if(!demo){pending=ImportLocal(files);return;}
        int invalid=0;
        foreach(var file in files){
            var f=new System.IO.FileInfo(file);
            if(!f.Exists || !f.Extension.Equals(".pdf",StringComparison.OrdinalIgnoreCase)){invalid++;continue;}
            vm.Add(System.IO.Path.GetFileNameWithoutExtension(f.Name),$"{f.Length/1048576.0:0.###}");
        }
        importNote=invalid>0?$"已忽略 {invalid} 个非 PDF 或不可用文件。":"";
        Go("new");
    }
    void Samples()
    {
        vm.Add("Spatial Context for Tiny Targets","3.6");
        vm.Add("Feature Alignment in Aerial Images","5.1");
        vm.Add("Learning Sparse Representations for Image Restoration","6.4");
        importNote=""; Draw(true);
    }
    F NewPage()
    {
        var drafts=vm.Drafts;
        var files=V(13,Upload(false),importNote==""?null:Note(importNote,"orange"),
            Between(T("已选论文 "+drafts.Count,15,"title",true),Btn("清空列表",()=>{drafts.Clear();Draw();},"","link")));
        void Move(Draft f,int offset)
        {
            int i=drafts.IndexOf(f),j=i+offset;
            if(j>=0 && j<drafts.Count){(drafts[i],drafts[j])=(drafts[j],drafts[i]); Draw(true);}
        }
        foreach(var f in drafts){
            bool duplicate=vm.Tasks.Any(p=>p.Title==f.Title && p.Size==f.Size) || drafts.Any(d=>d.Id!=f.Id&&d.Title==f.Title&&d.Size==f.Size);
            var label=V(3,T(f.Title,14,"title",true,true),T($"{f.Size} MB  ·  DEMO-{f.Id}",12,"muted"),
                f.Custom==null?null:T(f.Custom.Summary+(f.Custom.Optimize?" · 优化":""),12,"blue"),
                duplicate?Btn("可能重复 · 查看历史",()=>{Go("history");query=f.Title;Draw();},"history","link"):null);
            var controls=H(0,Ic("up","上移",()=>Move(f,-1)),Ic("down","下移",()=>Move(f,1)),
                Ic("sliders","本篇独立配置",()=>EditOne(f,null),f.Custom!=null),Ic("x","移出列表",()=>{drafts.Remove(f);Draw(true);}));
            files.Children.Add(Cols((52,Cover(f.Id-2408)),(-1,label),(0,controls)));files.Children.Add(Rule());
        }
        files.Children.Add(Note("演示只取文件名和大小，重复提示仅供核对。页数、费用、译文和版面均为样例。"));
        var setup=Box(V(14,Between(T("本次配置",17,"title",true),Btn("恢复默认",()=>{vm.Batch=vm.Presets[vm.DefaultPreset] with {};Draw(true);},"repeat","link")),
            Rule(),Field("翻译预设",Choice(vm.Presets.Select(p=>p.Name).ToArray(),vm.Presets.FindIndex(p=>p.Name==vm.Batch.Name),
                i=>{vm.Batch=vm.Presets[i] with {};Draw(true);})),
            Form(vm.Batch,()=>Draw(true),false),
            Btn("预检全部 · "+drafts.Count,()=>{if(vm.Submit() is {} p)Go("pre",p);else Info(InvalidConfig);},"shield","primary",drafts.Count>0),
            Center(T("零模型演示 · 逐篇核对授权",12,"muted"))),"bg",18,18,"line",12);
        setup.VerticalAlignment=VerticalAlignment.Top;
        return V(20,Header("新建翻译",Btn("返回队列",()=>Go("queue"),"back","plain")),
            Area<870?V(20,files,setup):Cols((-1,Space(files,0,0,26)),(Area<1050?340:396,setup)));
    }
    F Form(Options c,Action redraw,bool single)
    {
        string[] models=!demo?catalog.Models.Where(m=>m.Api==c.Api).Select(m=>m.Model).ToArray():c.Api?["deepseek-flash","deepseek-v4-pro"]:
            ["gpt-6.2-sol","gpt-6.3-astra","gpt-6.2-astra","gpt-6.1-terra","gpt-6.1-sol","gpt-6-astra","gpt-6-sol","gpt-6-luna","gpt-5.6-luna"];
        string[] efforts=!demo?CapabilityFor(c)?.Efforts??[]:c.Api?["disabled","enabled"]:["low","medium","high","xhigh"];
        string[] strategies=c.Api?["full","deep"]:["focused","full","deep"];
        void Quality(int i){
            c.Strategy=c.Api&&i==0?"full":new[]{"focused","full","deep"}[i];
            string desired=c.Api?(i==0?"disabled":"enabled"):new[]{"low","medium","high"}[i];
            if(efforts.Contains(desired))c.Effort=desired;
            redraw();
        }
        F BackendButton(bool api)=>Btn(api?"DeepSeek API":"Codex CLI",()=>{if(demo)c.Switch(api);else if(c.Api!=api)SetBackend(c,api);redraw();},
            api?"ds":"terminal",c.Api==api?"sel":"plain");
        F Two(F a,F b)=>Cols((-1,Space(a,0,0,8)),(-1,b));
        return V(12,Field("翻译后端",Box(Two(BackendButton(false),BackendButton(true)),"soft",3,3)),
            demo?null:Field("质量模式 · 可在下方微调",Choice(["极速阅读","日常精读","深度精审"],
                c.Strategy=="focused"||c.Api&&c.Effort=="disabled"&&c.Strategy=="full"?0:c.Strategy=="deep"?2:1,Quality)),
            Two(Field("模型",Choice(models,Array.IndexOf(models,c.Model),i=>{c.Model=models[i];if(!demo){if(!CapabilityFor(c)!.Efforts.Contains(c.Effort))c.Effort=CapabilityFor(c)!.Efforts[0];redraw();}})),
                Field(c.Api?"思考模式":"推理强度",Choice(demo&&c.Api?["关闭 · disabled","开启 · high"]:efforts,Array.IndexOf(efforts,c.Effort),i=>c.Effort=efforts[i]))),
            demo?null:Field("审校策略",Choice(c.Api?["全量模型审校","精审及定修"]:["异常重点审校","全量模型审校","精审及定修"],
                Array.IndexOf(strategies,c.Strategy),i=>{c.Strategy=strategies[i];redraw();})),
            !demo&&c.Api?T("DeepSeek 仅支持开关思考，付费流程始终全量审校和定修。",12,"muted"):null,
            demo?null:Two(Field("单次超时",Choice(["240 秒","360 秒","600 秒"],Array.IndexOf(new[]{240,360,600},c.Timeout),
                i=>c.Timeout=new[]{240,360,600}[i])),c.Api?Field("网络重试",T("未决即停",13,"muted")):
                Field("网络重试 · 每次请求",Choice(["不重试","最多 1 次","最多 2 次"],c.Retries,i=>c.Retries=i))),
            c.Api?Two(Field("单篇上限（元）",Input(c.Limit,s=>c.Limit=s)),Field("Token 上限",Input(c.Tokens,s=>c.Tokens=s))):null,
            c.Api?Two(Field(demo?"请求上限":"请求上限 · 空为自动",Input(c.Requests,s=>c.Requests=s)),Field("单次输出上限",Input(c.Output,s=>c.Output=s))):null,
            !demo?T(c.Api?"凭据在正式计划中核验 · 设置中管理":"复用本机 ChatGPT 登录 · 设置中检查",12,"muted"):c.Api?Between(T($"模拟槽 02 · {vm.Credential} / 第 {vm.Epoch} 代",12,"muted"),single?null:Btn("管理凭据",Vault,"","link")):
                T("模型与强度均为演示选项，生产能力待 G1 核验。",12,"muted"),
            !demo?null:Field("导出位置",Choice(Destinations,c.Dest,i=>{c.Dest=i;redraw();})),
            !demo?null:c.Dest==2?Input(c.Path,s=>c.Path=s):T(c.Dest==1||vm.DefaultDest==1?"原文件所在目录":vm.DefaultPath,12,"muted"),
            Between(T("PDF 无损优化",13),single?Switch("PDF 无损优化",c.Optimize,()=>{c.Optimize=!c.Optimize;redraw();}):T("默认关闭 · 按篇启用",12,"muted")),
            c.Optimize?Note("字体子集可能影响后续编辑。仅本篇启用。","orange"):null,T(MemoryMode.Current,12,"muted"));
    }
    void EditOne(Draft? f,Paper? p)
    {
        var c=(p?.Config??f?.Custom??vm.Batch) with {};
        var warning=T("",13,"red");
        void Save()
        {
            if(!c.Valid){warning.Text=InvalidConfig;return;}
            if(p!=null){ vm.Recheck(p,c);Go("pre",p); }
            else {f!.Custom=c with {};Draw(true);}
        }
        void ShowForm(){
            warning=T("",13,"red");
            Modal(p==null?"本篇独立配置":"调整本篇并重新预检",V(10,
                T(p?.Title??f!.Title,15,"title",true),T("仅应用于本篇。重新预检将清除旧授权。",13,"muted"),
                Form(c,ShowForm,true),warning,Right(Wrap(f==null?null:Btn("恢复批量配置",()=>{f.Custom=null;Draw(true);},"repeat"),
                    Btn("取消",Dismiss),Btn(p==null?"应用到本篇":"重新预检",Save,"check","primary")))));
        }
        ShowForm();
    }
    F Presets()
    {
        void Select(int i){presetIndex=i;edit=vm.Presets[i] with {};Draw();}
        var left=V(9,T("我的预设 · "+vm.Presets.Count,13,"muted"));
        foreach(int i in Enumerable.Range(0,vm.Presets.Count)){
            var c=vm.Presets[i];
            var b=Clickable(V(6,T(c.Name+(i==vm.DefaultPreset?"    默认":""),14,"title",true),Engine(c)),()=>Select(i),c.Name,
                i==presetIndex?"hint":"clear",i==presetIndex?"selected":"clear",14,81);
            b.HorizontalContentAlignment=HorizontalAlignment.Stretch;left.Children.Add(b);
        }
        void Save()
        {
            if(demo?!edit.Valid:!ValidLocal(edit)){Info(InvalidConfig);return;}
            if(string.IsNullOrWhiteSpace(edit.Name)||vm.Presets.Where((_,i)=>i!=presetIndex).Any(p=>p.Name==edit.Name)){Info("请填写不重复的预设名称。");return;}
            if(presetIndex==vm.Presets.Count)vm.Presets.Add(edit with {});
            else vm.Presets[presetIndex]=edit with {};
            if(presetIndex==vm.DefaultPreset)SetPreset(presetIndex);
            if(!demo)SaveLocal();
            Draw(true);Info(demo?"已在本次演示中保存预设。":"已保存本地预设。");
        }
        var right=V(15,Between(T("编辑预设",18,"title",true),Btn("设为默认",()=>{SetPreset(presetIndex);Draw(true);},"check","",presetIndex<vm.Presets.Count)),
            Field("预设名称",Input(edit.Name,s=>edit.Name=s)),Form(edit,()=>Draw(true),false),
            Note("预设不包含按篇优化、凭据、授权或审核记录。"),
            Right(H(8,Btn("放弃修改",()=>Select(Math.Min(presetIndex,vm.Presets.Count-1))),Btn("保存预设",Save,"check","primary"))));
        return V(20,Header("翻译预设",Btn("新建预设",()=>{presetIndex=vm.Presets.Count;edit=vm.Presets[vm.DefaultPreset] with{Name="自定义预设 "+(presetIndex+1)};Draw();},"plus","primary")),
            Split(left,right));
    }
    void Vault()=>Modal("DeepSeek API · 模拟凭据",V(16,Between(Engine(vm.Presets.FirstOrDefault(c=>c.Api)??new Options{Api=true}),
        T($"演示槽 02 / 第 {vm.Epoch} 代",13,"green")),Rule(),T("切换演示状态",13,"muted"),
        Wrap(new[]{"已绑定","未绑定","已失效"}.Select(s=>Btn(s,()=>{vm.SetCredential(s);Draw(true);Vault();},"",s==vm.Credential?"sel":"")).ToArray()),
        Note("禁止录入密钥。切换状态后，旧代次的待派发计划失效，需重新预检。"),Right(Btn("完成",Dismiss,"","primary"))));
    void CacheDialog()=>Modal("缓存管理",V(16,Note("后端缓存已锁定。仅预览可再生的界面缩略图标记，不操作磁盘。"),
        Pair("缩略图",cleared?"已模拟清理":vm.Tasks.Count+" 个演示标记"),Right(Btn("预览清理范围",()=>
            Modal("预览清理范围",V(14,Pair("演示对象","界面缩略图缓存标记"),Pair("磁盘操作","无"),
                Right(H(8,Btn("取消",Dismiss),Btn("模拟清理",()=>{cleared=true;CacheDialog();},"trash","primary"))))),"trash","",!cleared))));
    F SettingsPage()
    {
        F Line(string title,string note,F control)=>V(14,Between(V(4,T(title,14,"title",true),T(note,13,"muted")),control),Rule());
        var path=Input(vm.DefaultPath,_=>{});
        string[] themes=["浅色","深色"];
        var panel=V(18,T("外观与阅读",17,"title",true),
            Line("界面主题","深色主题保留白色纸面。",H(4,Btn(themes[0],()=>{dark=false;Draw(true);},"sun",!dark?"sel":"plain"),
                Btn(themes[1],()=>{dark=true;Draw(true);},"moon",dark?"sel":"plain"))),
            Line("同步滚动","对照阅读时两侧按相对位置联动。",Switch("同步滚动",sync,()=>{sync=!sync;Draw(true);})),
            T("翻译与导出",17,"title",true),
            Line("默认预设","仅影响新建任务",Wide(Choice(vm.Presets.Select(x=>x.Name).ToArray(),vm.DefaultPreset,i=>{vm.SetDefault(i);Draw(true);}),215)),
            Line("默认导出位置","不回写已冻结的计划",Wide(Choice(["指定目录","原文件所在目录"],vm.DefaultDest,i=>{vm.DefaultDest=i;Draw(true);}),215)),
            vm.DefaultDest==0?Between(path,Space(Btn("保存目录",()=>{if(!Options.ValidPath(path.Text)){Info("请输入本地绝对路径。");return;}
                vm.DefaultPath=path.Text;Info("已保存到本次演示。");}),10)):null,
            Line("凭据管理",vm.Credential+" · 仅模拟槽，无密钥输入。",Btn("管理模拟凭据",Vault,"lock")),
            Line("任务与缓存","保留所有运行、恢复、审计及交付依赖。",Btn("缓存管理",CacheDialog,"trash")),
            Note("离线演示使用 LOW_MEMORY。窗口关闭后，任务和偏好重置。"));
        panel.MaxWidth=950;panel.HorizontalAlignment=HorizontalAlignment.Left;
        panel.Width=Math.Min(950,Math.Max(400,Area-2*MarginX-24));
        return V(22,Header("设置"),panel);
    }
}
