"""Lossless logical equivalence comparison for relay migrations.

This is an independent checker: it does not ask the writer whether a write was
correct.  It reads two authoritative documents (before/after), reconstructs the
COMPLETE logical state of each from the official protocol modules, locates
every record by record_type + record_id, and compares canonical per-record
digests, array order, field types and relations.

Only these may differ between a pre-migration and a post-migration document:

  * the protocol schema name;
  * storage references (an inline evidence list becomes an index reference);
  * compaction, migration and acceptance-map metadata;
  * revision, timestamps, writer lease and this migration's operation receipt.

Business fields are never on an ignore list.  A record that is missing, extra,
duplicated or changed is reported by name.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from relay_errors import RelayError
import progress as p
import storage as fs
import v4 as relay_v4

COLLECTIONS = ("tasks", "blockers", "evidence", "decisions", "corrections")
MANAGED_EXTENSIONS = ("compaction", "migration", "migration_v5", "migration_v6", "ac_map",
                      "external_markdown")


def _document_parts(text):
    import document
    lines, body, meta = document.split(text)
    return body, meta


def logical_state(text, root=None):
    """Complete logical state: v2/v3 inline, v4/v5 resolved, v6 resolved plus archive.

    A v6 archive is cold history of the same logical state, so archived records
    are folded back into their collections (and archived extension namespaces
    into extensions) before anything is compared.
    """
    body, meta = _document_parts(text)
    schema = meta["schema"]
    if schema == "project-continuity/v1":
        raise ValueError("v1 has no structured state")
    if schema in relay_v4.EXTERNAL_SCHEMAS:
        if root is None:
            raise ValueError("an external document needs an explicit project root")
        state = relay_v4.resolve(text, root)
        import document
        _, stub, matches = relay_v4.envelope_state(text)
        p.require(matches, "derived view conflict")
        meta["receipt_records"] = document._archive_chain(root, stub, meta)
        meta["cold_ids"] = {}
        meta["extension_history"] = []
        if schema in p.ARCHIVE_SCHEMAS:
            _meta, stub, _matches = relay_v4.envelope_state(text)
            for record in relay_v4.collect_archive(stub, root, meta["project_id"]):
                if record["collection"] == "extensions":
                    meta["extension_history"].append(record)
                else:
                    meta["cold_ids"].setdefault(record["collection"], []).append(record["record_id"])
                    state.setdefault(record["collection"], []).append(record["record"])
            state.pop("archive", None)
        return state, meta
    state, _matches = p.parse_body(body)
    return state, meta


def _records(state):
    out = {}
    for name in COLLECTIONS:
        rows = state.get(name)
        if isinstance(rows, dict):
            rows = []
        table = {}
        for row in rows or []:
            record_id = row.get("id")
            if not isinstance(record_id, str):
                raise ValueError("a " + name + " record has no id")
            if record_id in table:
                raise ValueError("duplicate " + name + " id " + record_id)
            table[record_id] = row
        out[name] = table
    return out


def _extension_view(extensions):
    return {key: value for key, value in (extensions or {}).items()
            if key not in MANAGED_EXTENSIONS}


def compare(before_text, after_text, root=None):
    """Return (equal, report) for two relay documents."""
    before_state, before_meta = logical_state(before_text, root)
    after_state, after_meta = logical_state(after_text, root)
    before_records = _records(before_state)
    after_records = _records(after_state)
    report = {"equal": True, "before_sha256": hashlib.sha256(before_text.encode("utf-8")).hexdigest(),
              "after_sha256": hashlib.sha256(after_text.encode("utf-8")).hexdigest(),
              "before_schema": before_meta["schema"], "after_schema": after_meta["schema"],
              "before_revision": int(before_meta["revision"]),
              "after_revision": int(after_meta["revision"]),
              "collections": {}, "project": "identical", "extensions": "identical",
              "operations": {}, "roundtrip": None}
    report["same_project"] = before_meta["project_id"] == after_meta["project_id"]
    report["markdown_equal"] = (relay_v4.resolve_markdown(before_text, root)
                                == relay_v4.resolve_markdown(after_text, root))
    report["extension_history_equal"] = (p.digest(before_meta.get("extension_history", []))
                                         == p.digest(after_meta.get("extension_history", [])))
    report["equal"] = all(report[key] for key in ("same_project", "markdown_equal", "extension_history_equal"))
    for name in COLLECTIONS:
        left, right = before_records[name], after_records[name]
        missing = sorted(set(left) - set(right))
        extra = sorted(set(right) - set(left))
        changed = sorted(key for key in set(left) & set(right)
                         if p.digest(left[key]) != p.digest(right[key]))
        cold_left = before_meta.get("cold_ids", {}).get(name, [])
        cold_right = after_meta.get("cold_ids", {}).get(name, [])
        moved = set(cold_right) - set(cold_left)
        order = ([key for key in left if key not in moved] == [key for key in right if key not in moved]
                 and [key for key in left if key in moved] == [key for key in right if key in moved])
        report["collections"][name] = {"before": len(left), "after": len(right),
                                       "missing": missing, "extra": extra,
                                       "changed": changed,
                                       "order_preserved": None if moved and order else order,
                                       "order_reconstructible": not moved}
        if missing or extra or changed or not order:
            report["equal"] = False
    if p.digest(before_state["project"]) != p.digest(after_state["project"]):
        report["equal"] = False
        report["project"] = "changed"
    left_ext = _extension_view(before_state.get("extensions"))
    right_ext = _extension_view(after_state.get("extensions"))
    if p.digest(left_ext) != p.digest(right_ext):
        report["equal"] = False
        report["extensions"] = {"changed_keys": sorted(
            key for key in set(left_ext) | set(right_ext)
            if key not in left_ext or key not in right_ext or p.digest(left_ext[key]) != p.digest(right_ext[key]))}
    operations = _operation_report(before_state, after_state, before_meta, after_meta, root)
    report["operations"] = operations
    if operations["missing"] or operations["unexpected"]:
        report["equal"] = False
    report["roundtrip"] = _roundtrip(after_state, after_meta, root, after_text)
    if not report["roundtrip"]["matches"]:
        report["equal"] = False
    return report["equal"], report


def _operation_report(before_state, after_state, before_meta, after_meta, root):
    import document

    def records(state, meta):
        # Validate the original stub, not a hot/cold union with a hot-only AC map.
        archived = meta.get("receipt_records", [])
        if state["extensions"].get("compaction", {}).get("head") and root is None:
            raise ValueError("archived receipts require an explicit project root")
        if meta["schema"] not in p.EXTERNAL_SCHEMAS and root is not None:
            archived = document._archive_chain(root, state, meta)
        return {row["id"]: row for row in state["operations"] + archived}, len(archived)

    left, _ = records(before_state, before_meta)
    right, archived = records(after_state, after_meta)
    missing = sorted(k for k in left if right.get(k) != left[k])
    extra = sorted(set(right) - set(left))
    start, end = int(before_meta["revision"]), int(after_meta["revision"])
    revisions = sorted(right[k]["revision"] for k in extra)
    valid = end - start == len(extra) and all(r == start + i for i, r in enumerate(revisions, 1))
    return {"before_inline": len(before_state["operations"]),
            "after_inline": len(after_state["operations"]), "after_archived": archived,
            "missing": missing, "extra": extra, "unexpected": not valid}


def _roundtrip(after_state, after_meta, root, after_text):
    if after_meta["schema"] != p.SCHEMA_V4 or root is None:
        return {"matches": True, "applicable": False}
    stub, plans, _texts = relay_v4.plan_full(after_state, fs.root_path(root),
                                             after_meta["project_id"])
    body, meta = _document_parts(after_text)
    document_stub, _matches = p.parse_body(body)
    keys = ("evidence", "corrections")
    matches = all(document_stub.get(key) == stub.get(key) for key in keys)
    matches = matches and document_stub["extensions"].get("ac_map") == \
        stub["extensions"].get("ac_map")
    return {"matches": matches, "applicable": True,
            "evidence_ref": stub.get("evidence"), "planned_objects": len(plans)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, help="pre-migration CURRENT.md path")
    parser.add_argument("--after", required=True, help="post-migration CURRENT.md path")
    parser.add_argument("--root", help="project root that owns the post-migration objects")
    args = parser.parse_args(argv)
    try:
        before = fs.read(Path(args.before).expanduser().absolute())
        after = fs.read(Path(args.after).expanduser().absolute())
        equal, report = compare(before, after, args.root)
    except (p.Invalid, fs.Error, ValueError, RelayError, OSError, KeyError, TypeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    report["equal"] = bool(equal)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if equal else 1


if __name__ == "__main__":
    raise SystemExit(main())
