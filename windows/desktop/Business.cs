using System.IO;
using System.Windows.Input;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using F=System.Windows.FrameworkElement;

namespace PaperBridge;

record Job(string Id,string Binding,string Source,Evidence Origin,int Revision,string Domain,string State,
    string Run,long Rank,string Stage,string[] Events,JsonElement Plan,long[] Spent,long[] Held,int Calls,
    int Completed,int Batch,bool Unknown,long Expires,long? Tokens,JsonElement? Receipt)
{
    public long StartedAt {get;init;}
    public int Drafted {get;init;}
    public int Basic {get;init;}
    public Dictionary<string,int>? Durations {get;init;}
    public string TimeText(){
        if(StartedAt<=0)return "";
        long elapsed=Math.Max(0,(Receipt?.GetProperty("time").GetInt64()??DateTimeOffset.UtcNow.ToUnixTimeSeconds())-StartedAt);
        static string Clock(long n)=>$"{n/60}分{n%60:00}秒";
        string times=Durations==null?"":string.Join("  ",Durations.Select(k=>$"{k.Key} {Clock(k.Value)}"));
        int done=Completed-(Resume?.GetProperty("reviewed").GetInt32()??0);
        int left=Plan.GetProperty("units").GetInt32()-Completed;
        string eta=Live?(done>0&&left>0?" · 预计翻译剩余 "+Clock(elapsed*left/done):left==0?" · 等待双版回读":" · 预计剩余时间待估算"):"";
        return $"已用 {Clock(elapsed)}{eta}  {times}";
    }
    public string? BatchStatus {get;init;}
    public bool VerifiedStop {get;init;}
    public string? CheckError {get;init;}
    public JsonElement? PartialReading {get;init;}
    public bool CanCheck {get;init;}
    public bool Offline {get;init;}
    public bool CanRetain=>CanRecover&&Assessment is {} a&&a.GetProperty("reviewed").GetInt32()>0;
    public JsonElement? Assessment {get;init;}
    public long? KnownTokens {get;init;}
    public int Unverified {get;init;}
    public JsonElement? Resume=>Plan.TryGetProperty("resume",out var r)?r:null;
    public bool Started {get;init;}
    public bool CanRecover=>!CanCheck&&Started&&(Plan.GetProperty("api").GetBoolean()?
        State=="blocked"&&!Unknown&&!Offline:State is "frozen" or "blocked");
    public bool StopsQueue=>State=="frozen"&&(!VerifiedStop||Plan.GetProperty("api").GetBoolean());
    public int[] Retained=>Plan.TryGetProperty("retained",out var pages)?pages.Deserialize<int[]>()??[]:[];
    public static string Partial(int[] pages)=>$"部分翻译 · 第 {string.Join("、",pages)} 页无法安全分离图文，将整页保留原文，不发送该页内容。";
    public string BatchLabel=>$"批次 {(Batch>0?Batch.ToString():"未取得")} / {Plan.GetProperty("batches").GetArrayLength()}"+
        (string.IsNullOrEmpty(BatchStatus)?"":" · "+BatchStatus);
    public bool Live=>State is "running" or "cancelling";
    public long Order=>Live?0:State=="queued"?Rank:long.MaxValue;
    public object Ticket=>new {Id,Binding,Source,Origin,Revision,Domain,Run};
    public bool Terminal=>PartialReading!=null||State is "complete" or "cancelled" or "expired"||
        State=="blocked"&&!CanRecover&&!CanCheck&&!Offline;
    public string Label=>PartialReading is {} copy?(copy.GetProperty("partial").GetBoolean()?"部分翻译完成":"阅读版已生成"):
        CanCheck?"待恢复回读":BatchStatus?.Contains("请求超时")==true?"请求超时 · 待恢复":
        CanRecover?"待恢复":State switch{
        "review"=>"待核对","queued"=>"已确认 · 排队中","running"=>"执行中","cancelling"=>"取消中",
        "frozen"=>"未决 · 已冻结","cancelled"=>"已取消","complete"=>Retained.Length>0?"部分翻译结束":Domain=="TEST_ONLY_G2A"?"演练结束":"翻译结束",
        "expired"=>"需重新确认",_=>"翻译失败"};
}

