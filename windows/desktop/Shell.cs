using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

partial class Shell : Window
{
    readonly WorkspaceViewModel vm;
    readonly bool demo;
    Grid host=new();
    readonly DispatcherTimer resize=new(){Interval=TimeSpan.FromMilliseconds(160)};
    readonly Dictionary<string,(string name,string icon)> routes=new(){
        ["new"]=("新建翻译","plus"),["queue"]=("翻译队列","list"),["pre"]=("预检与授权","shield"),
        ["review"]=("语义审核","review"),["reader"]=("对照阅读","book"),["export"]=("导出中心","download"),
        ["history"]=("历史记录","history"),["presets"]=("翻译预设","sliders"),["settings"]=("设置","settings")};
    string view="queue",filter="",query="",tab="审核摘要";
    int provider,issue;
    Paper? selected;
    bool dark,empty,sync=true;
    bool? collapsed;
    bool Mini=>collapsed??(view=="reader"||host.ActualWidth<1100);
    double SideWidth=>Mini?70:host.ActualWidth<=1250?200:222;
    double Area=>host.ActualWidth-SideWidth;
    bool Narrow=>Area<705;
    double MarginX=>Area<760?17:Area<1050?26:44;
    ScrollViewer? contentScroll;
    IInputElement? previousFocus;
    bool Overlay=>host.Children.Count>1;
    public Shell(bool demo,string? testFolder)
    {
        this.demo=demo;
        base.Icon=System.Windows.Media.Imaging.BitmapFrame.Create(new Uri("pack://application:,,,/assets/PaperBridge.ico"));
        vm=new(demo);
        stateFile=LocalStore.FileName(testFolder);
        Title="PaperBridge-Lite    ·    5.0.0 RC7    ·    "+(demo?"离线演示":ModeLabel);
        Width=Math.Min(1520,SystemParameters.WorkArea.Width*.94);
        Height=Math.Min(1040,SystemParameters.WorkArea.Height*.93);
        MinWidth=Math.Min(700,Width); MinHeight=Math.Min(540,Height); WindowStartupLocation=WindowStartupLocation.CenterScreen;
        FontFamily=new FontFamily("Segoe UI, Microsoft YaHei UI");FontSize=14;
        TextOptions.SetTextFormattingMode(this,TextFormattingMode.Display);
        UseLayoutRounding=true;
        DataContext=vm;
        Resources.MergedDictionaries.Add(new ResourceDictionary{Source=new Uri("Controls.xaml",UriKind.Relative)});
        Content=host;
        Loaded+=(_,_)=>{if(demo)Draw();else pending=RestoreLocal();};
        Closing+=(_,e)=>{if(!demo&&pumping){e.Cancel=true;closeRequested=true;Info("等待当前后端任务返回后关闭，后续任务不会自动启动。","等待任务结束");return;}
            if(busy||changing){e.Cancel=true;return;}if(!demo && ready)SaveLocal();};
        resize.Tick+=(_,_)=>{resize.Stop();if(!Overlay) Draw(true);};
        SizeChanged+=(_,_)=>{if(IsLoaded){resize.Stop();resize.Start();}};
        // An Image also raises this routed event on first measure. Only a
        // change of the window's own DPI should rebuild and cancel the reader.
        DpiChanged+=(_,e)=>{if(ReferenceEquals(e.OriginalSource,this))resize.Start();};
        Closed+=(_,_)=>renderCancel?.Cancel();
        PreviewKeyDown+=(_,e)=>{
            if(e.IsRepeat&&e.Key==Key.Enter){e.Handled=true;return;}
            if(busy||changing)return;
            if(e.Key==Key.Escape && Overlay){Dismiss();e.Handled=true;return;}
            if(Overlay) return;
            if(Keyboard.Modifiers==ModifierKeys.Control && e.Key is Key.K or Key.N)
            {if(e.Key==Key.K) Search();else Go("new");e.Handled=true;}
            else if(view=="reader" && Keyboard.FocusedElement is not (TextBox or ComboBox or ComboBoxItem) && e.Key is Key.Left or Key.Right)
            { Turn(page+(e.Key==Key.Left?-1:1));e.Handled=true; }
        };
        AllowDrop=true;
        DragOver+=(_,e)=>{e.Effects=!busy&&!Overlay&&e.Data.GetDataPresent(DataFormats.FileDrop)?DragDropEffects.Copy:DragDropEffects.None;e.Handled=true;};
        Drop+=(_,e)=>{ImportDrop(e.Data);};
    }

