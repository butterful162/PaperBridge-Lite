using System.Diagnostics;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using Microsoft.Win32;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

record ReadingVersion(int Number,bool Current,string Binding,string Audit,bool Partial,int[] Retained,int[] Pages,
    int Total,int Translated,int Model,int Basic,int Edited,bool Invalid)
{
    public string Title=>$"V{Number}"+(Invalid?" · 校验失败":(Current?" · 当前":"")+(Partial?" · 部分翻译":" · 阅读版"));
}

record ExportEntry(string When,string Title,string Source,string Binding,string Name,int Format,string Version,
    string Folder,Dictionary<string,string> Files,string Status,string Error);
record ExportResult(bool Conflict,string Directory,Dictionary<string,string> Files);

class ExportRow(LocalItem item,ReadingVersion[] versions)
{
    public LocalItem Paper=item;
    public ReadingVersion[] Versions=versions;
    public int Index=versions.Length-1;
    public ReadingVersion Version=>Versions[Index];
    public bool Selected;
    public string Name=Path.GetFileNameWithoutExtension(item.Path);
    public ReviewDecision? Approval {
        get{
            var v=Version;
            var p=Paper.Progress;
            return !v.Invalid&&v.Current&&p.Approved&&p.Binding==v.Binding&&p.Audit==v.Audit&&Paper.Job is {} job
                ?new(Paper.Digest,job.Id,v.Binding,v.Audit,v.Partial,true):null;
        }
    }
    public string Review=>Approval==null?"未人工审核":Version.Partial?"人工审核通过（已译部分）":"人工审核通过";
}

