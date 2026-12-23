# PaperBridge-Lite v0.1.0-beta.5 privacy / 隐私说明

## Before signing in or sending a document

PaperBridge-Lite opens OpenAI's official authorization page in your browser.
It receives an authorization code on 127.0.0.1 and requests identity, renewable
session and ChatGPT plan access. The Beta uses your chosen registration, tools
run on your computer, and your plan limits apply. You can use plan, demo,
offline resume and check without signing in. PaperBridge-Lite has no product
telemetry. Installation and warmup may fetch dependencies and layout assets
from their upstream sources. Those downloads do not include your documents.

Each subscription run needs your direct terminal approval. The document
confirmation identifies the PDF by SHA-256. PaperBridge-Lite sends selected
extracted text, title or context if available, matching terms and, during
review or correction, translation drafts or validation feedback. It sends
these to the public OpenAI Responses endpoint with store=false and stream=true.
The original PDF, path, and document hash are not uploaded by the translation
backend. Selected text may contain unpublished research or personal
information. Confirm that you have permission to send it before approving a
run. The optional synthetic probe sends one fixed sample after its own prompt.
OpenAI's applicable terms and privacy policy govern submitted content.
[OpenAI privacy policy](https://openai.com/policies/privacy-policy/) ·
[Sign in with ChatGPT terms](https://openai.com/policies/sign-in-with-chatgpt-terms/)

The optional PDF optimization processes the new layout on this computer using
local PDF libraries and Poppler. Its layout receipt records file digests,
the per-format result and fallback reasons. It adds no network request to
the translation and review flow.

Offline `resume` stores a copy of the reviewed material, the source snapshot, original paths, digests, plan and prior-task references. Keep the original PDF, previous task and external correction JSON unchanged at their original paths while checks or exports are needed. Keep the recovery index and private logs local. Deleting these inputs can prevent re-export. A reviewed offline root has no authority to send a document.

Drafts, reviewed translations, evidence logs and resulting PDFs can contain
paper text and stay in the local Beta work and cache directories. Delete the
relevant local task or cache when you no longer need it. The account registration,
identity and renewable tokens are separately encrypted by Windows DPAPI for
the current Windows user under %LOCALAPPDATA%\PaperBridge-Lite-Beta\siwc.
Tokens are kept out of translation databases and task reports. The application
does not use browser cookies, Codex CLI credentials or a paid API fallback.

Use accounts to identify a registration and sign-out to request revocation
and remove its local tokens. If remote revocation cannot be confirmed, disconnect
the application in ChatGPT Settings. Its usage is visible in
[ChatGPT Settings → Usage](https://chatgpt.com/settings/usage).

## 登录、发送和撤销

浏览器登录通过 OpenAI 官方授权页完成，授权码经本机回调交给 Beta。应用申请
账户身份、可续期会话和 ChatGPT 套餐权限。计划、样张、离线续接和实物回读
可以不登录。Beta 不发送产品遥测。部署和资源预热可能向上游下载依赖及版面资源，
这些下载无需提交论文。

联网翻译前由用户在交互式终端同意该次请求。仅发送范围内的抽取文本、必要标题
或上下文、命中术语，以及审阅需要的初译或修订反馈。翻译后端不上传原 PDF、
本机路径或文件哈希。独立合成探针只发送显示的固定句子。用户应先核实自己有权
向后端提交该文。请求使用官方 Responses 端点并设定 store=false、stream=true。

可选 PDF 优化在本机使用 PDF 库和 Poppler 处理新排版。排版回执记录文件哈希、
双格式结果和回退原因。优化步骤不会增加翻译或审核的网络请求。

离线 `resume` 保存校订材料副本、原件快照、原始路径、摘要、冻结计划与原任务关联。仍需回读、导出或重导时，原件、原任务和外部校订文件必须保持原路径和内容。保留恢复索引，不公开工作目录及日志。离线编审任务没有联网发送权限。

译文、抽取文本、证据和 PDF 存在本地 Beta 任务目录或缓存，用户可按需删除。
账户注册、身份及令牌由当前 Windows 用户的 DPAPI 加密，存于
%LOCALAPPDATA%\PaperBridge-Lite-Beta\siwc。令牌不会写入翻译库、任务报告
或日志。sign-out 请求撤销并清除本地令牌。远端撤销未确认时，可在 ChatGPT
设置断开应用。退出后保留注册信息以便重新授权。请将含有论文内容的任务日志和译文
作为本地私有数据处理。套餐适用额度可在 [ChatGPT 用量](https://chatgpt.com/settings/usage) 查看。
