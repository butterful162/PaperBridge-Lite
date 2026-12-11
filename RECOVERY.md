# Review and recover a task / 复核与恢复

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

旧任务必须真实结束于候选拒绝，已审阅及被拒单元共同覆盖重新收集的范围。`local_repairs` 必须对应全部被拒单元。请对照原页核实数字、术语、上下文和公式占位，保留前序任务。命令会重新验签并再次验证译文，用 0 次模型调用进行排版。

```powershell
& $py -B $entry resume $paper .\continuation.json --run-id paper-resumed
& $py -B $entry check paper-resumed
```

Add the same `--protect-regions` argument to `resume` if the task uses a reviewed region manifest. When a network or quota failure leaves incomplete results, retain the approved cache and original evidence. A later newly authorized run with the same paper, account/workspace registration, model and policy can reuse matching candidates. A complete offline continuation requires the full candidate inventory and a real rejection receipt.

## Layout review / 排版复查

The CLI exposes plan, guarded translation, reviewed continuation and final-file readback. A human or Agent establishes L1, L2 or L3 from the files. When a local drawing is displaced, compare the original and both outputs, preserve the parent files and verify a narrowly scoped native correction in each format. Recompute output identities and repeat independent readback and visual review. This release has no generic PDF drawing repair command. L2 needs separate authorization and a complete Chinese note for the retained passage. If essential content cannot be safely preserved, stop delivery and retain the evidence.

局部排版修复需要 Agent 或人工核对原件，并针对实际 PDF 处理。保留原候选和执行回执，分别验证两种输出，更新修订件身份并重新回读和渲染。通用入口没有自动移动公式或替换局部绘制的命令。

For beta.3, the independent check requires the bound `finishing.json` and `document-term-audit.json`. The per-readback `review-checks.json` and `REVIEW_TARGETS` carry the same terminology notes. Review advisory notes against the page. A blocking term finding, incomplete receipt, changed digest, or unresolved `identifier_wrap_skipped` prevents verified export. Keep the source and run evidence together when investigating a block.

beta.3 的独立回读要求绑定排版和术语审校回执。非阻断提示同步到回读文件及最终审核目标。阻断级术语问题、缺失或被改动的回执、未解决的标识符断行均会阻止验证导出。

## Continuation and review handoff

The production entry `continue PARENT_RUN_ID` checks the sealed plan and its original ordered witness, then uses the same model and effort. A pending remote request needs a new user SEND. Use `--offline-only` when all reviews are available. The entry completes independent readback and emits `REVIEW_TARGETS`, and accepts `--output-dir` for subsequent reviewed export. Keep beta.2 tasks, caches and reviewed exports with the beta.2 installation. The beta.3 candidate policy and receipts have new identities. An unproven order change is blocked. The public build supports interrupted-task continuation and re-export of a qualified review.

Targeted fixes may see only the selected source unit with its feedback. Review sentence continuations around page/column breaks, crops, formulas and figures. Episode-specific fixes require source evidence.
