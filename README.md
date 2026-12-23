# PaperBridge-Lite v0.1.0-beta.5 (RC_TEST_ONLY)

PaperBridge-Lite is an experimental, Agent-assisted tool for translating English research PDFs into Chinese. It writes a Chinese PDF and a side-by-side English–Chinese PDF. The target platform is Windows x64 with CPython 3.12. It uses the official Sign in with ChatGPT preview and the eligible usage of your own subscription. The CLI requires neither a Codex installation nor a separate API key.

This candidate strengthens figure and table isolation, checks nested regions, and recovers missing English word boundaries in prose and captions where the original supports the change. It can fill proven missing font mappings. Version 3 readback checks the frozen plan, source, protected regions and both PDFs. Detected damage to supported two-row indexed fractions blocks delivery. [Changelog](CHANGELOG.md) · [Recovery](RECOVERY.md)

**Public scope** Only Sign in with ChatGPT (SIWC) subscription access is supported. Paid API access, automatic fraction restoration (M02) and centralized semantic review (M03) are unavailable. Review the actual PDFs even after successful readback. Live SIWC end-to-end validation is pending for this candidate.

## Install on Windows x64

Install 64-bit **CPython 3.12** and a trusted, complete Windows **Poppler** distribution, including its DLLs and data. Extract the source to a writable directory and run PowerShell there as a regular user.

On Windows without long paths enabled, use a short root on a local drive, such as `\PaperBridge-Lite`; longer paths can exceed limits in Windows or its dependencies.

```powershell
.\install.ps1 -Warmup -PopplerExe "PATH_TO_POPPLER\pdftoppm.exe"
$py = ".\PaperBridge-Lite\.venv\Scripts\python.exe"
$entry = ".\skills\paperbridge-lite\scripts\entry.py"
& $py -B $entry doctor --low-memory
```

Omit `-PopplerExe` if `pdftoppm.exe` is on PATH. Pass `-PythonExe` if Python is outside the Windows launcher. Paths may contain spaces or Chinese characters. The installer creates a local venv from hash-locked wheels. `-Warmup` fetches the pinned BabelDOC assets locally. An optional `-Wheelhouse` supplies an existing directory of matching wheels. To use the optional Codex Skill, include `-InstallSkill` and explicitly invoke `$paperbridge-lite-beta`. The installer refuses to overwrite an existing Skill of that name. [Dependencies and asset sources](THIRD_PARTY_NOTICES.md)

`-Wheelhouse` supplies Python packages only. For offline installation, also stage the matching BabelDOC assets in `PaperBridge-Lite/home/.cache/babeldoc` and omit `-Warmup`. A first online warmup downloads resources. Check the interpreter, available resources and Poppler reported by doctor.

Try `-InstallSkill -SkillsRoot ".\Separate Skills"` in a fresh directory. The default root is `$HOME\.agents\skills`. To uninstall the Skill, verify the binding in `local.json` and remove only this installation's `paperbridge-lite-beta` subdirectory. This leaves accounts, tasks and the virtual environment intact.

For an offline installation check, use a synthetic PDF. The demo substitutes text deterministically and remains a test layout, ineligible for regular export.

```powershell
& $py -B $entry demo "SYNTHETIC.pdf" --low-memory --run-id sample-demo
& $py -B $entry check sample-demo --low-memory
```

## Plan, translate, and check

With the Skill, select a PDF and ask for both translations in one message. For example, ask to translate a paper with GPT-6.2 Sol at High and save the pair to a chosen folder. The Agent checks local prerequisites and opens the normal interactive translation. An eligible existing session needs one native SEND. You enter it yourself; the Agent handles readback, actual PDF review, and export of an approved pair. A valid online continuation needs a new SEND. Offline continuation and re-export use existing local evidence.

Omit `--reasoning-effort` or use `default` for the original service settings. `low` and `high` are qualified for `gpt-6.2-sol` through the official SIWC route, subject to the active account's model catalog and service acceptance. The synthetic qualification establishes request acceptance, while paper quality still requires actual review. [Qualification notes](REASONING_SIWC_zh.md)

```powershell
$paper = "PATH_TO_PAPER.pdf"
& $py -B $entry plan $paper --low-memory --run-id paper-plan
```

Stop to review selected text and scope. Run these online commands individually only after permission to submit the text.

```powershell
& $py -B $entry sign-in
& $py -B $entry accounts
& $py -B $entry models
& $py -B $entry translate $paper --model "MODEL_FROM_LIST" --run-id paper-run --low-memory
```

Plan runs with zero model calls. Check `PaperBridge-Lite/work/paper-plan/scope.json` for refusals and inspect `collected-units.json` to verify the text selection before translating. Plan completion is a prompt to review scope. For translation, choose a model returned by `models` for your active account and workspace. Availability and limits depend on account, plan, region and official preview rules. When the interactive terminal displays the paper, data scope, endpoint and applicable limits, enter its exact `SEND` phrase yourself if you approve. [Official preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) · [Privacy and consent](PRIVACY.md)

