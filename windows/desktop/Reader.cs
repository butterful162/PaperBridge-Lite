using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

partial class Shell
{
    record Origin(string View,Paper? Paper,string Tab,int Issue,double Offset,object? Tag,bool? Mini);
    Origin? origin;
    Paper? reading;
    string mode="对照";
    string[] local=[];
    bool fit=true,thumbs;
    int page=1,total=1,zoom=100;
    double fraction;
    CancellationTokenSource? renderCancel;
    Task rendering=Task.CompletedTask;
    ScrollViewer[] panes=[];
    string ReaderTitle=>!demo?current!.Title:local.Length>0?string.Join("   /   ",local.Select(Path.GetFileName)):reading!.Title+".pdf";
    static IEnumerable<DependencyObject> Tree(DependencyObject root)
    {
        yield return root;
        for(int i=0;i<VisualTreeHelper.GetChildrenCount(root);i++)
            foreach(var child in Tree(VisualTreeHelper.GetChild(root,i))) yield return child;
    }
    void Read(Paper p,int? number=null,string? format=null,Button? source=null)
    {
        Dismiss();
        if(view!="reader")
            origin=new(view,selected,tab,issue,contentScroll?.VerticalOffset??0,source?.Tag??(Keyboard.FocusedElement as Button)?.Tag,collapsed);
        local=[];reading=p;
        total=p.Pages;
        page=number??(p.Id==2411?4:1);
        mode=format??(p.State=="review"||p.Exportable?"对照":"原文");
        fraction=0;fit=true;thumbs=false;zoom=100;
        collapsed=null;view="reader";Draw();
    }
    void Back()
    {
        if(origin is not {} from){Go("queue");return;}
        renderCancel?.Cancel();
        view=from.View;selected=from.Paper;tab=from.Tab;issue=from.Issue;collapsed=from.Mini;
        origin=null;local=[];reading=null;panes=[];
        Draw();host.UpdateLayout();
        contentScroll!.ScrollToVerticalOffset(from.Offset);host.UpdateLayout();
        if(from.Tag!=null){
            var button=Tree(host).OfType<Button>().FirstOrDefault(b=>Equals(b.Tag,from.Tag));
            button?.Focus();button?.BringIntoView();
        }
    }
    Button ReaderLink(Paper p,string text,int number,string format,string icon,string style="")
    {
        Button? b=null;
        b=Btn(text,()=>Read(p,number,format,b),icon,style);
        b.Tag=$"{p.Ref}-{number}-{format}";
        return b;
    }
    void Turn(int value)
    {
        page=Math.Clamp(value,1,total);fraction=0;Draw();
    }
    void ChoosePdf()
    {
        var dialog=new OpenFileDialog{Filter="PDF|*.pdf",Multiselect=true,Title="只读查看 · 选择一份或两份本地 PDF"};
        if(dialog.ShowDialog(this)!=true)return;
        if(dialog.FileNames.Length>2||dialog.FileNames.Any(path=>new Uri(path).IsUnc)){
            Info("请选择一至两份本地 PDF。");return;
        }
        local=dialog.FileNames;page=total=1;fraction=0;fit=true;thumbs=false;mode=local.Length==2?"对照":"原文";Draw();
    }
    F Reader()
    {
        bool sample=local.Length==0;
        bool pair=mode=="对照";
        string[] modes=sample?(reading!.Exportable||reading.State=="review"?["原文","中文版","双语版","对照"]:["原文"]):
            local.Length==3?["原文","中文版","双语版","对照"]:local.Length==2?["原文","第二份","对照"]:["原文"];
        var jump=Wide(Input(page.ToString(),_=>{}),48);
        jump.TextAlignment=TextAlignment.Center;
        jump.KeyDown+=(_,e)=>{if(e.Key==Key.Enter){e.Handled=true;if(!e.IsRepeat&&int.TryParse(jump.Text,out int n))Turn(n);}};
        var pagesLabel=T("/ "+total,13,"muted");
        var percent=T(fit?"适宽":zoom+"%",13,"muted");
        void Zoom(int step)
        {
            if(fit && panes.FirstOrDefault()?.Content is PageSurface surface)
                zoom=(int)Math.Round(surface.Width/(mode=="双语版"?14.4:7.2));
            zoom=Math.Clamp(zoom+step,10,400);fit=false;Draw();
        }
        var toolbar=Wrap(!demo?Wide(Choice(items.Select(d=>d.Title).ToArray(),items.IndexOf(current!),i=>OpenDocument(items[i])),175):null,
            Ic("panel","缩略图",()=>{thumbs=!thumbs;Draw();},thumbs),
            H(2,modes.Select(s=>Btn(s,()=>{mode=s;Draw();},"",s==mode?"sel":"plain")).ToArray()),
            H(5,Ic("left","上一页",()=>Turn(page-1)),jump,pagesLabel,Ic("right","下一页",()=>Turn(page+1))),
            H(5,Ic("minus","缩小",()=>Zoom(-10)),percent,Ic("plus","放大",()=>Zoom(10)),Ic("fit","适宽",()=>{fit=true;Draw();},fit)),
            pair?Btn("同步滚动",()=>{sync=!sync;Draw();},"link",sync?"link":"plain"):null,
            demo?Ic("exit","外部阅读器",()=>Info("外部阅读器交接在 G0 仅作演示。可从阅读选项只读打开本地 PDF。")):null,
            !demo?Ic("help","阅读帮助",LocalHelp):Ic("more","阅读选项",()=>Modal("阅读选项",V(10,
                Btn("打开一至两份本地 PDF",()=>{Dismiss();ChoosePdf();},"folder"),
                Btn("快捷键与演示说明",Help,"help")))));
        string[] paths=sample?mode switch{
            "原文"=>["sample.pdf"],"中文版"=>["sample-zh.pdf"],"双语版"=>["sample-dual.pdf"],_=>["sample.pdf","sample-zh.pdf"]
        }:pair?local[..2]:[local[mode switch{"第二份" or "中文版"=>1,"双语版"=>2,_=>0}]];
        var status=T(!demo?"本地只读  ·  "+current!.Digest[..12]:sample?"离线演示  ·  合成 PDF 样本":"本地只读  ·  未绑定任务",12,"muted");
        F Pane(int index)
        {
            var s=panes[index];
            s.HorizontalScrollBarVisibility=ScrollBarVisibility.Auto;
            s.PanningMode=PanningMode.Both;
            var title=sample?(pair?index==0?"原文   EN":"中文译文   ZH":mode):Path.GetFileName(paths[index]);
            return Dock(Space(Between(T(title,12,"text",true,true),T($"第 {page} 页",12,"muted")),0,5,0,6),s);
        }
        panes=paths.Select(_=>Scroll(T("正在读取 PDF…",13,"muted"))).ToArray();
        var strip=V(8);
        var desk=Box(Cols((112,thumbs?Space(Scroll(strip),0,0,10):null),(-1,Pane(0)),(16,pair?new Border():null),(-1,pair?Pane(1):null)),"desk",16,3,radius:0);
        renderCancel?.Cancel();
        renderCancel=new();
        rendering=RenderPages(paths,panes,strip,pagesLabel,status,renderCancel.Token);
        void IssueTurn(int d)=>Turn(d>0?Issues.FirstOrDefault(x=>x.Page>page).Page is >0 and var next?next:4:
            Issues.LastOrDefault(x=>x.Page<page).Page is >0 and var prev?prev:8);
        int issueNumber=Array.FindIndex(Issues,x=>x.Page==page)+1;
        void IssueList()=>Modal("本篇核对位置",V(8,Issues.Select((entry,i)=>
            Btn($"第 {entry.Page} 页 · {entry.Name}",()=>{Dismiss();Turn(entry.Page);},"flag")).ToArray()));
        var footer=Cols((-1,status),(0,sample&&reading!.State=="review"?H(2,Ic("left","上一处",()=>IssueTurn(-1)),
            Btn(issueNumber==0?"3 处待核对":$"问题 {issueNumber} / 3",IssueList,"flag","plain"),Ic("right","下一处",()=>IssueTurn(1))):null),
            (0,!demo&&current?.Packet!=null?Btn("核对点",ReaderPoints,"flag","plain"):null),
            (0,Btn(origin?.View=="review"?"返回审核":"返回",Back,"back","link")));
        return Dock(V(0,Box(toolbar,"bg",12,6),Rule()),desk,Box(footer,"bg",15,4));
    }
    async Task RenderPages(string[] paths,ScrollViewer[] readers,StackPanel strip,TextBlock pagesLabel,TextBlock status,CancellationToken token)
    {
        try{
            await Dispatcher.Yield(DispatcherPriority.Loaded);
            token.ThrowIfCancellationRequested();
            host.UpdateLayout();
            double dpi=VisualTreeHelper.GetDpi(host).DpiScaleX;
            double width=fit?Math.Max(80,readers[0].ActualWidth-SystemParameters.VerticalScrollBarWidth-2):
                (mode=="双语版"?14.4:7.2)*zoom;
            int count=int.MaxValue;
            for(int i=0;i<paths.Length;i++){
                var path=Path.GetFullPath(paths[i],AppContext.BaseDirectory);
                var result=await PdfPage.Load(path,page,(int)Math.Ceiling(width*dpi),token,demo?null:PageDigest(path));
                token.ThrowIfCancellationRequested();
                count=Math.Min(count,result.Layer.Count);
                readers[i].Content=new PageSurface(result,width);
            }
            if(local.Length>0) total=count;
            if(!demo&&current!=null){
                if(current.Progress.Pages.Add(page))SaveLocal();
                status.Text=$"已查看 {current.Progress.Pages.Count} / {total} 页"+
                    (current.Packet is {} packet?$" · 已核对 {current.Progress.Checked.Count} / {packet.Units.Length} 处"+(packet.Partial?" · 部分翻译":""):"");
            }
            pagesLabel.Text="/ "+total;
            host.UpdateLayout();
            foreach(var s in readers) s.ScrollToVerticalOffset(fraction*s.ScrollableHeight);
            host.UpdateLayout();
            foreach(var s in readers) s.ScrollChanged+=(_,e)=>{
                if(token.IsCancellationRequested || e.VerticalChange==0 || s.ScrollableHeight==0)return;
                fraction=PageScroll.Position(s);
                if(sync && readers.Length==2){
                    var other=readers.First(x=>x!=s);
                    if(Math.Abs(other.VerticalOffset-other.ScrollableHeight*fraction)>1) PageScroll.Sync(s,other);
                }
            };
            if(thumbs){
                // Only rasterize the current thumbnail. The page links remain cheap.
                for(int i=Math.Max(1,page-12);i<=Math.Min(total,page+12);i++){
                    int n=i;
                    F preview=n==page?new Image{Width=54,Source=((PageSurface)readers[0].Content).Bitmap}:demo?Center(Cover(n)):Center(Icon("file","muted"));
                    var link=Clickable(V(4,preview,Center(T("第 "+n+" 页",12,n==page?"blue":"muted"))),
                        ()=>Turn(n),"第 "+n+" 页",n==page?"selected":"clear");
                    strip.Children.Add(link);
                    if(n==page) _=Dispatcher.BeginInvoke(()=>link.BringIntoView(),DispatcherPriority.Loaded);
                }
            }
        }
        catch(OperationCanceledException) when(token.IsCancellationRequested){}
        catch(Exception ex){
            if(token.IsCancellationRequested)return;
            if(!demo && ex.Message=="SOURCE_CHANGED" && current!=null && paths.Length==1 && paths[0]==current.Path)InvalidateSource(current!);
            foreach(var s in readers) s.Content=Note(ex.Message=="SOURCE_CHANGED"?Changed:"无法读取此页。请核对文件、页码、加密状态和本机 PDF 环境。","orange");
            status.Text=ex.Message=="LOW_MEMORY"?"可用内存不足，已暂停阅读":"读取失败 · 未执行翻译";
        }
    }
}