    void ImportDrop(IDataObject data)
    {
        if(!busy && !changing && !Overlay && data.GetData(DataFormats.FileDrop) is string[] files) Import(files);
    }
    void Go(string route,Paper? paper=null)
    {
        Dismiss();
        if(!demo){LocalGo(route);return;}
        if(route=="reader"){
            if(view!="reader") Read(paper??(view is "review" or "pre" or "export"?selected:null)??vm.ListFor("review").FirstOrDefault()??vm.Tasks[0]);
            return;
        }
        renderCancel?.Cancel();
        origin=null; panes=[]; reading=null; local=[];
        view=route;collapsed=null;empty=false;filter=query="";provider=0;
        if(route is "review" or "pre" or "export")
        {
            var list=vm.ListFor(route);
            selected=list.FirstOrDefault(t=>t==(paper??selected))??list.FirstOrDefault(t=>t.State=="ready")??list.FirstOrDefault();
        }
        if(route=="review"){tab="审核摘要";issue=0;}
        Draw();
    }
    F? fixedActions;
    void Draw(bool keep=false)
    {
        resize.Stop();
        fixedActions=null;
        var focus=keep?Keyboard.FocusedElement as FrameworkElement:null;
        string focusLabel=focus==null?"":System.Windows.Automation.AutomationProperties.GetName(focus);
        int caret=(focus as TextBox)?.CaretIndex??0;
        double y=keep?contentScroll?.VerticalOffset??0:0;
        Dismiss(); Theme();
        if(busy){ShowStage();return;}
        host.Children.Clear();
        F body;
        if(view=="reader") body=Reader();
        else {
            F pageView=!demo?LocalPage():view switch{
                "new"=>NewPage(),"review" or "pre" or "export"=>Master(),
                "presets"=>Presets(),"settings"=>SettingsPage(),_=>Queue()};
            pageView.MaxWidth=1450;
            contentScroll=Scroll(Space(pageView,MarginX,Area<850?18:28,MarginX,36));
            contentScroll.ScrollToVerticalOffset(y);
            body=fixedActions==null?contentScroll:Dock(new Border(),contentScroll,
                V(0,Rule(),Box(fixedActions,"bg",16,6)));
        }
        host.Children.Add(Cols((SideWidth,Sidebar()),(-1,Dock(Bar(),body))));
        if(focusLabel!=""&&focus!=null){
            var next=Tree(host).OfType<FrameworkElement>().FirstOrDefault(x=>x.GetType()==focus.GetType()&&
                x.IsEnabled&&System.Windows.Automation.AutomationProperties.GetName(x)==focusLabel);
            if(next!=null){next.Focus();if(next is TextBox editBox)editBox.CaretIndex=Math.Min(caret,editBox.Text.Length);}
        }
    }

