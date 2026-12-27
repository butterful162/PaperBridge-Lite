# Windows x64 构建、验证和替换依赖

5.0.0-rc.8 审查候选。先读[站点和许可](THIRD_PARTY.md)、[上游源码](SOURCES.md)、[基础声明](NOTICES.txt)、[补编](SUPPLEMENT.txt)和 [Rust 声明](RUST_NOTICES.txt)。此构建生成一个混合联网安装器。公开分发要单独核定许可边界和源码提供方式。

## 从 windows 目录构建

需要新的短路径源码目录、Windows x64、系统 .NET Framework 4.8、[.NET 10 SDK](https://dotnet.microsoft.com/download/dotnet/10.0) 与 WindowsDesktop 引用包。封装调用 SDK 自带的 Roslyn 和 Windows .NET Framework64 引用文件。维护构建使用 SDK 10.0.302、Python 3.13.9，客户端 Python 则固定为 3.12.10。请勿开启 Python 优化。不要把别的目录、翻译凭据、编译缓存或旧运行包复制进源码树。

`make_resources.py` 仅在提供 `--fetch` 时联网，按 `assets.csv` 在固定提交取回 180 份 OFL 字体与 Adobe 映射。已有本地 SHA-256 文件名缓存时可去掉该选项。资源 ZIP 没有上游可执行文件。请保持临时目录在项目外，输出目录不得已存在同名产物。

~~~powershell
$root = (Get-Location).Path
$work = Join-Path $env:TEMP ('pb-' + [guid]::NewGuid().ToString('N').Substring(0,8))
$cache = Join-Path $work 'assets'
$out = Join-Path $work 'build'
$zip = Join-Path $work 'resources.zip'
New-Item -ItemType Directory -Path $work -ErrorAction Stop | Out-Null
python -B -I -X utf8 ./packaging/make_resources.py $cache $zip --fetch
if ($LASTEXITCODE) { throw 'Resources failed' }
try { & ./desktop/build.ps1 } finally { Set-Location -LiteralPath $root }
if ($LASTEXITCODE) { throw 'Desktop build failed' }
python -B -I -X utf8 ./packaging/build.py $out $zip
if ($LASTEXITCODE) { throw 'Packaging failed' }
python -B -I -X utf8 ./packaging/audit.py $out
if ($LASTEXITCODE) { throw 'Payload verification failed' }
Get-Content "$out/SHA256SUMS.txt"
~~~

`build.py` 封装前复核资源，按模板生成候选清单、双锁、启动器、项目 ZIP 和安装器。`audit.py` 回读内嵌归档、清单和文件哈希，检查资源与敏感标记。不同工具链或换行转换可能改变产物摘要。`stage` 只是项目文件，不可单独运行。`release-c40.json` 保持为 unsealed 源模板。请勿以编辑封装成品或关闭校验替代重建。

## 装配验证

[online.lock.json](online.lock.json) 每行依次为类型、HTTPS URL、SHA-256、字节数和资源目标路径。93 个原件包括 Python NuGet 包、71 个应用 wheel、临时 zstandard、18 个 Conda 包、版面权重和符号字体。`Bootstrap.cs` 预检 Python，`obtain.py` 离线选取 [runtime.sha256](runtime.sha256) 中 8,050 项。运行目录不使用私有 .NET/VC++/UCRT。详见[用户安装前提](../../docs/windows.md)。

测试账户可勾选保留下载缓存，或准备自己有权使用的原始包。文件名可以是原始 URL 末段或小写 SHA-256。`/prepare` 接受分号分隔的本地输入目录，目录名不能有分号或末尾反斜杠。此模式只读本地输入，不联网、不注册软件。目标必须尚不存在，使用短路径。以下示例接续上面的 PowerShell 会话。

~~~powershell
$inputs = Join-Path $env:LOCALAPPDATA 'PaperBridge-Lite-Setup\downloads-v1'
$target = Join-Path $work 'check'
$exe = (Get-Item "$out/*-web-setup.exe").FullName
& $exe /prepare $target /quiet $inputs | Out-Host
if ($LASTEXITCODE) { throw 'Assembly failed' }
& "$target/PaperBridge-Lite.exe" /verify /quiet | Out-Host
if ($LASTEXITCODE) { throw 'Verification failed' }
& "$target/app/runtime/python/python.exe" -I -B -X utf8 ./packaging/check_first.py
if ($LASTEXITCODE) { throw 'First use check failed' }
~~~

`check_first.py` 将测试进程的本地数据重定向到临时目录，只做首次初始化与正反向校验，不派发翻译。运行树按桌面功能裁剪，未安装通用 CLI、Gradio、其他云翻译 SDK 等完整依赖。修改需要在独立副本上验证受影响的导入、渲染、排版和导出路径。

## 修改和重封装

按适用许可可以修改、调试和替换兼容组件。无需维护者私钥。直接换掉已封装的文件会触发完整性校验。RC8 不装配先前涉及的 libiconv、gettext、GLib、Cairo 或 FFmpeg DLL。以下提供源级替换实例的操作方法，不能据此认定所有 LGPL 义务已经满足。

1. 以 FreeType 为例，按 `conda.csv`、`recipes.csv`、`sources.csv` 获取匹配的原始包、配方、补丁和源码。使用兼容 Windows x64 ABI 的构建，按 FTL 保留许可、版权和修改说明，制作含 `Library/bin/freetype.dll` 的 .conda 输入。检查实际导入及依赖。
2. 对包、库分别计算 SHA-256，更新 `online.lock.json` 的对应来源、大小和哈希及来源索引。仅供自己本地验证的自建包应使用自己的目录和 `/prepare`，保持原有受限网络来源策略，禁止在公共构建里指向没有实际依据的地址。在 `runtime.sha256` 同步更新 `app/runtime/poppler/freetype.dll` 和 `app/runtime/python/Lib/site-packages/freetype/libfreetype.dll`，关联依赖如有变化也须相应更新。
3. 为自己的构建设置独立版本，更新 `desktop/PaperBridge.G0.csproj`、`desktop/Shell.cs`、`PaperBridge-Lite/api_release.py` 和 `PaperBridge-Lite/release-c40.json`。按上文重新构建、装配、校验。检查两个入口的字体加载、字形尺寸、合成 PDF 和阅读器。修改三个带 VC++ 导入名映射的扩展时，同时复核 `obtain.py` 里的输入哈希与输出摘要，严禁修改微软运行库或伪造签名。
4. 若引入受 LGPL 限制的库，需按具体版本和链接方式重新核实源码、目标文件或其他重链接条件，确保实际可替换、可调试。项目未通过该路径授权重新分发现成的混合运行树。
