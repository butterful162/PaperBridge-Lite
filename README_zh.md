# PaperBridge-Lite v0.1.0-beta.1

PaperBridge-Lite 是实验性的 Agent 辅助学术 PDF 翻译工具，将英文论文排版为中文单语和左英右中双语 PDF。本 Beta 在 Windows x64、CPython 3.12.10 上完成验收。翻译使用官方 Sign in with ChatGPT 预览接口及用户自身符合资格的订阅额度，命令行入口无需安装 Codex CLI 或配置额外 API Key。

当前 SIWC Beta 已有一篇 18 页真实论文达到 L1，交付前进行了四条候选的局部编审及三处绘制位置修正。此前三篇真实论文是在独立的个人版上交付的。发行包中的测试及示例均使用合成内容。每篇论文都需要完成实际阅读复核。

## Windows x64 安装

预先安装 64 位 **CPython 3.12** 及可信的完整 Windows **Poppler** 发行包，保留其 DLL 与配套数据。将源码解压到可写目录，在该目录用普通权限打开 PowerShell。

```powershell
.\install.ps1 -Warmup -PopplerExe "PATH_TO_POPPLER\pdftoppm.exe"
$py = ".\PaperBridge-Lite\.venv\Scripts\python.exe"
$entry = ".\skills\paperbridge-lite\scripts\entry.py"
& $py -B $entry doctor
```

已将 `pdftoppm.exe` 加入 PATH 时可省略 `-PopplerExe`。Windows Python 启动器找不到解释器时，用 `-PythonExe` 指定。路径可包含空格及中文。安装器按哈希锁安装 wheel 到本地 venv，`-Warmup` 在本机下载固定版本的 BabelDOC 资源。已有匹配的 wheel 目录可用 `-Wheelhouse` 提供。若要安装可选的 Codex Skill，在安装命令中加入 `-InstallSkill`，使用时显式指定 `$paperbridge-lite-beta`。安装器拒绝覆盖同名 Skill。 [依赖及资源来源](THIRD_PARTY_NOTICES.md)

## 计划、翻译和复核

```powershell
$paper = "PATH_TO_PAPER.pdf"
& $py -B $entry plan $paper --run-id paper-plan
& $py -B $entry sign-in
& $py -B $entry accounts
& $py -B $entry models
& $py -B $entry translate $paper --model "MODEL_FROM_LIST" --run-id paper-run
& $py -B $entry check paper-run
& $py -B $entry sign-out
```

`plan` 不调用模型。先查看 `PaperBridge-Lite/work/paper-plan/scope.json` 是否记录隔离失败，再逐项核对 `collected-units.json` 的实际选文。翻译时从当前账号及工作区通过 `models` 返回的列表选择模型。模型、套餐准入与额度随账号、工作区、地区及官方预览规则而定。交互式终端会显示论文、待发送范围、后端及额度说明。同意后请亲自在终端输入它显示的完整 `SEND` 短语。 [官方预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) · [隐私与授权](PRIVACY.md)

每次尝试使用新任务 ID。成功排版后，两份候选 PDF 位于 `PaperBridge-Lite/work/paper-run/pdf`。`check` 核对文件身份、回读两份 PDF 并生成逐页总览。请结合原件检查可搜索正文、题注、公式、表格及参考文献。 [区域保护及离线续接](RECOVERY.md)

`sign-in --profile PROFILE` 可重新授权 `accounts` 列出的注册。默认 `sign-out` 对当前注册请求远端撤销并清除本地令牌。可用 `sign-out --profile PROFILE` 指定其他注册。远端撤销未确认时，请在 ChatGPT 设置断开应用。Beta 使用当前账号适用的订阅额度，没有付费 API 回退。 [ChatGPT 用量](https://chatgpt.com/settings/usage)

## 交付等级与已知限制

- **L1** 正文及外部题注完整中文化，公式、图表内部和书目保持原样。复核两份实际 PDF 后才判定通过。
- **L2** 仅在得到用户明确授权后，由 Agent 对具体任务保留极少量复杂段落的原生绘制，并提供完整中文译文及位置说明。
- **L3** 存在实质遗漏、损坏、严重语义问题或无法证明的原文保护时停止交付，保留任务证据和已通过候选。

这些等级由实际阅读验收决定。命令行返回的是候选、回读或阻断状态。复杂公式可能发生分数线或修饰符错位，跨模板表格、分裂题注和混排书目需要人工确认。PDF 抽取粘连可能触发候选拒绝。中文断行和空白可能变化，部分内部跳转可能丢失。当前真实论文样本有限，仍需视觉与语义复核，平台验收限于上述 Windows x64 环境。

[English](README.md) · [更新记录](CHANGELOG.md) · [许可证](LICENSE)
