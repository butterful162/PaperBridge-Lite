# PaperBridge-Lite v0.1.0-beta.5 · Review and recovery / 复核与恢复

## Optional PDF optimization / 可选 PDF 优化

New `translate --optimize-pdf` runs bind the option in their supervised SIWC task configuration. Independent readback checks the sealed configuration and both format receipts. A format that falls back keeps its pre-optimization PDF. `continue` creates a new task on the existing layout path. Use the original installation to continue or re-export an earlier prerelease's task.

新建 `translate --optimize-pdf` 任务将选项封存到受监督的 SIWC 配置中。独立回读核对已封存配置和双格式回执。单侧回退保留该侧的压缩前文件。`continue` 创建的新任务沿用既有排版路径。旧预发布版的任务请使用原安装续接或重导。

## Reviewed original regions / 原文区域保护

`--protect-regions` applies to `plan`, `translate`, and `resume`. It can resolve a reported isolation refusal for a **figure**, **table**, or **bibliography** when the Agent or reader can identify a tighter native boundary. Start with the existing `scope.json` and a rendered original. Confirm a matching source refusal for the boundary-refinement format below.

`--protect-regions` 适用于计划、翻译和离线续接。先阅读零模型计划的 `scope.json`，定位 `refused` 的图、表或书目，渲染原页并核实区域边界、相邻正文及外部题注。能取得原生隔离的边界才纳入清单。

The manifest is UTF-8 JSON with exactly `source_sha256` and a nonempty `regions` list. Each record contains:

| Field | Value |
|---|---|
| `page` | One-based original page number / 原始页码从 1 起 |
| `role` | `figure`, `table`, or `bibliography`, matching the refusal |
| `detected_rect` | Exact `rect` copied from the current refusal |
| `rect` | Reviewed bounds `[x0, y0, x1, y1]` in PyMuPDF page points, origin at top left |
| `text_sha256` | SHA-256 of UTF-8 `page.get_text(clip=pymupdf.Rect(rect))`, with no text normalization |

Compute `source_sha256` from the original PDF bytes. For the actual reviewed boundary, calculate the text SHA-256 with Python in the installed venv:

```python
from hashlib import sha256
from pathlib import Path
import pymupdf

source = Path("PATH_TO_PAPER.pdf")
page_number = 1
rect = [52, 106, 258, 168]  # Illustration only. Review your actual page.
print(sha256(source.read_bytes()).hexdigest())
with pymupdf.open(source) as doc:
    value = doc[page_number - 1].get_text(clip=pymupdf.Rect(rect))
    print(sha256(value.encode("utf-8")).hexdigest())
```

For a self-contained example, generate a synthetic table PDF and matching JSON in a new directory. The fixture supplies a deterministic refusal through its detector stub. The real detector is free to identify the synthetic page differently, so the generated manifest is a schema and test example.

```powershell
& $py -B .\examples\synthetic_regions.py .\PaperBridge-Lite\work\region-example
$env:PYTHONPATH = "$PWD;$PWD\PaperBridge-Lite"
& $py -B -m unittest discover -s tests -p test_protect_regions.py -v
```

Use a fresh task ID and rerun the real plan for your document. Inspect the new `scope.json`, the region carrier evidence and the translation queue. Carry the same verified manifest into translation or resume.

```powershell
& $py -B $entry plan $paper --protect-regions .\regions.json --run-id protected-plan
& $py -B $entry translate $paper --protect-regions .\regions.json --model "MODEL_FROM_LIST" --run-id protected-run
```

引擎将 PDF、页号、角色、拒绝边界和区域文本绑定。修订框应在页内，与对应拒绝区域充分重合，并避开已有保护区域和题注。引擎物理隔离载体，核验原字形、位置、清除结果及 1、2、3 倍原生绘制一致性。任何失败都应重新检查真实原页。整表数据和相邻内容无法安全分离时，维持 L3。

For a diagnosed missed figure or table, the reviewed-native format binds the original PDF, page, role, native bounds and clipped text digest. Keep the same top-level fields. Replace `detected_rect` with `caption_sha256` and `wire`. The caption digest uses the complete native caption string. `wire` lists the exact protected labels expected to disappear from collection. A source-proven captionless region uses `captionless: true` in place of the caption digest. Confirm the isolation, exterior caption and collected wire evidence before translating.

For an explicitly reviewed single-line table caption, use `role: "table_caption"` with `page`, `rect`, `text_sha256`, `wire` (at least two exact source fragments in reading order), and `literals` (exact tokens to retain). The original source line must match and sit separately below a protected table.

