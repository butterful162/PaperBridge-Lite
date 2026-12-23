# PaperBridge-Lite v0.1.0-beta.5 (RC_TEST_ONLY)

PaperBridge-Lite 是实验性的 Agent 辅助学术 PDF 翻译工具，将英文论文排版为中文单语和左英右中双语 PDF。目标环境为 Windows x64 和 CPython 3.12。翻译使用官方 Sign in with ChatGPT 预览接口及用户自身符合资格的订阅额度，命令行入口无需安装 Codex CLI 或配置额外 API Key。

本版加强图表隔离、嵌套候选核验和正文、题注的英文词界恢复。只有原件证据充分时才恢复空格或补全缺失的字体映射。v3 回读核对冻结计划、原件、保护区与双版 PDF，并阻断已识别的双行下标分式错排。[更新记录](CHANGELOG.md) · [恢复说明](RECOVERY.md)

**公开版范围** 仅支持 Sign in with ChatGPT（SIWC）订阅路径。不支持付费 API、M02 自动分式回填或 M03 集中语义审核。排版、回读和实际审核是独立步骤。此候选尚未完成真实 SIWC 端到端验证。

## Windows x64 安装

预先安装 64 位 **CPython 3.12** 及可信的完整 Windows **Poppler** 发行包，保留其 DLL 与配套数据。将源码解压到可写目录，在该目录用普通权限打开 PowerShell。

Windows 未启用长路径时，建议在本地盘使用较短的安装根目录，例如盘符下的 `\PaperBridge-Lite`。更长的路径可能超过 Windows 或依赖包的路径限制。

```powershell
.\install.ps1 -Warmup -PopplerExe "PATH_TO_POPPLER\pdftoppm.exe"
$py = ".\PaperBridge-Lite\.venv\Scripts\python.exe"
$entry = ".\skills\paperbridge-lite\scripts\entry.py"
& $py -B $entry doctor --low-memory
```

已将 `pdftoppm.exe` 加入 PATH 时可省略 `-PopplerExe`。Windows Python 启动器找不到解释器时，用 `-PythonExe` 指定。路径可包含空格及中文。安装器按哈希锁安装 wheel 到本地 venv，`-Warmup` 在本机下载固定版本的 BabelDOC 资源。已有匹配的 wheel 目录可用 `-Wheelhouse` 提供。若要安装可选的 Codex Skill，在安装命令中加入 `-InstallSkill`，使用时显式指定 `$paperbridge-lite-beta`。安装器拒绝覆盖同名 Skill。 [依赖及资源来源](THIRD_PARTY_NOTICES.md)

`-Wheelhouse` 只提供 Python 包。离线安装还需要事先准备相同版本的 BabelDOC 资源，放入 `PaperBridge-Lite/home/.cache/babeldoc`，此时省略 `-Warmup`。首次联网预热会下载资源。每次开始前检查 doctor 输出中的解释器、资源余量和 Poppler。

可用 `-InstallSkill -SkillsRoot ".\专用技能"` 在空目录试装。默认根为 `$HOME\.agents\skills`。卸载时只移除确认属于本安装的 `paperbridge-lite-beta` 子目录，先核对其中 `local.json` 指向本安装。卸载 Skill 不会清理账号、任务或虚拟环境。

只想离线检查安装时，用合成 PDF 运行下列两条命令。样张使用确定性替换，只用于排版检查，不具备正式交付资格。

```powershell
& $py -B $entry demo "SYNTHETIC.pdf" --low-memory --run-id sample-demo
& $py -B $entry check sample-demo --low-memory
```

## 计划、翻译和复核

使用 Skill 时，选定 PDF 后可直接委托一次，例如“用 GPT-6.2 Sol 的 High 把这篇论文译成中文和中英对照，保存到指定目录”。代理运行本地预检，为本人保留原生终端授权，完成独立回读、两份实物复核，并在合格后导出。已登录且模型可用时只需本人确认一次原生 SEND。合法联网续接需新 SEND，离线续接与已核验结果重导为本地操作。

省略档位或使用 `default` 沿用原行为。官方 SIWC 路由的 `gpt-6.2-sol` 已通过 Low 和 High 的真实合成句接口资格验证。本次账号还须通过模型目录和服务端最终核验。接口资格不代表论文译文质量优劣。 [档位说明](REASONING_SIWC_zh.md)

```powershell
$paper = "PATH_TO_PAPER.pdf"
& $py -B $entry plan $paper --low-memory --run-id paper-plan
```

先停下来核对选文与保护范围。确认允许上传选文后，再逐条执行下列联网命令。

```powershell
& $py -B $entry sign-in
& $py -B $entry accounts
& $py -B $entry models
& $py -B $entry translate $paper --model "MODEL_FROM_LIST" --run-id paper-run --low-memory
```

`plan` 不调用模型。先查看 `PaperBridge-Lite/work/paper-plan/scope.json` 是否记录隔离失败，再逐项核对 `collected-units.json` 的实际选文。翻译时从当前账号及工作区通过 `models` 返回的列表选择模型。模型、套餐准入与额度随账号、工作区、地区及官方预览规则而定。交互式终端会显示论文、待发送范围、后端及额度说明。同意后请亲自在终端输入它显示的完整 `SEND` 短语。 [官方预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) · [隐私与授权](PRIVACY.md)

每次尝试使用新任务 ID。成功排版后，两份候选 PDF 位于 `PaperBridge-Lite/work/paper-run/pdf`。`check` 核对文件身份、回读两份 PDF 并生成逐页总览。请结合原件检查可搜索正文、题注、公式、表格及参考文献。 [区域保护及离线续接](RECOVERY.md)