    F Sidebar()
    {
        var logo=new Image{Width=34,Height=34,Source=base.Icon};
        var brand=Center(H(8,logo,Mini?null:H(0,T("PaperBridge",17,"title",true),T("-Lite",16,"blue"))));
        bool compact=Mini&&host.ActualHeight<640;
        F Nav(string key)
        {
            var (name,icon)=routes[key];
            bool active=view==key,add=key=="new";
            string fg=add?"white":active?"blue":"text";
            int n=!demo?(key=="pre"?items.Count:0):key switch{"export"=>vm.ReadyCount,"pre"=>vm.PreCount,"review"=>vm.ReviewCount,_=>0};
            var badge=T("",13,fg);
            if(!demo)badge.Text=n.ToString();else if(n>0)badge.SetBinding(TextBlock.TextProperty,key switch{"export"=>"ReadyCount","pre"=>"PreCount",_=>"ReviewCount"});
            F item=Mini?Icon(icon,fg,20):Between(H(11,Icon(icon,fg,19),T(name,14,fg,active||add)),
                add && SideWidth>210?T("Ctrl N",11,fg):n>0?badge:null);
            var b=Clickable(item,()=>Go(key),name,add?"brand":active?"selected":"clear",x:Mini?5:12,height:compact?37:42);
            b.HorizontalContentAlignment=HorizontalAlignment.Stretch;
            b.Tag="nav-"+key;
            b.ToolTip=name+(n>0?" · "+n:"");
            return b;
        }
        var links=V(compact?2:4,Nav("new"),Space<F>(Mini?Rule():T("工作区",12,"muted"),Mini?0:12,compact?6:18,0,5),
            Nav("queue"),Nav("pre"),Nav("review"),Nav("reader"),Nav("export"),
            Space<F>(Mini?Rule():T("管理",12,"muted"),Mini?0:12,compact?6:18,0,5),Nav("history"),Nav("presets"));
        var footer=V(9,Nav("settings"),Rule(),H(10,Box(Icon("local","blue"),"selected",10,10,radius:20),
            Mini?null:V(1,T("本地工作区",13,"title",true),T("个人版",12,"muted"))));
        var nav=Scroll(links);
        if(Mini)nav.VerticalScrollBarVisibility=ScrollBarVisibility.Hidden;
        var frame=Box(Dock(Space(brand,0,5,0,24),nav,Space(footer,0,6)),"side",Mini?11:14,16,radius:0);
        frame.BorderBrush=B("line");frame.BorderThickness=new(0,0,1,0);
        return frame;
    }
    F Bar()
    {
        bool read=view=="reader";
        var search=Clickable(H(8,Icon("search"),T("搜索任务",13,"muted"),Area>965?Space(T("Ctrl K",12,"muted"),76):null),Search,"搜索任务","soft","line",11);
        var bar=Cols((0,Ic("panel","展开或收起侧栏",()=>{collapsed=!Mini;Draw(true);})),
            (0,read?Ic("back","返回",Back):Area>730?H(8,T(view is "settings" or "history" or "presets"?"管理":"工作区",13,"muted"),Icon("right","muted",14)):null),
            (-1,Space(T(read?ReaderTitle:routes[view].name,14,"title",true,true),10,0,12)),
            (0,read?null:search),(0,Space(!demo?Btn(ModeLabel,LocalHelp,"shield","sel"):Clickable(H(6,T("●",10,"orange"),T("离线演示",12),Icon("down","muted",14)),Demo,"离线演示","soft","line"),12,0,10)),
            (0,Ic(dark?"sun":"moon","切换主题",()=>{dark=!dark;Draw(true);})),(0,Ic("help","帮助与快捷键",demo?Help:LocalHelp)));
        var frame=Box(bar,"bg",Area>750?22:9,0,radius:0);frame.Height=60;
        frame.BorderBrush=B("line");frame.BorderThickness=new(0,0,0,1);return frame;
    }
    F Header(string title,F? action=null,string sub="")=>Between(H(13,T(title,Area<920?22:26,"title",true),
        sub==""||Narrow?null:T(sub,13,"muted")),action);
    Action? discardProposal;
    void Dismiss()
    {
        if(!Overlay) return;
        host.Children.RemoveAt(1);host.Children[0].IsEnabled=true;
        if(previousFocus!=null) Keyboard.Focus(previousFocus);
        previousFocus=null;
        var discard=discardProposal;
        discardProposal=null;
        discard?.Invoke();
    }
    void Modal(string title,F body,double width=510,bool drawer=false,F? focus=null)
    {
        if(Overlay)Dismiss();
        previousFocus=Keyboard.FocusedElement;
        var close=Ic("x","关闭",Dismiss);
        var head=Box(Between(T(title,17,"title",true),close),"bg",20,12);
        F? footer=null;
        if(!demo&&body is StackPanel stack&&stack.Children.Count>0&&
           stack.Children[stack.Children.Count-1] is F actions&&actions.HorizontalAlignment==HorizontalAlignment.Right
           && Tree(actions).OfType<Button>().Any()){
            stack.Children.Remove(actions);
            footer=Box(actions,"bg",18,9);
        }
        var card=Box(Dock(V(0,head,Rule()),Scroll(Box(body,"bg",23,20)),footer),"bg",radius:drawer?0:12);
        card.MaxWidth=width;
        card.VerticalAlignment=drawer?VerticalAlignment.Stretch:VerticalAlignment.Center;
        if(drawer){card.Width=width;card.HorizontalAlignment=HorizontalAlignment.Right;}
        KeyboardNavigation.SetTabNavigation(card,KeyboardNavigationMode.Cycle);
        var shade=new Border{Background=Solid("#53203150"),Child=card,Padding=new(drawer?0:22)};
        host.Children[0].IsEnabled=false;
        host.Children.Add(shade);
        Dispatcher.BeginInvoke(()=>{if(host.Children.Contains(shade)) (focus??close).Focus();},DispatcherPriority.Input);
    }
    void Info(string message,string? title=null)=>Modal(title??(demo?"离线演示":"本地预检"),V(15,Note(message),Right(Btn("知道了",Dismiss,"","primary"))));
    void Help()=>Modal("PaperBridge-Lite · 离线演示",V(14,Note("任务、页码、金额和审核记录均为示例。不会发送内容、调用模型、签署或导出。关闭窗口后重置。"),
        Pair("新建翻译","Ctrl + N　或拖入 PDF，仅取名称和大小"),Pair("搜索任务","Ctrl + K"),Pair("阅读器","← / → 翻页，拖选文字后 Ctrl + C"),
        Pair("关闭弹层","Esc"),Note("可从阅读器选择本地 PDF，只读查看，不与演示任务绑定。")));
    void Demo()=>Modal("离线演示",V(10,Note("所有任务均为内存中的模拟数据。"),
        Btn("示例队列",()=>Go("queue"),"list"),Btn("空白队列",()=>{Go("queue");empty=true;Draw();},"file"),
        Btn("当前执行任务",()=>{if(vm.Active is {} a) Detail(a);else Info("当前执行位空闲。");},"run"),
        Btn("集中预检",()=>Go("pre"),"shield"),Btn("费用未决",()=>{Go("queue");filter="hold";Draw();},"lock"),
        Btn("可恢复任务",()=>{Go("queue");filter="recover";Draw();},"repeat")));
    void Search()
    {
        var results=V(5);
        void Match(string text)
        {
            results.Children.Clear();
            if(!demo)foreach(var d in items.Where(x=>x.Matches(text)))results.Children.Add(LocalRow(d));
            foreach(var p in vm.Find(text))
                results.Children.Add(RowButton(p,()=>OpenTask(p),false));
            if(results.Children.Count==0) results.Children.Add(T("没有匹配的任务",14,"muted"));
        }
        var input=Input("",Match);
        Match("");
        Modal("搜索任务",V(12,Field("论文名称、任务编号或批次",input),results),690,focus:input);
    }
    void OpenTask(Paper p)
    {
        if(p.Pre) Go("pre",p);
        else if(p.State=="review") Go("review",p);
        else if(p.Exportable) Go("export",p);
        else Detail(p);
    }
}
