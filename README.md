# PaperBridge-Lite v0.1.0-beta.1

PaperBridge-Lite is an experimental, Agent-assisted tool for translating English research PDFs into Chinese. It writes a Chinese PDF and a side-by-side English–Chinese PDF. This Beta was tested on Windows x64 with CPython 3.12.10. It uses the official Sign in with ChatGPT preview and the eligible usage of your own subscription. The CLI requires neither a Codex installation nor a separate API key.

One 18-page paper reached L1 in the SIWC Beta after four local candidate reviews and three drawing-position corrections. The three earlier paper deliveries used the separate personal build. Tests and release files contain synthetic material only. Review each paper’s result before treating it as a reading copy.

## Install on Windows x64

Install 64-bit **CPython 3.12** and a trusted, complete Windows **Poppler** distribution, including its DLLs and data. Extract the source to a writable directory and run PowerShell there as a regular user.

```powershell
.\install.ps1 -Warmup -PopplerExe "PATH_TO_POPPLER\pdftoppm.exe"
$py = ".\PaperBridge-Lite\.venv\Scripts\python.exe"
$entry = ".\skills\paperbridge-lite\scripts\entry.py"
& $py -B $entry doctor
```

Omit `-PopplerExe` if `pdftoppm.exe` is on PATH. Pass `-PythonExe` if Python is outside the Windows launcher. Paths may contain spaces or Chinese characters. The installer creates a local venv from hash-locked wheels. `-Warmup` fetches the pinned BabelDOC assets locally. An optional `-Wheelhouse` supplies an existing directory of matching wheels. To use the optional Codex Skill, include `-InstallSkill` and explicitly invoke `$paperbridge-lite-beta`. The installer refuses to overwrite an existing Skill of that name. [Dependencies and asset sources](THIRD_PARTY_NOTICES.md)

## Plan, translate, and check

```powershell
$paper = "PATH_TO_PAPER.pdf"
& $py -B $entry plan $paper --run-id paper-plan
& $py -B $entry sign-in
& $py -B $entry accounts
& $py -B $entry models
& $py -B $entry translate $paper --model "MODEL_FROM_LIST" --run-id paper-run
& $py -B $entry check paper-run
& $py -B $entry sign-out
```

Plan runs with zero model calls. Check `PaperBridge-Lite/work/paper-plan/scope.json` for refusals and inspect `collected-units.json` to verify the text selection before translating. Plan completion is a prompt to review scope. For translation, choose a model returned by `models` for your active account and workspace. Availability and limits depend on account, plan, region and official preview rules. When the interactive terminal displays the paper, data scope, endpoint and applicable limits, enter its exact `SEND` phrase yourself if you approve. [Official preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) · [Privacy and consent](PRIVACY.md)

Use a fresh run ID for every attempt. An accepted layout writes the two PDFs under `PaperBridge-Lite/work/paper-run/pdf`. `check` verifies file identities, reads both outputs and renders page contact sheets. Compare the searchable PDFs with the original, especially headings, captions, equations, tables and bibliography. See [recovery and region protection](RECOVERY.md) for failures, reusing approved translations and manual checks.

`sign-in --profile PROFILE` reauthorizes a saved registration shown by `accounts`. `sign-out` attempts remote revocation for the active registration and removes local tokens. Use `sign-out --profile PROFILE` for another saved registration. If remote revocation is unconfirmed, disconnect the app in ChatGPT Settings. Billing uses the connected account’s eligible plan only. The Beta has no paid API fallback. [Usage](https://chatgpt.com/settings/usage)

## Delivery levels and known limitations

- **L1** Complete Chinese prose and external captions, with original formulas, figure/table interiors and bibliography preserved. Review both actual PDFs before accepting.
- **L2** After explicit approval, an Agent may retain a specific difficult source passage as native drawing and provide its complete Chinese translation and location in a note. This is a manual, task-specific option.
- **L3** Stop delivery for material omissions, damaged content, serious translation errors or unresolved protection checks. Keep task evidence and validated candidates.

These levels are review outcomes. The CLI reports candidate, check or blocked status. Complex formulas may have misplaced bars or accents. Tables, split captions and mixed-page bibliography can require manual scope checks. PDF extraction can join words and trigger candidate rejection. Chinese line breaks, whitespace and internal PDF jumps can differ. This Beta has limited real-paper coverage. Visual and semantic review remain necessary. The supported platform is the Windows x64 environment described above.

[简体中文](README_zh.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)
