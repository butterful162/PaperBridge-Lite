"""Publish an independently read and explicitly reviewed pair of local PDFs."""
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import stat
from uuid import uuid4

from diagnostics import atomic_json, read_json
from pdf_optimization_receipt import ALGORITHM, validate_pdf_optimization
from recovery import Chain, LIMIT, exclusive, hash_file


def ordinary(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not kind(info.st_mode)):
        raise ValueError(f"Expected a direct local {'directory' if directory else 'file'}: {path}")
    return info


@contextmanager
def hold_path(path, *, directory=False, create_child=False):
    """Pin a direct Windows directory or a read-only PDF until the check ends."""
    ordinary(path, directory=directory)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    # Read-attributes alone is a metadata open and need not enforce share-delete.
    access = 0x1 | 0x80 | (0x4 if create_child else 0)  # List/read data, read attributes, optionally add subdirectory.
    share_without_delete = 0x1 | (0x2 if directory else 0)
    backup_semantics_with_open_reparse_point = 0x02000000 | 0x00200000
    handle = open_file(str(path), access, share_without_delete, None, 3,
                       backup_semantics_with_open_reparse_point, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = (wintypes.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        get_info.restype = wintypes.BOOL
        if not get_info(handle, 9, attributes, ctypes.sizeof(attributes)):  # FileAttributeTagInfo
            raise ctypes.WinError(ctypes.get_last_error())
        if (attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or bool(attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
            raise ValueError(f"Expected a direct local {'directory' if directory else 'file'}: {path}")
        yield handle
    finally:
        close(handle)


def hold_directory(path, *, create_child=False):
    return hold_path(path, directory=True, create_child=create_child)


def canonical_directory(handle):
    get_name = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    get_name.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    get_name.restype = wintypes.DWORD
    name = ctypes.create_unicode_buffer(32768)
    length = get_name(handle, name, len(name), 0)  # FILE_NAME_NORMALIZED | VOLUME_NAME_DOS
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(name) or not re.match(r"^\\\\\?\\[A-Za-z]:\\", name.value):
        raise ValueError("The held directory has no canonical local path")
    return Path(name.value[4:])


def validate_run_id(task):
    if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", task) or Path(task).is_reserved():
        raise ValueError("Invalid Lite run identity")


def output_path(value):
    # Use the caller's current directory for relative paths. A drive-relative
    # path ("D:folder") and a device / network path have different semantics.
    supplied = Path(value)
    if supplied.drive and not supplied.is_absolute():
        raise ValueError("Use an absolute path or a path relative to the current directory")
    # Validate before GetFullPathNameW can strip a trailing dot or space.
    components = re.split(r"[\\/]", os.fspath(value))
    if any(part.endswith((" ", ".")) for part in components if part not in (".", "..")):
        raise ValueError("The output directory uses an invalid Windows path component")
    path = Path(os.path.abspath(supplied))
    if (len(path.drive) != 2 or path.drive[-1] != ":"
            or not ("A" <= path.drive[0].upper() <= "Z")):
        raise ValueError("Choose an output directory on a local Windows drive")
    drive_type = ctypes.WinDLL("kernel32").GetDriveTypeW
    drive_type.argtypes = (wintypes.LPCWSTR,)
    drive_type.restype = wintypes.UINT
    if drive_type(path.anchor) not in (2, 3, 6):  # Removable, fixed, RAM disk.
        raise ValueError("The output drive must be a mounted local writable volume")
    if any(part.endswith((" ", ".")) or Path(part).is_reserved()
           or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part) for part in path.parts[1:]):
        raise ValueError("The output directory uses an invalid Windows path component")
    return path


def pinned_prefix(held, path):
    existing = Path(path.anchor)
    handle = held.enter_context(hold_directory(existing))
    for part in path.parts[1:]:
        child = existing/part
        try:
            handle = held.enter_context(hold_directory(child))
        except FileNotFoundError:
            return canonical_directory(handle), path.relative_to(existing).parts
        existing = child
    return canonical_directory(handle), ()


def check_destination(output, final, roots):
    if any(output.is_relative_to(root) or final.is_relative_to(root) or root.is_relative_to(final)
           for root in roots):
        raise ValueError("The output directory intersects protected PaperBridge storage")


@contextmanager
def output_directory(path, reserved, task, *, create):
    with ExitStack() as held:
        roots = []
        for root in reserved:
            existing, tail = pinned_prefix(held, output_path(root))
            roots.append(existing.joinpath(*tail))
        existing, tail = pinned_prefix(held, path)
        output = existing.joinpath(*tail)
        check_destination(output, output/task, roots)
        held.enter_context(hold_directory(existing, create_child=True))
        if create:
            for part in tail:
                child = existing/part
                check_destination(child, output/task, roots)
                child.mkdir()
                handle = held.enter_context(hold_directory(child, create_child=True))
                existing = canonical_directory(handle)
            output = existing
            check_destination(output, output/task, roots)
        yield output, existing, roots


def reserve(path, size):
    if shutil.disk_usage(path).free < size:
        raise OSError(f"Insufficient disk space for both PDFs in {path}")


def inspect_destination(value, reserved, task):
    validate_run_id(task)
    with output_directory(output_path(value), reserved, task, create=False) as (path, existing, _):
        reserve(existing, 1)
        if os.path.lexists(path/task):
            raise FileExistsError(f"An output bundle already exists: {path/task}")
        return path


SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
FINISHING_RECEIPT_SCHEMA = 2
TERM_AUDIT_REQUIRED_FIELDS = ("status", "findings", "unresolved_units", "candidate_sha256")
TERM_AUDIT_CHECK_FIELDS = frozenset({"path", "sha256", "status", "blocking_count", "note_count", "notes"})


def sealed_optimization(folder, layout):
    import pdf_readback
    identity = folder / "chain.json"
    root_index = Chain(folder.parent, folder.name).index
    if not any(os.path.lexists(path) for path in (identity, root_index, folder/".worker.lock")):
        return None, None
    try:
        node = Chain.locate(folder.parent, folder.name).verify(sealed_run=folder.name)
        config = node["identity"]["config"]
        if layout.get("layout_receipt_schema") == pdf_readback.SCHEMA:
            required = {"chain.json", "result.json", "run-receipt.json", *layout["readback_inputs"]}
            if node["outcome"] != "layout_ready" or not required <= node["seal"].keys():
                raise ValueError("Missing sealed PDF readback inputs")
        if "pdf_optimization" not in config:
            return None, None
        job = read_json(folder/"run-receipt.json", LIMIT)
        if (config["pdf_optimization"] != ALGORITHM or node["outcome"] != "layout_ready"
                or not {"chain.json", "result.json", "run-receipt.json"} <= node["seal"].keys()
                or config["cache_identity"]["source_sha256"] != layout.get("source_sha256")
                or not config["resource_mode"] == layout.get("resource_mode") == job.get("resource_mode")
                or job.get("exit_code") != 0 or job.get("error")
                or job.get("members_after_root_exit") != [] or job.get("remaining_at_job_close") != []):
            raise ValueError("PDF optimization disagrees with the sealed task or layout supervision")
        return config["pdf_optimization"], node["seal"]["chain.json"]
    except (OSError, KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError("Invalid or missing sealed layout task configuration") from error


def validate_finishing_receipt(folder, layout):
    """Strictly verify finishing.json, finishing_sha256, and explicit wrap lists."""
    import pdf_readback
    digest = layout.get("finishing_sha256")
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise ValueError("Missing or malformed finishing_sha256 in result.json")
    finishing_path = folder / "finishing.json"
    if not finishing_path.is_file():
        raise ValueError("Finishing layout receipt (finishing.json) is missing")
    if hash_file(finishing_path) != digest:
        raise ValueError("The finishing layout receipt changed")
    finishing_data = read_json(finishing_path, LIMIT)
    if not isinstance(finishing_data, dict):
        raise ValueError("Finishing layout receipt is malformed")
    layout_schema = layout.get("layout_receipt_schema")
    current = pdf_readback.protocol(folder, layout, finishing_data)
    if layout_schema is not None and not current:
        if layout_schema != FINISHING_RECEIPT_SCHEMA:
            raise ValueError(f"Unsupported layout_receipt_schema: {layout_schema!r}")
        if finishing_data.get("schema") != FINISHING_RECEIPT_SCHEMA:
            raise ValueError("Finishing layout receipt is missing matching schema version")
    elif not current and "schema" in finishing_data and finishing_data["schema"] != FINISHING_RECEIPT_SCHEMA:
        raise ValueError(f"Unsupported finishing.json schema: {finishing_data['schema']!r}")
    if "identifier_wrap_repairs" not in finishing_data or "identifier_wrap_skipped" not in finishing_data:
        raise ValueError("Finishing receipt is missing required identifier_wrap_repairs or identifier_wrap_skipped fields")
    repairs = finishing_data["identifier_wrap_repairs"]
    skipped = finishing_data["identifier_wrap_skipped"]
    if not isinstance(repairs, list) or not isinstance(skipped, list):
        raise ValueError("Malformed identifier wrap receipt in finishing.json")
    for item in skipped:
        if (
            not isinstance(item, dict)
            or type(item.get("page")) is not int
            or item["page"] < 1
            or not isinstance(item.get("identifiers"), list)
            or not item["identifiers"]
            or any(not isinstance(tok, str) or not tok for tok in item["identifiers"])
            or not isinstance(item.get("reason"), str)
            or not item["reason"]
        ):
            raise ValueError("Malformed skipped identifier wrap entry in finishing.json")
    expected, chain_digest = sealed_optimization(folder, layout)
    validate_pdf_optimization(finishing_data, layout, expected=expected)
    return {"digest": digest, "repairs": repairs, "skipped": skipped, "optimization_chain": chain_digest,
            "mapping": finishing_data["text_mapping"] if current else None}


def validate_document_term_audit(folder, layout):
    """Unconditionally verify bound document-term-audit.json and extract non-blocking review notes."""
    digest = layout.get("document_term_audit_sha256")
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise ValueError("Missing or malformed document_term_audit_sha256 in result.json")
    audit_path = folder / "document-term-audit.json"
    if not audit_path.is_file():
        raise ValueError("Final terminology audit receipt (document-term-audit.json) is missing")
    if hash_file(audit_path) != digest:
        raise ValueError("The final terminology audit receipt changed")
    audit = read_json(audit_path, LIMIT)
    if not isinstance(audit, dict):
        raise ValueError("Final terminology audit receipt is malformed")
    for field in TERM_AUDIT_REQUIRED_FIELDS:
        if field not in audit:
            raise ValueError(f"Final terminology audit receipt is missing required field: {field}")
    status = audit["status"]
    findings = audit["findings"]
    unresolved = audit["unresolved_units"]
    cand_sha = audit["candidate_sha256"]
    if (
        status not in {"CHECKED", "CHECKED_WITH_NOTES"}
        or not isinstance(findings, list)
        or not isinstance(unresolved, list)
        or unresolved
        or not isinstance(cand_sha, str)
        or not SHA256_RE.fullmatch(cand_sha)
    ):
        raise ValueError("Final terminology audit is invalid or blocked")
    for item in findings:
        if (
            not isinstance(item, dict)
            or "blocking" not in item
            or type(item["blocking"]) is not bool
            or item["blocking"]
            or type(item.get("unit")) is not int
            or item["unit"] < 0
            or not isinstance(item.get("term"), str)
            or not item["term"]
            or not isinstance(item.get("code"), str)
            or not item["code"]
        ):
            raise ValueError("Final terminology audit contains a blocking or malformed finding")
    if (status == "CHECKED") != (len(findings) == 0):
        raise ValueError("Final terminology audit status disagrees with findings list")
    notes = list(findings)
    return {
        "path": str(audit_path),
        "sha256": digest,
        "status": status,
        "blocking_count": 0,
        "note_count": len(notes),
        "notes": notes,
    }


def validate_recorded_term_audit(checks, expected):
    """Unconditionally require review-checks.json to contain a complete document_term_audit block."""
    if "document_term_audit" not in checks:
        raise ValueError("Independent readback is missing the document_term_audit check")
    recorded = checks["document_term_audit"]
    if not isinstance(recorded, dict):
        raise ValueError("Independent readback has a malformed document_term_audit check")
    missing = TERM_AUDIT_CHECK_FIELDS - recorded.keys()
    if missing:
        raise ValueError(
            "Independent readback document_term_audit check is missing required fields: "
            + ", ".join(sorted(missing))
        )
    if (
        not isinstance(recorded["path"], str)
        or not recorded["path"]
        or Path(recorded["path"]) != Path(expected["path"])
        or recorded["sha256"] != expected["sha256"]
        or recorded["status"] != expected["status"]
        or type(recorded["blocking_count"]) is not int
        or recorded["blocking_count"] != 0
        or type(recorded["note_count"]) is not int
        or recorded["note_count"] != expected["note_count"]
        or not isinstance(recorded["notes"], list)
        or recorded["notes"] != expected["notes"]
    ):
        raise ValueError("Independent readback terminology audit record disagrees with document-term-audit.json")
    return recorded


def check_digest(folder):
    inputs = {name: hash_file(folder/name) for name in ("result.json", "endpoint.jsonl", "run-receipt.json")}
    for name in ("scope.json", "translation-plan.json", "reviewed.json"):
        if (path := folder/name).is_file():
            inputs[name] = hash_file(path)
    layout = read_json(folder/"result.json",LIMIT)
    if "api_binding" in layout or (folder/"layout-input.json").exists() or folder.name.startswith("api-layout-"):
        from api_workflow import validate_layout
        inputs.update(validate_layout(folder,layout))
    finishing = validate_finishing_receipt(folder, layout)
    inputs["finishing.json"] = finishing["digest"]
    if finishing["mapping"] is not None:
        inputs.update(layout["readback_inputs"])
    if finishing["optimization_chain"] is not None:
        inputs["chain.json"] = finishing["optimization_chain"]
    term_audit = validate_document_term_audit(folder, layout)
    inputs["document-term-audit.json"] = term_audit["sha256"]
    if "native_inline_math_sha256" in layout:
        for name, key in (("native-inline-math.json","native_inline_math_sha256"),
                          ("document-term-audit.json","document_term_audit_sha256")):
            if hash_file(folder/name) != layout[key]:
                raise ValueError("The native fraction or final quality receipt changed")
            inputs[name] = layout[key]
    if ("offline_repair_sha256" in layout
            or layout.get("transform") == "source-bound offline repair"
            or (folder / "offline-repair.json").is_file()):
        for name, key in (("offline-repair.json","offline_repair_sha256"),
                          ("document-term-audit.json","document_term_audit_sha256")):
            digest = layout.get(key)
            if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                raise ValueError(f"Missing or malformed {key} in result.json")
            path = folder / name
            if not path.is_file() or hash_file(path) != digest:
                raise ValueError("The offline repair or final quality receipt changed")
            inputs[name] = digest
    return inputs


def readback_record(folder, audit, inputs):
    import pdf_readback
    layout = read_json(folder/"result.json", LIMIT)
    record = {"schema": 2, "run_id": folder.name, "inputs": inputs,
              "checks_sha256": hash_file(audit/"review-checks.json"),
              "job_sha256": hash_file(audit/"run-receipt.json")}
    if layout.get("layout_receipt_schema") == pdf_readback.SCHEMA:
        record.update(schema=pdf_readback.SCHEMA, readback=audit.name, source=layout["source_sha256"],
                      pdfs={k: v["sha256"] for k, v in layout["files"].items()})
    return record


def bind_readback(folder, audit, inputs):
    import pdf_readback
    if inputs != check_digest(folder):
        raise ValueError("Readback inputs changed during the check")
    # Use a per-check snapshot so later checks cannot change an earlier approval.
    ordinary(audit/"review-checks.json")
    record = readback_record(folder, audit, inputs)
    if record["schema"] == pdf_readback.SCHEMA:
        if (audit/"readback-binding.json").exists() or (audit/"semantic-review.json").exists():
            raise ValueError("Use a fresh independent readback directory")
        layout = read_json(folder/"result.json", LIMIT)
        mapping = read_json(folder/"finishing.json", LIMIT)["text_mapping"]
        pdf_readback.verify_report(folder, layout, read_json(audit/"review-checks.json", LIMIT), mapping)
    atomic_json(audit/"readback-binding.json", record)


def reviewed_layout(folder, audit_id):
    import pdf_readback
    validate_run_id(folder.name)
    if not isinstance(audit_id, str) or not re.fullmatch(r"skill-readback-[a-f0-9]{10}", audit_id):
        raise ValueError("Use the reviewed check's exact Readback ID")
    audit = folder/audit_id
    ordinary(audit, directory=True)
    inputs = check_digest(folder)
    binding = read_json(audit/"readback-binding.json")
    expected = readback_record(folder, audit, inputs)
    if binding.get("schema") != expected["schema"]:
        raise ValueError("Run the local check again to bind the internal Job receipt")
    if binding != expected:
        raise ValueError("The review no longer binds to these PDFs and readback")
    jobs = [read_json(path/"run-receipt.json", LIMIT) for path in (folder, audit)]
    for name, job in zip(("internal layout", "independent readback"), jobs, strict=True):
        if (job["exit_code"] != 0 or job["error"] or job["members_after_root_exit"]
                or job["remaining_at_job_close"]):
            raise ValueError(f"The {name} Job failed")
    checks = read_json(audit/"review-checks.json", LIMIT)
    layout = read_json(folder/"result.json", LIMIT)
    finishing = validate_finishing_receipt(folder, layout)
    term_audit = validate_document_term_audit(folder, layout)
    if "native_inline_math_sha256" in layout and not checks.get("native_inline_math"):
        raise ValueError("Independent readback is missing the native fraction geometry check")
    if "offline_repair_sha256" in layout and not checks.get("offline_repair"):
        raise ValueError("Independent readback is missing the offline repair audit check")
    wrap = checks.get("identifier_wrap")
    if not isinstance(wrap, dict):
        raise ValueError("Independent readback is missing the identifier wrap check")
    if "repairs" not in wrap or "skipped" not in wrap or not isinstance(wrap["repairs"], list) or not isinstance(wrap["skipped"], list):
        raise ValueError("Independent readback has a malformed identifier wrap check")
    if wrap["skipped"] != finishing["skipped"] or wrap["repairs"] != finishing["repairs"]:
        raise ValueError("Independent readback identifier wrap record disagrees with finishing.json")
    if wrap["skipped"]:
        details = "; ".join(
            f"page {item.get('page')} {item.get('identifiers')} ({item.get('reason')})"
            if isinstance(item, dict) else str(item)
            for item in wrap["skipped"]
        )
        raise ValueError(f"Readback recorded unrepairable split technical identifiers requiring review: {details}")
    if wrap.get("status") != "CLEAN":
        raise ValueError("Independent readback identifier wrap status is not CLEAN")
    validate_recorded_term_audit(checks, term_audit)
    if finishing["mapping"] is not None:
        pdf_readback.verify_report(folder, layout, checks, finishing["mapping"])
    if (any(job["resource_mode"] != layout["resource_mode"] for job in jobs)
            or checks["resource_mode"] != layout["resource_mode"]):
        raise ValueError("The layout and Job receipts use different resource modes")
    pages = checks["pages"]
    if (not pages or not all(page["sheet_geometry"] and page["dual_left_text_match"]
                             and page["dual_right_text_match"] for page in pages)
            or not all(line["matches"] for line in checks.get("local_lines", ()))
            or not all(zone["mono_text_matches"] and zone["dual_text_matches"]
                       and zone["mono_pixels"].get("shape_equal") and zone["dual_pixels"].get("shape_equal")
                       and zone["mono_pixels"]["delta_gt_16"] == zone["dual_pixels"]["delta_gt_16"] == 0
                       for zone in checks["actual_protected_regions"])):
        raise ValueError("Readback has a failed delivery check")
    return layout, len(pages), binding


def verify_pdf(path, item, pages):
    import pymupdf
    info = ordinary(path)
    if (info.st_size != item["bytes"] or hash_file(path) != item["sha256"]):
        raise ValueError(f"PDF bytes differ from the approved result: {path}")
    with pymupdf.open(path) as doc:
        if not doc.is_pdf or doc.is_encrypted or doc.page_count != pages:
            raise ValueError(f"Invalid or incomplete PDF: {path}")


def copy_pdf(source, target):
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


def directory_identity(path):
    info = ordinary(path, directory=True)
    if not info.st_ino:
        raise ValueError("The output volume does not provide a stable directory identity")
    return [info.st_dev, info.st_ino]


def matches_export(prior, identity):
    if (prior.get("status") not in ("prepared", "complete")
            or prior.get("semantic_sha256")!=identity.get("semantic_sha256")
            or prior.get("readback_sha256")!=identity.get("readback_sha256")
            or (identity.get("schema") == 3 and prior.get("readback") != identity["readback"])
            or any(prior.get(key) != identity[key] for key in ("schema", "run_id", "result_sha256"))
            or Path(prior.get("directory", "")) != Path(identity["directory"])):
        return False
    files = prior.get("files", {})
    return files.keys() == identity["files"].keys() and all(
        Path(files[kind].get("path", "")) == Path(item["path"])
        and files[kind].get("sha256") == item["sha256"] and files[kind].get("bytes") == item["bytes"]
        for kind, item in identity["files"].items())


@contextmanager
def verified_bundle(final, output, task, roots, expected_id, evidence, pages):
    """Caller holds final through verification and the complete receipt write."""
    if final.parent != output or final.name.casefold() != task.casefold():
        raise ValueError("The submitted output has a different canonical path")
    check_destination(output, final, roots)
    if directory_identity(final) != expected_id:
        raise FileExistsError(f"The output bundle has a different directory identity: {final}")
    if set(final.iterdir()) != {Path(item["path"]) for item in evidence.values()}:
        raise ValueError("An output bundle has unexpected files")
    with ExitStack() as held:
        for item in evidence.values():
            held.enter_context(hold_path(Path(item["path"])))
        for item in evidence.values():
            verify_pdf(Path(item["path"]), item, pages)
        yield


def clean_stage(stage, expected_id, names):
    if expected_id is None or not os.path.lexists(stage):
        return
    try:
        with hold_directory(stage):
            if directory_identity(stage) != expected_id:
                return
            for name in names:
                (stage/name).unlink(missing_ok=True)
            empty = not any(stage.iterdir())
        if empty and directory_identity(stage) == expected_id:
            stage.rmdir()
    except (OSError, ValueError):
        # A foreign, occupied or replaced temporary name is left for inspection.
        pass


def export_reviewed(folder, audit_id, value, reserved):
    import pdf_readback
    layout, pages, binding = reviewed_layout(folder, audit_id)
    semantic = {}
    if layout.get("api_binding",{}).get("segment_review"):
        from api_semantic import approved
        semantic["semantic_sha256"] = approved(folder,folder/audit_id,layout,binding)
    files = {kind: {**item, "filename": Path(item["path"]).name} for kind, item in layout["files"].items()}
    if set(files) != {"zh", "en-zh"}:
        raise ValueError("Both reviewed PDF formats are required")
    if len({item["filename"].casefold() for item in files.values()}) != 2:
        raise ValueError("Both reviewed PDFs require different names")
    for item in files.values():
        verify_pdf(Path(item["path"]), item, pages)
    pdf_readback.require_fraction_geometry(layout)
    path = output_path(value)
    current = binding["schema"] == pdf_readback.SCHEMA
    if current and layout["status"] == "TEST_ONLY_LAYOUT_PRODUCED" and "api_binding" not in layout:
        if folder.parent.name != "TEST_ONLY-work" or path != folder.parent.parent/"TEST_ONLY-exports":
            raise ValueError("TEST_ONLY layouts require the isolated rehearsal directory")
        reserved = [*reserved, folder.parent]
    if "api_binding" in layout:
        reserved = [*reserved,folder.parent]
        if layout["api_binding"]["test_only"] and (
                folder.parent.name!="TEST_ONLY-work" or path!=folder.parent.parent/"TEST_ONLY-exports"):
            raise ValueError("TEST_ONLY API exports require the isolated rehearsal directory")
    receipts = folder/"exports"
    receipts.mkdir(exist_ok=True)
    ordinary(receipts, directory=True)
    with exclusive(receipts/".export.lock"), output_directory(path, reserved, folder.name, create=True) as (output, _, roots):
        final = output/folder.name
        key = sha256(os.path.normcase(str(final)).encode("utf-8")).hexdigest()
        receipt = receipts/(key+".json")
        evidence = {kind: {"path": str(final/item["filename"]), "sha256": item["sha256"], "bytes": item["bytes"]}
                    for kind, item in files.items()}
        identity = {**semantic, "schema": 1, "run_id": folder.name, "directory": str(final), "files": evidence,
                    "result_sha256": binding["inputs"]["result.json"]}
        if current:
            identity.update(schema=pdf_readback.SCHEMA, readback=audit_id,
                            readback_sha256=hash_file(folder/audit_id/"readback-binding.json"))
        prior = read_json(receipt) if receipt.is_file() else None
        if os.path.lexists(final):
            if prior is None or not matches_export(prior, identity):
                raise FileExistsError(f"An output bundle already exists: {final}")
            directory_id = prior["directory_identity"]
        else:
            if prior is not None and (prior.get("status") == "complete" or not matches_export(prior, identity)):
                raise FileExistsError("An existing export receipt cannot be replaced; choose a different output directory")
            reserve(output, sum(item["bytes"] for item in files.values()))
            stage = output/(".paperbridge-incomplete-"+uuid4().hex)
            check_destination(output, stage, roots)
            stage.mkdir()
            directory_id = None
            names = []
            try:
                with hold_directory(stage):
                    directory_id = directory_identity(stage)
                    for item in files.values():
                        target = stage/item["filename"]
                        names.append(target.name)
                        try:
                            copy_pdf(Path(item["path"]), target)
                        except FileExistsError:
                            names.pop()
                            raise
                        verify_pdf(target, item, pages)
                    if set(stage.iterdir()) != {stage/name for name in names}:
                        raise ValueError("The staged bundle has unexpected files")
                    if current:
                        if reviewed_layout(folder, audit_id)[2] != binding:
                            raise ValueError("Readback changed during delivery")
                        if semantic and approved(folder, folder/audit_id, layout, binding) != semantic["semantic_sha256"]:
                            raise ValueError("Semantic approval changed during delivery")
                    atomic_json(receipt, {**identity, "readback": audit_id, "status": "prepared",
                                          "directory_identity": directory_id, "staging": str(stage)})
                # The ordinary path rename needs the stage pin released. Keep
                # the parent pinned and prove the identity again after rename.
                if directory_identity(stage) != directory_id:
                    raise ValueError("The staged directory changed before submission")
                stage.rename(final)
            finally:
                clean_stage(stage, directory_id, names)
        with hold_directory(final) as handle:
            with verified_bundle(canonical_directory(handle), output, folder.name, roots, directory_id, evidence, pages):
                if prior is not None and prior.get("status") == "complete":
                    return {**prior, "receipt": str(receipt)}
                completed = {**identity, "readback": audit_id, "status": "complete", "directory_identity": directory_id}
                atomic_json(receipt, completed)
                return {**completed, "receipt": str(receipt)}
