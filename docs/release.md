# PaperBridge-Lite Windows 5.0.0-rc.8 预发行草案

拟用标签 `v5.0.0-rc.8`，与旧 CLI 的 `v0.1.0-beta.5` 分线保留。尚未创建该标签或发布安装器。RC5 源码的既有审查结论限于原文件，RC8 需独立验收。

## Windows 用户

Codex CLI 和 DeepSeek API 两种后端，提供极速阅读、日常精读、深度精审三档模式。支持逐篇预检和授权、串行队列、恢复计划、双语对照阅读、语义审核与按版本导出。外部模型可能接收论文文本并消耗账户额度或产生 API 费用。内置 DeepSeek 价表从北京时间 2027-01-17 08:37:58 起失效，发布当天还须核对[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)。

| 文件 | 使用方式 |
| --- | --- |
| `PaperBridge-Lite-5.0.0-rc.8-source.zip` | 同版项目源码与[构建说明](../windows/packaging/README.md)。不含模型、运行时或字体。 |
| `PaperBridge-Lite-5.0.0-rc.8-x64-web-setup.exe` | 待审安装器，约 121.2 MiB，另需下载约 310.62 MiB。审核前不提供公开下载。 |
| `SHA256SUMS.txt` | 按同名文件[核对完整摘要](windows.md)。摘要不代表签名或发行授权。 |

## 发行改动

- 与 RC5 相比，采用系统 .NET 10 桌面运行时、VC++ 14.52 及以上 x64 和系统 UCRT。选用 GUI 需要的运行文件，复用同一版本 FreeType。安装器内置 34 个排版字体与 146 份 CMap，93 个其余输入在本机取回和校验。无离线整包和便携版。
- 新增断点续传、有限重试、取消、缓存重用、同目录更新的失败回滚和卸载时的数据保护。引入上游源码索引、构建配方摘要、许可补编和本地校验工具。
- 为 Poppler 提供符号及字符查找支持。修正 150% 缩放下图片的 DPI 事件触发重复重绘、导致对照页停留在读取状态的问题。按实际导入表检查四个系统 VC++ 库，含 ONNX Runtime 需要的 `msvcp140_1.dll`。未改变翻译授权和计费逻辑。
- 仍有[第三方权利](../windows/packaging/THIRD_PARTY.md)待确认，尤其是版面模型、词表与对应源码范围。未签名，未完成干净 Windows 全链验证。真实长文翻译用时没有充足数据。未嵌入的字体可能被替代，符号编码和字宽冲突的 PDF 可能显示重叠。请核对原件。

**English**  Windows GUI release candidate for review. The installer requires system Microsoft runtimes and additional downloads from third parties. Distribution remains on hold pending rights and installation reviews. Translation may send text to the chosen provider and consume quota or incur charges. [Project overview](../README.md#english).
