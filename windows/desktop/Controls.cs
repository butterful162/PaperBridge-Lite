using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Shapes;
using F=System.Windows.FrameworkElement;
using static PaperBridge.WorkspaceViewModel;

namespace PaperBridge;

partial class Shell : Window
{
    static readonly Dictionary<string,(string Light,string Dark)> Palette=new(){
        ["bg"]=("#FFFFFF","#151A24"),["side"]=("#F5F7FB","#10151F"),["soft"]=("#F7F9FC","#1B222F"),
        ["desk"]=("#E9EDF3","#090E17"),["title"]=("#192338","#F0F4FF"),["text"]=("#354159","#CED8EA"),
        ["muted"]=("#67738A","#A2B0C7"),["line"]=("#E3E8F0","#293344"),["input"]=("#D7DEEA","#39475D"),
        ["blue"]=("#305FEB","#8EACFF"),["selected"]=("#E7EEFF","#233458"),["green"]=("#008568","#55D6B1"),
        ["orange"]=("#AF610A","#FABA66"),["purple"]=("#7852C7","#BBA2FF"),["red"]=("#C44C42","#FF948D"),
        ["brand"]=("#305DE8","#305DE8"),["white"]=("#FFFFFF","#FFFFFF"),["clear"]=("#00000000","#00000000"),
        ["hint"]=("#F1F5FF","#1B2A47"),["warn"]=("#FFF3DF","#392D20"),["ok"]=("#E1F6F0","#153831")
    };
    static SolidColorBrush Solid(string hex)
    {
        var b=new SolidColorBrush((Color)ColorConverter.ConvertFromString(hex)); b.Freeze(); return b;
    }
    Brush B(string key)=>(Brush)Resources[key];
    [System.Runtime.InteropServices.DllImport("dwmapi.dll")]
    static extern int DwmSetWindowAttribute(IntPtr window,int attribute,ref int value,int size);
    void Theme()
    {
        foreach(var (k,v) in Palette) Resources[k]=Solid(dark?v.Dark:v.Light);
        Background=B("bg"); Foreground=B("text");
        var handle=new System.Windows.Interop.WindowInteropHelper(this).Handle;
        int value=dark?1:0;
        if(handle!=IntPtr.Zero&&DwmSetWindowAttribute(handle,20,ref value,4)!=0)
            DwmSetWindowAttribute(handle,19,ref value,4);
    }
    TextBlock T(string text,double size=14,string color="text",bool bold=false,bool cut=false)
    {
        var t=new TextBlock{Text=text,FontSize=size,Foreground=B(color),FontWeight=bold?FontWeights.SemiBold:FontWeights.Normal,
            VerticalAlignment=VerticalAlignment.Center,TextWrapping=cut?TextWrapping.NoWrap:TextWrapping.Wrap,
            TextTrimming=cut?TextTrimming.CharacterEllipsis:TextTrimming.None,LineHeight=Math.Ceiling(size*1.52)};
        if(cut) t.ToolTip=text;
        return t;
    }
    static Thickness Pad(double x,double y)=>new(x,y,x,y);
    static E Space<E>(E e,double left=0,double top=0,double right=0,double bottom=0) where E:F
    { e.Margin=new(left,top,right,bottom);return e; }
    static E Wide<E>(E e,double w) where E:F {e.Width=w;return e;}
    static E Right<E>(E e) where E:F {e.HorizontalAlignment=HorizontalAlignment.Right;return e;}
    static E Center<E>(E e) where E:F {e.HorizontalAlignment=HorizontalAlignment.Center;return e;}
    static StackPanel Stack(bool horizontal,double gap,params F?[] items)
    {
        var p=new StackPanel{Orientation=horizontal?Orientation.Horizontal:Orientation.Vertical};
        if(horizontal) p.VerticalAlignment=VerticalAlignment.Center;
        foreach(var item in items) if(item!=null){
            if(p.Children.Count>0 && gap>0) p.Children.Add(new Border{Width=horizontal?gap:0,Height=horizontal?0:gap});
            p.Children.Add(item);
        }
        return p;
    }
    static StackPanel V(double gap,params F?[] items)=>Stack(false,gap,items);
    static StackPanel H(double gap,params F?[] items)=>Stack(true,gap,items);
    static WrapPanel Wrap(params F?[] items)
    {
        var w=new WrapPanel{VerticalAlignment=VerticalAlignment.Center};
        foreach(var item in items) if(item!=null) w.Children.Add(Space(item,0,3,7,3));
        return w;
    }
    // Zero = Auto; negative widths are proportional star units.
    static Grid Cols(params (double w,F? child)[] items)
    {
        var g=new Grid();
        foreach(var (w,child) in items) if(child!=null){
            Grid.SetColumn(child,g.ColumnDefinitions.Count);
            g.ColumnDefinitions.Add(new(){Width=w<0?new(-w,GridUnitType.Star):w==0?GridLength.Auto:new(w)});
            g.Children.Add(child);
        }
        return g;
    }
    static Grid Between(F main,F? action)=>Cols((-1,main),(0,action));
    static DockPanel Dock(F top,F body,F? bottom=null)
    {
        var p=new DockPanel();
        DockPanel.SetDock(top,System.Windows.Controls.Dock.Top); p.Children.Add(top);
        if(bottom!=null){ DockPanel.SetDock(bottom,System.Windows.Controls.Dock.Bottom);p.Children.Add(bottom); }
        p.Children.Add(body);return p;
    }
    Border Box(F child,string color="clear",double x=0,double y=0,string edge="clear",double radius=8)=>
        new(){Child=child,Background=B(color),Padding=Pad(x,y),CornerRadius=new(radius),
            BorderBrush=B(edge),BorderThickness=new(edge=="clear"?0:1)};
    Border Rule()=>new(){Height=1,Background=B("line")};
    static ScrollViewer Scroll(F child)=>new(){Content=child,VerticalScrollBarVisibility=ScrollBarVisibility.Auto,
        HorizontalScrollBarVisibility=ScrollBarVisibility.Disabled,Focusable=false,CanContentScroll=false};
    new F Icon(string name,string color="muted",double size=17)
    {
        if(name=="ds")name="link";
        var c=new Canvas{Width=24,Height=24};
        c.Children.Add(new Path{Data=Geometry.Parse(Design.Icons[name]),
            Stroke=B(color),StrokeThickness=name=="more"?3.4:1.75,
            StrokeStartLineCap=PenLineCap.Round,StrokeEndLineCap=PenLineCap.Round,StrokeLineJoin=PenLineJoin.Round});
        return new Viewbox{Child=c,Width=size,Height=size,VerticalAlignment=VerticalAlignment.Center};
    }
    Button Clickable(F content,Action action,string name,string bg="clear",string edge="clear",double x=8,double height=34)
    {
        var b=new Button{Content=content,Background=B(bg),BorderBrush=B(edge),BorderThickness=new(edge=="clear"?0:1),
            Padding=Pad(x,3),MinHeight=height,VerticalAlignment=VerticalAlignment.Center,Cursor=Cursors.Hand,
            HorizontalContentAlignment=HorizontalAlignment.Center};
        AutomationProperties.SetName(b,name);
        b.Click+=(_,e)=>{e.Handled=true;action();};
        return b;
    }
    Button Btn(string label,Action action,string icon="",string style="",bool enabled=true)
    {
        string fg=style switch{"primary"=>"white","link" or "sel"=>"blue","danger"=>"red","plain"=>"muted",_=>"text"};
        var b=Clickable(H(6,icon==""?null:Icon(icon,fg,16),T(label,style=="primary"?14:13,fg,style!="plain")),
            action,label,style switch{"primary"=>"brand","sel"=>"selected","plain" or "link"=>"clear",_=>"bg"},
            style is "" or "danger"?"input":"clear",style is "link" or "plain"?6:12,style=="primary"?40:34);
        b.IsEnabled=enabled;
        return b;
    }
    Button Ic(string icon,string label,Action action,bool on=false)
    {
        var b=Clickable(Icon(icon,on?"blue":"muted",18),action,label,on?"selected":"clear");
        b.ToolTip=label;return b;
    }
    F Field(string label,F e)
    {
        AutomationProperties.SetName(e,label);
        return V(5,T(label,13),e);
    }
    TextBox Input(string value,Action<string> change,string hint="")
    {
        var input=new TextBox{Text=value,Padding=Pad(9,5),Background=B("bg"),Foreground=B("text"),CaretBrush=B("text"),
            BorderBrush=B("input"),BorderThickness=new(1),VerticalContentAlignment=VerticalAlignment.Center,MinHeight=37,
            FontSize=13,ToolTip=hint.Length>0?hint:null,MaxLength=300};
        input.TextChanged+=(_,_)=>change(input.Text);
        return input;
    }
    ComboBox Choice(string[] list,int selected,Action<int> change)
    {
        var box=new ComboBox{ItemsSource=list,SelectedIndex=selected,Foreground=B("text"),MinHeight=37,FontSize=13};
        box.SelectionChanged+=(_,_)=>{if(box.SelectedIndex>=0) change(box.SelectedIndex);};
        return box;
    }
    F Switch(string label,bool value,Action action)
    {
        var dot=new Ellipse{Width=14,Height=14,Fill=B("white"),HorizontalAlignment=value?HorizontalAlignment.Right:HorizontalAlignment.Left};
        return Clickable(Wide(Box(dot,value?"brand":"muted",3,3,radius:10),34),action,label,x:1);
    }
    F Note(string message,string tone="blue")=>Box(Cols((24,Icon(tone=="green"?"ok":tone=="blue"?"info":"alert",tone,16)),
        (-1,T(message,13,tone))),tone=="green"?"ok":tone=="blue"?"hint":"warn",12,11);
    F Pair(string label,string value)=>Cols((120,T(label,13,"muted")),(-1,T(value,13)));
    F Heading(string text,string icon)=>H(8,Icon(icon,"blue"),T(text,15,"title",true));
    F State(Paper p)
    {
        var s=States[p.State];return H(6,Icon(s.Icon,s.Color,16),T(s.Name,13,s.Color,true));
    }
    F Engine(Options c)=>H(7,Icon(c.Api?"ds":"terminal","muted",17),T(c.Engine,13));
    F Tab(string name,bool selected,Action action)
    {
        var b=Btn(name,action,"",selected?"link":"plain");
        b.MinHeight=45;
        return new Border{Child=b,BorderThickness=new(0,0,0,2),BorderBrush=B(selected?"blue":"clear")};
    }
}
