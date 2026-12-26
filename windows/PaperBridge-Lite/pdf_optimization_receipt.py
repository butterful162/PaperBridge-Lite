"""Validation for the optimization evidence sealed by the layout task."""
import re

ALGORITHM = "paperbridge-lossless-pdf-v1"
CHECKS = (
    "pdf_object_graph", "pymupdf_rgb_1x_2x_3x", "poppler_cairo_rgb_72_144_216",
    "poppler_splash_rgb_72_144_216", "native_glyph_identity", "text_and_search",
    "raw_and_decoded_images", "parse_diagnostics",
)
DIGEST = re.compile(r"^[a-f0-9]{64}$")
REQUIRED = {"algorithm", "status", "before", "after", "before_sha256", "after_sha256",
            "checks", "fonts", "seconds"}
CANDIDATE = {"candidate_bytes", "candidate_sha256"}
PASS_EVIDENCE = CANDIDATE | {"poppler", "verified_object_pairs"}
ALL_FIELDS = REQUIRED | PASS_EVIDENCE | {"reason", "font_usage"}
OPT_FIELDS = ALL_FIELDS - {"before", "after"}
FONT_FIELDS = {"name", "encoded_sha256", "candidate_decoded_sha256", "used_gids", "retain_first_gids"}


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def text(value):
    return isinstance(value, str) and bool(value.strip())


def valid_font(row):
    return (isinstance(row, dict) and row.keys() == FONT_FIELDS and text(row["name"])
            and digest(row["encoded_sha256"]) and digest(row["candidate_decoded_sha256"])
            and integer(row["used_gids"], 1) and integer(row["retain_first_gids"]))


def validate_pdf_optimization(finishing, layout, *, expected=None):
    """Validate both formats against the option from the verified task config."""
    options = layout.get("task_options")
    has_marker = isinstance(options, dict) and "pdf_optimization" in options
    formats = (("mono", "zh"), ("dual", "en-zh"))
    receipts = {}
    for kind, fmt in formats:
        section = finishing.get(kind)
        if isinstance(section, dict):
            receipts[fmt] = section.get("compression")
    has_receipt = any(isinstance(row, dict) and (row.keys() & OPT_FIELDS) for row in receipts.values())
    if expected is None and not has_marker and not has_receipt:
        return
    if expected != ALGORITHM or not has_marker or options["pdf_optimization"] != expected:
        raise ValueError("Missing or unsupported PDF optimization binding")
    files = layout.get("files")
    if not isinstance(files, dict):
        raise ValueError("Invalid PDF optimization files")
    for _, fmt in formats:
        row, file = receipts.get(fmt), files.get(fmt)
        if not isinstance(row, dict) or row.get("algorithm") != expected or not isinstance(file, dict):
            raise ValueError(f"Missing PDF optimization receipt for {fmt}")
        if not REQUIRED <= row.keys() <= ALL_FIELDS:
            raise ValueError(f"Invalid PDF optimization receipt fields for {fmt}")
        before, after = row["before"], row["after"]
        bsha, asha = row["before_sha256"], row["after_sha256"]
        if (not integer(before, 1) or not integer(after, 1) or not digest(bsha) or not digest(asha)
                or not integer(file.get("bytes"), 1) or (after, asha) != (file["bytes"], file.get("sha256"))):
            raise ValueError(f"Invalid PDF optimization file binding for {fmt}")
        checks, fonts, seconds = row["checks"], row["fonts"], row["seconds"]
        if (not isinstance(checks, list) or any(not isinstance(check, str) or check not in CHECKS for check in checks)
                or len(checks) != len(set(checks))):
            raise ValueError(f"Invalid PDF optimization checks for {fmt}")
        if (not isinstance(fonts, list) or not all(valid_font(font) for font in fonts)
                or type(seconds) not in (int, float) or not 0 <= seconds < float("inf")):
            raise ValueError(f"Invalid PDF optimization metadata for {fmt}")
        if "font_usage" in row:
            usage = row["font_usage"]
            if (not isinstance(usage, dict) or usage.keys() != {"operations", "forms_checked"}
                    or not all(integer(value) for value in usage.values())):
                raise ValueError(f"Invalid PDF optimization font usage for {fmt}")
        if (fonts and "font_usage" not in row
                or "poppler" in row and not text(row["poppler"])
                or "verified_object_pairs" in row and (not integer(row["verified_object_pairs"], 1)
                                                      or not PASS_EVIDENCE <= row.keys())
                or checks and "verified_object_pairs" not in row):
            raise ValueError(f"Invalid PDF optimization evidence for {fmt}")
        if row.keys() & CANDIDATE:
            if (not CANDIDATE <= row.keys() or not integer(row["candidate_bytes"], 1)
                    or row["candidate_bytes"] >= before or not digest(row["candidate_sha256"])
                    or row["candidate_sha256"] == bsha):
                raise ValueError(f"Invalid PDF optimization candidate for {fmt}")
        if row["status"] == "FALLBACK":
            if (before, bsha) != (after, asha) or not text(row.get("reason")):
                raise ValueError(f"Invalid PDF optimization fallback for {fmt}")
        elif (row["status"] not in ("PASS", "PASS_EXISTING_WARNING") or set(checks) != set(CHECKS)
              or not PASS_EVIDENCE <= row.keys() or "reason" in row
              or (row["candidate_bytes"], row["candidate_sha256"]) != (after, asha)):
            raise ValueError(f"Incomplete PDF optimization proof for {fmt}")
