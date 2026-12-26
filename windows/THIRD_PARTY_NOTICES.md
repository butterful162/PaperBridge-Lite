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
| Poppler 26.07.0 | GPL-2.0-or-later under the [conda-forge build record](https://api.anaconda.org/release/conda-forge/poppler/26.07.0). [Upstream source](https://poppler.freedesktop.org/poppler-26.07.0.tar.xz). |
| Assets | [BabelDOC asset repository](https://github.com/funstory-ai/BabelDOC-Assets). See packaging/NOTICES.txt for individual notices, including [NAVER](https://help.naver.com/service/30016/contents/18088?lang=ko&osType=PC). |

Source distributions exclude runtime binaries, fonts, models and user content. For Windows runtime details see packaging/THIRD_PARTY.md in source or THIRD_PARTY.md beside this notice in local builds. The upstream dependencies keep their original licenses. No affiliation or endorsement is implied.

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