partial class Shell
{
    static string ModeLabel=>LocalStore.TestBuild?"离线测试":"逐篇确认";
    readonly string session=Guid.NewGuid().ToString("N");
    bool pumping,changing,closeRequested;
    string sessionError="";
    Job[] jobs=[];
    Task commandTask=Task.CompletedTask,pumpTask=Task.CompletedTask;
    static string Cost(long n)=>$"¥{n/1000000m:0.000000}";
    bool Locked(LocalItem d)=>d.Job?.CanRecover==true||d.Job is {State:"queued" or "running" or "cancelling" or "frozen"};
    bool Occupied=>pumping||jobs.Any(j=>j.Live||j.State=="queued");
    Task<T> Command<T>(string op,LocalItem? d=null,Job? j=null,string? path=null,JsonElement? choice=null,object? edit=null)=>LocalStore.Call<T>(new {
        op,path,session,choice,edit,resume=op=="confirm"?j?.Resume:null,retained=op=="confirm"?j?.Retained:null,workspace=Path.GetFileNameWithoutExtension(stateFile),ticket=j?.Ticket,
        origin=d?.Active,config=d?.Request(vm.Batch)
    },business:true,fixture:op is "versions" or "deliver");

    readonly SemaphoreSlim statusGate=new(1,1);
    int refreshVersion;
    async Task RefreshJobs(bool attach=false,bool inspect=false)
    {
        int version=++refreshVersion;
        await statusGate.WaitAsync();
        try{
            var next=await Command<Job[]>(inspect?"inspect":attach?"attach":"status");
            if(version!=refreshVersion)return;
            if(next.Any(j=>j.Domain!=(LocalStore.TestBuild?"TEST_ONLY_G2A":"GUI_LITE")))throw new InvalidDataException();
            jobs=next;
            foreach(var d in items){
                var updated=jobs.LastOrDefault(x=>x.Source==d.Digest&&x.Origin==d.Active&&x.Revision==d.Revision);
                if(updated?.Id!=d.Job?.Id)d.Packet=null;
                d.Job=updated;
            }
            sessionError="";
        }catch(Exception e){sessionError="无法核实后端队列，禁止派发。"+Explain(e);}
        finally{statusGate.Release();}
    }
    async Task Change(Func<Task> action)
    {
        if(changing||busy||closeRequested)return;
        changing=true;
        try{await action();}
        catch(Exception e){await RefreshJobs();changing=false;Draw(true);Info(Explain(e));}
        finally{changing=false;if(closeRequested&&!pumping&&!busy)Close();else if(view=="settings"&&!Overlay)Draw(true);}
    }
    void Act(Func<Task> action)=>commandTask=Change(action);
    F? SessionNotice()
    {
        var warning=sessionError!=""?sessionError:jobs.Any(j=>j.StopsQueue)?"存在未核实任务，暂停新增授权和派发。":
            jobs.Any(j=>j.CanRecover)?"任务已停止，原任务与历史用量保留。续译需要重新确认。":"";
        return warning==""&&checkResult==""?null:V(5,warning==""?null:Note(warning,"orange"),
            checkResult==""?null:Note(checkResult),
            Right(Btn(checking?"正在检查…":"核对后端状态",()=>Act(CheckBackend),"repeat","",!checking)));
    }
    bool checking;
    string checkResult="";
    async Task CheckBackend()
    {
        checking=true;checkResult="正在检查执行回执、用量、缓存和检查点…";Draw(true);
        try{
            await Task.Yield();
            await RefreshJobs(inspect:true);
            var failed=jobs.Where(x=>!string.IsNullOrEmpty(x.CheckError)).Select(x=>x.CheckError);
            var reason=sessionError!=""?sessionError:string.Join(" · ",failed);
            var result=reason!=""?"核对失败 · "+reason:jobs.Any(x=>x.StopsQueue)?"核对完成 · 仍有未决记录，继续冻结。":
                jobs.Any(x=>x.CanRecover)?"核对完成 · 旧执行已退出，已校验缓存，未重新派发。":"核对完成 · 已同步后端状态。";
            checkResult=$"{DateTime.Now:HH:mm:ss}  {result}";
        }finally{checking=false;Draw(true);}
    }
    static string RecoveryText(JsonElement r)
    {
        int N(string k)=>r.GetProperty(k).GetInt32();
        var u=r.GetProperty("prior");
        var phase=r.GetProperty("phase").GetString() switch{
            "drafts"=>$"第 {N("batch")} 批草稿","reviewed"=>$"第 {N("batch")} 批审校",
            "repair_drafts"=>$"第 {N("batch")} 批草稿定修","repair_reviewed"=>$"第 {N("batch")} 批审校定修",_=>"仅恢复排版"};
        var repair=r.TryGetProperty("repairs",out var groups)&&groups.GetArrayLength()>0?
            "待定修 · "+string.Join("、",groups.EnumerateArray().Select(g=>
                $"第 {g.GetProperty("batch")} 批{(g.GetProperty("stage").GetString()=="drafts"?"草稿":"审校")} {g.GetProperty("keys").GetArrayLength()} 个"))+"\n":"";
        return repair+$"可复用 {N("reviewed")} 个审校结果、{N("drafts")-N("reviewed")} 个待审草稿 · 剩余 {N("remaining")} 个单元 · {phase}\n"+
            $"历史已派发 {u.GetProperty("model_calls")} 次 · 已确认 {u.GetProperty("total_tokens")} Token · 未核实 {u.GetProperty("model_calls_without_usage")} 次\n"+
            $"预计新增 {N("expected")} 次 · 含历史、补译和定修累计最多 {N("limit")} 次";
    }
    void ShowPartialFolder(JsonElement record)
    {
        var path=record.GetProperty("folder").GetString()??"";
        var work=Path.GetFullPath(Path.Combine(LocalStore.Data,@"..\work"));
        if(!Directory.Exists(path)||Path.GetFileName(path)!="pdf"||Directory.GetParent(path)?.Parent?.FullName!=work){
            Info("候选目录已移动，请核对本地文件。");return;
        }
        System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(path){UseShellExecute=true});
    }
    async Task ReviewOriginals(LocalItem d,Job parent)
    {
        if(!parent.CanRetain||Occupied||d.Job!=parent)return;
        BeginLocal("核验可保留的英文单元与已审校缓存…");
        JsonElement offer;
        try{offer=await Command<JsonElement>("retention-plan",d,parent);}
        finally{busy=false;Draw(true);}
        var units=offer.GetProperty("units").EnumerateArray().ToArray();
        var list=string.Join("\n",units.Select(u=>$"第 {u.GetProperty("number")} 单元 · {u.GetProperty("reason")}\n{u.GetProperty("snippet")}"));
        var button=Btn("保留原文并排版",()=>Act(async()=>{
            if(!Overlay||Occupied||parent!=d.Job||d.Active!=parent.Origin)return;
            BeginLocal("正在离线排版并独立回读双版 PDF，不请求模型…");
            JsonElement result;
            try{
                result=await Command<JsonElement>("retain",d,parent,choice:offer.GetProperty("choice"));
                d.Packet=null;d.Progress=new();SaveLocal();
                await RefreshJobs();
            }finally{busy=false;Draw(true);}
            Modal("部分翻译 · 双版回读完成",V(10,T(d.Title,16,"title",true),
                Note($"保留 {units.Length} 个英文原文单元。未核实的历史用量仍保留。"),
                Right(Wrap(Btn("关闭",Dismiss),Btn("打开候选目录",()=>ShowPartialFolder(result),"folder","primary")))));
        }),"check","primary");
        Modal("核对原文保留范围",V(10,T(d.Title,16,"title",true),
            Note($"复用 {offer.GetProperty("reviewed")} 个审校结果。以下 {units.Length} 个未完成单元保留英文，不计入审校完成数。","orange"),
            T(list,13),Note("不调用模型，不消耗新增额度。原任务保留，可返回核对恢复计划继续定修。"),
            Right(Wrap(Btn("返回",Dismiss),button))),700);
    }
    async Task Withdraw(LocalItem d,Job proposal)
    {
        var result=await Command<Job>("cancel",d,proposal);
        if(result.State!="cancelled"||result.Calls!=proposal.Calls)throw new InvalidDataException("撤回状态有变化，请刷新队列。");
        await RefreshJobs();
        Draw(true);
    }
    async Task ReviewRecovery(LocalItem d,Job parent)
    {
        if(d.Job!=parent||!parent.CanRecover||d.Active==null||d.Report==null||d.Problem!="")return;
        current=d;view="pre";BeginLocal("核验旧任务、缓存和累计用量，重新生成本篇恢复计划…");
        Job j;
        try{j=await Command<Job>("recover",d,parent);}
        finally{busy=false;Draw(true);}
        var p=j.Plan;
        if(j.Resume is not {} r||current!=d||parent!=d.Job||j.Source!=d.Digest||j.Domain!="GUI_LITE"
            ||j.Origin!=d.Active||j.Revision!=d.Revision||j.State!="review"||p.GetProperty("api").GetBoolean()!=d.Custom!.Api
            ||r.GetProperty("parent").GetString()!=parent.Plan.GetProperty("root").GetString()
            ||p.GetProperty("treeLimitMiB").GetInt32()!=MemoryMode.Session.Active
            ||!j.Retained.SequenceEqual(parent.Retained))throw new InvalidDataException("恢复任务与原文绑定不匹配。");
        var confirm=Btn(Occupied?"继续翻译并加入队列":"继续翻译",()=>Act(async()=>{
            if(!Overlay||current!=d||view!="pre"||d.Job!=parent||d.Active!=j.Origin)return;
            discardProposal=null;Dismiss();BeginLocal("核验一次性续译授权和剩余额度…");
            try{await Command<Job>("confirm",d,j);await RefreshJobs();}
            finally{busy=false;}
            checkResult="";view="queue";query="";Draw();
            if(sessionError==""&&d.Job?.State=="queued"&&!pumping)pumpTask=Pump();
        }),"shield","primary");
        bool api=p.GetProperty("api").GetBoolean();
        var spent=api?r.GetProperty("priorSpent"):default;
        var limits=p.GetProperty("limits");
        string message=api?
            $"复用 {r.GetProperty("reviewed")} 个审校结果 · 余下 {r.GetProperty("remaining")} 个单元 · 预计新增 {p.GetProperty("regular").GetProperty("requests")} 次\n"+
            $"已结算 {spent[0]} 次 · {spent[1]} Token · {Cost(spent[2].GetInt64())}\n"+
            $"累计上限 {limits[0]} 次 · {limits[1]} Token · {Cost(limits[2].GetInt64())} · 价表 {p.GetProperty("price")}":RecoveryText(r);
        Modal("核对恢复计划 · 仅限本篇",V(10,T(d.Title,16,"title",true),T(d.Path,12,"muted"),
            Note(message),j.Retained.Length>0?Note(Job.Partial(j.Retained),"orange"):null,
            Pair("原任务",r.GetProperty("parent").ToString()),Pair("新计划",p.GetProperty("root").ToString()),
            Pair("执行参数",$"{(api?"DeepSeek":"Codex CLI")} · {p.GetProperty("model")} / {p.GetProperty("effort")} · {MemoryMode.Current}"),
            Pair("原范围",$"页码 {p.GetProperty("pages")} · 共 {p.GetProperty("units")} 单元 · PDF 优化{(p.GetProperty("optimize").GetBoolean()?"开":"关")}"),
            Pair("使用账户",p.GetProperty("credential").ToString()),
            Note(RetryNotice(d.Custom!,p)),
            Pair("本次有效至",DateTimeOffset.FromUnixTimeSeconds(j.Expires).ToLocalTime().ToString("G")),
            Note(api?"将向 DeepSeek 发送缺项所需文本、上下文和草稿，消耗账户余额。继续使用原预算和期限。":
                r.GetProperty("remaining").GetInt32()==0?"全部审校结果已齐备，仅重新排版，不发送翻译请求。":
                "将向 Codex CLI 发送剩余任务所需文本和上下文并消耗账户额度。未核实的请求可能已消耗额度，继续即接受重复消耗风险。旧用量记录不会清零。","orange"),
            Right(Wrap(Btn("返回核对",Dismiss),confirm))),720);
        discardProposal=()=>Act(()=>Withdraw(d,j));
    }
    static string RetryNotice(Options c,JsonElement plan){
        string run=plan.TryGetProperty("runSeconds",out var n)?$" · 运行最多 {n.GetInt32()/60} 分钟":" · 不超过计划和价表有效期";
        return $"{c.ReviewLabel} · 单次 {c.Timeout} 秒{run}。"+(c.Api?
            "缺项可补发一次并定修，受总预算约束。网络未决保留预留，不自动重发。":
            c.Retries==0?"网络失败不自动重试。":$"确认即同意每次网络失败或超时后最多重试 {c.Retries} 次，可能重复消耗额度，计入累计上限。");
    }
    async Task ReviewBusiness(LocalItem d)
    {
        if(d.Active==null||d.Report==null||Locked(d)||current!=d||d.Problem!="")return;
        BeginLocal(LocalStore.TestBuild?"核对隔离证据，生成独立测试计划…":"重新生成正式计划，核对凭据、范围及预算上限…");
        Job j;
        try{
            j=await Command<Job>("stage",d);
            await RefreshJobs();
        }finally{busy=false;Draw(true);}
        if(current!=d||d.Job?.Binding!=j.Binding||d.Active!=j.Origin||j.Source!=d.Digest||j.Revision!=d.Revision)
            throw new InvalidDataException("绑定已变化，请重新核对。");
        var plan=j.Plan;
        string P(string key)=>plan.GetProperty(key).ToString();
        var preview=d.Report.Value;
        var config=d.Custom!;
        bool api=plan.GetProperty("api").GetBoolean();
        var cap=plan.GetProperty("limits");
        string Amount(string key)=>Cost(plan.GetProperty(key).GetProperty("cost_micros").GetInt64());
        List<string> changes=[];
        if(P("scope")!=preview.GetProperty("paper").GetProperty("scope").GetString()||
            P("pages")!=preview.GetProperty("pages").ToString()||P("units")!=preview.GetProperty("units").ToString()||
            !JsonElement.DeepEquals(plan.GetProperty("batches"),preview.GetProperty("batches")))changes.Add("范围或批次");
        if(P("model")!=config.Model||P("effort")!=config.Effort||api!=config.Api||
            plan.GetProperty("optimize").GetBoolean()!=config.Optimize)changes.Add("执行参数");
        if(api){
            if(!JsonElement.DeepEquals(plan.GetProperty("priceSnapshot"),preview.GetProperty("price"))||
                !JsonElement.DeepEquals(plan.GetProperty("regular"),preview.GetProperty("regular"))||
                !JsonElement.DeepEquals(plan.GetProperty("maximum"),preview.GetProperty("maximum")))changes.Add("价表或估算");
            if(cap[0].GetInt32()!=preview.GetProperty("requested").GetInt32()||cap[1].ToString()!=config.Tokens||
                cap[2].GetDecimal()/1000000m!=decimal.Parse(config.Limit,System.Globalization.CultureInfo.InvariantCulture)||
                P("output")!=config.Output)changes.Add("预算或输出上限");
            if(!LocalStore.TestBuild&&P("epoch")=="0"){
                await Withdraw(d,j);
                Info("本次正式采集未绑定凭据，不可授权。请到设置中添加 DeepSeek 凭据，然后重新核对计划。","仅预检 · 未绑定");return;
            }
            if(!LocalStore.TestBuild&&P("route")!="direct")changes.Add("传输方式");
        }
        if(P("resource")!="low-memory"||plan.GetProperty("treeLimitMiB").GetInt32()!=MemoryMode.Session.Active
            ||changes.Count!=0||sessionError!=""||j.Domain!=(LocalStore.TestBuild?"TEST_ONLY_G2A":"GUI_LITE")
            ||P("digest")!=d.Digest||LocalStore.TestBuild!=plan.TryGetProperty("dispatchable",out var flag)
            ||LocalStore.TestBuild&&flag.GetBoolean())
            throw new InvalidDataException("正式计划与预检不一致，请重新核对。"+string.Join("、",changes));
        int[] retained=j.Retained;
        if(!retained.SequenceEqual(preview.GetProperty("retained").Deserialize<int[]>()??[]))
            throw new InvalidDataException("原文保留页发生变化，请重新预检。");
        string button=retained.Length==0?(Occupied?"确认并加入队列":"确认并开始翻译"):
            (Occupied?"确认部分翻译并加入队列":"确认部分翻译并开始");
        var confirm=Btn(button,()=>Act(async()=>{
            if(!Overlay||current!=d||view!="pre"||d.Job?.Binding!=j.Binding||d.Active!=j.Origin)return;
            discardProposal=null;Dismiss();
            BeginLocal("核对本篇授权与执行位…");
            try{
                await Command<Job>("confirm",d,j);
                await RefreshJobs();
            }finally{busy=false;}
            var next=items.SkipWhile(x=>x!=d).Skip(1).Concat(items.TakeWhile(x=>x!=d))
                .FirstOrDefault(x=>x.Active!=null&&x.Problem==""&&x.Report is {} r&&
                    r.GetProperty("state").GetString() is "auth" or "unbound"&&x.Job is null or {State:"review" or "expired"});
            if(next!=null){current=next;view="pre";}else view="queue";
            query="";Draw();
            if(sessionError==""&&d.Job?.State=="queued"&&!pumping)pumpTask=Pump();
        }),"shield","primary");
        var regions=plan.GetProperty("regions").EnumerateObject().SelectMany(x=>x.Value.EnumerateArray()
            .Select(a=>$"第 {x.Name} 页 {a.GetProperty("role")} {a.GetProperty("rect")}")).ToArray();
        Modal("本人确认 · "+ModeLabel,V(10,
            retained.Length>0?Note(Job.Partial(retained),"orange"):null,
            Note(LocalStore.TestBuild?"离线测试，不发送内容，不产生费用。":(api?"将消耗 DeepSeek 账户余额。":"将消耗 ChatGPT 账户额度。")+"仅发送选定文本、指令、术语及所需草稿，不上传 PDF。","orange"),
            T(d.Title,17,"title",true),T(d.Path,12,"muted"),Pair("SHA-256",d.Digest),
            Pair("本次计划",$"P{d.Revision} · {P("root")}\n{P("planId")}"),
            Pair("范围",$"页码 {P("pages")} · {P("units")} 单元 · 每批 {string.Join("、",plan.GetProperty("batches").EnumerateArray())}"),
            Pair("保护区域",regions.Length==0?"无":string.Join("\n",regions)),
            Pair("执行参数",$"{config.Engine} · {P("model")} / {P("effort")} · {config.ReviewLabel} · 优化{(config.Optimize?"开":"关")}"),
            Pair("当前内存模式",MemoryMode.Current),
            Note(RetryNotice(config,plan)),
            Pair("凭据状态",P("credential")+(api&&P("epoch")!="0"?" · 代次 "+P("epoch"):"")),
            api?Pair("预算硬上限",$"{Cost(cap[2].GetInt64())} · {cap[0]} 次 · {cap[1]} Token · {P("output")} / 次"):Pair("额度",$"预计 {P("expected")} 次，最多 {cap[0]} 次 CLI 派发"),
            api?Pair("费用依据",$"{P("price")} · 预计 {Amount("regular")} · 最大理论工作量 {Amount("maximum")}"):null,
            api?Note($"常规预计 {plan.GetProperty("regular").GetProperty("requests")} 次。补译和定修共享单篇上限，超额即停。"):null,
            Pair("本次确认有效至",DateTimeOffset.FromUnixTimeSeconds(j.Expires).ToLocalTime().ToString("G")),
            Note("本次仅确认这一篇，重启不重发。"),
            Right(Wrap(Btn("返回核对",Dismiss),confirm))),760);
        discardProposal=()=>Act(()=>Withdraw(d,j));
    }

    async Task Pump()
    {
        pumping=true;
        try{
            do{
                var execution=Command<Job>("run");
                while(!execution.IsCompleted){
                    await Task.WhenAny(execution,Task.Delay(900));
                    if(!execution.IsCompleted&&!changing){
                        await RefreshJobs();
                        if(!Overlay&&!busy&&view is "queue" or "pre"&&Keyboard.FocusedElement is not TextBox){
                            Draw(true);
                        }
                    }
                }
                var result=await execution;
                await RefreshJobs();
                if(!busy&&!Overlay)Draw(true);
                if(result.State is "blocked" or "frozen"){
                    await RefreshJobs(inspect:true);
                    if(jobs.Any(x=>x.StopsQueue)||result.Plan.GetProperty("api").GetBoolean())break;
                }
                if(sessionError!="")break;
            }while(!closeRequested&&jobs.Any(j=>j.State=="queued"));
        }catch(Exception){await RefreshJobs();sessionError="执行位返回异常，请核对终态。未自动重发。";}
        finally{
            pumping=false;
            if(!busy&&!Overlay&&view is "queue" or "pre" or "settings")Draw(true);
            if(closeRequested&&!changing)Close();
        }
    }
    F? JobSummary(LocalItem d)
    {
        if(d.Job is not {} j||j.State=="review"){
            if(view!="pre"||d.Report is not {} r||r.GetProperty("state").GetString()=="fail"||d.Problem!="")return null;
            if(r.GetProperty("treeLimitMiB").GetInt32()!=MemoryMode.Session.Active)
                return Note("内存模式已变化。请重新预检，本篇旧记录仅供查看。","orange");
            fixedActions=Right(Btn(LocalStore.TestBuild?"核对本篇测试计划":"核对正式计划",()=>Act(()=>ReviewBusiness(d)),"shield","primary",
                sessionError==""&&!jobs.Any(x=>x.StopsQueue)));
            return null;
        }
        bool api=j.Plan.GetProperty("api").GetBoolean();
        string money=api?$"已发生 {Cost(j.Spent[2])} · 当前预留 {Cost(j.Held[2])} · 未决 {(j.Unknown?"待核实，保留预留":"无")} · 已用 {j.Spent[1]} Token":
            j.Unknown?"CLI 用量未核实":j.Tokens is long t?$"CLI 已记录 {t} Token":"CLI 额度以服务端为准";
        if(!api){
            var prior=j.Resume?.GetProperty("prior");
            long known=prior?.GetProperty("total_tokens").GetInt64()??0;
            int missing=prior?.GetProperty("model_calls_without_usage").GetInt32()??0;
            if(j.Assessment is {} report)money=RecoveryText(report);
            else if(j.KnownTokens!=null||prior!=null)
                money=$"CLI 已确认 {known+(j.KnownTokens??0)} Token · 未核实 {missing+j.Unverified} 次"+(j.Unknown?" · 当前用量未结清":"");
        }
        void Update(string op)=>Act(async()=>{
            await Command<Job>(op,d,j);await RefreshJobs();Draw(true);
        });
        var queued=jobs.Where(x=>x.State=="queued").OrderBy(x=>x.Rank).ToArray();
        bool waiting=j.State=="queued";
        return Box(V(6,T($"{ModeLabel}  ·  {j.Label}  ·  {j.Stage}",13,j.State=="frozen"?"orange":"blue",true),
            T($"草稿 {Math.Max(j.Drafted,j.Completed)} · 自动校验通过 {j.Completed} / {j.Plan.GetProperty("units")} 单元"+
                (j.Basic>0?$"（其中 {j.Basic} 个仅基础校验）":"")+$" · {j.BatchLabel} · 请求 {j.Calls}",13),
            j.StartedAt>0?T(j.TimeText(),12,"muted"):null,
            j.Live?new ProgressBar{Height=5,Maximum=j.Plan.GetProperty("units").GetInt32(),Value=j.Completed,Foreground=B("brand")}:null,
            view!="pre"&&j.Retained.Length>0?Note(Job.Partial(j.Retained),"orange"):null,
            T("本篇内存模式 · "+MemoryMode.Label(j.Plan.GetProperty("treeLimitMiB").GetInt32()),13,"muted"),
            T((LocalStore.TestBuild?"模拟用量 · ":"")+money,13,"muted"),
            !string.IsNullOrEmpty(j.CheckError)?Note(j.CheckError,"orange"):null,
            Wrap(CanExport(d)?Btn("导出阅读版",()=>Act(()=>LoadExports(d)),"download","primary"):null,
                !LocalStore.TestBuild&&Reviewable(d)?Btn("语义审核",()=>Act(()=>OpenPacket(d)),"review","primary"):null,
                !LocalStore.TestBuild&&(j.PartialReading!=null||j.State=="complete")?Btn("对照阅读",()=>OpenDocument(d),"book"):null,
                j.PartialReading is {} reading?Btn("打开阅读版目录",()=>ShowPartialFolder(reading),"folder","primary"):null,
                (j.CanCheck||api&&j.Offline&&j.State!="complete")?Btn("离线恢复回读",()=>Update("readback"),"repeat","primary",!Occupied):null,
                j.CanRetain&&j.PartialReading==null?Btn(j.Completed==j.Plan.GetProperty("units").GetInt32()?"离线重新排版":"保留英文原文",()=>Act(()=>ReviewOriginals(d,j)),"file","",!checking&&!busy&&!Occupied&&d.Problem==""):null,
                j.CanRecover?Btn("核对恢复计划",()=>Act(()=>ReviewRecovery(d,j)),"repeat","primary",
                !checking&&!busy&&!pumping&&d.Report!=null&&d.Problem==""):null,Btn("阶段记录",()=>Modal("本篇阶段记录",V(9,T(d.Title,15,"title",true),Pair("任务",j.Id),
                Pair("本篇内存模式",MemoryMode.Label(j.Plan.GetProperty("treeLimitMiB").GetInt32())),Pair("当前生效",MemoryMode.Current),
                Pair("后端任务",j.Plan.GetProperty("root").ToString()),Pair("执行位",j.Run),Pair("后端回执",j.Receipt?.GetProperty("state").GetString()??"等待终态"),T(string.Join("\n",j.Events),13))),"history","link"),
                waiting?Btn("上移",()=>Update("up"),"up","",j!=queued.First()):null,
                waiting?Btn("下移",()=>Update("down"),"down","",j!=queued.Last()):null,
                waiting||j.State=="running"?Btn(waiting?"撤销排队":"取消本篇",()=>Modal("停止本篇",V(12,T(d.Title,15,"title",true),
                    Note("在途请求需等待原后端返回，未决费用继续冻结。"),Right(H(5,Btn("返回",Dismiss),Btn("确认停止",()=>{Dismiss();Update("cancel");},"stop","danger"))))),"stop"):null,
                j.State=="expired"?Btn("重新预检本篇",()=>pending=PrepareLocal([d]),"repeat"):null,
                waiting&&!pumping?Btn("继续已确认队列",()=>{if(!pumping)pumpTask=Pump();},"run"):null)),"soft",12,9);
    }
}