partial class Shell
{
    static readonly string[] Formats=["中文 + 双语","仅中文 PDF","仅双语 PDF"];
    readonly List<ExportRow> exportRows=[];
    List<ExportEntry> exports=[];
    string exportFolder=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments),"PaperBridge");
    int exportFormat;
    string exportNotice="";
    bool exportHistory;
    static bool CanExport(LocalItem d)=>d.Job is {State:"complete"} or {PartialReading:not null};

    async Task LoadExports(LocalItem? only=null)
    {
        BeginLocal("正在核对原文、译文版本及双版回读记录…");
        renderCancel?.Cancel();origin=null;panes=[];local=[];query="";collapsed=null;
        exportRows.Clear();exportHistory=false;exportNotice="";
        try{
            foreach(var d in items.Where(CanExport)){
                try{
                    var versions=await Command<ReadingVersion[]>("versions",d,d.Job);
                    var row=new ExportRow(d,versions);
                    row.Selected=!row.Version.Invalid&&(only==d||only==null&&exportRows.Count==0);
                    exportRows.Add(row);
                }catch(InvalidDataException e){exportNotice+=$"{d.Title} · {e.Message}\n";}
            }
        }finally{busy=false;view="export";Draw();}
    }
    void SelectFolder(){
        var dialog=new OpenFolderDialog{Title="选择保存目录",Multiselect=false};
        if(Directory.Exists(exportFolder))dialog.InitialDirectory=exportFolder;
        if(dialog.ShowDialog(this)==true){exportFolder=dialog.FolderName;SaveLocal();Draw(true);}
    }
    F ExportCard(ExportRow row){
        var v=row.Version;
        var check=new CheckBox{IsChecked=row.Selected,IsEnabled=!v.Invalid,VerticalAlignment=VerticalAlignment.Center};
        System.Windows.Automation.AutomationProperties.SetName(check,"选择 "+row.Paper.Title);
        check.Click+=(_,_)=>{row.Selected=check.IsChecked==true;Draw(true);};
        var name=Input(row.Name,x=>row.Name=x);
        name.MaxLength=120;
        var versions=Choice(row.Versions.Select(x=>x.Title).ToArray(),row.Index,i=>{
            row.Index=i;row.Selected=!row.Version.Invalid;Draw(true);
        });
        var fields=Cols((-1,Space(Field("文件名",name),0,0,14)),(176,Field("译文版本",versions)));
        var title=Cols((26,check),(-1,V(3,T(row.Paper.Title,15,"title",true,true),
            T(Path.GetFileName(row.Paper.Path),12,"muted"))),(0,T(v.Invalid?"不可导出":row.Review,13,
                v.Invalid?"red":row.Approval==null?"muted":"green",true)));
        F status=v.Invalid?Note("来源、译文或回读记录无法核实。请选择其他版本或返回任务检查。","orange"):
            V(7,T($"结构校验通过   ·   可译单元 {v.Translated}/{v.Total}（{100.0*v.Translated/v.Total:F1}%）   ·   模型审校 {v.Model}   ·   仅基础校验 {v.Basic}   ·   人工修正 {v.Edited}",13,"blue"),
              v.Partial?Note("部分翻译"+(v.Retained.Length>0?"   ·   保留英文单元 "+string.Join("、",v.Retained):"")+
                 (v.Pages.Length>0?"   ·   整页保留原文 "+string.Join("、",v.Pages)+"（不计入单元覆盖率）":""),"orange"):null);
        return Box(V(10,title,status,fields),row.Selected?"hint":"bg",16,14,row.Selected?"selected":"line",10);
    }
    F ExportPage(){
        var header=Header("导出中心",Btn(exportHistory?"选择论文":$"导出历史 · {exports.Count}",()=>{
            exportHistory=!exportHistory;exportNotice="";Draw();},"history"));
        if(exportHistory)return V(16,header,exportNotice==""?null:Note(exportNotice),
            exports.Count==0?Note("还没有导出记录。"):V(10,exports.Select(ExportRecord).ToArray()));
        int count=exportRows.Count(r=>r.Selected);
        void Select(bool value){foreach(var r in exportRows)r.Selected=value&&!r.Version.Invalid;Draw(true);}
        fixedActions=Between(T($"已选 {count} 篇",14,"title",true),Wrap(
            Btn("刷新",()=>Act(()=>LoadExports()),"repeat"),
            Btn($"导出所选 · {count}",()=>Act(()=>Publish(exportRows.Where(r=>r.Selected).ToList())),"download","primary",count>0&&!Occupied)));
        var folder=Cols((-1,Space(Input(exportFolder,x=>exportFolder=x),0,0,10)),(0,Btn("选择目录",SelectFolder,"folder","",!LocalStore.TestBuild)));
        var format=Field("导出格式",Choice(Formats,exportFormat,i=>exportFormat=i));
        var save=Field("保存到",folder);
        return V(15,header,exportNotice==""?null:Note(exportNotice.Trim(),"orange"),
            Box(V(10,Area>940?Cols((-1,Space(save,0,0,14)),(198,format)):V(9,save,format),
                T("每篇保存到独立版本目录，附交付说明。未人工审核也可导出阅读版，不调用模型。",13,"muted")),"soft",16,14),
            Occupied?Note("请等待当前队列空闲后再导出。","orange"):null,
            exportRows.Count==0?Note("完成翻译和双版回读后，可在这里选择阅读版。"):
            V(11,Between(Heading("可选论文","book"),H(6,Btn("全选",()=>Select(true),"","link"),
                Btn("清空选择",()=>Select(false),"","link"))),V(12,exportRows.Select(ExportCard).ToArray())));
    }

    async Task Publish(List<ExportRow> rows,bool numbered=false,int done=0,int failed=0,int skipped=0)
    {
        if(rows.Count==0)return;
        var kinds=exportFormat switch{1=>new[]{"zh"},2=>new[]{"en-zh"},_=>new[]{"zh","en-zh"}};
        while(rows.Count>0){
            var row=rows[0];var d=row.Paper;var v=row.Version;
            var entry=new ExportEntry(DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss"),d.Title,d.Digest,v.Binding,
                row.Name,exportFormat,v.Title.Replace(" · 当前",""),exportFolder,[],row.Review,"");
            BeginLocal("正在校验并复制 · "+row.Name+"（余 "+rows.Count+" 篇）");
            try{
                var result=await Command<ExportResult>("deliver",d,d.Job,edit:new{
                    v.Number,v.Current,v.Binding,directory=exportFolder,name=row.Name,formats=kinds,numbered,approval=row.Approval});
                if(result.Conflict){
                    busy=false;Draw(true);
                    Modal("同名文件或目录已存在",V(13,T(result.Directory,13),
                        Note("原文件将保留。另存会自动增加序号。返回可修改文件名，已经导出的论文不受影响。","orange"),
                        Right(Wrap(Btn("返回修改",Dismiss),
                            Btn("跳过本篇",()=>{Dismiss();rows.RemoveAt(0);
                                if(rows.Count==0){exportHistory=true;exportNotice="已跳过同名文件。";Draw();}
                                else Act(()=>Publish(rows,false,done,failed,skipped+1));}),
                            Btn("另存为新副本",()=>{Dismiss();Act(()=>Publish(rows,true,done,failed,skipped));},"download","primary")))),580);
                    return;
                }
                entry=entry with{Folder=result.Directory,Files=result.Files};
                done++;
            }catch(Exception e){entry=entry with{Error=Explain(e)};failed++;}
            finally{busy=false;}
            exports.Insert(0,entry);SaveLocal();numbered=false;rows.RemoveAt(0);
        }
        exportNotice=$"已导出 {done} 篇 · 失败 {failed} 篇 · 跳过 {skipped} 篇";
        exportHistory=true;Draw();
    }
    void OpenCopy(string file,bool folder=false){
        try{
            if(folder?!Directory.Exists(file):(!File.Exists(file)||!file.EndsWith(".pdf",StringComparison.OrdinalIgnoreCase)))
                throw new IOException();
            Process.Start(new ProcessStartInfo(file){UseShellExecute=true});
        }catch{Info("无法打开该文件或目录。请检查文件位置和默认 PDF 阅读器。","打开失败");}
    }
    F ExportRecord(ExportEntry e){
        void Again(){
            var row=exportRows.FirstOrDefault(r=>r.Paper.Digest==e.Source);
            int n=row==null?-1:Array.FindIndex(row.Versions,v=>!v.Invalid&&v.Binding==e.Binding);
            if(row==null||n<0){Info("该版本当前不可用。请刷新并核对任务与源文件。","无法重新导出");return;}
            foreach(var r in exportRows)r.Selected=r==row;
            row.Index=n;row.Name=e.Name;exportFormat=e.Format;
            exportFolder=e.Error==""?Path.GetDirectoryName(e.Folder)!:e.Folder;
            exportHistory=false;exportNotice="";Draw();
        }
        bool ok=e.Error=="";
        return Box(V(7,Between(T(e.Title,15,"title",true,true),T(ok?"已导出":"导出失败",13,ok?"green":"red",true)),
            T($"{e.When}   ·   {e.Version}   ·   {Formats[e.Format]}   ·   {e.Status}",13,"muted"),
            T(e.Folder,13),ok?null:Note(e.Error,"orange"),Wrap(
                e.Files.TryGetValue("zh",out var zh)?Btn("打开中文",()=>OpenCopy(zh),"file"):null,
                e.Files.TryGetValue("en-zh",out var dual)?Btn("打开双语",()=>OpenCopy(dual),"book"):null,
                ok?Btn("打开所在目录",()=>OpenCopy(e.Folder,true),"folder"):null,
                Btn("重新导出",Again,"repeat","link"))),"bg",15,13,"line",10);
    }
}
