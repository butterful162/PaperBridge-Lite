"""Generate a TEST_ONLY PDF and manifest for the synthetic detector fixture."""
from hashlib import sha256
import json
from pathlib import Path
import sys

import pymupdf as pdf


DETECTED = (50, 65, 260, 174)
REVIEWED = (52, 106, 258, 168)


def fixture(output):
    output.mkdir(parents=True, exist_ok=True)
    source = output / "synthetic-table.pdf"
    manifest = output / "synthetic-regions.json"
    if source.exists() or manifest.exists():
        raise FileExistsError("Use a directory without existing fixture outputs")
    with pdf.open() as doc:
        page = doc.new_page(width=330, height=230)
        page.insert_text((55, 43), "Synthetic model comparison")
        page.insert_text((55, 86), "Table 1. Synthetic timing results.")
        for y in (115, 132, 156):
            page.draw_line((58, y), (250, y))
        page.insert_text((65, 127), "Method                 Time (s)")
        page.insert_text((65, 148), "Example A               2.5")
        page.insert_text((55, 194), "The experiment uses a fixed input.")
        text = page.get_text(clip=pdf.Rect(REVIEWED))
        doc.save(source, no_new_id=True)
    manifest.write_text(json.dumps({
        "source_sha256": sha256(source.read_bytes()).hexdigest(),
        "regions": [{"page": 1, "role": "table", "detected_rect": DETECTED,
                     "rect": REVIEWED, "text_sha256": sha256(text.encode("utf-8")).hexdigest()}],
    }, indent=2) + "\n", encoding="utf-8")
    return source, manifest


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: synthetic_regions.py OUTPUT_DIRECTORY")
    for path in fixture(Path(sys.argv[1])):
        print(path)
