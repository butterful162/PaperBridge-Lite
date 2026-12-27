# Windows 5.0.0-rc.8 联网安装与第三方声明

2026-12-27 · 待审候选。PaperBridge-Lite 按 AGPL-3.0-only 提供。第三方各自保留权利。项目源码包含可修改程序、构建与安装脚本、清单和声明。安装器另含项目启动器、WPF 应用、34 个字体和 146 个字符映射。运行环境、版面模型、符号字体、外置词表文件、Codex CLI、论文及密钥不在安装器中。源码与安装器未获本轮公开授权。

**使用前请确认有权取得和使用所选内容。** 安装器只在用户选择联网后直接请求下表前五类地址。也可选已有的完整输入目录。下载不包含论文、密钥和翻译请求，站点能看到连接信息。中断时保留已取得的文件和断点。成功后默认清理已核验的下载，除非选择保留。用户自行获取、联网组装、进程分离或动态链接均须分别评估适用义务。请勿转发缓存或直接重打包本机运行树。本文未对上游许可另加限制。

| 站点与条件 | 内容与边界 |
| --- | --- |
| [NuGet](https://www.nuget.org/policies/Terms) | 使用微软[包内容接口](https://learn.microsoft.com/nuget/api/package-base-address-resource)取得 [CPython 3.12.10](https://www.nuget.org/packages/python/3.12.10)。仅选标准库、解释器及所需运行文件。保留 PSF、OpenSSL、libffi、Expat、zlib、bzip2、liblzma、SQLite 和 libmpdec 的来源说明或声明。无 Tcl/Tk。 |
| [PyPI](https://policies.python.org/pypi.org/Terms-of-Service/) | 71 个 wheel 和安装时临时使用的 zstandard 0.25.0。未执行第三方安装脚本。保留包内许可。此桌面选集不支持上游完整 Web 或命令行依赖集。[chardet 7.4.3](https://pypi.org/project/chardet/7.4.3/) 声明为 0BSD，早期版本有[许可争议](https://github.com/chardet/chardet/issues/327)，另见[维护者对第 7 版重写的说明](https://dan-blanchard.github.io/blog/chardet-rewrite-controversy/)。未据此推定旧版许可已变。 |
| [conda-forge](https://www.anaconda.com/legal) | 18 个指定构建，为独立 Poppler 工具、数据与相关库提供文件。社区频道的免支付说明不替代[平台条款](https://www.anaconda.com/legal/terms/terms-of-service)。本项目未镜像软件仓库。 |
| [GitHub](https://docs.github.com/site-policy) | 仅在安装时获取 [URW StandardSymbolsPS.ttf](https://github.com/ArtifexSoftware/urw-base35-fonts/tree/3c0ba3b5687632dfc66526544a4e811fe0ec0cd9)。按 [AGPLv3 与字体嵌入例外](https://github.com/ArtifexSoftware/urw-base35-fonts/blob/3c0ba3b5687632dfc66526544a4e811fe0ec0cd9/LICENSE) 处理。例外适用于指定的 PDF、PostScript 嵌入。 |
| [Hugging Face](https://huggingface.co/terms-of-service) | 使用固定修订的 [resolve 下载](https://huggingface.co/docs/hub/rate-limits)。下述授权差异仍在审查。 |
| [Microsoft](https://learn.microsoft.com/dotnet/core/install/windows) | 用户另行安装和更新系统 .NET Desktop Runtime 10 x64 和 [VC++ 14.52+ x64](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist)，Windows 负责 UCRT。安装器既不自动安装微软系统运行库，也不将其复制到项目。原始上游包中可能带有不选取的 VC++ 文件等，取得原包仍受相应条件约束。 |

## 许可、变更与来源

- 桌面版继续使用原项目图标。原始几何定义在同版源码 `windows/desktop/assets/make_icon.py`，没有外部图形或字库输入。RC8 调整运行环境部署与本机组装方式，修正高缩放显示器上的阅读器重复重绘，未改变正式翻译授权逻辑。
- BabelDOC 0.7.1、pdf2zh-next 2.10.2、PyMuPDF 与 MuPDF 1.28.2 按 AGPLv3 路线。Poppler 26.07.0 采用 GPL-2.0-or-later，poppler-data 0.4.12 依文件适用 Adobe 声明或 GPL。项目随附 LICENSE、NOTICES.txt、SUPPLEMENT.txt。**可修改源码、下载入口、构建材料及 MPL 文件**见 `SOURCES.md` 和 `RUST_NOTICES.txt`，安装后在 `app/sources`。项目公开二进制需同时提供同版可修改源码和适用的完整对应源码。
- FreeType 选用 [FreeType License](https://freetype.org/license.html)。Portions of this software are copyright © 2026 The FreeType Project (www.freetype.org). All rights reserved. 两处使用同一 libfreetype6 2.14.3 构建，未采用 freetype-py 内置的 2.13.2。GLib、Cairo、libiconv、gettext、libspatialindex、Gradio 和 FFmpeg 二进制均不进入运行树。完整性校验拒绝原地改写。允许按上游许可调试、重建和重新封装，无需维护者私钥。参见源码 `windows/packaging/README.md`。
- NumPy、SciPy 保留 OpenBLAS、LAPACK 及 GCC 运行库例外的原文。安装时 `obtain.py` 仅将 hyperscan、NumPy 的三个开源扩展中由打包工具改名的 DLL 导入名复原为 `msvcp140.dll`。输入和结果分别按哈希校验。未修改微软 DLL。
- 字体和 JSON CMap 来自 [BabelDOC-Assets 固定版本](https://github.com/funstory-ai/BabelDOC-Assets/tree/1eeeec2a63b05fe6fe7a1f45f0955a8fa98793c4)。保留字体名称和声明，遵守 [OFL 1.1](https://openfontlicense.org/open-font-license-official-text/) 和保留名称约束，不单独出售。参见 [NAVER](https://help.naver.com/service/30016/contents/18088?lang=ko&osType=PC)、[Adobe 原始资源](https://github.com/adobe-type-tools/cmap-resources/tree/ecd209bb8c9b7d9a4a7e58900df179cefb92abbb)。本地 `share/fonts/arialuni.ttf` 是与 SourceHanSansCN-Regular 完全相同的私有查找副本，字体内部名称不变，未提供微软 Arial Unicode。
- [原权重](https://huggingface.co/juliozhao/DocLayout-YOLO-DocStructBench/tree/8c3299a30b8ff29a1503c4431b035b93220f7b11) 与 [转换 ONNX](https://huggingface.co/wybxc/DocLayout-YOLO-DocStructBench-onnx/tree/ee7c3d744e5c47c58e267044ac825f95abe69653) 模型卡均标 Apache-2.0。文件内部含 AGPLv3 声明，[项目成员也指向 AGPL](https://github.com/opendatalab/DocLayout-YOLO/issues/110#issuecomment-2727825741)。按更严格路径审查，仍需厘清转换和权利链，未取得独立再分发的确认。
- 词表从上游 BabelDOC 扩展所含 [tiktoken-rs 0.12.1](https://github.com/zurawiki/tiktoken-rs/tree/72a5a800651a1cea1ad609292446ba02c80e3bcd) 字节在本机生成缓存。安装器不向 OpenAI 取件。库的 MIT 声明不能单独证明词表数据的再分发授权。翻译时如选用外部后端，文本可能发往相应供应商并消耗额度或产生费用。
