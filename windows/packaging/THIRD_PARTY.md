# Windows 5.0.0-rc.5 · 联网安装与权利说明

2026-12-26 · 内部候选，尚未批准公开。此候选由项目源代码构建，附安装脚本、项目启动器、桌面 DLL、应用源码、许可及依赖清单。安装器自身不携带第三方运行时、模型、字体、论文或密钥。相对 RC3 改为用户确认后在本机取件组装，更新版本与校验摘要，增加声明。无翻译算法更改。

项目采用 AGPL-3.0-only，许可见 LICENSE。安装器需与同版完整项目源码、构建和安装脚本、哈希以及适用的依赖源码说明一同提供。不得只发布 EXE。第三方权利分别保留。下载安装不解除适用的版权、源代码、重新链接或服务使用条件。请先确认所在组织和网络允许访问以下服务，不接受时取消安装。

| 上游 | 内容与条款 |
| --- | --- |
| [Microsoft](https://dotnet.microsoft.com/en-us/platform/legal) 和 [NuGet](https://www.nuget.org/policies/Terms) | 从微软获取 .NET 10.0.10 Core、Windows Desktop，从 NuGet 获取 [CPython 3.12.10](https://www.nuget.org/packages/python/3.12.10)。NuGet 仅跟随至 api.nuget.org、globalcdn.nuget.org 或 nuget.azure.cn 的 HTTPS 重定向。其他上游可能使用 HTTPS 内容分发网络。保留运行目录下对应的许可文件。Windows 系统需已安装 [VC++ v14 x64](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist) 14.44.35208 或更新版本。 |
| [PyPI](https://policies.python.org/pypi.org/Terms-of-Service/) | 128 个锁定 wheel 及安装期间使用的 zstandard 0.25.0。保留各包内的许可和版权，另见 NOTICES.txt 和 SUPPLEMENT.txt。BabelDOC 0.7.1、pdf2zh-next 2.10.2、PyMuPDF 和 MuPDF 1.28.2 按 AGPL 路线核查。Levenshtein 0.27.3 为 GPL v2 或以后版本。 |
| [conda-forge](https://www.anaconda.com/legal) | 29 个指定构建，含 Poppler 26.07.0、poppler-data 0.4.12 和依赖。适用各包及平台条款。未从该渠道安装 VC++、vcomp14 或 UCRT。 |
| [GitHub](https://github.com/funstory-ai/BabelDOC-Assets/tree/1eeeec2a63b05fe6fe7a1f45f0955a8fa98793c4) | 34 个排版字体及 146 个 JSON CMap。保留原字体版权、OFL、Adobe 声明，另见 SUPPLEMENT.txt。 |
| [Hugging Face](https://huggingface.co/terms-of-service) | [原权重](https://huggingface.co/juliozhao/DocLayout-YOLO-DocStructBench) 与 [转换 ONNX](https://huggingface.co/wybxc/DocLayout-YOLO-DocStructBench-onnx) 模型卡均标注 Apache-2.0。 |
| [OpenAI](https://github.com/openai/tiktoken/blob/main/tiktoken_ext/openai_public.py) | 客户端直接取 o200k_base 词表。库和外置词表的权利需分别确认。未包含 Codex CLI。 |

各站点会接收网络请求。安装器只取固定公开地址，无需供应商登录，不读取论文或翻译凭据。正式翻译会向所选服务发送内容并可能计费。本次只评估用户本机组装，转发已组装目录会产生另外的分发问题。本文未对项目代码施加超出原许可的限制。

源树中的 online.lock.json 与 runtime.sha256 分别约束下载物和最终文件。python.csv 和 conda.csv 是原候选来源索引，含仅供历史审查的条目，按联网清单决定实际取用。安装过程不执行第三方包的安装脚本。NOTICES.txt 中也保留了旧运行树的历史声明。未随包提供完整第三方对应源码，仍待审查。

## 可修改源码及嵌套库

- 本项目图标与侧栏共用 PaperBridge.ico。原始几何定义与打包程序在同版源码 windows/desktop/assets/make_icon.py，随项目按 AGPL-3.0-only 提供。程序不读入外部图形或字库。
- 本应用使用 FreeType 团队的成果。Portions of this software are copyright © 2023, 2026 The FreeType Project (www.freetype.org). All rights reserved. 使用 [FreeType License](https://freetype.org/license.html) 选项，保留许可、版权和无担保声明。freetype-py 的 [打包脚本](https://github.com/rougier/freetype-py/blob/v2.5.1/setup-build-freetype.py) 指向 FreeType 2.13.2。Poppler 环境中的 FreeType 为 2.14.3。详见 NOTICES.txt。
- [libspatialindex 2.1.0](https://github.com/libspatialindex/libspatialindex/tree/2.1.0) 的 MIT 声明与头文件版权见 SUPPLEMENT.txt 及上游 include 目录。
- 下列上游项目含 MPL-2.0 文件。保留每项原有复合许可及声明。可免费从以下链接取得对应版本源码，SHA-256 供核对。具体范围见各项目的许可文件和源文件标记。

- [certifi-2026.6.17.tar.gz](https://files.pythonhosted.org/packages/c9/c7/424b75da314c1045981bd9777432fad05a9e0c69daa4ed7e308bbaffe405/certifi-2026.6.17.tar.gz) `024c88eeec92ca068db80f02b8b07c9cef7b9fe261d1d535abfd5abd6f6af432`

- [orjson-3.11.9.tar.gz](https://files.pythonhosted.org/packages/7e/0c/964746fcafbd16f8ff53219ad9f6b412b34f345c75f384ad434ceaadb538/orjson-3.11.9.tar.gz) `4fef17e1f8722c11587a6ef18e35902450221da0028e65dbaaa543619e68e48f`

- [tqdm-4.68.3.tar.gz](https://files.pythonhosted.org/packages/87/d7/0535a28b1f5f24f6612fb3ff1e89fb1a8d160fee0f976e0aa6803862134b/tqdm-4.68.3.tar.gz) `00dfa48452b6b6cfae3dd9885636c23d3422d1ec97c66d96818cbd5e0821d482`
