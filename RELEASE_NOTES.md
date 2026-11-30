# PaperBridge-Lite v0.1.0-beta.1

**GitHub description**  
Experimental Agent-assisted academic PDF translation for Windows. Chinese and
side-by-side English–Chinese PDFs, with official Sign in with ChatGPT.

**Topics**  
`academic-papers`, `pdf-translation`, `english-to-chinese`, `windows`, `python`,
`babeldoc`, `human-in-the-loop`

## First release (English)

This experimental source Beta targets Windows x64 and CPython 3.12. It uses
the official Sign in with ChatGPT preview with your own eligible account and
asks you to approve each paper before sending extracted text. The CLI requires
neither Codex nor a separate API key.

- Plan the scope locally and check source-bound table and bibliography regions.
- Produce a Chinese PDF and a side-by-side English–Chinese PDF.
- Reuse validated candidates and finish a fully accounted rejected run with
  source-bound offline review.
- Read back both output files and render every page for review.

This Beta produced an L1 reading delivery for one 18-page paper, with
four local candidate reviews and manual repositioning of three drawing objects.
Three earlier paper deliveries used a separate personal build. Complex PDFs can
require manual adjustments or be blocked. This source archive includes synthetic
examples and documentation. See [installation](README.md) and [privacy](PRIVACY.md).

## 首发版本（中文）

本实验性源码 Beta 面向 Windows x64 与 CPython 3.12，使用符合资格的用户自身
订阅及官方 Sign in with ChatGPT 预览接口。每篇论文发送抽取文本前均需确认。
命令行无需 Codex CLI 或额外 API Key。

- 在本机收集翻译计划，可用绑定原件的清单保护表格与书目。
- 生成中文单语和左英右中 PDF，并独立回读、逐页渲染。
- 保留通过的译文候选，允许对已完整收集的拒绝任务进行绑定原件的离线续接。

本 Beta 已完成一篇 18 页真实论文的 L1 阅读交付，实际涉及四条候选的局部编审
及三处绘制位置修正。此前三篇论文由独立的个人版交付。复杂版面仍可能需要人工
核对、局部处理或停止交付。发行包包含源码、公开文档和合成示例。
[安装使用](README_zh.md) · [隐私说明](PRIVACY.md)
