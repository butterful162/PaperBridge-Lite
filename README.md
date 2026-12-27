# PaperBridge-Lite

把英文论文 PDF 译成中文，保留一份可逐页对照的双语 PDF。Windows 桌面版把本地预检、逐篇授权、续译、语义审核和导出放在一个工作区内。

**Windows x64 · 5.0.0-rc.8 联网安装候选**　[安装与使用](docs/windows.md) · [发行说明](docs/release.md) · [构建与依赖](windows/packaging/README.md) · [English](#english)

> RC8 供审查，尚无可公开下载的 Windows 安装包。安装器约 121.2 MiB，首次联网另取约 310.62 MiB，合计约 431.8 MiB。系统需另备微软 .NET 10 桌面和 VC++ 14.52 及以上运行库（均为 x64）。没有离线整包或便携包。需要原有命令行版，请使用 [v0.1.0-beta.5](https://github.com/butterful162/PaperBridge-Lite/releases/tag/v0.1.0-beta.5) 和 [CLI 中文指南](README_zh.md)。根目录的 `install.ps1` 用于旧 CLI。GUI 独立放在 [windows/](windows/)。

![双语阅读器在同一页并列展示英文和中文](docs/reader.png)

*沿用 RC5 真实桌面程序的离线演示截图，版本号与当前候选不同。使用合成样稿，页面中的任务、金额和审核结果仅作演示。*

## 初次安装

按[Windows 指南](docs/windows.md)核对来源、摘要和系统要求。满足前提后双击安装器，确认条款，选择 **确认并联网安装**。进度窗口可以取消，重新运行会检查缓存并尽可能续传。已有本机完整缓存时选 **从本地文件安装…**。用户数据与程序分开保存。

## 先预检，再决定是否翻译

1. 在 **设置 → 后端与凭据** 选择可用的登录方式。Codex CLI 使用你的 ChatGPT 登录和适用额度。DeepSeek API 使用你自己的密钥，按供应商规则付费。
2. 在 **新建翻译** 拖入 PDF，选后端与质量模式，点 **预检全部**。本地预检不调用翻译模型。请核对选文和无法处理的区域。
3. 在 **预检与授权** 核对正式计划。只有在你有权发送内容、接受费用时才逐篇确认。确认后所选服务可能收到论文文本和上下文。批量任务按队列串行运行。
4. 在 **对照阅读** 切换原文、中文版、双语版和对照视图。到 **导出中心** 选择版本与格式，按篇另存。导出的阅读版可能仍含英文或未审核的段落。

| 质量模式 | Codex CLI 默认意图 | DeepSeek API 默认意图 |
| --- | --- | --- |
| 极速阅读 | 低推理，重点审校异常 | 关闭思考，仍全量审校 |
| 日常精读 | 中推理，全量审校 | 开启思考，全量审校 |
| 深度精审 | 高推理，精审及定修 | 开启思考，精审及定修 |

模式是参数预设。模型能力可能限制可选项，以确认页为准。没有足够的真实长文计时数据可承诺完成时间或质量提升。

## 中断与校对

有可用断点时，点 **核对恢复计划** 查看已完成部分、待补内容和累计用量，重新确认后再续译。若界面提供 **离线恢复回读** 可先尝试本地恢复。费用未决时先向供应商核账，避免重复付费。

![语义审核界面列出三处校对点和证据入口](docs/review.png)

*语义审核可以逐项核对。文件通过技术检查不代表译文准确。引用前请回看原文、数字、公式和图表。*

## 使用边界

- 当前构建未签名，未在全新 Windows 环境完成全链路验证。请保持 Windows 安全防护开启。
- 数据目录、备份限制、费用和价表到期处理见[使用指南](docs/windows.md)。不要公开上传文件、账本、密钥、缓存或含个人信息的日志。
- 项目源码采用 [AGPL-3.0-only](LICENSE)。[GUI 第三方声明](windows/THIRD_PARTY_NOTICES.md) · [运行时许可说明](windows/packaging/THIRD_PARTY.md)。本项目独立开发，无供应商背书。

## English

PaperBridge-Lite translates English research PDFs into Chinese and provides side-by-side PDFs. The Windows x64 GUI and web installer sources are under [windows/](windows/). The RC8 installer (121.2 MiB) requires the system .NET 10 Desktop and Visual C++ 14.52+ x64 runtimes. With your consent, it retrieves about 310.62 MiB of pinned files from upstream sites. Downloads can resume. You can also select a complete local cache. No Windows installer or portable download is cleared for publication. The [existing CLI](CLI.md) remains on its own beta track.

Local preflight makes no translation requests. Confirming a paper can transmit text to an external service and consume your ChatGPT allowance via Codex CLI or incur DeepSeek API charges. Review interrupted jobs before resuming. Exports may be partial or unreviewed. Both views were rendered by the RC5 WPF application in offline demo mode using synthetic data. Builds are unsigned. Clean Windows installation and long-paper throughput remain unverified.
