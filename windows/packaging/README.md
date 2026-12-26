# Windows x64 联网安装器构建与修改

5.0.0-rc.5 仅构建联网安装器，尚未获准发布。使用干净的 Windows x64 源码目录、Python 3.12、[.NET 10 SDK](https://dotnet.microsoft.com/download/dotnet/10.0) 及 WindowsDesktop 引用包、系统 .NET Framework 4.8 与其 Framework64 编译器。请先阅读 [许可与站点条件](THIRD_PARTY.md)、[基础声明](NOTICES.txt) 和 [补编](SUPPLEMENT.txt)。不需要翻译凭据。

## 从 windows 目录编译

以下 PowerShell 命令使用新的短路径输出目录。编译只需要项目文件及上述工具链。请勿启用 Python 优化模式，校验使用断言。不要把其他目录的 DLL、环境或测试文件混入源码。

~~~powershell
$root = (Get-Location).Path
$out = Join-Path $env:TEMP ('pb-' + [guid]::NewGuid().ToString('N').Substring(0,8))
try { & ./desktop/build.ps1 } finally { Set-Location -LiteralPath $root }
if ($LASTEXITCODE) { throw 'Desktop build failed' }
python -B -I -X utf8 ./packaging/build.py $out
if ($LASTEXITCODE) { throw 'Packaging failed' }
python -B -I -X utf8 ./packaging/audit.py $out
if ($LASTEXITCODE) { throw 'Payload verification failed' }
Get-Content "$out/SHA256SUMS.txt"
~~~

`build.py` 生成应用配置、双锁清单与启动器，再封装项目 ZIP 及联网引导器。`audit.py` 核对内嵌归档、清单摘要、程序文件、获取脚本和锁。编译和压缩时间等会影响 EXE 摘要。`stage` 只包含项目文件，组装前不可运行。`runtime.py` 仅复用文件复制与哈希工具，请勿按旧流程运行。保留 `release-c40.json` 的 unsealed 源模板，构建时在暂存区封装。

## 取件和隔离验证

[Bootstrap.cs](Bootstrap.cs) 固定 x64 [Python 3.12.10 NuGet](https://www.nuget.org/packages/python/3.12.10) 的 URL 和 SHA-256。另 342 项见 [online.lock.json](online.lock.json)，每行依次为种类、HTTPS 地址、SHA-256、字节数和资产目标。`obtain.py` 按 [runtime.sha256](runtime.sha256) 选择固定文件，最终按 `files.sha256` 检查完整应用。用户安装前需满足[系统要求](../../docs/windows.md)，确认访问第三方站点。源包和 EXE 不包含完整依赖源码。

可在独立 Windows 账户使用本地输入测试。将有权使用的原始包按 URL 末段命名，放入若干目录，首目录必须包含 `python.3.12.10.nupkg`。传入分号分隔的绝对目录，目录名不得包含分号或以反斜杠结尾。示例假设已将所有输入放入 `C:\PBInputs`。目标必须不存在。该模式不联网，不创建快捷方式或卸载项。避免在个人正式账户测试。

~~~powershell
$target = Join-Path $out 'assembled'
$exe = (Get-Item "$out/*-web-setup.exe").FullName
& $exe /prepare $target /quiet 'C:\PBInputs' | Out-Host
if ($LASTEXITCODE) { throw 'Assembly failed' }
& "$target/PaperBridge-Lite.exe" /verify /quiet | Out-Host
if ($LASTEXITCODE) { throw 'Verification failed' }
& "$target/app/runtime/python/python.exe" -I -B -X utf8 ./packaging/check_first.py
if ($LASTEXITCODE) { throw 'First use check failed' }
~~~

## 替换兼容的动态库

允许按适用许可修改库、调试修改并重新构建。本项目的清单不需要维护者私钥。直接改动已封装目录会触发旧摘要。请在独立源码副本中重建。

1. 例如替换 libiconv，使用兼容 Windows x64 ABI 的构建，保留许可证、修改说明和构建输入。包内保持 `Library/bin/iconv.dll` 与 `Library/bin/charset.dll` 两条路径。用 `Get-FileHash -Algorithm SHA256` 对包和解出的库分别取小写摘要。
2. 在 online.lock.json 更新对应 conda 记录的地址、包摘要和大小。私有本地测试可用 `https://example.invalid/` 加独有文件名作标识，并只使用上述离线准备模式。在 runtime.sha256 更新两个 `app/runtime/poppler/` 文件的摘要。不得借此移除验证。
3. 为自己的修改分配新版本，同步 desktop/PaperBridge.G0.csproj、desktop/Shell.cs、PaperBridge-Lite/api_release.py 及 PaperBridge-Lite/release-c40.json。按上文重新构建、组装、验证。用合成 PDF 运行 pdftotext 和 pdftoppm，测试受影响路径。其他组件若改变文件布局，还需更新提取规则和声明。

[Python 索引](python.csv)、[Conda 配方入口](conda.csv)、[资产索引](assets.csv) 供溯源。是否允许向他人提供相应组合、还需要哪些对应源码及版权材料，须按实际修改及分发内容另行核查。
