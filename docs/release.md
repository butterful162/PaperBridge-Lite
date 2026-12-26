# PaperBridge-Lite Windows 5.0.0-rc.5 · 预发行草案

建议标签 `v5.0.0-rc.5`，对应 Windows 桌面线。旧 `v0.1.0-beta.5` 和之前的 CLI 标签、历史、下载继续保留。此页不表示已有该标签或已发布安装包。

## 可供审核的内容

- `PaperBridge-Lite-5.0.0-rc.5-source.zip` 、`PaperBridge-Lite-5.0.0-rc.5-x64-web-setup.exe` 和 `SHA256SUMS.txt`。解压进入 `windows/`，阅读[构建要求](../windows/packaging/README.md)。校验与下载说明见[使用指南](windows.md)。
- Windows WPF 界面，支持 Codex CLI、DeepSeek API、三档质量模式、串行队列、按篇授权、恢复计划、双语对照阅读、语义审核和按版本导出。
- 2026-12-26 相对内部 5.0.0-rc.2 的发行改动包括改用通用连接图标、更新版本与完整性清单、增加许可材料和构建输入索引。没有改变模型调用策略。
- 运行时、字体、权重、个人凭据与论文均不包含在源码中。2026-12-26 相对 RC3 改为联网安装，从上游下载后逐项校验，在本地组装。补入 Adobe 及 Web 字体声明。运行树剔除可选 FFmpeg 插件、ONNX 示例、部分 VC++ 和安装器元数据。需系统 VC++ v14 x64。对应源码、服务条款及附属资产仍在核查，暂缓公开。无离线包或便携版。

- 2026-12-26 更新应用图标与侧栏，加入[可复建图标源码](../windows/desktop/assets/make_icon.py) 和 FreeType、libspatialindex 及 MPL 组件来源说明。保留启动器完整性验证和 LGPL 库的[本地重封装步骤](../windows/packaging/README.md)。

## 使用前请阅读

外部模型可能接收论文文本并消耗账户额度或产生 API 费用。DeepSeek 内置价格快照在北京时间 2027-01-17 08:37:58 失效。届时需要有新快照的构建。未签名，未完成全新 Windows x64 全链路验证。未充分实测真实长文速度。请人工核对原文，特别注意部分翻译、公式和图表。

**English**  Proposed Windows GUI prerelease with a web installer (approximately 756 MiB of additional downloads). No bundled runtimes or models. External processing may use account quota or incur charges. Installation packages remain on hold. See the [project overview](../README.md#english).
