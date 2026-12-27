# Windows 5.0.0-rc.7 源码与构建材料

项目主页为 [butterful162/PaperBridge-Lite](https://github.com/butterful162/PaperBridge-Lite)。发行草案建议把同版项目源码 ZIP、校验值及本说明紧邻安装器提供。当前候选仍在审查，未创建公开标签。项目构建步骤见项目源码 `windows/packaging/README.md`。安装后此文及索引位于 `app/sources`。`app/LICENSE`、`app/NOTICES.txt`、`app/SUPPLEMENT.txt` 和本目录 `RUST_NOTICES.txt` 保留许可与声明。

## 取回上游源码

在本目录运行下列 PowerShell 命令。需要 Python 3.12。只能在你有权访问这些站点时使用 `--fetch`。默认离线核验文件基名和 SHA-256，允许传入多个目录。下载只使用 HTTPS，不执行包内代码，不替换已有文件。缺失、超时或哈希错误会返回非零。归档请存放在应用目录之外。

~~~powershell
$dest = Join-Path $env:TEMP ('pb-src-' + [guid]::NewGuid().ToString('N'))
python -B -I -X utf8 ./get_sources.py $dest --fetch
if ($LASTEXITCODE) { throw 'Check each missing archive before continuing' }
python -B -I -X utf8 ./get_sources.py $dest
~~~

默认 128 份，包含下表中的六个 Python 源包、MuPDF、Poppler、poppler-data、FreeType 及 BabelDOC 锁定的 118 个 crate。加 `--all` 核验 207 份，另含其他已锁定的 Python 和原生源码归档。数量仅指索引中的带 SHA-256 归档。`sources.csv` 的 `git` 行使用完整提交 ID，需要另取仓库和子模块。Git 提交标记和源码归档不保证能重现上游二进制，原生编译器、构建依赖和许可应逐件复核。

| 对象 | 获取与重建入口 |
| --- | --- |
| BabelDOC 0.7.1 | `python.csv` 的 sdist、`rust.csv`、源码内 `rust/Cargo.lock`、`pyproject.toml` 与[上游 Windows 工作流](https://github.com/funstory-ai/BabelDOC/blob/d922e2b0c5a353bde8731921eb442c07ae75849d/.github/workflows/build-wheel-matrix.yml)。按工作流在同版 Rust/MSVC 工具链用 `cargo fetch --locked --manifest-path rust/p2_bridge/Cargo.toml`，再从项目根目录用 maturin 1.15.0 执行 `maturin build --release --locked --out dist`。本地 crate 归档需按 Cargo 规则导入，不能当作已配置的依赖仓库。 |
| pdf2zh-next 2.10.2 | `python.csv` 有完整源包。[发布配置](https://github.com/PDFMathTranslate-next/PDFMathTranslate-next/blob/07022b4d8585330c6b8413dd2cea9d203d1efb36/.github/workflows/release.yml) 的 `uv build` 步骤及源包内的 `pyproject.toml`。 |
| PyMuPDF 与 MuPDF 1.28.2 | 前者按 `python.csv`，后者按 `sources.csv` 的 `mupdf` 行取含第三方目录的官方 source.tar.gz。查看 [build_wheels.yml](https://github.com/pymupdf/PyMuPDF/blob/12786d12b2962a1d77fd13b103162eddf749644c/.github/workflows/build_wheels.yml) 与同提交 `setup.py`。可用 `PYMUPDF_SETUP_MUPDF_BUILD` 指向匹配的解压源码树。选择 AGPL 路线，未取得商业授权。 |
| Poppler 26.07.0、poppler-data 0.4.12 及原生依赖 | `conda.csv` 固定包和构建号，`sources.csv` 列原源码哈希。用支持 .conda 的归档工具打开原包内 `info-*.tar.zst`，按 `recipes.csv` 核验 `info/index.json`、配方、补丁和授权文件。参考 `info/recipe` 下渲染后的配方、父配方及 Windows 构建脚本。Poppler 应包含 `windows-data.patch` 等补丁，保留程序与 `../share/poppler` 的相对位置。检查 `conda.csv` 中的上游许可声明时还需阅读对应原文。 |
| certifi、orjson、tqdm | 在 `python.csv` 依名称取免费、同版本的 sdist 和校验值，保留 MPL-2.0 源码形式。orjson 还需 Apache-2.0 或 MIT，参见同源 `LICENSE-*`、`Cargo.lock`、`pyproject.toml` 和 README 的 maturin 步骤。tqdm 同时有 MIT 部分。 |
| 其他组件 | `python.csv` 有 71 个 wheel，68 个有对应 sdist。其余 ONNX Runtime、OpenCV 及其 Python 打包仓库、FlatBuffers 的提交与 CPython、OpenBLAS 及其 Windows 打包仓库均见 `sources.csv`。`zstandard` 是安装临时工具。`assets.csv` 列 184 项资源与派生来源。符号字体保留 [URW 原始多格式文件与许可](https://github.com/ArtifexSoftware/urw-base35-fonts/tree/3c0ba3b5687632dfc66526544a4e811fe0ec0cd9)。 |

## 发行维护

项目的确切版本必须同时提供可修改源码、对应构建/安装脚本和许可。对受 AGPL/GPL 要求约束的对象，按适用版本选择合规的对应源码交付方式。若用 AGPLv3/GPLv3 第 6(d) 条网络提供途径，应在二进制旁给出清晰、免费、同等便捷且能持续访问的完整源码取得方式。发布者负责其可用性。GPLv2 适用部分应独立按第 3 条处理。第三方链接、散列或一个可运行的安装器均不足以证明完整履约。

以上入口是核查及重建材料。此版没有分发上游运行时或模型文件，未完成全链原生重编、受限模型的权利核定及长期源码托管承诺。请勿将个人组装目录作为已审查的公开包。
