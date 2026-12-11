---
name: paperbridge-lite-beta
description: Translate a selected academic PDF to Chinese and left-English/right-Chinese using a bound PaperBridge-Lite Beta installation when the user asks for that workflow. Supports model, reasoning effort, destination and continuation.
---

# PaperBridge-Lite Beta workflow

Lossless PDF size optimization is off by default. Add `--optimize-pdf` to a new `translate` command only when the user explicitly asks for this option. Keep native SEND and independent readback. Each format must pass exact pixel and structure checks. Fallback reasons are recorded in `finishing.json`. For a local synthetic sample, use `demo --optimize-pdf`.

PDF 无损体积优化默认关闭。只有用户明确要求为本篇译文进行无损体积优化时，在新建 `translate` 命令追加 `--optimize-pdf`。保持原生 SEND 和独立回读流程。双格式分别接受像素与结构校验，回退原因记录在 `finishing.json`。离线样张可用 `demo --optimize-pdf`。

Use the installation's `local.json` and its own `.venv/Scripts/python.exe` to call `scripts/entry.py`. Identify the selected original PDF, any requested model and effort, and any destination. Preserve path quoting. Check local runtime prerequisites, source scope when needed, and destination safety. If verification fails, stop before asking for SEND and report the concrete blocker.

Run `translate ORIGINAL.pdf` with the user's explicit `--model`, `--reasoning-effort`, and `--output-dir` options as supplied. Map “GPT-6.2 Sol” to `gpt-6.2-sol` and explicit “High” or “高” to `--reasoning-effort high`. Low and High are qualified only for that model on the official SIWC route when the account's actual catalog includes the model. Omitted settings preserve model preference and service defaults. Stop on unsupported choices without silently changing them.

Launch the native command in an interactive terminal the user can type into. Preserve the same process and terminal through SEND and completion. The translator checks the active session and applicable model catalog. The user handles login or initial model selection when prompted. In a usable existing session, the user only needs to type the single native SEND displayed for this request. Never supply SEND, authentication codes, account-switch confirmation or credentials on the user's behalf. Stop immediately if they cancel. The user need not issue any internal CLI command or copy task IDs.

Read the REVIEW_TARGETS JSON line for the actual RUN_ID, READBACK_ID, original, both PDF paths and checks. Cross-check it with the local result receipt. Obtain the independent check's ID from its output and verify its binding against the current result and Job receipts. If the command did not perform readback, call `check RUN_ID` yourself and require its success. This applies equally when no destination was supplied. Open both PDFs and the necessary original pages. Check page alignment, formulas, numeric values, omissions, references, figures and tables, text extraction, and material rendering defects. Resolve differences with actual source evidence. If either file fails, report the precise issue and keep the internal pair pending.

When both files pass human-level review, `export RUN_ID --reviewed READBACK_ID` uses the requested and approved destination. Without a destination, present the checked internal pair with its paths. Never invent a readback ID or supply `--reviewed` on the basis of a machine pass alone. Confirm the export receipt, the two actual files and their hashes, then return their paths. Explain any material verified limits.

Read the terminology notes included in REVIEW_TARGETS with the two actual PDFs. A missing or changed audit receipt or an unresolved identifier-wrap record blocks verified export.

When resuming, derive a new node through `continue PARENT_RUN_ID`; inherit the sealed model and effort. Pass the authorized destination as --output-dir if needed. For verified complete candidates, use `--offline-only`. An online continuation requires its own new user SEND when the sealed missing scope is shown. Apply the same check, physical review and export sequence to the child. A requested re-export reuses the qualified review and calls only export. An output conflict preserves the old files and the reviewed internal pair; wait for an authorized distinct destination if needed.
