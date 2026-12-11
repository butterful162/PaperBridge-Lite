# Third-party notices

Project-owned source is licensed under AGPL-3.0-only. LICENSE contains the
unmodified FSF license text. Third-party material remains subject to its
applicable notices and terms.

| Component | License and acquisition |
|---|---|
| BabelDOC 0.7.1 | AGPL v3. [Upstream distribution](https://pypi.org/project/BabelDOC/0.7.1/) |
| PDFMathTranslate-next 2.10.2 | AGPL v3. [Upstream distribution](https://pypi.org/project/pdf2zh-next/2.10.2/) |
| PyMuPDF 1.28.2 and MuPDF | AGPL route. Artifex offers separate commercial terms. [License](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright) |
| pypdf, NumPy, Pillow | BSD-3-Clause, NumPy's multiple wheel notices and MIT-CMU respectively. Notices ship with upstream wheels. |
| fontTools 4.63.0 | MIT. The pinned upstream wheel carries its license. Used locally to subset approved embedded TrueType programs. |
| Poppler | Installed independently with its DLLs and data. Optional optimization uses pdftoppm, pdftocairo and pdftotext from the same distribution. conda-forge lists GPL-2.0-or-later. [Project](https://poppler.freedesktop.org/) |
| cryptography 49.0.0 | Apache-2.0 or BSD-3-Clause. The pinned upstream wheel includes its own and bundled dependency notices. Used for signature verification and already included in the lock. [Upstream distribution](https://pypi.org/project/cryptography/49.0.0/) |
| Fonts and CMaps | Official [BabelDOC asset path](https://github.com/funstory-ai/BabelDOC-Assets). Noto, Source Han, LXGW, Klee and MaruBuri have OFL notices in their source distributions. For GoNotoKurrent, verify the notice for the exact font. |
| Layout weights | The BabelDOC 0.7.1 model is fetched during warmup. The [ONNX distribution](https://huggingface.co/wybxc/DocLayout-YOLO-DocStructBench-onnx) labels it Apache-2.0. The [DocLayout-YOLO code](https://github.com/opendatalab/DocLayout-YOLO) is AGPL v3. |

Python dependency notices remain in their upstream distributions. This source
release does not carry fonts, CMaps, tokenizer resources, model weights,
executables or papers. PDF source material and translations retain their own rights.

## BabelDOC wire markers in adapter.py

The short literals identifying batch structure, batch input, paragraph rules,
paragraph input and the single-text prompt come from funstory-ai/BabelDOC.
The parser uses them to recognize upstream requests. Relevant sources are
[v0.6.2 batch IL](https://github.com/funstory-ai/BabelDOC/blob/v0.6.2/babeldoc/format/pdf/document_il/midend/il_translator_llm_only.py),
[v0.6.2 paragraph IL](https://github.com/funstory-ai/BabelDOC/blob/v0.6.2/babeldoc/format/pdf/document_il/midend/il_translator.py)
and the single-text translator in
[v0.6.2](https://github.com/funstory-ai/BabelDOC/blob/v0.6.2/babeldoc/translator/translator.py)
and [v0.7.1](https://github.com/funstory-ai/BabelDOC/blob/v0.7.1/babeldoc/translator/translator.py).
Those sources are available under the GNU Affero GPL v3 in the respective
[v0.6.2 LICENSE](https://github.com/funstory-ai/BabelDOC/blob/v0.6.2/LICENSE)
and [v0.7.1 LICENSE](https://github.com/funstory-ai/BabelDOC/blob/v0.7.1/LICENSE).

The Sign in with ChatGPT client follows OpenAI's public protocol documentation.
OpenAI's DevKit source and assets are not included. The account service has
[its own terms](https://openai.com/policies/sign-in-with-chatgpt-terms/).

PaperBridge-Lite is an independent project. OpenAI, ChatGPT and Codex names
identify optional integration and account services.
