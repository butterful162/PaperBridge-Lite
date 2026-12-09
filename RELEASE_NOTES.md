# PaperBridge-Lite v0.1.0-beta.3 (RC_TEST_ONLY)

Windows x64 prerelease source for Agent-assisted academic PDF translation. Official Sign in with ChatGPT and the native per-document SEND are unchanged. An online continuation still requires a new SEND.

- Improve native figure and table isolation, including safer recovery of low-confidence detections, shared caption scanlines, and bounded caption clearance.
- Improve References detection and preserve verified technical identifiers and word boundaries. Unresolved identifier-wrap records block verified export.
- Check document terminology before finishing. Independent readback binds the layout and terminology receipts and carries advisory notes into the Agent review.
- Keep beta.2 installed for older tasks and their existing receipts. Use a separate beta.3 installation for new work.

The Windows x64 offline suite recorded 225 passes and one environment-dependent skip for the 8.3 short-name fixture. A separate synthetic PDF passed zero-model planning, deterministic layout and independent readback. Live SIWC, a fresh Windows installation, first-time asset downloads and physical 8 GB hardware were outside this validation.

## 中文说明

本版继续作为 Windows x64 源码预发布。保留官方 SIWC 和本人在原生终端确认 SEND 的流程。改进低置信度图表检测框回收、紧邻题注保护、参考文献识别、标识符断行和文档术语审校。独立回读绑定两类回执，向审核者提供非阻断提示。合法离线续接继续使用同一任务链验证。本次以合成材料完成离线验证，225 项通过，1 项因本机未生成 8.3 短文件名而跳过。独立的合成 PDF 通过零模型计划、确定性排版和回读。旧任务和回执请保留在 beta.2 安装中，新任务从独立 beta.3 安装开始。

[Installation](README.md) · [中文说明](README_zh.md) · [Recovery](RECOVERY.md) · [Privacy](PRIVACY.md) · [Offline tests](tests/README.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)
