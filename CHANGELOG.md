# Changelog

## v0.1.0-beta.1 — Windows x64 experimental source Beta

- Separate Windows venv setup, resource warmup, cache and tool discovery.
- Add a separate explicitly invoked Skill and a deterministic TEST_ONLY demo.
- Keep source-bound offline continuation, resource limits and dual-PDF readback.
- Add the official Sign in with ChatGPT preview path, locally protected account
  sessions, a per-paper authorization prompt and isolated subscription cache.
- Handle a missing Content-Type only for a validated official Responses SSE
  stream. Keep response identity, completion, and candidate checks.
- Add source-bound, reviewed table and bibliography regions through
  `--protect-regions`.
- Attribute BabelDOC wire markers and replace the two paper-derived prompt examples.
- Verified official authorization, synthetic inference and revocation, plus
  one 18-page L1 paper with offline candidate review and manual drawing placement
  corrections. The release contains synthetic examples and tests.