对于预检定位的漏检图表，可用原生区域格式绑定源文件、页码、角色、边界及裁剪文字摘要，并提供原生完整题注摘要和待保护的标签原文。确认无题注时用 `captionless: true`。单行表题的人工保护格式还需按原顺序提供原生片段和必须保留的字面值。翻译前重新核对实际计划和保护证据。

## Offline candidate review / 候选离线编审

When an earlier task completed at candidate rejection, an Agent or reviewer can compare each rejected translation with the actual page and prepare a source-bound continuation. Keep the original task receipts. The continuation JSON contains:

- `prior_run` with the earlier run ID and `source_sha256` with the original PDF identity.
- `prior_sha256` with the SHA-256 of both `reviewed.json` and `rejected.json` in that run.
- `local_repairs` keyed by each exact rejected source unit. Each value supplies `source_page` (one-based), `source_anchors` (actual phrases readable on that page) and `target` (complete corrected Chinese). Optional `source_with_spaces` may document an original PDF spacing correction. Only whitespace changes are allowed.

旧任务必须真实结束于候选拒绝，已审阅及被拒单元共同覆盖重新收集的范围。`local_repairs` 必须对应全部被拒单元。请对照原页核实数字、术语、上下文和公式占位，保留前序任务。命令会重新核验来源及摘要并再次验证译文，用 0 次模型调用进行排版。

```powershell
& $py -B $entry resume $paper .\continuation.json --low-memory --run-id paper-resumed
& $py -B $entry check paper-resumed --low-memory
```

**Keep all three inputs at their original paths with unchanged contents:** the original PDF, the prior task (including its chain records where present) and the external correction JSON. Keep the new task and its `work/.recovery` records too. The supervisor seals a new offline root with `chain.json`, `continuation.json` and `approved-plan.json`. These bind the review and regenerated scope. They grant no SIWC sending rights. Moving or editing inputs can block a later check or export. Restore exact originals from your backup if needed. Never recreate missing seals manually.

**原件、原任务及外部人工校订 JSON 的路径和内容均不得改变。** 新任务和 `work/.recovery` 也要保留。离线编审单独封存，没有发送许可。材料变动会阻断后续复核及导出。有备份时按原路径恢复原字节，不手工补写封存。实际阅读双版后可执行 `& $py -B $entry export paper-resumed --reviewed READBACK_ID --output-dir ".\译文 输出"`，替换为本次回读 ID。

Add the same `--protect-regions` argument to `resume` if the task uses a reviewed region manifest. When a network or quota failure leaves incomplete results, retain the approved cache and original evidence. A later newly authorized run with the same paper, account/workspace registration, model and policy can reuse matching candidates. A complete offline continuation requires the full candidate inventory and a real rejection receipt.

## Layout review / 排版复查

For v3 layouts keep `finishing.json`, `document-term-audit.json`, the plan, scope, PDFs and per-check evidence together. Examine `REVIEW_TARGETS` and both actual PDFs. Missing evidence, unresolved identifier wraps or blocking terminology findings prevent verified export. An identified `fraction_repair_required` finding blocks delivery. Preserve the parent and inspect the affected page against the original. An existing qualified pair can be re-exported with its own approval. For a damaged layout retain the evidence and wait for a supported repair or use a separately authorized new task. Editing a PDF invalidates its binding. There is no public M02 repair or M03 centralized approval command.

保留排版、术语、计划、保护区、原件和双版回读证据。核查术语提示并阅读实物。缺失证据、阻断级术语问题、未解决的标识符断行或已识别的分式错排均阻断交付。按报告页码对照原件，保留父布局。已有合格版本可使用其自身审核记录重导。损坏的布局应等待受支持的修复，或另行授权新任务。手改 PDF 会使绑定失效。公开版无 M02 自动回填或 M03 集中审核。

## Continuation and review handoff

The production entry `continue PARENT_RUN_ID` checks the sealed plan and its original ordered witness, then uses the same model and effort. A pending remote request needs a new user SEND. Use `--offline-only` when all reviews are available. The entry completes independent readback and emits `REVIEW_TARGETS`, and accepts `--output-dir` for subsequent reviewed export. Keep old tasks and caches with the installation that created them. An unproven order change is blocked. The public build supports interrupted-task continuation and re-export of a qualified review.

Targeted fixes may see only the selected source unit with its feedback. Review sentence continuations around page/column breaks, crops, formulas and figures. Episode-specific fixes require source evidence.

中断恢复使用 `& $py -B $entry continue PARENT_RUN_ID --offline-only --run-id paper-child`，替换为最新未完成任务 ID。该命令继承资源模式。审校不完整时会停止。仅经本人批准才去掉 `--offline-only` 发起联网续作，并由本人重新输入 SEND。成功后自动回读，按实际审核结果决定导出。