Use a fresh run ID for every attempt. An accepted layout writes the two PDFs under `PaperBridge-Lite/work/paper-run/pdf`. `check` verifies file identities, reads both outputs and renders page contact sheets. Compare the searchable PDFs with the original, especially headings, captions, equations, tables and bibliography. See [recovery and region protection](RECOVERY.md) for failures, reusing approved translations and manual checks.

`sign-in --profile PROFILE` reauthorizes a saved registration shown by `accounts`. `sign-out` attempts remote revocation for the active registration and removes local tokens. Use `sign-out --profile PROFILE` for another saved registration. If remote revocation is unconfirmed, disconnect the app in ChatGPT Settings. Billing uses the connected account’s eligible plan only. The Beta has no paid API fallback. [Usage](https://chatgpt.com/settings/usage)

## Recovery and export

`translate` and `continue` run independent readback on success. For interruptions use `continue PARENT_RUN_ID` on the latest unfinished node. It inherits resource mode. Add `--offline-only` to stop unless every review is available. Any new online continuation requires your own fresh SEND.

For a complete inventory with rejected candidates use offline `resume`, then run `check` separately. **Keep the original PDF, prior task directory and external reviewed JSON at their original paths with unchanged contents** for checks, export and re-export. Follow [Recovery](RECOVERY.md). Use the actual readback ID only after reviewing both files.

## Optional lossless PDF size optimization

The option is off by default. For a new translation, add `--optimize-pdf` to the usual `translate` command. With the optional Skill, explicitly request lossless size optimization for the paper. The common SIWC consent and SEND flow still applies. For an offline synthetic test, use `demo --optimize-pdf`. Recovery with `continue` uses the existing layout path.

The three Windows Poppler executables `pdftoppm.exe`, `pdftocairo.exe` and `pdftotext.exe` must be available in the same bin directory for optimization. Each format is verified independently against its new, pre-compression layout. PyMuPDF, Poppler Cairo and Poppler Splash must match every pixel at 72, 144 and 216 DPI. The checks also cover native glyph identities, extracted and searchable text, encoded and decoded images, document structure and parser diagnostics. Each side keeps its original layout if the candidate fails a gate, the resources are unavailable or there is no saving. Independent readback binds the selected output and layout receipts.

Multiple rendering passes can add substantial time. Savings vary with input and are measured against the new layout before compression. The existing compact path may produce a smaller file. Unused glyphs may be removed, so the available glyph set for subsequent PDF editing can be smaller. The option applies to new layouts. [Validation limits](RELEASE_NOTES.md)

## Delivery levels and known limitations

For an upgrade, extract into a new directory and keep the beta.4 installation and its tasks intact. Install independently and use a separate Skill root for validation. Switch back to the original entry to roll back. After moving tools or installation files, rerun doctor. An invalid explicit Poppler path must be corrected. A stale older record can fall back to a validated PATH candidate and reports that choice. Recreate a relocated venv with the installer if its Python launcher no longer works.

- **L1** Complete Chinese prose and external captions, with original formulas, figure/table interiors and bibliography preserved. Review both actual PDFs before accepting.
- **L2** After explicit approval, an Agent may retain a specific difficult source passage as native drawing and provide its complete Chinese translation and location in a note. This is a manual, task-specific option.
- **L3** Stop delivery for material omissions, damaged content, serious translation errors or unresolved protection checks. Keep task evidence and validated candidates.

These levels are review outcomes. The CLI reports candidate, check or blocked status. Complex formulas may have misplaced bars or accents. Tables, split captions and mixed-page bibliography can require manual scope checks. PDF extraction can join words and trigger candidate rejection. Chinese line breaks, whitespace and internal PDF jumps can differ. This Beta has limited real-paper coverage. Visual and semantic review remain necessary. The supported platform is the Windows x64 environment described above.

A fresh external Windows host, the first full online install and a physical 8 GB device remain untested. User takeover of the native prompt in the actual Codex desktop host is pending final validation.

[简体中文](README_zh.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)

## Choose a delivery directory

Append `--output-dir ".\PDF Output"` to the usual translate command. The normal SIWC SEND is required as before. The entry runs independent readback with or without a custom destination and prints the review targets. Once the actual two PDFs have been reviewed, run `& $py -B $entry export RUN_ID --reviewed READBACK_ID --output-dir ".\PDF Output"` at the same entry. This publishes a two-PDF `RUN_ID` folder by a same-volume directory rename and writes the delivery receipt to the internal task. Use `export ... --output-dir PATH` to choose another destination without translation or authentication. An older layout needs a fresh local `check RUN_ID` to issue a review ID.

Relative paths are based on the caller's directory. Use a direct local Windows path. A missing directory is created at export. Existing unrelated output bundles are preserved. Omit `--output-dir` to keep both checked PDFs in the internal task.
