---
name: paperbridge-lite-beta
description: Use only when the user explicitly invokes $paperbridge-lite-beta or names the PaperBridge-Lite Beta for academic PDF planning, review, layout and the interactive ChatGPT-plan preview.
---

Use the installation-specific local.json to find the Lite directory and its
.venv/Scripts/python.exe. Run scripts/entry.py with that interpreter.

- doctor checks installation and resource headroom.
- plan ORIGINAL.pdf collects scope without model calls.
- resume ORIGINAL.pdf CONTINUATION.json requires a reviewed same-source continuation.
- check RUN_ID verifies identities and renders both outputs.
- demo SYNTHETIC.pdf exercises deterministic TEST_ONLY layout.
- sign-in, accounts, models and sign-out manage the official authorization.
- translate ORIGINAL.pdf --model MODEL needs the user's direct terminal approval
  after disclosing the source, model, data to be sent and applicable plan limits.
  Stop if a real terminal or the selected registration is unavailable. Never
  type the SEND confirmation on behalf of the user.
- siwc-smoke --model MODEL is a separately approved one-sentence synthetic probe.

Review both actual PDFs for omissions, formulas, figures and tables. Keep any
local original-language exception separately authorized, located and fully
translated in a note. Report failures and retain evidence.
