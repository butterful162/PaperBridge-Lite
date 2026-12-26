using System.Diagnostics;
using System.IO;
using System.Windows;

namespace PaperBridge;

partial class Shell
{
    record Accounts(string Cli,string Source,string Version,string Path,string Slot,int Epoch);
    Accounts? accounts;
    readonly AccountHistory summaries=new();
    string accountNote="检查本机登录与凭据槽，不调用翻译模型。";

    FrameworkElement BackendSettings()
    {
        bool enabled=!LocalStore.TestBuild&&!MemoryLocked;
        bool hasSlot=accounts?.Epoch>0;
        return V(10,Between(Heading("后端与凭据","lock"),
            Btn("检查状态",()=>Act(()=>RefreshAccounts()),"repeat","",enabled)),
            Between(T("Codex CLI · "+(accounts?.Cli??"尚未检查"),13),
                Wrap(Btn("选择 codex.exe",ChooseCli,"folder","",enabled),
                     Btn("恢复自动识别",()=>Act(()=>RefreshAccounts("")),"repeat","",enabled),
                     Btn("登录帮助",LoginHelp,"terminal","",enabled))),
            accounts==null?null:T($"{accounts.Source}  ·  {(accounts.Version==""?"版本未知":accounts.Version)}",13),
            string.IsNullOrEmpty(accounts?.Path)?null:T(accounts.Path,12,"muted"),
            Between(T("DeepSeek · "+(hasSlot?"槽尾号 "+accounts!.Slot[^6..]+" · 第 "+accounts.Epoch+" 代":
                accounts==null?"尚未检查":"未配置"),13),
                Wrap(Btn(hasSlot?"更换密钥":"添加密钥",()=>SlotDialog(hasSlot?"rotate":"add"),"lock","",enabled&&accounts!=null),
                     hasSlot?Btn("停用",()=>SlotDialog("revoke"),"stop","",enabled):null)),
            T(LocalStore.TestBuild?"离线测试不访问登录和凭据。":accountNote,12,"muted"));
    }
    void ChooseCli()
    {
        if(MemoryLocked||LocalStore.TestBuild)return;
        var dialog=new Microsoft.Win32.OpenFileDialog{
            Title="选择本机可信的 Codex CLI",Filter="Codex CLI|codex.exe",CheckFileExists=true
        };
        if(dialog.ShowDialog(this)==true)Act(()=>RefreshAccounts(dialog.FileName));
    }
    async Task RefreshAccounts(string? selection=null)
    {
        try{
            var fresh=await Command<Accounts>(selection==null?"accounts":"select-cli",path:selection);
            accounts=fresh with {Cli=summaries.Display(fresh.Path,fresh.Cli)};
            catalog=await LocalStore.Call<Catalog>(new{action="catalog"});
            accountNote=fresh.Path==""?"没有找到 Codex CLI。点登录帮助查看安装步骤，或添加自己的 DeepSeek 密钥。":"沿用现有 ChatGPT 登录。密钥只在原生无回显窗口输入，状态不代表账户余额或模型权限。";
        }finally{Draw(true);}
    }
    void LoginHelp()=>Modal("Codex CLI 登录",V(12,
        Note("已登录 ChatGPT 时直接复用。优先使用手动路径，自动识别依次检查 PATH 和当前用户的 WindowsApps 安装。可在设置中选择可信的 codex.exe。"),
        Note("未安装时请按官方 Windows 指引安装 Codex CLI，然后重新启动或选择 codex.exe。"),
        Btn("查看安装指引",()=>Process.Start(new ProcessStartInfo("https://developers.openai.com/codex/windows/"){UseShellExecute=true}),"help"),
        Note("未登录时可打开原生登录窗口。完成后点“检查状态”刷新本机模型目录。"),
        Right(Wrap(Btn("返回",Dismiss),Btn("打开登录窗口",()=>LaunchAccount("gui-login"),"terminal","primary")))));
    void SlotDialog(string op)
    {
        var slot=accounts!;
        if(op!="add"&&slot.Epoch<1)return;
        string[] args=op=="add"?["api","slot","add"]:["api","slot",op,slot.Slot,"--epoch",slot.Epoch.ToString()];
        Modal("DeepSeek · 本机凭据",V(12,Note(op=="revoke"?
            "仅停用本机槽，不撤销供应商密钥。请在原生窗口按提示确认。":
            "请等待原生窗口出现无回显提示，再输入密钥。不要粘贴到聊天、界面或日志中。"),
            Note("更换或停用后，旧代次计划不能继续使用。此操作不发起翻译。"),
            Right(Wrap(Btn("取消",Dismiss),Btn("打开原生窗口",()=>LaunchAccount(args),"lock","primary")))));
    }
    void LaunchAccount(params string[] args)
    {
        if(MemoryLocked||LocalStore.TestBuild)return;
        Dismiss();
        Act(async()=>{
            string root=Path.GetDirectoryName(LocalStore.Desktop)!;
            var start=new ProcessStartInfo(PdfPage.Python){
                UseShellExecute=false,CreateNoWindow=false,WorkingDirectory=root,
                ArgumentList={"-I","-B","-X","utf8",Path.Combine(root,@"skills\paperbridge-lite\scripts\entry.py")}
            };
            foreach(var a in args)start.ArgumentList.Add(a);
            using var child=Process.Start(start)??throw new IOException();
            await child.WaitForExitAsync();
            await RefreshAccounts();
            if(child.ExitCode!=0)Info("登录或凭据操作未完成，请核对状态。");
        });
    }
}
