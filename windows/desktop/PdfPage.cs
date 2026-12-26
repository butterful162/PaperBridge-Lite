using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace PaperBridge;

record Word(double X, double Y, double R, double B, string Text);
record TextLayer(int Count, Word[] Words, long Peak);
record PdfPage(BitmapSource Image, TextLayer Layer)
{
    internal static readonly string Python = Path.GetFullPath(Path.Combine(LocalStore.Desktop,@"..\runtime\python\python.exe"));
    static readonly SemaphoreSlim Slot = new(1);
    public static long WorkerPeak { get; private set; }

    public static async Task<PdfPage> Load(string path, int number, int width, CancellationToken token,string? digest=null)
    {
        await Slot.WaitAsync(token);
        try
        {
            if(Memory.Available()<1024L*1024*1024) throw new IOException("LOW_MEMORY");
            var start = new ProcessStartInfo(Python) {
                UseShellExecute=false, CreateNoWindow=true, RedirectStandardOutput=true, RedirectStandardError=true,
                WorkingDirectory=AppContext.BaseDirectory,
                ArgumentList={"-I","-B","-X","utf8",Path.Combine(AppContext.BaseDirectory,"pdf_page.py"),
                              path, number.ToString(), width.ToString()}
            };
            if(digest!=null) start.ArgumentList.Add(digest);
            using var p = Process.Start(start) ?? throw new IOException();
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
            deadline.CancelAfter(TimeSpan.FromSeconds(18));
            using var registration = deadline.Token.Register(() => {
                try { if (!p.HasExited) p.Kill(entireProcessTree:true); } catch (InvalidOperationException) {}
            });
            using var buffer = new MemoryStream();
            var errors = p.StandardError.BaseStream.CopyToAsync(Stream.Null);
            var copy = p.StandardOutput.BaseStream.CopyToAsync(buffer);
            while (!copy.IsCompleted)
            {
                try { p.Refresh(); WorkerPeak=Math.Max(WorkerPeak, p.PeakWorkingSet64); }
                catch (InvalidOperationException) {}
                await Task.WhenAny(copy, Task.Delay(25));
            }
            await Task.WhenAll(copy, errors, p.WaitForExitAsync());
            token.ThrowIfCancellationRequested();
            if(p.ExitCode==3)throw new IOException("SOURCE_CHANGED");
            if (p.ExitCode!=0 || buffer.Length<10) throw new InvalidDataException();
            return await Task.Run(() => Decode(buffer), token);
        }
        finally { Slot.Release(); }
    }

    static PdfPage Decode(MemoryStream data)
    {
        byte[] bytes = data.GetBuffer();
        int size = (int)data.Length;
        int split = Array.IndexOf(bytes,(byte)10,0,size);
        var layer = JsonSerializer.Deserialize<TextLayer>(bytes.AsSpan(0,split))!;
        WorkerPeak=Math.Max(WorkerPeak,layer.Peak);
        using var png = new MemoryStream(bytes,split+1,size-split-1,false);
        var bitmap = BitmapFrame.Create(png, BitmapCreateOptions.None, BitmapCacheOption.OnLoad);
        bitmap.Freeze();
        return new(bitmap,layer);
    }
}

// Draw only the current page. Coordinates are normalized after PDF rotation.
class PageSurface : FrameworkElement
{
    readonly PdfPage page;
    public BitmapSource Bitmap=>page.Image;
    int start=-1, end=-1;
    public string Selection => start<0 ? "" : string.Join(" ",page.Layer.Words
        .Skip(Math.Min(start,end)).Take(Math.Abs(end-start)+1).Select(w=>w.Text));

    public PageSurface(PdfPage page, double width)
    {
        this.page=page;
        Width=width;
        Height=width*page.Image.PixelHeight/page.Image.PixelWidth;
        Cursor=Cursors.IBeam;
        Focusable=true;
        VerticalAlignment=VerticalAlignment.Top;
        MouseLeftButtonDown+=(_,e)=>{Focus(); CaptureMouse(); SelectAt(e.GetPosition(this),true);};
        MouseMove+=(_,e)=>{if(IsMouseCaptured) SelectAt(e.GetPosition(this),false);};
        MouseLeftButtonUp+=(_,_)=>ReleaseMouseCapture();
        KeyDown+=(_,e)=>{
            if(e.Key==Key.C && Keyboard.Modifiers==ModifierKeys.Control && Selection.Length>0)
            {
                try { Clipboard.SetText(Selection); }
                catch(System.Runtime.InteropServices.COMException) { System.Media.SystemSounds.Beep.Play(); }
                e.Handled=true;
            }
        };
    }

    Rect Box(Word w)=>new(new Point(w.X*Width,w.Y*Height),new Point(w.R*Width,w.B*Height));
    public void SelectAt(Point point, bool first)
    {
        int index=Array.FindIndex(page.Layer.Words,w=>Box(w).Contains(point));
        if(first || start<0) start=end=index;
        if(index>=0 && start>=0) end=index;
        InvalidateVisual();
    }
    protected override void OnRender(DrawingContext dc)
    {
        dc.DrawImage(page.Image,new Rect(RenderSize));
        if(start<0) return;
        var brush=new SolidColorBrush(Color.FromArgb(85,55,110,246));
        for(int i=Math.Min(start,end);i<=Math.Max(start,end);i++)
            dc.DrawRectangle(brush,null,Box(page.Layer.Words[i]));
    }
}

static class PageScroll
{
    public static double Position(ScrollViewer s)=>s.ScrollableHeight>0 ? s.VerticalOffset/s.ScrollableHeight : 0;
    public static void Sync(ScrollViewer from,ScrollViewer to) =>
        to.ScrollToVerticalOffset(Position(from)*to.ScrollableHeight);
}

static class Memory
{
    [System.Runtime.InteropServices.DllImport("kernel32.dll")]
    static extern bool GlobalMemoryStatusEx([System.Runtime.InteropServices.In, System.Runtime.InteropServices.Out] ulong[] data);
    internal static long Available()
    {
        ulong[] data=[64,0,0,0,0,0,0,0];
        return GlobalMemoryStatusEx(data)?(long)data[2]:0;
    }
}
