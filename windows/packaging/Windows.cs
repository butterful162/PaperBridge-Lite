using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Security.Cryptography;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

static partial class Windows
{
    const string Name="PaperBridge-Lite", Exe=Name+".exe", Index="files.sha256";
    const string Key=@"Software\Microsoft\Windows\CurrentVersion\Uninstall\PaperBridge-Lite";
    static readonly string Self=Application.ExecutablePath, Home=Path.GetDirectoryName(Self);
    static readonly string Local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
    static readonly string[] Links={Environment.GetFolderPath(Environment.SpecialFolder.Programs),
                                   Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory)};
    static bool quiet;
    static volatile string status=null;
    static string Quote(string path){return "\""+path+"\"";}
    static bool Same(string a,string b){return String.Equals(a,b,StringComparison.OrdinalIgnoreCase);}
    static string Installed(){
        using(var k=Registry.CurrentUser.OpenSubKey(Key))return k==null?"":(string)k.GetValue("InstallLocation","");
    }
    static void Need(bool ok,string message){if(!ok)throw new IOException(message);}
    static string Hash(string path){
        using(var stream=File.OpenRead(path))
        using(var h=SHA256.Create()) return BitConverter.ToString(h.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
    }
    static Form Panel(string title,int height){
        return new Form{Text=Name+"   ·   "+Build.Version,Icon=Icon.ExtractAssociatedIcon(Self),StartPosition=FormStartPosition.CenterScreen,
            Font=new Font("Microsoft YaHei UI",10),ClientSize=new Size(540,height),FormBorderStyle=FormBorderStyle.FixedDialog,
            BackColor=Color.White,MaximizeBox=false,AutoScaleMode=AutoScaleMode.Dpi,
            Controls={new Label{Text=title,Left=24,Top=20,Width=495,Height=32,ForeColor=Color.FromArgb(25,79,165),Font=new Font("Microsoft YaHei UI",12,FontStyle.Bold)}}};
    }
    static void Progress(string text,Action action){
        if(quiet){action();return;}
        Exception failure=null;
        using(var f=Panel(text,104)){
            f.ControlBox=false;
            f.Controls.Add(new ProgressBar{Left=24,Top=65,Width=490,Height=8,Style=ProgressBarStyle.Marquee});
            var label=(Label)f.Controls[0];
            using(var timer=new System.Windows.Forms.Timer{Interval=300}){
            timer.Tick+=delegate{if(status!=null)label.Text=status;};
            timer.Start();
            f.Shown+=async delegate{try{await Task.Run(action);}catch(Exception e){failure=e;}finally{f.Close();}};
            f.ShowDialog();
            }
        }
        if(failure!=null)throw failure;
    }
    static void Shortcuts(string dir,bool remove,bool desktop){
        dynamic shell=Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        foreach(var folder in Links){
            if(String.IsNullOrEmpty(folder))continue;
            var file=Path.Combine(folder,Name+".lnk");
            dynamic link=shell.CreateShortcut(file);
            string target=Path.Combine(dir,Exe);
            if(File.Exists(file)&&!Same(link.TargetPath,target))continue;
            if(remove||(!desktop&&folder==Links[1])){
                if(File.Exists(file))File.Delete(file);
            }else{
                link.TargetPath=target; link.WorkingDirectory=dir;link.IconLocation=target+",0";link.Save();
            }
        }
    }
    // The expected file list is fixed at build time. Never recurse through a user junction.
    const string Broken="缺少文件或完整性检查失败，请重新安装。";
    static void Verify(string dir,bool remove){
        try{VerifyFiles(dir,remove);}
        catch(FileNotFoundException){throw new IOException(Broken);}
        catch(DirectoryNotFoundException){throw new IOException(Broken);}
    }
    static void VerifyFiles(string dir,bool remove){
        string index=Path.Combine(dir,Index);
        Need(File.Exists(index)&&Hash(index)==Build.Pin,Broken);
        var dirs=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var files=new List<string>();
        foreach(var row in File.ReadLines(index)){
            var path=Path.Combine(dir,row.Substring(65).Replace('/','\\'));
            if(remove&&!File.Exists(path))continue;
            for(string d=Path.GetDirectoryName(path);!Same(d,dir)&&dirs.Add(d);d=Path.GetDirectoryName(d))
                Need(Directory.Exists(d)&&(File.GetAttributes(d)&FileAttributes.ReparsePoint)==0,Broken+"\n"+row.Substring(65));
            bool intact=File.Exists(path)&&Hash(path)==row.Substring(0,64);
            if(remove&&!intact)continue;
            Need(intact,Broken+"\n"+row.Substring(65));
            files.Add(path);
        }
        if(!remove)return;
        foreach(var path in files)File.Delete(path);
        foreach(var d in dirs.OrderByDescending(s=>s.Length))
            if(Directory.Exists(d)&&!Directory.EnumerateFileSystemEntries(d).Any())Directory.Delete(d);
        File.Delete(index);File.Delete(Path.Combine(dir,Exe));
        if(!Directory.EnumerateFileSystemEntries(dir).Any())Directory.Delete(dir);
    }

#if SETUP
    static readonly string[] Values={"DisplayName","DisplayVersion","InstallLocation","DisplayIcon","UninstallString"};
    static void CheckSpace(string dir){
        long required=checked(Build.Size+Build.Expanded+256L*1024*1024);
        long free=new DriveInfo(Path.GetPathRoot(dir)).AvailableFreeSpace;
        Need(free>=required,String.Format("安装磁盘可用空间不足。需要至少 {0} MiB，当前可用 {1} MiB。",
            (required+1048575)/1048576,free/1048576));
    }
    static void Install(string dir,bool desktop,bool prepare,string cache){
        Prerequisites();
        if(prepare)Need(!Directory.Exists(dir)&&!File.Exists(dir),"准备目录必须尚不存在。");
        string previous=prepare?"":Installed();
        bool upgrade=Same(dir,previous);
        Need(previous==""||upgrade||!Directory.Exists(previous),"已安装在 "+previous+"。更换目录前请先卸载。");
        Need(dir.Length<=90&&dir.Length>3&&Path.IsPathRooted(dir)&&new DriveInfo(Path.GetPathRoot(dir)).DriveType==DriveType.Fixed,
             "请选择长度不超过 90 个字符的本机固定磁盘目录。");
        string profile=Path.Combine(Local,Name);
        Need(!(dir+"\\").StartsWith(profile+"\\",StringComparison.OrdinalIgnoreCase),"请勿安装到用户数据目录。");
        bool exists=Directory.Exists(dir);
        if(exists){
            Need((File.GetAttributes(dir)&FileAttributes.ReparsePoint)==0,"安装目录不可重定向。");
            Need(!Directory.EnumerateFileSystemEntries(dir).Any()||(upgrade&&File.Exists(Path.Combine(dir,Index))&&File.Exists(Path.Combine(dir,Exe))),
                "请选择空目录，已有文件不会被覆盖。");
        }
        CheckSpace(dir);
        string stage=dir+".new-"+Guid.NewGuid().ToString("N").Substring(0,10);
        string old=dir+".previous-"+DateTime.Now.ToString("yyyyMMddHHmmss");
        string zip=stage+".zip";
        bool staged=false,createdZip=false;
        Need(!Directory.Exists(stage)&&!Directory.Exists(old),"暂存或回退目录已存在，请稍后重试。");
        // Snapshot exactly the registration values and links that this installation manages.
        var prior=new Dictionary<string,object>();
        bool hadKey;
        using(var k=Registry.CurrentUser.OpenSubKey(Key)){
            hadKey=k!=null;
            if(hadKey)foreach(var value in Values)prior[value]=k.GetValue(value,null,RegistryValueOptions.DoNotExpandEnvironmentNames);
        }
        var links=Links.Where(x=>!String.IsNullOrEmpty(x)).Select(x=>Path.Combine(x,Name+".lnk"))
            .Distinct().ToDictionary(x=>x,x=>File.Exists(x)?File.ReadAllBytes(x):null);
        try{
            Directory.CreateDirectory(stage);
            staged=true;
            using(var src=File.OpenRead(Self))
            using(var dest=new FileStream(zip,FileMode.CreateNew)){
                createdZip=true;
                src.Seek(-Build.Size,SeekOrigin.End);src.CopyTo(dest);
            }
            Need(Hash(zip)==Build.Pin,"安装包损坏，请重新获取完整文件。");
            ZipFile.ExtractToDirectory(zip,stage);
            File.Delete(zip);createdZip=false;
            Obtain(stage,cache);
            if(prepare){Directory.Move(stage,dir);staged=false;return;}
            if(exists)Directory.Move(dir,old);
            bool switched=false;
            try{
                Directory.Move(stage,dir);
                switched=true;
                staged=false;
                using(var k=Registry.CurrentUser.CreateSubKey(Key)){
                    k.SetValue("DisplayName",Name);k.SetValue("DisplayVersion",Build.Version);
                    k.SetValue("InstallLocation",dir);k.SetValue("DisplayIcon",Path.Combine(dir,Exe));
                    k.SetValue("UninstallString",Quote(Path.Combine(dir,Exe))+" /uninstall");
                }
                Shortcuts(dir,false,desktop);
            }catch{
                if(switched){Directory.Move(dir,stage);staged=true;}
                if(exists)Directory.Move(old,dir);
                if(switched){
                    if(!hadKey)Registry.CurrentUser.DeleteSubKey(Key,false);
                    else using(var k=Registry.CurrentUser.CreateSubKey(Key)){
                        foreach(var pair in prior){
                            if(pair.Value==null)k.DeleteValue(pair.Key,false);
                            else k.SetValue(pair.Key,pair.Value);
                        }
                    }
                    foreach(var pair in links){
                        if(pair.Value==null){if(File.Exists(pair.Key))File.Delete(pair.Key);}
                        else if(!File.Exists(pair.Key)||!File.ReadAllBytes(pair.Key).SequenceEqual(pair.Value))
                            File.WriteAllBytes(pair.Key,pair.Value);
                    }
                }
                throw;
            }
            // After commit, a different build remains available as a rollback copy.
            if(exists)try{
                if(!Directory.EnumerateFileSystemEntries(old).Any())Directory.Delete(old);
                else if(Hash(Path.Combine(old,Exe))==Hash(Path.Combine(dir,Exe))){
                    using(var proc=Process.Start(Path.Combine(dir,Exe),"/cleanup "+Quote(old)))proc.WaitForExit();
                }
            }catch(IOException){}catch(UnauthorizedAccessException){}catch(System.ComponentModel.Win32Exception){}
        }finally{
            try{if(createdZip)File.Delete(zip);}
            finally{
                if(staged&&Directory.Exists(stage)&&Same(Path.GetFullPath(stage),stage)
                    &&(File.GetAttributes(stage)&FileAttributes.ReparsePoint)==0)
                    Directory.Delete(stage,true);
            }
        }
    }
    static void Setup(string[] args){
        bool desktop=true;
        bool prepare=args.Length==4&&args[0]=="/prepare"&&args[2]=="/quiet";
        string cache="";
        if(quiet){
            Need(prepare&&args[3].Length>0&&args[3].Split(';').All(d=>Path.IsPathRooted(d)&&Directory.Exists(d)&&!d.Contains("\"")&&!d.EndsWith("\\")),
                "静默模式仅供离线准备验证，必须指定完整本地输入。");
            cache=args[3];
        }else Need(args.Length==0,"请双击安装器启动。");
        string dir=prepare?args[1]:Installed();
        if(dir=="")dir=Path.Combine(Local,"Programs",Name);
        if(quiet){desktop=false;}
        else using(var f=Panel("联网安装 PaperBridge-Lite",365)){
            var box=new TextBox{Text=dir,Left=24,Top=92,Width=394};
            var browse=new Button{Text="浏览…",Left=428,Top=90,Width=86,Height=30};
            var check=new CheckBox{Text="创建桌面快捷方式",Checked=true,Left=24,Top=135,Width=400};
            browse.Click+=delegate{using(var pick=new FolderBrowserDialog{Description="选择安装目录"})if(pick.ShowDialog()==DialogResult.OK)box.Text=pick.SelectedPath;};
            var terms=new LinkLabel{Text="查看下载来源、许可与安装条件",Left=24,Top=240,Width=450};
            terms.LinkClicked+=delegate{Terms();};
            f.Controls.AddRange(new Control[]{box,browse,check,terms,
                new Label{Text="当前用户安装。下载约 756 MiB，建议预留 3 GB。",Left=24,Top=56,Width=490},
                new Label{Text="将从微软、PyPI、conda-forge 等站点直接获取运行环境及模型。请先核对来源与条款，确认后开始联网。卸载保留用户数据。",Left=24,Top=170,Width=490,Height=66},
                new Button{Text="确认并联网安装",DialogResult=DialogResult.OK,Left=346,Top=295,Width=169,Height=38,BackColor=Color.RoyalBlue,ForeColor=Color.White}});
            if(f.ShowDialog()!=DialogResult.OK)return;
            dir=box.Text.Trim();desktop=check.Checked;
        }
        dir=Path.GetFullPath(dir).TrimEnd('\\');
        Progress("正在校验并安装运行环境…",()=>Install(dir,desktop,prepare,cache));
        if(!quiet)MessageBox.Show("安装完成。请从开始菜单打开 "+Name+"。",Name);
    }
#else
    static string RunPython(string script,string args){
        var start=new ProcessStartInfo(Path.Combine(Home,@"app\runtime\python\python.exe"),
            "-I -B -X utf8 "+Quote(Path.Combine(Home,@"app\desktop",script))+" "+args){
            UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=Path.Combine(Home,"app"),
            RedirectStandardOutput=script=="maintenance.py"
        };
        if(start.RedirectStandardOutput)start.StandardOutputEncoding=System.Text.Encoding.UTF8;
        using(var p=Process.Start(start)){
            var result=start.RedirectStandardOutput?p.StandardOutput.ReadToEnd().Trim():"";
            p.WaitForExit();
            Need(p.ExitCode==0,script=="maintenance.py"?"数据维护失败。请选择本用户创建的完整备份，检查保存位置及磁盘空间。":
                "无法完成启动或运行。请检查内存、用户目录和随附的运行环境。");
            return result;
        }
    }
    static void Maintenance(){
        var choice=MessageBox.Show("是 — 创建本机备份\n否 — 恢复工作区或只读历史资料\n取消 — 退出\n\n含工作区与论文资料，不备份密钥和派发授权，仅限同机同一 Windows 用户。备份文件本身未加密，请妥善保管。外部原文和导出文件请另行备份。",Name,MessageBoxButtons.YesNoCancel);
        if(choice==DialogResult.Cancel)return;
        bool save=choice==DialogResult.Yes;
        using(FileDialog pick=save?(FileDialog)new SaveFileDialog{FileName=Name+"-"+DateTime.Now.ToString("yyyyMMdd-HHmmss")+".zip"}:new OpenFileDialog()){
            pick.Filter="PaperBridge-Lite (*.zip)|*.zip";
            if(pick.ShowDialog()!=DialogResult.OK)return;
            if(save)Need(!File.Exists(pick.FileName),"备份已存在，请选择新名称。");
            else if(MessageBox.Show("用量、冻结状态和密钥不会回退。仅当本机任务记录一致时恢复工作区并另存原目录。其他备份仅提取只读历史资料。继续吗？",Name,MessageBoxButtons.OKCancel)!=DialogResult.OK)return;
            string result="";
            Progress("正在核验并处理本地数据…",()=>result=RunPython("maintenance.py",(save?"backup ":"restore ")+Quote(pick.FileName)));
            MessageBox.Show(result,Name);
        }
    }
    static void Remove(string dir){
        Need(Same(dir,Installed())&&!Same(dir,Home)&&Same(Hash(Self),Hash(Path.Combine(dir,Exe))),"安装位置不匹配。");
        Progress("正在卸载，保留用户数据…",delegate{
            Verify(dir,true);
            Shortcuts(dir,true,false);
            Registry.CurrentUser.DeleteSubKey(Key,false);
        });
        if(!quiet)MessageBox.Show("已卸载。论文、设置和历史记录均保留。",Name);
    }
#endif
    [STAThread]
    static int Main(string[] args){
        Application.EnableVisualStyles();quiet=args.Contains("/quiet");
        try{
#if CLIENT
            if(args.Length==2&&args[0]=="/cleanup"){
                quiet=true;
                Need(Same(Home,Installed())&&System.Text.RegularExpressions.Regex.IsMatch(args[1],"^"+System.Text.RegularExpressions.Regex.Escape(Home)+@"\.previous-\d{14}$"),"无效的升级路径。");
                Need(Hash(Self)==Hash(Path.Combine(args[1],Exe)),"升级记录不匹配。");
                Verify(args[1],true);return 0;
            }
            if(args.Length>0&&args[0]=="/uninstall"){
                if(!quiet&&MessageBox.Show("移除程序和快捷方式？保留所有用户数据。",Name,MessageBoxButtons.OKCancel)!=DialogResult.OK)return 0;
                var temp=Path.Combine(Path.GetTempPath(),"PaperBridge-remove-"+Guid.NewGuid().ToString("N")+".exe");
                File.Copy(Self,temp);
                Process.Start(new ProcessStartInfo(temp,"/remove "+Quote(Home)+" "+Process.GetCurrentProcess().Id+(quiet?" /quiet":"")){UseShellExecute=false,WorkingDirectory=Path.GetTempPath()});
                return 0;
            }
            if(args.Length>=3&&args[0]=="/remove"){
                try{using(var parent=Process.GetProcessById(Int32.Parse(args[2])))parent.WaitForExit(15000);}catch(ArgumentException){}
            }
#endif
            using(var mutex=new Mutex(false,@"Local\PaperBridge-Lite-Session")){
                try{Need(mutex.WaitOne(args.Contains("/data")?30000:0),"请先关闭正在运行的 PaperBridge-Lite。");}catch(AbandonedMutexException){}
                try{
#if SETUP
                    Setup(args);
#else
                    if(args.Length>=3&&args[0]=="/remove"){Remove(args[1]);return 0;}
                    Progress("正在检查 PaperBridge-Lite 运行环境…",()=>Verify(Home,false));
                    if(args.Length==0)RunPython("supervise_gui.py","");
                    else if(args[0]=="/data")Maintenance();
                    else if(!args.Contains("/verify"))return 2;
#endif
                }finally{mutex.ReleaseMutex();}
            }
            return 0;
        }catch(Exception e){
            if(!quiet)MessageBox.Show(e.Message,Name,MessageBoxButtons.OK,MessageBoxIcon.Warning);
            else Console.Error.WriteLine(e.Message);
            return 1;
        }
    }
}
