"""Relay envelope parsing and receipt-chain validation, independent of CLI routing."""
import hashlib
import json
import re

import progress as p
import storage as fs

SECRET = re.compile(
    r"(?i)(?:api[ _-]?key|password|passwd|secret|token|cookie|authorization|bearer)[\"']?\s*[:=]\s*[\"']?\S+"
    r"|(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
    r"|(?<![A-Za-z0-9_-])(?:AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})|-----BEGIN [^-]*PRIVATE KEY-----"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)

ARCHIVE_DIR = "receipts"
ARCHIVE_SUFFIX = ".jsonl"
def scan(document, enforce_limit=True):
    p.require(not SECRET.search(document), "refusing possible sensitive content")
    if enforce_limit:
        p.require(len(document.encode("utf-8")) <= p.MAX_BYTES,
                  "document exceeds 64 KiB; no content was truncated")


def split(document, enforce_limit=True):
    scan(document, enforce_limit=enforce_limit)
    lines = document.splitlines(keepends=True)
    p.require(lines and lines[0].strip() == "---", "missing front matter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    p.require(end is not None, "unterminated front matter")
    meta = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        p.require(not line[0].isspace() and ":" in line, "only flat front matter supported")
        key, value = line.rstrip("\r\n").split(":", 1)
        p.require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key) and key not in meta, "invalid or duplicate metadata")
        meta[key] = value.strip()
    p.require(meta.get("schema") in ("project-continuity/v1", *p.SUPPORTED_SCHEMAS), "unsupported schema")
    p.require(re.fullmatch(r"[0-9]+", meta.get("revision", "")), "invalid revision")
    p.identifier(meta.get("project_id"), "project_id")
    p.require(meta.get("status") in ("active", "paused", "blocked", "complete"), "invalid metadata status")
    p.timestamp(meta.get("updated_at"))
    if meta["schema"] == "project-continuity/v1":
        # Hand-written v1 documents sometimes leave an absent lease empty.
        for key in ("writer", "lease_until"):
            if meta.get(key) == "":
                meta[key] = "null"
    writer, until = meta.get("writer"), meta.get("lease_until")
    p.require(writer is not None and until is not None, "missing lease fields")
    if writer != "null":
        p.identifier(writer, "writer")
        p.timestamp(until)
    else:
        p.require(until == "null", "lease without writer")
    baseline(meta)
    return lines[1:end], "".join(lines[end + 1:]), meta


def baseline(meta):
    """The recorded Git baseline as written in the document front matter.

    Kept for compatibility: it never claims to be a current-environment check.
    """
    if "git_baseline" in meta:
        value = p.loads(meta["git_baseline"])
        p.require(isinstance(value, dict), "invalid Git baseline")
        scan(json.dumps(value, ensure_ascii=False))
        return value
    return {"kind": "legacy", "branch": meta.get("branch"), "head": meta.get("base_commit")}


def _archive_name(value):
    p.require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}\.jsonl", value),
              "invalid receipt archive name")
    return value


def _receipt(value):
    p.require(isinstance(value, dict), "invalid operation receipt")
    p.require(set(value) == {"id", "hash", "revision"}, "invalid operation receipt")
    p.identifier(value["id"])
    p.require(isinstance(value["hash"], str) and re.fullmatch(r"[0-9a-f]{64}", value["hash"]),
              "invalid operation receipt")
    p.require(type(value["revision"]) is int and value["revision"] >= 0, "invalid operation receipt")
    return value


def _archive_payload(project_id, previous, records):
    header = {"schema": p.RECEIPT_SCHEMA, "project_id": project_id,
              "previous": previous, "count": len(records)}
    lines = [json.dumps(header, ensure_ascii=False, sort_keys=True, separators=(",", ":"))]
    lines.extend(json.dumps(_receipt(record), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                 for record in records)
    return "\n".join(lines) + "\n"


def _archive_chain(root, state, meta):
    """Return all committed archived receipts, or fail closed on corruption."""
    compaction = state["extensions"].get("compaction")
    if compaction is None:
        return []
    p.require(meta["schema"] in p.RECEIPT_SCHEMAS,
              "receipt archive requires project-continuity/v3 or later")
    p.validate(state)
    head = compaction["head"]
    if head is None:
        p.require(compaction["count"] == 0, "receipt archive count mismatch")
        return []
    directory = fs.child(root, ".relay", ARCHIVE_DIR, exists=True)
    seen_files, seen_ids, records = set(), set(), []
    while head is not None:
        _archive_name(head)
        p.require(head not in seen_files, "receipt archive cycle")
        seen_files.add(head)
        path = fs.child(directory, head, exists=True)
        raw = fs.read(path)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest() + ARCHIVE_SUFFIX
        p.require(digest == head, "receipt archive hash mismatch")
        lines = raw.splitlines()
        p.require(lines, "empty receipt archive")
        header = p.loads(lines[0])
        p.require(isinstance(header, dict) and set(header) == {"schema", "project_id", "previous", "count"},
                  "invalid receipt archive header")
        p.require(header["schema"] == p.RECEIPT_SCHEMA and header["project_id"] == meta["project_id"],
                  "receipt archive identity mismatch")
        previous = header["previous"]
        p.require(previous is None or isinstance(previous, str), "invalid receipt archive link")
        if previous is not None:
            _archive_name(previous)
        p.require(type(header["count"]) is int and 0 < header["count"] <= p.RECEIPT_SEGMENT_MAX and
                  header["count"] == len(lines) - 1,
                  "receipt archive count mismatch")
        for line in lines[1:]:
            record = _receipt(p.loads(line))
            p.require(record["id"] not in seen_ids, "duplicate archived operation")
            seen_ids.add(record["id"])
            records.append(record)
        head = previous
    p.require(compaction["count"] == len(records), "receipt archive total mismatch")
    current_ids = {record["id"] for record in state["operations"]}
    p.require(not current_ids.intersection(seen_ids), "operation receipt appears in current and archive")
    return records
