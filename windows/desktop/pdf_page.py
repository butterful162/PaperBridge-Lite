"""One bounded, read-only PDF page per process. No backend imports."""
import ctypes
import json
import math
import sys

import pymupdf as pdf


def memory_peak():
    # First two DWORDs are cb and PageFaultCount, followed by eight SIZE_T fields.
    counters = (ctypes.c_size_t * 9)()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(counters), ctypes.sizeof(counters)):
        raise OSError("process counters unavailable")
    return counters[1]


def render(path, page, width):
    with pdf.open(path, filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass or not 1 <= page <= len(doc):
            raise ValueError("unavailable")
        p = doc[page - 1]
        w, h = p.rect.width, p.rect.height
        scale = min(width / w, 4096 / max(w, h), math.sqrt(4_000_000 / (w * h)))
        pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False)
        words = []
        if doc.permissions & pdf.PDF_PERM_COPY:
            for x, y, r, b, word, *_ in p.get_text("words", sort=True)[:8000]:
                box = pdf.Rect(x, y, r, b) * p.rotation_matrix
                words.append(dict(X=box.x0/w, Y=box.y0/h, R=box.x1/w, B=box.y1/h, Text=word))
        png = pix.tobytes("png")
        meta = json.dumps(dict(Count=len(doc), Words=words, Peak=memory_peak()), ensure_ascii=True)
        if len(sys.argv)==5:
            with source_file(path).open("rb") as stream:
                if file_digest(stream,"sha256").hexdigest()!=sys.argv[4]:
                    sys.exit(3)
        sys.stdout.buffer.write(meta.encode("ascii") + b"\n" + png)


if __name__ == "__main__":
    if len(sys.argv)==5:
        from pathlib import Path
        from hashlib import file_digest
        sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
        from g1_paths import source_file, setup
        setup()
        try:
            with source_file(sys.argv[1]).open("rb") as stream:
                if file_digest(stream,"sha256").hexdigest()!=sys.argv[4]:
                    sys.exit(3)
        except (ValueError,OSError):
            sys.exit(3)
    render(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
