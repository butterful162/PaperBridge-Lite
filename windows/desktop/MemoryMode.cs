using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;

namespace PaperBridge;

record MemoryMode(int Total,int Physical,int Commit,int Recommended,int Active,string Source)
{
    public static readonly int[] Limits=[3072,6144,8192];
    public static MemoryMode Session {get;private set;}=null!;
    public static string Label(int cap)=>cap switch {
        3072=>"低内存模式 · 3072 MiB",6144=>"标准模式 · 6144 MiB",8192=>"高内存模式 · 8192 MiB",
        _=>throw new InvalidDataException("无效的内存模式。")
    };
    public static string Current=>Label(Session.Active);
    public static bool Initialize()
    {
        try{
            var info=JsonSerializer.Deserialize<MemoryMode>(Environment.GetEnvironmentVariable("PAPERBRIDGE_MEMORY_START")??"",
                new JsonSerializerOptions(JsonSerializerDefaults.Web));
            if(info==null||!Limits.Contains(info.Active)||!Limits.Contains(info.Recommended)
                ||info.Active.ToString()!=Environment.GetEnvironmentVariable("PAPERBRIDGE_GUI_TREE_MIB"))return false;
            Session=info;
            return true;
        }catch(JsonException){return false;}
    }
}

partial class Shell
{
    int nextLimit=MemoryMode.Session.Active;
    bool badPreference=MemoryMode.Session.Source=="invalid";
    string preferenceFile=>Path.ChangeExtension(stateFile,"memory.json");
    bool MemoryLocked=>Occupied||busy||changing||closeRequested||sessionError!="";
    void SelectMemory(int index)
    {
        if(MemoryLocked){Draw(true);return;}
        int limit=MemoryMode.Limits[index];
        string temp=preferenceFile+"."+Guid.NewGuid().ToString("N");
        try{
            if(File.GetAttributes(LocalStore.Data).HasFlag(FileAttributes.ReparsePoint))throw new IOException();
            using(var stream=new FileStream(temp,FileMode.CreateNew))JsonSerializer.Serialize(stream,limit);
            File.Move(temp,preferenceFile,true);
            nextLimit=limit;
            badPreference=false;
            Draw(true);
        }catch(Exception e) when(e is IOException or UnauthorizedAccessException){
            Draw(true);
            Info("偏好未保存，当前内存上限未变。请检查目录权限和可用空间。","内存模式");
        }
    }
    FrameworkElement MemorySettings()
    {
        var info=MemoryMode.Session;
        var choice=Choice(MemoryMode.Limits.Select(MemoryMode.Label).ToArray(),
            badPreference?-1:Array.IndexOf(MemoryMode.Limits,nextLimit),SelectMemory);
        choice.IsEnabled=!MemoryLocked;
        System.Windows.Automation.AutomationProperties.SetName(choice,"内存模式");
        return V(10,Heading("内存模式","sliders"),
            Pair("当前生效",MemoryMode.Current+" · 单篇串行"),
            Pair("启动时推荐",MemoryMode.Label(info.Recommended)),
            T($"物理内存 {info.Total} MiB · 启动时可用 {info.Physical} MiB · 可用提交量 {info.Commit} MiB",12,"muted"),
            Field("重启后使用",choice),
            badPreference?Note("无法读取偏好，本次使用低内存模式。请重新选择。","orange"):null,
            MemoryLocked?Note(sessionError!=""?"队列状态未核实，暂时不能更改。":"任务执行或已确认排队期间不能更改。"):null,
            nextLimit==info.Active?null:Note("重启后生效："+MemoryMode.Label(nextLimit)+"。当前窗口继续使用原上限。","orange"),
            T("私有内存和工作集分别使用所选上限。切换后需重新启动，不会重试失败任务。",13,"muted"));
    }
}