`sign-in --profile PROFILE` 可重新授权 `accounts` 列出的注册。默认 `sign-out` 对当前注册请求远端撤销并清除本地令牌。可用 `sign-out --profile PROFILE` 指定其他注册。远端撤销未确认时，请在 ChatGPT 设置断开应用。Beta 使用当前账号适用的订阅额度，没有付费 API 回退。 [ChatGPT 用量](https://chatgpt.com/settings/usage)

## 续作与导出

`translate` 和 `continue` 成功后自动独立回读。网络中断可对最新未完成节点使用 `continue PARENT_RUN_ID`，继承原资源模式。加 `--offline-only` 要求已有完整审校结果，否则停止。仍需联网时必须由本人重新确认 SEND。

候选被拒且材料齐全时，用 `resume` 离线编审，随后单独运行 `check`。**原件、原任务目录和外部人工校订 JSON 均须保留在原路径，内容不得改变**，直至不再需要复核、导出或重导。操作见 [恢复说明](RECOVERY.md)。审核双版后使用实际回读 ID 导出。

## 可选 PDF 无损体积优化

默认关闭。新建翻译时可在原有 `translate` 命令追加 `--optimize-pdf`。使用可选 Skill 时，请明确要求本篇论文采用无损体积优化。SIWC 授权和本人确认 SEND 流程照常执行。零模型样张可使用 `demo --optimize-pdf`。通过 `continue` 恢复任务时使用原有排版路径。

启用优化需要同一个 Poppler bin 目录内的 `pdftoppm.exe`、`pdftocairo.exe` 和 `pdftotext.exe`。中文单语和左英右中分别与新生成的压缩前排版文件对比。PyMuPDF、Poppler Cairo 和 Poppler Splash 在 72、144、216 DPI 下均须逐页零像素差异，并核对原生字形身份、文字提取与搜索、原始编码及解码图像、文档结构和解析诊断。任一侧校验失败、资源不足或没有收益，就保留该侧原排版文件。独立回读绑定选定的输出和排版回执。

多轮渲染会增加耗时。节省量随输入而变，默认以新排版的压缩前文件为基准，既有压缩方式可能生成更小的文件。未使用字形可能被裁剪，二次编辑 PDF 时可用字形集合可能减少。此选项用于新生成的候选。 [验收边界](RELEASE_NOTES.md)

## 交付等级与已知限制

升级时解包到新目录，保留 beta.4 和原任务。先独立安装并用隔离 Skill 根验证。回退直接使用原入口。移动工具或安装文件后重新运行 doctor。显式 Poppler 路径失效时应修正设置，旧版历史记录失效时可回退到通过实测的 PATH 路径并给出诊断。移动导致虚拟环境启动失败时，用安装器在新目录重建。

- **L1** 正文及外部题注完整中文化，公式、图表内部和书目保持原样。复核两份实际 PDF 后才判定通过。
- **L2** 仅在得到用户明确授权后，由 Agent 对具体任务保留极少量复杂段落的原生绘制，并提供完整中文译文及位置说明。
- **L3** 存在实质遗漏、损坏、严重语义问题或无法证明的原文保护时停止交付，保留任务证据和已通过候选。

这些等级由实际阅读验收决定。命令行返回的是候选、回读或阻断状态。复杂公式可能发生分数线或修饰符错位，跨模板表格、分裂题注和混排书目需要人工确认。PDF 抽取粘连可能触发候选拒绝。中文断行和空白可能变化，部分内部跳转可能丢失。当前真实论文样本有限，仍需视觉与语义复核，平台验收限于上述 Windows x64 环境。

外部全新 Windows、首次联网全量安装和物理 8 GB 设备尚未实测。真实 Codex 桌面宿主的原生交互接管仍待最终验证。

[English](README.md) · [更新记录](CHANGELOG.md) · [许可证](LICENSE)

## 选择成品目录

在已有有效 ChatGPT 会话时，正常翻译沿用已确认的模型偏好，或接受本次的 `--model`，由本人完成一次生产 SEND。需要用户目录时，在原翻译命令追加 `--output-dir '.\译文 输出'`。相对路径以启动入口的当前目录为基准。选择直接的本地 Windows 目录，可含中文和空格。目标不存在时在导出阶段创建。工作目录、已批准原件、缓存和回执继续留在内部任务中。未指定该选项时，仍会自动独立回读，两份成品保留在任务目录。

`translate` 或 `continue` 产生双格式候选后会自动完成独立回读，并给出 `READBACK_READY_FOR_AGENT_REVIEW` 和一个 `skill-readback-…` ID。审核者查看实际两份 PDF，确认语义、公式、图表及布局合格后，在同一入口运行：

```powershell
& $py -B $entry export RUN_ID --reviewed READBACK_ID --output-dir ".\译文 输出"
```

该命令登记对所列回读的审核确认，并在约定目录下以 `RUN_ID` 子目录提交两份 PDF。内部导出回执记录实际路径、大小及 SHA-256。若要选择另一目录，可追加 `--output-dir '.\另一个成品目录'`。导出或重导不会登录或请求模型。既有任务没有绑定回读 ID 时，先运行本地 `check RUN_ID` 并按实际文件审核。

同名子目录出现时会明确提示冲突，已有文件保持原样。导出先在目标同卷暂存并校验两份文件，再通过一次目录重命名提交。正常复制失败不会留下单份正式结果。若中断发生在目录提交与内部回执之间，同一任务和同一目录可以核对既有双份文件并补齐回执。异常强杀可能留下名为 `.paperbridge-incomplete-…` 的暂存目录，正式结果仅以成功导出回执为准。
