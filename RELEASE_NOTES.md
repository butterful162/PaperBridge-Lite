# PaperBridge-Lite v0.1.0-beta.4 (RC_TEST_ONLY)

Windows x64 source prerelease candidate. New translations can opt into local, verified, lossless PDF size optimization with `--optimize-pdf`. The default uses the existing layout and compression path. Official Sign in with ChatGPT and native SEND are still required for a new online translation. Existing task recovery and manual review continue to use their established entry points.

The Chinese and bilingual outputs are evaluated separately against their own pre-compression layouts. PyMuPDF, Poppler Cairo and Poppler Splash must match every pixel at 72, 144 and 216 DPI. The gates also compare native glyph identities, extracted text, encoded and decoded images, font mappings, document structure and parser diagnostics. An unacceptable candidate falls back to its pre-compression PDF with a recorded reason. Readback and export validate the sealed task and output receipts. Unused glyphs can be removed, which can limit subsequent editing.

In three local real-layout comparisons, the optimized PDFs were 40.58–87.82% smaller than their pre-compression inputs. Compared with the existing compact path on the same inputs, one strict output was 1.14% smaller and two were 3.04% and 25.89% larger. The existing path changed glyph identities on those samples. Strict optimization took 43.5–116.3 seconds per file versus 1.4–2.4 seconds for the existing path on this host. Figures describe these inputs and are sensitive to page complexity and available resources.

Offline validation recorded 249 tests passed and one environment-dependent 8.3 short-name skip. The separately installed entry exercised planning, default-off, opt-in, missing-Poppler fallback and independent readback on synthetic data with zero model calls. Installation was tested on the validation host with local hash-locked wheels and prepositioned assets. Live SIWC authentication and translation, first-time online asset downloads, a separate clean Windows host, a physical 8 GB device and additional PDF renderers remain outside this candidate's validation.

## 中文说明

这是 Windows x64 源码预发布候选。新建翻译时可显式传入 `--optimize-pdf`，在本机尝试经过核验的无损体积优化。默认沿用既有排版和压缩方式。在线新建翻译仍使用官方 SIWC 并由本人确认 SEND。恢复与人工审读继续使用原有入口。

中文和双语 PDF 分别与各自的压缩前排版比较。PyMuPDF、Poppler Cairo 和 Poppler Splash 在 72、144、216 DPI 下均要求逐页零像素差，同时检查原生字形身份、文本提取、图像原始编码及解码像素、字体映射、文档结构与解析诊断。候选不满足要求时保留压缩前文件并记录原因。独立回读和导出核对封存任务及输出回执。未使用的字形可能被裁剪，后续编辑 PDF 时可用字形集合可能减少。

对三份既有真实排版进行本地测试，严格优化相对压缩前输入缩小 40.58%–87.82%。以相同输入运行既有压缩再比较，严格优化有一份小 1.14%，另两份大 3.04% 和 25.89%。这三份样本经既有压缩后检测到字形身份变化。本机严格优化每份耗时 43.5–116.3 秒，既有压缩为 1.4–2.4 秒。具体收益和耗时随页面复杂度及可用资源变化。

离线回归 249 项通过，1 项因本机没有生成 8.3 短文件名而跳过。通过隔离安装入口用合成数据完成计划、默认关闭、显式开启、Poppler 缺失回退及独立回读，正式模型调用为零。安装验收使用本机的哈希锁定离线轮子及预置资源。本轮未实测在线 SIWC 授权与翻译、首次联网下载资源、另一台全新 Windows 主机、实体 8 GB 机器或其他 PDF 渲染器。

[Installation](README.md) · [中文说明](README_zh.md) · [Recovery / 恢复](RECOVERY.md) · [Privacy / 隐私](PRIVACY.md) · [Offline tests](tests/README.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)
