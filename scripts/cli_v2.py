"""Explicit local progress CLI. No network, model calls, Git writes or background work."""
from __future__ import annotations

import argparse
import copy
from collections import Counter
from contextlib import nullcontext
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from document import (ARCHIVE_DIR, ARCHIVE_SUFFIX, SECRET, _archive_chain,
                      _archive_name, _archive_payload, _receipt, baseline, scan, split)
import git_state
import objectstore as obs
import progress as p
import storage as fs
import v4 as relay_v4
from relay_errors import (
    CORRUPTION_CODES,
    RelayError,
    RELAY_PAGE_CURSOR_STALE,
    RELAY_CORRECTION_TARGET_UNREACHABLE,
    RELAY_CURRENT_CAPACITY_EXCEEDED,
    RELAY_OBJECT_SCHEMA_INVALID,
    RELAY_PREVIEW_LEASE_CONFLICT,
    RELAY_SCHEMA_V4_REQUIRES_RESOLVER,
    RELAY_VALIDATION_BUDGET_EXCEEDED,
)

BUNDLE_MAX_BYTES = 64 * 1024 * 1024
BUNDLE_MAX_ENTRIES = 16_384


def now():
    return datetime.now(timezone.utc)


def iso(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def metadata(lines, changes):
    out, seen = [], set()
    for line in lines:
        key = line.split(":", 1)[0]
        if key in changes:
            out.append(f"{key}: {changes[key]}\n")
            seen.add(key)
        else:
            out.append(line)
    out.extend(f"{key}: {value}\n" for key, value in changes.items() if key not in seen)
    return "---\n" + "".join(out) + "---\n"


def parsed_body(body):
    state, matches = p.parse_body(body)
    # Raw JSON may encode ASCII secrets as Unicode escapes; inspect decoded
    # values (including arbitrary extensions) before returning or rendering them.
    scan(json.dumps(state, ensure_ascii=False), enforce_limit=False)
    if "recovery_log" in state["extensions"]:
        p.require(isinstance(state["extensions"]["recovery_log"], list),
                  "reserved recovery_log must be a list")
    return state, matches


def read_envelope(root):
    """Read CURRENT.md and its managed JSON without loading external objects."""
    current = fs.child(root, ".relay", "CURRENT.md", exists=True)
    document = fs.read(current)
    lines, body, meta = split(document)
    if meta["schema"] in p.SUPPORTED_SCHEMAS:
        state, matches = parsed_body(body)
        compaction = state["extensions"].get("compaction")
        p.require((meta["schema"] in p.RECEIPT_SCHEMAS) == (compaction is not None),
                  "receipt archive metadata/schema mismatch")
        p.require(state["project"]["status"] == meta["status"], "metadata/project status conflict")
        if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS:
            p.require(p.is_external(state),
                      "an external document requires an external evidence index")
            p.require("corrections" not in state or isinstance(state["corrections"], dict),
                      "an external document requires an external corrections index")
        if meta["schema"] in p.MARKDOWN_SCHEMAS:
            p.require(isinstance(state.get("markdown"), dict)
                      and isinstance(state.get("ac_map"), dict),
                      "v5 requires external markdown and acceptance map indexes (v6 too)")
        else:
            p.require("markdown" not in state and "ac_map" not in state,
                      "only a v5 or v6 document externalises markdown and the acceptance map")
        p.require((meta["schema"] in p.ARCHIVE_SCHEMAS) == isinstance(state.get("archive"), dict),
                  "only a v6 document carries an archive, and it always does")
    else:
        state, matches = None, True
    return document, lines, body, meta, state, matches


def resolve(document_text, project_root=None):
    """Public resolver contract: the complete logical state of a document.

    project_root is mandatory for a v4 document.  An envelope parse never
    substitutes for this call.
    """
    return relay_v4.resolve(document_text, project_root)


def resolve_markdown(document_text, project_root=None):
    """Public resolver contract: the exact custom Markdown of a document.

    For a v5 document the text is reconstructed byte for byte from the bound
    objects, so a reader that looks for a marker keeps seeing the real content
    instead of the generated stub.
    """
    return relay_v4.resolve_markdown(document_text, project_root)


def envelope_state(document_text):
    """Read-only front matter plus managed JSON (never a completed state)."""
    return relay_v4.envelope_state(document_text)


def read(root):
    """Full documented read: v4 evidence is reconstructed from its objects."""
    document, lines, body, meta, state, matches = read_envelope(root)
    if state is not None and meta["schema"] in relay_v4.EXTERNAL_SCHEMAS:
        state = relay_v4.expand(state, root, meta["project_id"])
    return document, lines, body, meta, state, matches


def lease_active(meta):
    return meta["writer"] != "null" and datetime.fromisoformat(meta["lease_until"].replace("Z", "+00:00")) > now()


# ---------------------------------------------------------------------------
# One read-only baseline collection per command.
#
# The recorded baseline, the observed environment and the comparison outcome are
# three different things and are reported separately.  A command never falls
# back to the historical baseline and then claims current verification: when the
# capture is unavailable, the reason is named and nothing is marked verified.
# ---------------------------------------------------------------------------

BASELINE_OK = "ok"
BASELINE_NOT_A_REPOSITORY = "not_a_repository"
BASELINE_TIMEOUT = "timeout"
BASELINE_CAPTURE_FAILED = "capture_failed"

# Comparison outcomes.  They are intentionally distinct from p.BASELINE_*, which
# describes one evidence record's own baseline rather than the environment check.
CHECK_PASS = "pass"
CHECK_STALE = "stale"
CHECK_UNAVAILABLE = "unavailable"
CHECK_UNCHECKED = "unchecked"
CHECK_NOT_A_REPOSITORY = "not_a_repository"
CHECK_TIMEOUT = "timeout"
CHECK_CAPTURE_FAILED = "capture_failed"

CHECK_REASONS = {
    CHECK_STALE: "baseline_mismatch",
    CHECK_UNAVAILABLE: "current_baseline_unavailable",
    CHECK_UNCHECKED: "baseline_not_checked",
    CHECK_NOT_A_REPOSITORY: "current_baseline_not_a_repository",
    CHECK_TIMEOUT: "current_baseline_timeout",
    CHECK_CAPTURE_FAILED: "current_baseline_capture_failed",
}


def capture_baseline(root):
    """Collect the current environment exactly once, with a named outcome."""
    try:
        value = git_state.capture(root)
    except Exception:  # noqa: BLE001 - a capture failure must not abort a read-only report
        value = {"kind": "error", "reason": "Git inspection unavailable"}
    if not isinstance(value, dict):
        value = {"kind": "error", "reason": "Git inspection returned no record"}
    kind = value.get("kind")
    if kind == "git":
        return {"state": BASELINE_OK, "reason": None, "kind": "git", "baseline": value,
                "fingerprint": value.get("fingerprint"), "head": value.get("head"),
                "branch": value.get("branch")}
    if kind == "none":
        return {"state": BASELINE_NOT_A_REPOSITORY, "reason": "current_baseline_not_a_repository",
                "kind": "none", "baseline": None, "fingerprint": None, "head": None,
                "branch": None}
    detail = value.get("reason")
    state, reason = BASELINE_CAPTURE_FAILED, "current_baseline_capture_failed"
    if isinstance(detail, str) and "timed out" in detail.lower():
        state, reason = BASELINE_TIMEOUT, "current_baseline_timeout"
    return {"state": state, "reason": reason, "kind": "error", "baseline": None,
            "fingerprint": None, "head": None, "branch": None}


def recorded_baseline(meta):
    """The recorded baseline plus its named state; never rewritten here."""
    if "git_baseline" not in meta:
        return {"state": "unchecked", "source": "absent", "kind": "legacy",
                "branch": meta.get("branch"), "head": meta.get("base_commit"),
                "fingerprint": None, "baseline": None}
    try:
        value = baseline(meta)
    except (p.Invalid, RelayError, ValueError, TypeError, KeyError):
        return {"state": "invalid", "source": "git_baseline", "kind": None, "branch": None,
                "head": None, "fingerprint": None, "baseline": None}
    if not isinstance(value, dict) or not value or value.get("kind") != "git":
        return {"state": "unavailable", "source": "git_baseline", "kind": value.get("kind"),
                "branch": value.get("branch"), "head": value.get("head"),
                "fingerprint": None, "baseline": None}
    return {"state": "recorded", "source": "git_baseline", "kind": "git",
            "branch": value.get("branch"), "head": value.get("head"),
            "fingerprint": value.get("fingerprint"), "baseline": value}


def compare_baseline(recorded, observed):
    """Compare one recorded baseline with one captured environment."""
    if observed is None:
        return CHECK_UNCHECKED, CHECK_REASONS[CHECK_UNCHECKED], False
    if observed["state"] != BASELINE_OK:
        return observed["state"], observed["reason"], False
    if recorded is None or recorded.get("state") == "unchecked" or recorded.get("baseline") is None:
        return CHECK_UNCHECKED, CHECK_REASONS[CHECK_UNCHECKED], False
    if recorded.get("state") != "recorded":
        return CHECK_UNAVAILABLE, "recorded_baseline_invalid", False
    if recorded["baseline"] != observed["baseline"]:
        return CHECK_STALE, CHECK_REASONS[CHECK_STALE], False
    return CHECK_PASS, None, True


def baseline_block(meta, observed):
    """The shared three-part baseline block: recorded, observed, comparison.

    ``observed=None`` means the caller never captured the environment: the block
    then names that as a state instead of pretending the recorded baseline is a
    current check.
    """
    if observed is None:
        observed = {"state": CHECK_UNCHECKED, "reason": CHECK_REASONS[CHECK_UNCHECKED],
                    "kind": "none", "baseline": None, "fingerprint": None, "head": None,
                    "branch": None}
    recorded = recorded_baseline(meta)
    state, reason, verified = compare_baseline(recorded, observed)
    return {"recorded": {"state": recorded["state"], "source": recorded["source"],
                         "kind": recorded["kind"], "branch": recorded["branch"],
                         "head": recorded["head"], "fingerprint": recorded["fingerprint"]},
            "observed": {"state": observed["state"], "kind": observed["kind"],
                         "branch": observed["branch"], "head": observed["head"],
                         "fingerprint": observed["fingerprint"]},
            "check": {"checked": state != CHECK_UNCHECKED, "state": state,
                      "verified": verified, "reason": reason,
                      "scope": "git_identity_and_working_tree_fingerprint",
                      "covers": ["branch", "head", "dirty", "untracked", "fingerprint"],
                      "does_not_cover": ["external_references", "seals", "test_suites",
                                         "provider_calls", "network"]}}


def baseline_verified(meta, observed):
    return compare_baseline(recorded_baseline(meta), observed)[2]


def external_check(args):
    """External references are only ever named, never inferred from Git."""
    acknowledged = bool(getattr(args, "acknowledge_external", False))
    return {"checked": acknowledged,
            "state": "acknowledged" if acknowledged else "not_checked",
            "reason": None if acknowledged else "external_checks_not_executed",
            "scope": "caller_declared",
            "not_run": ["external_references", "seal_bytes", "test_suites",
                        "provider_calls", "network_fetches"]}


def git_fields(value):
    return {"branch": value.get("branch") or "null", "base_commit": value.get("head") or "null",
            "git_baseline": json.dumps(value, ensure_ascii=True, separators=(",", ":"))}


def _archive_info(root, state, meta):
    compaction = state["extensions"].get("compaction") if state else None
    if compaction is None:
        current = len(state["operations"]) if state else 0
        return {"integrity": "not_configured", "head": None, "archived": 0,
                "current": current, "retained": current, "reclaimable_bytes": 0}
    try:
        records = _archive_chain(root, state, meta)
    except (fs.Error, p.Invalid, OSError, UnicodeError, ValueError, TypeError, KeyError):
        current = len(state["operations"])
        return {"integrity": "invalid", "head": compaction.get("head"),
                "archived": compaction.get("count", 0), "current": current, "retained": current,
                "reclaimable_bytes": 0}
    current = len(state["operations"])
    return {"integrity": "ok", "head": compaction["head"], "archived": len(records),
            "current": current, "retained": current, "reclaimable_bytes": 0}


def _plan_compaction(state, project_id, force=False, schema=None):
    """Build a deterministic archive plan without touching the filesystem."""
    operations = list(state["operations"])
    keep = p.receipt_keep(schema)
    move_count = max(0, len(operations) - keep)
    records = operations[:move_count]
    compaction = state["extensions"].get("compaction")
    previous = compaction["head"] if compaction else None
    archived_count = compaction["count"] if compaction else 0
    segments, head = [], previous
    for index in range(0, len(records), p.RECEIPT_SEGMENT_MAX):
        chunk = records[index:index + p.RECEIPT_SEGMENT_MAX]
        payload = _archive_payload(project_id, head, chunk)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest() + ARCHIVE_SUFFIX
        segments.append((digest, payload))
        head = digest
        archived_count += len(chunk)
    if not records and not force and compaction is None:
        return copy.deepcopy(state), segments, False
    out = copy.deepcopy(state)
    out["operations"] = operations[move_count:]
    out["extensions"]["compaction"] = {"schema": p.RECEIPT_SCHEMA, "head": head,
                                          "count": archived_count, "retained": keep}
    p.validate(out)
    return out, segments, bool(records or force or compaction is not None)


def _store_archive_segments(root, segments):
    if not segments:
        return []
    directory = fs.child(root, ".relay", ARCHIVE_DIR)
    if not directory.exists():
        directory.mkdir(mode=0o700)
    warnings = []
    for name, payload in segments:
        path = fs.child(directory, name)
        warnings.extend(fs.immutable(path, payload))
        p.require(fs.read(path) == payload, "receipt archive readback mismatch")
    return warnings


def _candidate_bytes(document):
    # Parse all managed content and scan secrets, but defer the hard size check
    # until automatic compaction has had one deterministic chance to run.
    lines, body, meta = split(document, enforce_limit=False)
    if meta["schema"] in p.SUPPORTED_SCHEMAS:
        parsed_body(body)
    return len(document.encode("utf-8"))


def _plan_candidate(lines, body, state, updates, project_id, *, force=False, automatic=True,
                    markdown=None):
    """Pure budget/render plan; caller supplies complete transaction metadata.

    When the external Markdown records are supplied the candidate's unmanaged
    region is regenerated from them, so a v5 document can never drift from the
    objects its index reference names.
    """
    def render(value, compact=False):
        region = body if markdown is None else p.render_region(
            body, p.render_markdown_stub(markdown))
        return metadata(lines, updates) + p.render_body(value, region, compact=compact)

    candidate = render(state)
    ungoverned_bytes = _candidate_bytes(candidate)
    segments, compacted = [], False
    limit, trigger, target = p.budget(updates["schema"])
    surplus = len(state["operations"]) - p.receipt_keep(updates["schema"])
    if updates["schema"] in p.RECEIPT_SCHEMAS and (force or
            (automatic and ungoverned_bytes >= trigger
             and (surplus >= p.RECEIPT_SEGMENT_MIN or ungoverned_bytes > limit))):
        state, segments, compacted = _plan_compaction(state, project_id, force=True,
                                                      schema=updates["schema"])
        candidate = render(state)
        if len(candidate.encode("utf-8")) > target:
            candidate = render(state, compact=True)
    elif updates["schema"] in p.RECEIPT_SCHEMAS and automatic \
            and ungoverned_bytes >= trigger:
        # Deferred receipt compaction still keeps the derived view compact.
        candidate = render(state, compact=True)
    final_bytes = _candidate_bytes(candidate)
    return state, candidate, segments, compacted, ungoverned_bytes, final_bytes


AUTO_ARCHIVE_REASON = "automatic: the document reached the compaction trigger"
EXPLICIT_ARCHIVE_REASON = "explicit: extension namespace archived by the writer"
DECISION_ARCHIVE_REASON = "explicit: decision IDs selected by the writer"


def _plan_document(full, root, meta, schema, lines, body, updates, *, targets=None,
                   markdown=None, source_revision=None, force=False, automatic=True,
                   archive=(), unchanged=None):
    """The one planner shared by the commit and every preview of it.

    Returns (resolved state, document state, object plans, scan texts,
    candidate, receipt segments, compacted, ungoverned bytes, final bytes,
    records archived automatically, candidate bytes before archiving).  On v6, compact receipts before considering
    safe cold groups for an oversized document.
    """
    external = schema in relay_v4.EXTERNAL_SCHEMAS
    with_markdown = markdown if schema in p.MARKDOWN_SCHEMAS else None

    def plan(state, records, compact_first=False):
        if external and unchanged is not None and not records:
            # expand() already validated these bindings under the writer lock.
            stub = copy.deepcopy(unchanged)
            stub["operations"] = state["operations"]
            stub["project"] = state["project"]
            plans, texts = [], []
        elif external:
            stub, plans, texts = relay_v4.plan_full(
                state, root, meta["project_id"], targets, markdown=with_markdown,
                source_revision=source_revision if with_markdown is not None else None,
                archive=list(records) if schema in p.ARCHIVE_SCHEMAS else None)
        else:
            stub, plans, texts = state, [], []
        planned = _plan_candidate(lines, body, stub, updates, meta["project_id"], force=force or compact_first,
                                  automatic=automatic, markdown=with_markdown)
        return (stub, plans, texts) + planned[1:] + (planned[0],)

    records = list(archive)
    stub, plans, texts, candidate, segments, compacted, ungoverned, final, document = \
        plan(full, records)
    before_archive = ungoverned
    moved = []
    _limit, trigger, _target = p.budget(schema)
    if schema in p.ARCHIVE_SCHEMAS and automatic and final >= trigger:
        # Search the shortest safe prefix in stable record order. Keep receipt
        # compaction even if the smaller candidate no longer hits the trigger.
        low, high = 1, len(full["tasks"]) + len(full["blockers"])
        best = None
        best_size = final
        while low <= high:
            mid = (low + high) // 2
            hot, batch = p.plan_archive(full, int(updates["revision"]), AUTO_ARCHIVE_REASON,
                                        targets, prefix=mid)
            if not batch:
                low = mid + 1
                continue
            trial = plan(hot, records + batch, compact_first=compacted)
            size = trial[-2]
            if size <= _target or size < best_size:
                best = hot, batch, trial
                best_size = size
            if size <= _target:
                high = mid - 1
            else:
                low = mid + 1
        if best:
            full, moved, trial = best
            stub, plans, texts, candidate, segments, compacted, ungoverned, final, document = trial
    budget = obs.Budget()
    for item in plans:
        budget.consume(len(item["content"]))
    return (full, document, plans, texts, candidate, segments, compacted, ungoverned, final,
            moved, before_archive)


def _extension_archive_keys(patch, schema):
    """On v6 an extension set to null is archived and removed, never nulled."""
    if schema not in p.ARCHIVE_SCHEMAS or not isinstance(patch, dict) \
            or not isinstance(patch.get("extensions"), dict):
        return patch, []
    keys = [key for key, value in patch["extensions"].items() if value is None]
    if not keys:
        return patch, []
    trimmed = dict(patch)
    trimmed["extensions"] = {key: value for key, value in patch["extensions"].items()
                             if value is not None}
    return trimmed, keys


def _apply_progress_patch(state, patch, git, root, meta, revision, targets):
    """Shared typed patch path for writes and forecasts; no storage side effects."""
    p.require(isinstance(patch, dict), "change must be an object")
    ids = patch.get("archive_decisions", [])
    if "archive_decisions" in patch:
        p.require(meta["schema"] in p.ARCHIVE_SCHEMAS,
                  "archive_decisions requires v6; use migrate --to-latest")
        p.require(isinstance(ids, list), "archive_decisions must be a list of decision IDs")
        for key in ids:
            p.identifier(key)
        p.require(len(ids) == len(set(ids)), "duplicate archive_decisions ID")
    incoming = p.keyed(patch.get("decisions", []), "decisions")
    p.require(not (set(ids) & set(incoming)),
              "a decision ID cannot be archived and upserted in the same patch")
    if meta["schema"] in p.ARCHIVE_SCHEMAS and any(patch.get(k) for k in p.COLLECTIONS + ("corrections",)):
        cold = {(r["collection"], r["record_id"])
                for r in relay_v4.collect_archive(state, root, meta["project_id"])}
        for name in p.COLLECTIONS + ("corrections",):
            existing = p.keyed(state.get(name, []), name)
            for key, incoming_row in p.keyed(patch.get(name, []), name).items():
                if existing.get(key) == incoming_row:
                    continue
                if (name, key) in cold:
                    raise p.Invalid("new decision reuses an archived decision ID" if name == "decisions"
                                    else "record reuses an archived " + name + " ID")
    trimmed = {key: value for key, value in patch.items() if key != "archive_decisions"}
    trimmed, extension_keys = _extension_archive_keys(trimmed, meta["schema"])
    state = p.apply(state, trimmed, git, targets=targets)
    records = []
    if ids:
        state, records = p.archive_decisions(state, ids, revision, DECISION_ARCHIVE_REASON, targets)
    if extension_keys:
        state, extension_records = p.archive_extensions(
            state, extension_keys, revision, EXPLICIT_ARCHIVE_REASON)
        records.extend(extension_records)
    return state, records


def _collection_occupancy(body, total):
    """Exact UTF-8 value spans in CURRENT's JSON (keys/separators are overhead)."""
    a, b = p.block(body, p.DATA_START, p.DATA_END)
    raw = body[a:b]
    decoder, sizes = json.JSONDecoder(), {}
    offset = len(raw) - len(raw.lstrip()) + 1
    while True:
        while offset < len(raw) and raw[offset].isspace():
            offset += 1
        if raw[offset] == "}":
            break
        key, offset = decoder.raw_decode(raw, offset)
        while raw[offset].isspace() or raw[offset] == ":":
            offset += 1
        start = offset
        _value, offset = decoder.raw_decode(raw, offset)
        size = len(raw[start:offset].encode("utf-8"))
        sizes[key] = {"bytes": size, "ratio": round(size / total, 4)}
        while raw[offset].isspace():
            offset += 1
        if raw[offset] == ",":
            offset += 1
    return sizes


def _decision_candidates(state):
    rows = p.decision_archive_candidates(state)
    return {"eligible": [{"id": row["id"]} for row in rows if not row["blocked_by"]],
            "blocked": [row for row in rows if row["blocked_by"]],
            "selection": "technical eligibility is not a recommendation; explicitly select IDs",
            "preview": "capacity --input change.json (archive_decisions must explicitly list IDs)"}


def _capacity_advice(schema, collections, candidates):
    largest = max(collections, key=lambda key: collections[key]["bytes"], default=None)
    share = collections[largest]["ratio"] if largest else 0
    prefix = (f"{schema}; largest collection={largest} ({share:.1%}); "
              f"eligible decisions={len(candidates['eligible'])}; ")
    if schema in p.ARCHIVE_SCHEMAS:
        return prefix + ("review explicit archive_decisions IDs; " if candidates["eligible"] else
                         "no eligible decisions; review blocked relationships or other business content; ") + \
            "preview: capacity --input change.json; write_ready is not a patch-fit guarantee"
    return prefix + "use migrate --to-latest, then preview: capacity --input change.json"


def _archived_decisions(root, meta, stub, state, task_id=None):
    """Read-only discovery, bounded by the existing archive resolver budget."""
    try:
        records = (relay_v4.collect_archive(stub, root, meta["project_id"])
                   if meta["schema"] in p.ARCHIVE_SCHEMAS else [])
    except (RelayError, p.Invalid, fs.Error, OSError, ValueError) as exc:
        return {"count": None, "task_filter": task_id, "read": "archive",
                "reason": exc.code if isinstance(exc, RelayError) else "archive_read_failed",
                "decision_id_conflicts": None}
    decisions = [row for row in records if row["collection"] == "decisions"]
    hot_ids = {row["id"] for row in state["decisions"]}
    cold_ids = Counter(row["record_id"] for row in decisions)
    conflicts = sorted(key for key, count in cold_ids.items() if key in hot_ids or count > 1)
    selected = [row for row in decisions if task_id is None or task_id in row["record"]["task_ids"]]
    read = "archive" + (" --task " + task_id if task_id is not None else "")
    return {"count": len(selected), "task_filter": task_id, "read": read,
            "decision_id_conflicts": conflicts}


def _capacity_sections(document, body):
    """Report approximate UTF-8 byte ownership without parsing Markdown prose."""
    data_a = body.find(p.DATA_START)
    data_b = body.find(p.DATA_END)
    view_a = body.find(p.VIEW_START)
    view_b = body.find(p.VIEW_END)
    structured = len(body[data_a + len(p.DATA_START):data_b].encode("utf-8")) if data_a >= 0 and data_b >= data_a else 0
    view = len(body[view_a + len(p.VIEW_START):view_b].encode("utf-8")) if view_a >= 0 and view_b >= view_a else 0
    total = len(document.encode("utf-8"))
    managed = structured + view
    return {"front_matter_and_custom_markdown": max(0, total - managed),
            "structured_json": structured, "derived_view": view, "total": total}


def _reachable_archive_names(root, state, meta):
    """Return validated receipt segment names reachable from the current head."""
    if state["extensions"].get("compaction") is None:
        return []
    _archive_chain(root, state, meta)
    names, seen = [], set()
    head = state["extensions"]["compaction"]["head"]
    if head is None:
        return []
    directory = fs.child(root, ".relay", ARCHIVE_DIR, exists=True)
    while head is not None:
        _archive_name(head)
        p.require(head not in seen, "receipt archive cycle")
        seen.add(head)
        names.append(head)
        raw = fs.read(fs.child(directory, head, exists=True))
        header = p.loads(raw.splitlines()[0])
        head = header["previous"]
    return names


def _reachable_object_names(root, meta, stub):
    """Object files the committed state depends on (external schemas only)."""
    if meta["schema"] not in relay_v4.EXTERNAL_SCHEMAS or stub is None:
        return []
    names, budget = [], obs.Budget()
    fields = [("evidence", "evidence"), ("corrections", "correction")]
    if meta["schema"] in p.MARKDOWN_SCHEMAS:
        fields.extend([("markdown", "markdown"), ("ac_map", "ac-map")])
    if meta["schema"] in p.ARCHIVE_SCHEMAS:
        fields.append(("archive", "archive"))
    for field, record_type in fields:
        ref = stub.get(field)
        if isinstance(ref, dict) and ref.get("index") is not None:
            names.extend(obs.index_paths(root, meta["project_id"], record_type,
                                         ref["index"], budget))
    return sorted(set(names))


def _internal_refs(root, meta, stub, selected=None):
    """Only local protocol objects. Never dereference an arbitrary path for transfer."""
    if not stub:
        return {}
    pid = meta["project_id"]
    external = meta["schema"] in p.EXTERNAL_SCHEMAS
    state = relay_v4.expand(stub, root, pid) if external else stub
    out = {}
    for row in state["evidence"]:
        if selected is not None and row["id"] not in selected:
            continue
        raw = row["ref"]
        kind = _reference_kind(raw)
        if kind == "content_digest":
            paths = list((root / ".relay/objects").glob(f"*/{raw[:2]}/{raw}.json"))
            paths += list((root / ".relay/objects").glob(f"index/*/{raw[:2]}/{raw}.json"))
        elif kind == "protocol_object_reference":
            path = Path(raw)
            if path.is_absolute():
                paths = [path]
            elif raw.startswith("objects/"):
                paths = [root / ".relay" / path]
            else:
                paths = [root / path]
        else:
            continue
        bound = [path for path in paths if _bound_object(root, path, pid)]
        p.require(len(bound) == 1, "missing or ambiguous internal evidence reference")
        name = bound[0].relative_to(root / ".relay").as_posix()
        match = _OBJECT_NAME.fullmatch(name)
        names = {name}
        if name.startswith("objects/index/"):
            entries = obs.read_index(root, pid, match["type"], match["sha"], obs.Budget())
            budget = obs.Budget()
            for entry in entries:
                obs.read_object(root, pid, match["type"], entry, budget)
            names.update(obs.index_paths(root, pid, match["type"], match["sha"], budget))
        elif name.startswith("objects/manifest/"):
            budget = obs.Budget()
            node = obs.read_manifest_object(root, pid, match["sha"], budget)
            parts = []
            for part in node["chunks"]:
                sha = part["sha256"]
                obs.require_hex64(sha, RELAY_OBJECT_SCHEMA_INVALID, "invalid chunk")
                data = obs._read_hashed(obs.chunk_path(root, sha), sha, budget,
                                        RELAY_OBJECT_SCHEMA_INVALID, "chunk")
                p.require(len(data) == part["bytes"], "invalid chunk size")
                parts.append(data)
                names.add(f"objects/chunk/{sha[:2]}/{sha}.bin")
            data = b"".join(parts)
            p.require(len(data) == node["object_bytes"] and obs.sha256_hex(data) == node["object_sha256"],
                      "invalid referenced manifest")
            obs._envelope(data, pid, node["record_type"], "reference")
        out[row["id"]] = sorted(names)
    return out


def _check_closure(root, meta, stub):
    if meta["schema"] in p.EXTERNAL_SCHEMAS:
        result = relay_v4.object_integrity(root, meta["project_id"], stub, meta["schema"])
        if not result["verified"]:
            raise RelayError(result["reason"], "object validation failed")
    _reachable_archive_names(root, stub, meta)


def _bundle_payload(root, include=(), preview=False):
    old, _lines, _body, meta, stub, matches = read_envelope(root)
    p.require(stub is not None, "v1 is read-only; migrate before exporting a handoff bundle")
    p.require(matches, "derived view conflict; review direct edits before exporting")
    _check_closure(root, meta, stub)
    names = _reachable_archive_names(root, stub, meta)
    objects = set(_reachable_object_names(root, meta, stub))
    refs = {key: paths for key, paths in _internal_refs(root, meta, stub).items()
            if not set(paths) <= objects}
    p.require(set(include) <= refs.keys(), "unknown additional evidence reference")
    for key in include:
        objects.update(refs[key])
    omitted = sorted(key for key, paths in refs.items() if not set(paths) <= objects)
    if preview:
        return {"dry_run": True, "additional_refs": refs, "not_included": omitted,
                "objects": len(objects), "receipts": len(names)}
    p.require(len(objects) + len(names) + 2 <= BUNDLE_MAX_ENTRIES, "handoff bundle exceeds entry budget")
    files = {"CURRENT.md": old}
    size = len(old.encode())
    directory = fs.child(root, ".relay", ARCHIVE_DIR, exists=True) if names else None
    for name in names:
        data = fs.read_bytes(fs.child(directory, name, exists=True))
        p.require(obs.sha256_hex(data) == name[:-6], "receipt changed during export")
        size += len(data)
        p.require(size <= BUNDLE_MAX_BYTES, "handoff bundle exceeds size budget")
        files[f"receipts/{name}"] = data
    objects = sorted(objects)
    for name in objects:
        data = fs.read_bytes(fs.child(root, ".relay", *name.split("/")), max_bytes=obs.OBJECT_MAX_BYTES)
        p.require(obs.sha256_hex(data) == Path(name).stem, "object changed during export")
        size += len(data)
        p.require(size <= BUNDLE_MAX_BYTES, "handoff bundle exceeds size budget")
        files[name] = data
    manifest = {"format": "project-continuity/handoff/v1", "schema": meta["schema"],
                "project_id": meta["project_id"],
                "current_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                "receipts": names, "objects": objects}
    if include:
        manifest.update(format="project-continuity/handoff/v2", included_refs=sorted(set(include)))
    files["MANIFEST.json"] = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")) + "\n"
    p.require(len(files) <= BUNDLE_MAX_ENTRIES, "handoff bundle exceeds entry budget")
    p.require(size + len(files["MANIFEST.json"].encode()) <= BUNDLE_MAX_BYTES, "handoff bundle exceeds size budget")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o600 << 16
            info.flag_bits |= 0x800
            value = files[name]
            archive.writestr(info, value.encode("utf-8") if isinstance(value, str) else value,
                             compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    payload = out.getvalue()
    p.require(sum(len(value.encode("utf-8")) if isinstance(value, str) else len(value)
                 for value in files.values()) <= BUNDLE_MAX_BYTES,
              "handoff bundle exceeds uncompressed size budget")
    p.require(len(payload) <= BUNDLE_MAX_BYTES, "handoff bundle exceeds size budget")
    return payload, manifest, len(files), omitted


def _publish_bundle(path, payload):
    """Publish a handoff bundle without replacing an existing target."""
    path = Path(path).expanduser().absolute()
    p.require(path.suffix == ".zip", "bundle output must end in .zip")
    parent = path.parent
    try:
        info = fs._check(parent)
        fs._validate(info, directory=True)
        existing = fs._check(path, missing=True)
        if existing is not None:
            raise fs.Error("refusing to overwrite existing bundle")
        fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
        temporary = Path(raw)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError as exc:
                raise fs.Error("refusing to overwrite existing bundle") from exc
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, UnicodeError, ValueError) as exc:
        raise fs.Error("cannot publish handoff bundle") from exc
    return path


def export_bundle(args, root):
    if args.dry_run:
        return _bundle_payload(root, args.include_ref, True)
    p.require(args.output, "export requires --output")
    payload, manifest, files, omitted = _bundle_payload(root, args.include_ref)
    destination = _publish_bundle(args.output, payload)
    return {"exported": True, "bundle": destination.name, "not_included": omitted,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "schema": manifest["schema"], "receipts": len(manifest["receipts"]),
            "files": files}


def verify_bundle(args, root):
    path = Path(args.bundle).expanduser().absolute()
    info = fs._check(path, missing=False)
    fs._validate(info)
    # Bound the container itself before asking ``zipfile`` to enumerate its
    # central directory.  The normal exporter already enforces this size, so a
    # larger input can only be an invalid or hostile handoff bundle; rejecting
    # it here avoids unbounded metadata parsing before entry budgets apply.
    p.require(info.st_size <= BUNDLE_MAX_BYTES, "bundle exceeds size budget")
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = archive.namelist()
            if len(names) > BUNDLE_MAX_ENTRIES:
                raise fs.Error("bundle exceeds entry budget")
            p.require(len(names) == len(set(names)), "duplicate bundle entry")
            p.require("CURRENT.md" in names and "MANIFEST.json" in names, "bundle manifest is incomplete")
            total_size = 0
            for name in names:
                info = archive.getinfo(name)
                entry_limit = (BUNDLE_MAX_BYTES if name == "MANIFEST.json"
                               else obs.OBJECT_MAX_BYTES if name.startswith("objects/")
                               else p.MAX_BYTES)
                p.require(info.file_size <= entry_limit, "bundle entry exceeds size budget")
                total_size += info.file_size
                p.require(total_size <= BUNDLE_MAX_BYTES, "bundle exceeds size budget")
                file_mode = (info.external_attr >> 16) & 0o170000
                p.require(file_mode in (0, 0o100000) and "\\" not in name and
                          name == name.strip() and not name.startswith("/") and ".." not in Path(name).parts,
                          "invalid bundle path")
                p.require(name in {"CURRENT.md", "MANIFEST.json"} or
                          re.fullmatch(r"receipts/[0-9a-f]{64}\.jsonl", name) or
                          re.fullmatch(r"objects/[a-z-]+(/[a-z-]+)?/[0-9a-f]{2}/[0-9a-f]{64}\.(json|bin)",
                                       name), "unexpected bundle entry")
            manifest_raw = archive.read("MANIFEST.json").decode("utf-8")
            scan(manifest_raw, enforce_limit=False)
            manifest = p.loads(manifest_raw)
            p.require(isinstance(manifest, dict), "invalid bundle manifest")
            extended = manifest.get("format") == "project-continuity/handoff/v2"
            include = manifest.pop("included_refs", None) if extended else []
            p.require(isinstance(include, list) and all(isinstance(k, str) for k in include)
                      and len(set(include)) == len(include) and bool(include) == extended, "invalid reference list")
            if extended:
                manifest["format"] = "project-continuity/handoff/v1"
            p.require(isinstance(manifest, dict) and set(manifest) in (
                      {"format", "schema", "project_id", "current_sha256", "receipts"},
                      {"format", "schema", "project_id", "current_sha256", "receipts",
                       "objects"}), "invalid bundle manifest")
            p.require(manifest["format"] == "project-continuity/handoff/v1" and
                      manifest["schema"] in p.SUPPORTED_SCHEMAS, "unsupported bundle format")
            p.identifier(manifest["project_id"])
            p.require(isinstance(manifest["current_sha256"], str) and
                      re.fullmatch(r"[0-9a-f]{64}", manifest["current_sha256"]), "invalid bundle checksum")
            receipt_names = manifest["receipts"]
            p.require(isinstance(receipt_names, list) and len(receipt_names) == len(set(receipt_names)),
                      "invalid bundle receipts")
            expected = {f"receipts/{_archive_name(name)}" for name in receipt_names}
            p.require(expected == {name for name in names if name.startswith("receipts/")},
                      "bundle receipt manifest mismatch")
            receipt_payloads = {name: archive.read(f"receipts/{name}") for name in receipt_names}
            object_names = manifest.get("objects", [])
            p.require(isinstance(object_names, list)
                      and len(object_names) == len(set(object_names)), "invalid bundle objects")
            p.require(set(object_names) == {name for name in names if name.startswith("objects/")},
                      "bundle object manifest mismatch")
            object_payloads = {name: archive.read(name) for name in object_names}
            current = archive.read("CURRENT.md").decode("utf-8")
            p.require(hashlib.sha256(current.encode("utf-8")).hexdigest() == manifest["current_sha256"],
                      "bundle current checksum mismatch")
    except fs.Error:
        raise
    # ``ZipFile.read`` can raise ``RuntimeError`` for encrypted entries (and
    # unsupported compression methods).  A handoff bundle is untrusted input;
    # do not let that parser exception escape as a traceback from the CLI.
    except (KeyError, OSError, UnicodeError, ValueError, RuntimeError,
            zipfile.BadZipFile) as exc:
        raise fs.Error("invalid handoff bundle") from exc
    # Reuse the normal parser and archive-chain validator in an isolated,
    # throwaway directory; nothing from a bundle is written to the project.
    with tempfile.TemporaryDirectory() as raw:
        isolated = Path(raw).resolve()
        relay = isolated / ".relay"
        relay.mkdir(mode=0o700)
        (relay / "CURRENT.md").write_bytes(current.encode("utf-8"))
        if receipt_names:
            directory = relay / ARCHIVE_DIR
            directory.mkdir(mode=0o700)
            for name, payload in receipt_payloads.items():
                (directory / name).write_bytes(payload)
        for name, payload in object_payloads.items():
            target = relay.joinpath(*name.split("/"))
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_bytes(payload)
        doc, _, _, meta, state, matches = read_envelope(isolated)
        p.require(state is not None, "missing structured state")
        _check_closure(isolated, meta, state)
        required = set(_reachable_object_names(isolated, meta, state))
        if include:
            refs = _internal_refs(isolated, meta, state, include)
            p.require(set(include) == refs.keys(), "unbound attachment")
            for paths in refs.values():
                required.update(paths)
        p.require(required == set(object_names), "bundle object closure mismatch")
        p.require(matches and meta["project_id"] == manifest["project_id"], "bundle state mismatch")
        p.require(meta["schema"] == manifest["schema"], "bundle schema mismatch")
        p.require(set(_reachable_archive_names(isolated, state, meta)) == set(receipt_names),
                  "bundle contains unreachable receipts")
        if state["extensions"].get("compaction") is not None:
            _archive_chain(isolated, state, meta)
    return {"valid": True, "schema": manifest["schema"], "project_id": manifest["project_id"],
            "receipts": len(receipt_names), "bytes": len(current.encode("utf-8"))}


def _receipt_bytes(operation_id, revision):
    receipt = {"id": operation_id, "hash": "0" * 64, "revision": revision}
    return len(json.dumps(receipt, sort_keys=True, separators=(",", ":")))


def _plan_candidate_from_state(lines, body, state, updates, project_id, *, force=False,
                               automatic=True, markdown=None):
    """Plan one commit from a state that is already in memory."""
    _state, candidate, segments, would_compact, _ungoverned, projected = _plan_candidate(
        lines, body, copy.deepcopy(state), updates, project_id, force=force,
        automatic=automatic, markdown=markdown)
    return candidate, projected, segments, would_compact


def _commit_model(meta, lines, body, state, command, revision, operation_id, writer,
                  lease_minutes, stamp, *, patch=None, git=None, targets=None,
                  markdown=None, root=None):
    """Model one commit exactly as the write path performs it.

    An optional typed patch is applied first, using the same ``progress.apply``
    upsert as the commit, so a preview shares the commit's candidate builder
    instead of re-serialising the state.  ``git`` is the observed baseline that
    the commit would record; without it an evidence record would be modelled
    with a different (synthetic) baseline than the commit writes.
    """
    state = copy.deepcopy(state)
    # A v6 commit may archive cold records, which needs the resolved state.
    if root is not None and meta["schema"] in relay_v4.EXTERNAL_SCHEMAS \
            and p.is_external(state) and (patch or meta["schema"] in p.ARCHIVE_SCHEMAS):
        state = relay_v4.expand(state, root, meta["project_id"])
    extension_records = []
    if patch:
        if "prune" in patch:
            state = p.prune(state, patch["prune"])
            project_patch = patch.get("project")
            p.require(isinstance(project_patch, dict)
                      and set(project_patch) == {"next_step"},
                      "prune requires a next_step project update")
            p.text(project_patch["next_step"], "next_step", empty=True)
            state["project"]["next_step"] = project_patch["next_step"]
        else:
            state, extension_records = _apply_progress_patch(
                state, patch, git if git is not None else {"kind": "none"}, root, meta,
                revision, targets)
    receipt = {"id": operation_id, "hash": "0" * 64, "revision": revision}
    state["operations"] = list(state["operations"]) + [receipt]
    status = state["project"]["status"]
    if command == "resume" and status == "paused":
        status = "active"
    if command == "save":
        # A save releases the lease: the writer and its deadline are cleared,
        # and an active project is parked.  Modelling it as a renewed resume
        # would predict bytes the commit never writes.
        if status == "active" and "status" not in (patch or {}).get("project", {}):
            status = "paused"
        updates = {"schema": meta["schema"], "revision": str(revision),
                   "updated_at": iso(stamp), "writer": "null",
                   "lease_until": "null", "status": status}
    else:
        updates = {"schema": meta["schema"], "revision": str(revision),
                   "updated_at": iso(stamp), "writer": writer,
                   "lease_until": iso(stamp + timedelta(minutes=lease_minutes)),
                   "status": status}
    if git is not None:
        # A real commit also rewrites the recorded Git fields.  When the preview
        # captured the same environment it must include them, or the predicted
        # byte count would silently exclude the front-matter change.
        updates.update(git_fields(git))
    if root is not None and meta["schema"] in relay_v4.EXTERNAL_SCHEMAS \
            and not p.is_external(state):
        (state, document_state, plans, _texts, _candidate, segments, would_compact,
         _ungoverned, projected, _moved, _before) = _plan_document(
            state, root, meta, meta["schema"], lines, body, updates, targets=targets,
            markdown=markdown, archive=extension_records)
    else:
        document_state, plans = state, []
        _candidate, projected, segments, would_compact = _plan_candidate_from_state(
            lines, body, document_state, updates, meta["project_id"], markdown=markdown)
    receipt_bytes = len(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    model_state = document_state if (root is not None and
                                     meta["schema"] in relay_v4.EXTERNAL_SCHEMAS) else state
    return {"command": command, "revision": revision, "operation_id": operation_id,
            "candidate_bytes": projected, "archived_segments": len(segments),
            "would_compact": bool(would_compact), "receipt_bytes": receipt_bytes,
            "writer_bytes": len(writer.encode("utf-8")),
            "operation_id_bytes": len(operation_id.encode("utf-8")),
            "revision_digits": len(str(revision)), "state": model_state,
            "plans": plans, "patched": bool(patch)}


def _modelled_next_commit(lines, body, stub, meta):
    """Model the next commit including its own receipt, writer and lease.

    A preview that excludes the operation metadata cannot prove the next write
    fits, so the estimate always carries a modelled receipt.  The model reports
    its own assumptions, and the exact dry run with real arguments supersedes it
    when those arguments are supplied.
    """
    revision = int(meta["revision"]) + 1
    model = _commit_model(meta, lines, body, stub, "save", revision, "operation",
                          "writer", 15, now())
    limit = p.budget(meta["schema"])[0]
    return {"modelled": True, "models": "save-acquire", "candidate_bytes": model["candidate_bytes"],
            "would_fit": model["candidate_bytes"] <= limit,
            "would_compact": model["would_compact"],
            "archived_segments": model["archived_segments"],
            "model": {"operation_receipt_bytes": model["receipt_bytes"],
                      "operation_id_bytes": model["operation_id_bytes"],
                      "writer_bytes": model["writer_bytes"],
                      "lease_minutes": 15, "hash_bytes": 64,
                      "revision_digits": model["revision_digits"],
                      "operation_id": "operation", "writer": "writer"},
            "sensitivity_bytes_per_byte": {"operation_id": 1, "writer": 1,
                                           "next_step": 1},
            "recheck_on_apply": True}


def _unique_object_bytes(plans):
    """Planned bytes minus anything the store already holds."""
    planned, unique = 0, 0
    for plan in plans:
        size = len(plan["content"])
        planned += size
        if not os.path.lexists(plan["path"]):
            unique += size
    return planned, unique


def _record_cost(root, project_id, state, record, record_type, reference):
    """Object and index cost of one more record of a known class."""
    entry, plans = obs.entry_for(root, project_id, record_type, record)
    planned, unique = _unique_object_bytes(plans)
    index_planned, index_unique, index_nodes, split = 0, 0, 0, False
    ref = state.get(reference) if isinstance(state, dict) else None
    # Adding any record creates or rewrites at least one index node,
    # including the very first one, so the index cost is always modelled.
    entries = (obs.read_index(root, project_id, record_type, ref["index"], obs.Budget())
               if isinstance(ref, dict) and ref.get("index") is not None else [])
    split = len(entries) + 1 > obs.INDEX_LEAF_WRITE_ENTRIES
    index_plans, _sha = obs.plan_index(root, project_id, record_type, entries + [entry])
    index_planned, index_unique = _unique_object_bytes(index_plans)
    index_nodes = len(index_plans)
    return {"object_bytes": entry["object_bytes"], "storage": entry["storage"],
            "manifest": entry["manifest_sha256"], "envelope_plans": len(plans),
            "planned_object_bytes": planned, "new_object_bytes": unique,
            "index_planned_bytes": index_planned, "index_new_bytes": index_unique,
            "index_bytes": index_planned, "index_nodes": index_nodes,
            "index_split": split, "split": split}


def _growth_report(root, meta, lines, body, stub):
    """Marginal cost of one more record of each class, measured in memory.

    Every class reports the planned bytes and the bytes that would actually be
    published (byte-identical objects already in the store are not rewritten).
    A class that cannot be modelled is named unavailable rather than reported as
    zero, and the save cycle is two consecutive commits, not one renamed commit.
    """
    schema = meta["schema"]
    if not isinstance(stub, dict) or not stub.get("project"):
        # A document without a usable state cannot be modelled; the report
        # names that instead of pretending zero growth.
        return {"model": {"status": "unavailable",
                          "unavailable": "the document has no usable state",
                          "synthetic_sample": False}}
    project_id = meta["project_id"]
    tasks = stub.get("tasks") or []
    # A final task cannot take a new acceptance condition without failing the
    # completion gate, so the sample is the first task that is still open.
    open_tasks = [task for task in tasks if task.get("status") not in ("done", "cancelled")]
    sample = open_tasks[0] if open_tasks else None
    synthetic = sample is None or not sample.get("acceptance")
    task_id = sample["id"] if sample else "growth-task"
    generation = sample["generation"] if sample else 0
    condition = (sample["acceptance"][0] if sample and sample.get("acceptance")
                 else "growth acceptance condition")

    def document_bytes(value):
        return len((metadata(lines, {}) + p.render_body(value, body)).encode("utf-8"))

    base = document_bytes(stub)

    def measured(mutate, note=""):
        candidate = copy.deepcopy(stub)
        mutate(candidate)
        return {"current_bytes": document_bytes(candidate) - base,
                "planned_object_bytes": 0, "new_object_bytes": 0, "note": note}

    def bump(reference):
        def mutate(value):
            ref = value[reference]
            ref["count"] = ref["count"] + 1
            if ref["index"] is None:
                ref["index"] = "0" * 64
        return mutate

    report = {}
    if isinstance(stub.get("evidence"), dict):
        report["evidence"] = measured(
            bump("evidence"),
            note="document carries only the index reference; the record lives in the store")
    if isinstance(stub.get("corrections"), dict):
        report["correction"] = measured(
            bump("corrections"),
            note="document carries only the index reference; the relationship lives in the store")
    report["task"] = measured(
        lambda value: value["tasks"].append(
            {"id": "growth-task", "title": "growth task title", "status": "todo",
             "owner": None, "depends_on": [], "acceptance": [condition], "generation": 0}))
    if sample is not None:
        position = tasks.index(sample)
        report["acceptance"] = measured(
            lambda value: value["tasks"][position].__setitem__(
                "acceptance", list(value["tasks"][position]["acceptance"]) + [condition + " extra"]))
    else:
        report["acceptance"] = {"current_bytes": 0, "planned_object_bytes": 0,
                                "new_object_bytes": 0,
                                "unavailable": "the project has no open task to extend"}
    def ensure_sample_task(value):
        # A decision or blocker must reference a real task, so an empty
        # project needs one synthetic task before the sample is valid.
        if not any(task["id"] == task_id for task in value["tasks"]):
            value["tasks"].append({"id": task_id, "title": "growth sample task",
                                    "status": "todo", "owner": None,
                                    "depends_on": [],
                                    "acceptance": [condition], "generation": 0})

    def add_decision(value):
        ensure_sample_task(value)
        value["decisions"].append(
            {"id": "growth-decision", "task_ids": [task_id],
             "conclusion": "growth conclusion", "reason": "growth reason"})

    def add_blocker(value):
        ensure_sample_task(value)
        value["blockers"].append(
            {"id": "growth-blocker", "task_id": task_id,
             "description": "growth blocker", "status": "open"})

    def add_inline_evidence(value):
        ensure_sample_task(value)
        owner = next(task for task in value["tasks"] if task["id"] == task_id)
        value["evidence"].append(
            {"id": "growth-evidence", "task_id": task_id, "check": "growth probe",
             "result": "not_run", "at": iso(now()), "ref": "growth/probe", "baseline": {},
             "acceptance": [condition] if condition in owner["acceptance"] else [],
             "generation": owner["generation"]})

    if isinstance(stub.get("evidence"), list):
        report["evidence"] = measured(
            add_inline_evidence,
            note="inline evidence grows CURRENT.md; includes one synthetic sample task"
                 " when the project has no open task")
    report["decision"] = measured(add_decision,
        note="includes one synthetic sample task when the project has none")
    report["blocker"] = measured(add_blocker,
        note="includes one synthetic sample task when the project has none")
    revision = int(meta["revision"]) + 1
    report["operation_receipt"] = measured(
        lambda value: value["operations"].append(
            {"id": "growth-operation", "hash": "0" * 64, "revision": revision}))
    if schema in relay_v4.EXTERNAL_SCHEMAS:
        # Both classes are measured explicitly: a correction is the class a
        # reviewer is most likely to add, and an evidence record is the class a
        # normal round adds.  Neither is inferred from the other.
        evidence_record = {"id": "growth-evidence", "task_id": task_id,
                           "check": "growth probe", "result": "not_run",
                           "at": iso(now()), "ref": "growth/probe", "baseline": {},
                           "acceptance": [condition], "generation": generation}
        evidence_cost = _record_cost(root, project_id, stub, evidence_record,
                                     "evidence", "evidence")
        report.setdefault("evidence", measured(
            bump("evidence"),
            note="the document carries only the index reference")
        ).update(evidence_cost)
        report["evidence"]["note"] += " (new envelope plus rewritten index nodes)"
        report["evidence"]["index_created"] = evidence_cost["index_nodes"] > 0
        corrections_ref = stub.get("corrections")
        correction_record = {"id": "growth-correction", "kind": "correction",
                             "target_type": "evidence", "target_id": "growth-target",
                             "replacement_id": None, "reason": "growth probe",
                             "at": iso(now()), "target_sha256": "0" * 64}
        if isinstance(corrections_ref, dict):
            correction_cost = _record_cost(root, project_id, stub, correction_record,
                                           "correction", "corrections")
            report.setdefault("correction", measured(
                bump("corrections"),
                note="the document carries only the index reference")
            ).update(correction_cost)
            report["correction"]["note"] += (" (new relationship object plus rewritten"
                                             " corrections index nodes)")
            report["correction"]["index_created"] = (
                corrections_ref.get("index") is None and correction_cost["index_nodes"] > 0)
        else:
            report["correction"] = {"current_bytes": 0, "planned_object_bytes": 0,
                                    "new_object_bytes": 0,
                                    "unavailable": "this document has no corrections index"}

    stamp = now()
    writer = "growth-writer"
    first = _commit_model(meta, lines, body, stub, "resume", revision, "growth-resume",
                          writer, 30, stamp)
    second = _commit_model(meta, lines, body, first["state"], "save", revision + 1,
                           "growth-save", writer, 30, stamp)
    report["save_cycle"] = {
        "commits": 2,
        "operations": [{"command": first["command"], "revision": first["revision"],
                        "operation_id": first["operation_id"],
                        "receipt_bytes": first["receipt_bytes"],
                        "candidate_bytes": first["candidate_bytes"],
                        "revision_digits": first["revision_digits"]},
                       {"command": second["command"], "revision": second["revision"],
                        "operation_id": second["operation_id"],
                        "receipt_bytes": second["receipt_bytes"],
                        "candidate_bytes": second["candidate_bytes"],
                        "revision_digits": second["revision_digits"]}],
        "current_bytes": second["candidate_bytes"] - base,
        "current_delta_bytes": second["candidate_bytes"] - base,
        "object_bytes": 0, "planned_object_bytes": 0, "new_object_bytes": 0,
        "revision_digits": second["revision_digits"],
        "predicted_end_bytes": second["candidate_bytes"],
        "would_compact": first["would_compact"] or second["would_compact"],
        "archived_segments": first["archived_segments"] + second["archived_segments"],
        "operation_receipt_bytes": first["receipt_bytes"] + second["receipt_bytes"],
        "note": "two consecutive commits planned from one virtual start state",
    }
    report["model"] = {"status": "modelled", "synthetic_sample": synthetic,
                       "sample_task_id": task_id, "sample_generation": generation,
                       "commands": ["resume", "save"], "clock": iso(stamp),
                       "assumptions": ["operation ids growth-resume/growth-save",
                                       "writer growth-writer with a 30 minute lease",
                                       "receipt compaction is left to the writepath"],
                       "limitations": ["a real commit with another writer, operation id",
                                       " or clock differs in the bytes it names"]}
    return report


LONG_RECORD_HINT_BYTES = 4096
LONG_RECORD_FIELDS = {"tasks": ("title", "acceptance"),
                      "blockers": ("description", "resolution"),
                      "evidence": ("check", "ref"),
                      "decisions": ("conclusion", "reason")}


def _step_summary(model, limit):
    """One planned commit reduced to the capacity-relevant numbers."""
    return {"command": model["command"], "revision": model["revision"],
            "operation_id": model["operation_id"],
            "candidate_bytes": model["candidate_bytes"],
            "would_fit": model["candidate_bytes"] <= limit,
            "headroom_bytes": limit - model["candidate_bytes"],
            "would_compact": bool(model["would_compact"]),
            "archived_segments": model["archived_segments"]}


def _next_save_cycle(lines, body, state, meta, schema, revision, *, writer="next-writer",
                     lease_minutes=30, stamp=None, cycle=False):
    """Estimate the next independent checkpoint or an explicitly requested lease cycle.

    Modelled with the same planner as a commit, from the state that was just
    written.  It is an estimate, never a reservation: the real commit rereads
    under the lock and is not bound by this prediction.
    """
    stamp = stamp or now()
    limit = p.budget(schema)[0]
    if not cycle:
        save = _commit_model(meta, lines, body, state, "save", revision + 1,
                             "auto-" + "0" * 24, writer, lease_minutes, stamp)
        step = _step_summary(save, limit)
        return {"status": "modelled", "commands": ["save"], "mode": "save-acquire",
                "revision": revision, "steps": [step], "would_fit": step["would_fit"],
                "end_bytes": step["candidate_bytes"], "end_headroom_bytes": step["headroom_bytes"],
                "would_compact": step["would_compact"], "assumptions": ["no business changes"]}
    resume_op, save_op = writer + "-resume", writer + "-save"
    first = _commit_model(meta, lines, body, state, "resume", revision + 1, resume_op,
                          writer, lease_minutes, stamp)
    second = _commit_model(meta, lines, body, first["state"], "save", revision + 2,
                           save_op, writer, lease_minutes, stamp)
    steps = [_step_summary(first, limit), _step_summary(second, limit)]
    return {"status": "modelled", "commands": ["resume", "save"], "revision": revision,
            "steps": steps, "would_fit": all(step["would_fit"] for step in steps),
            "end_bytes": second["candidate_bytes"],
            "end_headroom_bytes": limit - second["candidate_bytes"],
            "would_compact": first["would_compact"] or second["would_compact"],
            "model": {"writer": writer, "operation_ids": [resume_op, save_op],
                      "lease_minutes": lease_minutes, "clock": iso(stamp),
                      "patch": "none (a metadata-only maintenance cycle)"},
            "assumptions": ["the project's business content is unchanged",
                            "the cycle is one resume followed by one save"],
            "invalidated_by": ["a different writer or operation id length",
                               "business content added or evidence recorded before the cycle",
                               "another concurrent commit changing the revision",
                               "receipt compaction triggered by a different history"]}


def _capacity_receipt(schema, before_bytes, after_bytes, *, committed, replayed=False,
                      object_store_new_bytes=0, archived_segments=0,
                      next_save_cycle=None, next_cycle_reason=None):
    """Uniform, backward-compatible capacity block for a write result.

    `delta_bytes` is the CURRENT.md net change only; object-store bytes are
    reported separately so the two are never added together.  A replay reports
    the current observed occupancy, never a fresh commit, and a model that could
    not be computed is named rather than reported as a reassuring zero.
    """
    limit, trigger, target = p.budget(schema)
    used = after_bytes
    near = used >= trigger
    if replayed:
        action = "replay: no new bytes were committed"
    elif not committed:
        action = "no commit was attempted"
    elif used > limit:
        action = "over the limit: migration or business review required"
    elif near:
        action = ("above the compaction trigger: review capacity --input change.json; "
                  + ("explicit archive_decisions can move selected v6 decisions"
                     if schema in p.ARCHIVE_SCHEMAS else "review migrate --to-latest"))
    else:
        action = "none"
    if next_save_cycle is None:
        next_save_cycle = {"status": "not_computed",
                           "reason": next_cycle_reason or "not modelled"}
    return {"committed": committed, "replayed": replayed, "used_bytes": used,
            "limit_bytes": limit, "headroom_bytes": limit - used, "delta_bytes": after_bytes - before_bytes,
            "trigger_bytes": trigger, "target_bytes": target, "near_limit": near,
            "recommended_action": action, "object_store_new_bytes": object_store_new_bytes,
            "archived_segments": archived_segments,
            "next_save_cycle_estimate": next_save_cycle}


def _record_field_bytes(record, field):
    value = record.get(field)
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _reference_kind(value):
    """A protocol object reference is provable; a plain path is only a pointer."""
    if not isinstance(value, str):
        return "not_a_reference"
    if re.match(r"^objects/", value) or ".relay/objects/" in value:
        return "protocol_object_reference"
    if re.fullmatch(r"[0-9a-f]{64}", value):
        return "content_digest"
    return "plain_path_reference"


def _bound_object(root, path, project_id):
    """Protocol identity, format and project binding via the owned storage checks."""
    try:
        relative = path.relative_to(fs.child(root, ".relay"))
        name = "/".join(relative.parts)
        match = _OBJECT_NAME.fullmatch(name)
        if not match or match["shard"] != match["sha"][:2] or match["ext"] != "json":
            return False
        # fs.child/read_bytes validate every ancestor, links and read races.
        checked_path = fs.child(root, ".relay", *relative.parts, exists=True)
        budget = obs.Budget()
        if relative.parts[1] == "index":
            obs.read_index(root, project_id, match["type"], match["sha"], budget)
        elif relative.parts[1] == "manifest":
            obs.read_manifest_object(root, project_id, match["sha"], budget)
        else:
            record_type = relative.parts[1]
            obs.require_record_type(record_type)
            raw = obs._read_hashed(checked_path, match["sha"], budget,
                                   RELAY_OBJECT_SCHEMA_INVALID, "reference object")
            envelope = obs._envelope(raw, project_id, record_type, "reference object")
            obs.record_id_of(envelope["payload"], RELAY_OBJECT_SCHEMA_INVALID, "reference object")
            if obs.canonical(envelope).encode("utf-8") != raw:
                return False
        return True
    except (RelayError, fs.Error, OSError, ValueError, KeyError, UnicodeError):
        return False


def _grade_reference(root, value, project_id=None):
    """Assurance of one evidence ref; plain path behavior is unchanged."""
    kind = _reference_kind(value)
    relay = root / ".relay"
    if kind in ("protocol_object_reference", "content_digest"):
        if project_id is None:
            try:
                project_id = read_envelope(root)[3]["project_id"]
            except (RelayError, p.Invalid, fs.Error, OSError, ValueError):
                return "claimed"
        if kind == "protocol_object_reference":
            candidate = Path(value)
            if ".." in candidate.parts:
                return "claimed"
            if value.startswith("objects/"):
                candidate = relay / candidate
            elif value.startswith(".relay/"):
                candidate = root / candidate
            elif not candidate.is_absolute():
                return "claimed"
            return "ref_bound" if _bound_object(root, candidate, project_id) else "claimed"
        matches = sorted((relay / "objects").glob(f"*/{value[:2]}/{value}.*")) + \
            sorted((relay / "objects").glob(f"index/*/{value[:2]}/{value}.*"))
        return "ref_bound" if any(_bound_object(root, path, project_id) for path in matches) else "claimed"
    if kind != "plain_path_reference" or "\n" in value or len(value) > 1024:
        return "claimed"
    # `a.md; b/manifest.json` names several files; every one of them must exist.
    parts = [part.strip() for part in value.split(";")]
    return "ref_resolved" if all(_path_exists(root, part) for part in parts) else "claimed"


def _path_exists(root, value):
    # A pointer such as `tests/test_x.py:12` or `REPORT.md#summary` names a file.
    target = re.sub(r"(#.*|:\d+(:\d+)?)$", "", value)
    candidate = Path(target)
    if not target or candidate.is_absolute() or ".." in candidate.parts:
        return False
    try:
        resolved = (root / candidate).resolve()
        resolved.relative_to(root.resolve())
        return resolved.exists()
    except (OSError, ValueError):
        return False


def grade_references(root, state, project_id=None, task=None):
    """Per-evidence assurance for the shared verification judgement."""
    records = state.get("evidence") if isinstance(state, dict) else None
    if not isinstance(records, list):
        return {}
    return {record["id"]: _grade_reference(root, record.get("ref"), project_id)
            for record in records if isinstance(record, dict) and "id" in record
            and (task is None or record["task_id"] == task)}


def _long_record_hints(state, threshold):
    """Non-blocking, byte-based hints; never truncates or rewrites content.

    `result` on an evidence record is an enum and is intentionally not treated
    as prose.  The report locates the collection, record id and field and never
    echoes the value, so a large note is not duplicated into the report.
    """
    hints, external = [], []
    for collection, fields in LONG_RECORD_FIELDS.items():
        rows = state.get(collection)
        if isinstance(rows, dict):
            external.append({"collection": collection,
                             "reason": "collection is externalised; it does not grow CURRENT.md"})
            continue
        for record in rows or []:
            if not isinstance(record, dict):
                continue
            base = {"collection": collection, "id": record.get("id")}
            for field in fields:
                size = _record_field_bytes(record, field)
                if size >= threshold:
                    hints.append({**base, "field": field, "bytes": size,
                                  "recommended": "keep a pointer here and put the detail in an evidence root"})
            total = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
            if total >= threshold:
                hints.append({**base, "field": "(record)", "bytes": total,
                              "recommended": "split the record or reference an evidence root"})
    references = [{"id": record.get("id"), "kind": _reference_kind(record.get("ref"))}
                  for record in (state.get("evidence") or [])
                  if isinstance(record, dict)]
    return {"threshold_bytes": threshold, "count": len(hints), "hints": hints,
            "external_collections": external, "references": references}


def _patch_preview(root, args, lines, body, meta, stub, patch):
    """Read-only preview of a typed patch, reusing the commit's planner.

    Never creates a lock, lease, object, receipt or history file and never
    changes CURRENT.md.  The real commit rereads and revalidates under the lock.
    """
    schema = meta["schema"]
    limit, _trigger, _target = p.budget(schema)
    writer = getattr(args, "writer", None) or "preview-writer"
    lease_minutes = getattr(args, "lease_minutes", None)
    lease_minutes = 30 if lease_minutes is None else lease_minutes
    p.require(0 < lease_minutes <= 1440, "lease must be 1 to 1440 minutes")
    p.identifier(writer)
    standalone = not args.cycle and "prune" not in patch and (args.acquire or not lease_active(meta))
    if (standalone or lease_active(meta)) and "prune" not in patch and args.writer and args.expected_revision is not None:
        identity = argparse.Namespace(**vars(args))
        identity.command, identity.acquire = "save", standalone
        key, digest = _operation_identity(identity, patch)
        receipts = stub["operations"] + _archive_chain(root, stub, meta)
        prior = next((r for r in receipts if r["id"] == key), None)
        if prior:
            p.require(prior["hash"] == digest, "operation ID reused with different input")
            return {"mode": "save-acquire" if standalone else "save", "replayed": True, "commands": [], "read_only": True,
                    "current_revision": int(meta["revision"]), "revision": prior["revision"],
                    "created_files": False, "would_fit": True, "would_commit": False}
    if getattr(args, "expected_revision", None) is not None:
        p.require(args.expected_revision == int(meta["revision"]),
                  f"revision conflict; current_revision={meta['revision']}")
    operation_id = getattr(args, "operation_id", None)
    full = copy.deepcopy(stub)
    resolver = relay_v4.make_target_resolver(root, meta["project_id"], stub)
    git = git_state.capture(root)
    if git.get("kind") == "error":
        return {"status": "unavailable", "reason": "Git inspection failed; preview refused"}
    md_patch = patch.get("markdown") if isinstance(patch, dict) else None
    markdown_records = None
    if schema in p.MARKDOWN_SCHEMAS:
        markdown_records = relay_v4.collect_markdown(stub, root, meta["project_id"])
    # A modelled resume renders the Markdown as it is; the patch applies later.
    resume_markdown = markdown_records
    if md_patch is not None:
        p.require(schema in p.MARKDOWN_SCHEMAS, "markdown changes require a v5 document (or v6)")
        markdown_records, _change = p.merge_markdown(markdown_records, md_patch)
    apply_patch = ({key: value for key, value in patch.items() if key != "markdown"}
                   if md_patch is not None else patch)
    if isinstance(apply_patch, dict) and "prune" in apply_patch:
        p.require(set(apply_patch) == {"prune", "project"},
                  "prune input must contain exactly prune and project")
        p.require(apply_patch["prune"].get("target_revision") == int(meta["revision"]),
                  "prune target revision does not match current revision")
    stamp = now()
    revision = int(meta["revision"])
    active = lease_active(meta)
    if active and meta["writer"] != writer:
        raise RelayError(RELAY_PREVIEW_LEASE_CONFLICT,
                         "another writer holds a live lease; no commit can be predicted")
    is_prune = isinstance(apply_patch, dict) and "prune" in apply_patch
    acquire = standalone or args.acquire
    if acquire:
        p.require(not is_prune, "--acquire previews save, not prune")
        p.require(not args.acquire or args.expected_revision == revision,
                  f"revision conflict; current_revision={revision}")
        old_git = baseline(meta)
        if old_git != git:
            p.require(getattr(args, "allow_drift", False), "Git drift detected; review before --allow-drift")
    elif not active and baseline(meta) != git and args.expected_revision is not None:
        p.require(args.allow_drift, "Git drift detected; review before --allow-drift")
    if (active or acquire) and not is_prune and (operation_id is None) and getattr(args, "writer", None) is not None and getattr(args, "expected_revision", None) is not None:
        identity_args = argparse.Namespace(**vars(args))
        identity_args.command = "save"
        identity_args.acquire = acquire
        operation_id, _hash = _operation_identity(identity_args, patch)
    def forecast_id(command, expected_revision, command_patch, fallback):
        if operation_id is not None or getattr(args, "writer", None) is None or getattr(args, "expected_revision", None) is None:
            return fallback
        identity_args = argparse.Namespace(**vars(args))
        identity_args.command = command
        identity_args.expected_revision = expected_revision
        return _operation_identity(identity_args, command_patch)[0]

    if acquire:
        if full["project"]["status"] == "paused":
            full["project"]["status"] = "active"
        model = _commit_model(meta, lines, body, full, "save", revision + 1,
                              operation_id or "preview-save", writer, lease_minutes, stamp,
                              patch=apply_patch, git=git, targets=resolver,
                              markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                              root=root)
        steps, mode, commands = [model], "save-acquire", ["save"]
    elif active:
        if is_prune:
            update = _commit_model(meta, lines, body, full, "update", revision + 1,
                                   operation_id or "preview-prune", writer, lease_minutes, stamp,
                                   patch=apply_patch, git=git, targets=resolver,
                                   markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                                   root=root)
            # A chained step starts from a document whose new objects were
            # only planned by the steps before it, never published.
            with obs.planned(update["plans"]):
                save = _commit_model(meta, lines, body, update["state"], "save", revision + 2,
                                     (operation_id + "-save") if operation_id else "preview-save",
                                     writer, lease_minutes, stamp, git=git, targets=resolver,
                                     markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                                     root=root)
            steps, mode, commands = [update, save], "update-save", ["update", "save"]
        else:
            model = _commit_model(meta, lines, body, full, "save", revision + 1,
                                  operation_id or "preview-save", writer, lease_minutes, stamp,
                                  patch=apply_patch, git=git, targets=resolver,
                                  markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                                  root=root)
            steps, mode, commands = [model], "save", ["save"]
    else:
        resume_op = ((operation_id + "-resume") if operation_id else
                     forecast_id("resume", revision, {}, "preview-resume"))
        first = _commit_model(meta, lines, body, full, "resume", revision + 1, resume_op,
                              writer, lease_minutes, stamp, git=git, targets=resolver,
                              markdown=resume_markdown, root=root)
        if is_prune:
            prune_op = (operation_id + "-prune") if operation_id else "preview-prune"
            with obs.planned(first["plans"]):
                update = _commit_model(meta, lines, body, first["state"], "update", revision + 2,
                                       prune_op, writer, lease_minutes, stamp, patch=apply_patch,
                                       git=git, targets=resolver,
                                       markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                                       root=root)
            save_op = ((operation_id + "-save") if operation_id else
                       forecast_id("save", revision + 2, {}, "preview-save"))
            with obs.planned(first["plans"] + update["plans"]):
                save = _commit_model(meta, lines, body, update["state"], "save", revision + 3,
                                     save_op, writer, lease_minutes, stamp, git=git,
                                     targets=resolver,
                                     markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                                     root=root)
            steps, mode, commands = [first, update, save], "cycle", ["resume", "update", "save"]
        else:
            save_op = ((operation_id + "-save") if operation_id else
                       forecast_id("save", revision + 1, patch, "preview-save"))
            with obs.planned(first["plans"]):
                second = _commit_model(meta, lines, body, first["state"], "save", revision + 2,
                                       save_op, writer, lease_minutes, stamp, patch=apply_patch,
                                       git=git, targets=resolver,
                                       markdown=markdown_records if schema in p.MARKDOWN_SCHEMAS else None,
                                       root=root)
            steps, mode, commands = [first, second], "cycle", ["resume", "save"]
    summaries = [_step_summary(step, limit) for step in steps]
    final_bytes = summaries[-1]["candidate_bytes"]
    drift = baseline(meta) != git
    result = {"status": "modelled", "mode": mode, "replayed": False,
              "estimate_only": args.writer is None or args.expected_revision is None,
              "preconditions_met": bool(args.writer and args.expected_revision is not None
                                        and (not drift or args.allow_drift or active)),
              "drift": drift, "commands": commands, "schema": schema,
              "revision": revision, "steps": summaries, "final_candidate_bytes": final_bytes,
              "final_headroom_bytes": limit - final_bytes,
              "would_fit": all(step["would_fit"] for step in summaries),
              "would_compact": any(step["would_compact"] for step in summaries),
              "model": {"writer": writer, "operation_ids": [step["operation_id"] for step in summaries],
                        "lease_minutes": lease_minutes, "clock": iso(stamp),
                        "patch_fields": sorted(patch) if isinstance(patch, dict) else []},
              "assumptions": ["the typed patch is applied on its designated commit",
                              "the preview models the same receipt, lease and derived view as a commit"],
              "invalidated_by": ["a concurrent commit changing the revision",
                                 "a different lease state at commit time",
                                 "business content added outside the patch"],
              "read_only": True, "created_files": False, "recheck_on_apply": True}
    if isinstance(patch, dict) and "project" in patch:
        next_step = patch["project"].get("next_step")
        if isinstance(next_step, str):
            result["next_step_bytes"] = len(next_step.encode("utf-8"))
    if isinstance(patch, dict) and "prune" in patch:
        prune_spec = patch["prune"]
        result["prune"] = {key: len(prune_spec.get(key, []))
                           for key in ("task_ids", "blocker_ids", "evidence_ids", "decision_ids")}
    if result["would_fit"]:
        try:
            nxt = _next_save_cycle(lines, body, steps[-1]["state"], meta, schema,
                                   steps[-1]["revision"], writer=writer,
                                   lease_minutes=lease_minutes, stamp=stamp, cycle=args.cycle)
            result["next_save_cycle_estimate"] = nxt
            if not nxt["would_fit"] or nxt["end_headroom_bytes"] < 0:
                result["recommended_action"] = (
                    "this save fits, but the next modelled write does not; "
                    "review capacity --input change.json and explicit archival first")
        except (RelayError, p.Invalid, fs.Error, OSError, ValueError, KeyError) as exc:
            result["next_save_cycle_estimate"] = {
                "status": "not_computed",
                "reason": exc.code if isinstance(exc, RelayError) else "model unavailable"}
    return result


def capacity_view(args, root):
    """Read-only capacity: current file, object store and the next commit."""
    path = fs.child(root, ".relay", "CURRENT.md")
    if not path.exists():
        return {"exists": False, "verification": "UNVERIFIED"}
    document, lines, body, meta, stub, _matches = read_envelope(root)
    size = len(document.encode("utf-8"))
    limit, trigger, target = p.budget(meta["schema"])
    stats = obs.store_stats(root)
    result = {"exists": True, "schema": meta["schema"], "revision": int(meta["revision"]),
              "current": {"bytes": size, "limit_bytes": limit,
                          "protocol_max_bytes": p.MAX_BYTES,
                          "headroom_bytes": limit - size,
                          "trigger_bytes": trigger, "target_bytes": target,
                          "ratio": round(size / limit, 4),
                          "sections": _capacity_sections(document, body)},
              "objects": {"files": stats["files"], "bytes": stats["bytes"],
                          "soft_quota_bytes": obs.OBJECT_SOFT_QUOTA_BYTES,
                          "hard_quota_bytes": obs.OBJECT_HARD_QUOTA_BYTES,
                          "disk_free_bytes": obs.disk_free(root),
                          "reserve_bytes": obs.DISK_RESERVE_BYTES},
              "garbage_collection": "never automatic"}
    threshold = getattr(args, "long_record_threshold", None)
    if threshold is None:
        threshold = LONG_RECORD_HINT_BYTES
    if stub is not None:
        result["long_records"] = _long_record_hints(stub, threshold)
        extension_limit = getattr(args, "extension_limit", 10)
        p.require(1 <= extension_limit <= 100, "--extension-limit must be 1 to 100")
        result["extensions"] = _extension_governance(stub, meta["schema"], extension_limit)
        collections = _collection_occupancy(body, size)
        result["current"]["collections"] = collections
        state = (relay_v4.expand(stub, root, meta["project_id"])
                 if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS else stub)
        result["decision_archival"] = _decision_candidates(state)
        result["decision_archival"]["supported"] = meta["schema"] in p.ARCHIVE_SCHEMAS
        archive_entries = (relay_v4.archive_entries(root, meta["project_id"], stub["archive"], obs.Budget())
                           if meta["schema"] in p.ARCHIVE_SCHEMAS else [])
        result["cold_archive"] = {"count": len(archive_entries),
                                  "object_bytes": sum(row["object_bytes"] for row in archive_entries)}
        result["archived_decisions"] = _archived_decisions(root, meta, stub, state)
        largest = []
        for name in (*p.COLLECTIONS, "corrections"):
            for record in stub.get(name, []) if isinstance(stub.get(name), list) else []:
                largest.append({"collection": name, "id": record["id"],
                                "bytes": len(json.dumps(record, ensure_ascii=False,
                                                       separators=(",", ":")).encode("utf-8"))})
        result["largest_records"] = sorted(largest, key=lambda row: (-row["bytes"], row["id"]))[:10]
        result["recommended_action"] = _capacity_advice(meta["schema"], collections, result["decision_archival"])
        result["collection_hints"] = ([{"collection": "decisions", "ratio": collections["decisions"]["ratio"],
                                       "reason": "decisions exceed 40% of CURRENT; keep concise conclusions and evidence pointers"}]
                                     if collections["decisions"]["ratio"] > 0.4 else [])
    p.require(not (args.acquire and args.cycle), "choose --cycle or --acquire")
    patch = input_patch(args) if getattr(args, "input", None) else ({} if getattr(args, "acquire", False) else None)
    if patch is not None:
        p.require(isinstance(patch, dict), "change must be an object")
        p.require(_matches, "derived view conflict")
        p.require(stub is not None, "v1 is read-only; migrate before previewing a patch")
        result["patch_preview"] = _patch_preview(root, args, lines, body, meta, stub, patch)
    if patch is None and all(value is not None for value in (getattr(args, "writer", None),
                                                             getattr(args, "expected_revision", None))):
        # Model the selected next write so that the predicted byte
        # count is the one the commit will actually produce.  The dry run runs the
        # same planning code as the commit, so with identical arguments the two
        # byte counts are equal rather than merely close.
        preview_args = argparse.Namespace(**vars(args))
        preview_args.command = "resume" if args.cycle else "save"
        preview_args.acquire = not args.cycle
        preview_args.input = None
        preview_args.no_auto_compact = False
        preview = mutate(preview_args, root, dry_run=True)
        replayed = bool(preview.get("replayed"))
        candidate_revision = int(meta["revision"]) if replayed else int(meta["revision"]) + 1
        model = {"operation_id": preview["operation_id"],
                 "writer": getattr(args, "writer", None),
                 "lease_minutes": getattr(args, "lease_minutes", None),
                 "revision": candidate_revision,
                 "revision_digits": len(str(candidate_revision)),
                 "operation_receipt_bytes": (0 if replayed else _receipt_bytes(
                     preview["operation_id"], candidate_revision))}
        result["next_commit"] = {"estimate_only": False,
                                 "excludes_new_operation_metadata": False,
                                 "modelled": False, "models": "resume" if args.cycle else "save-acquire",
                                 "candidate_bytes": preview.get("candidate_bytes", size),
                                 "replayed": replayed,
                                 "ungoverned_candidate_bytes":
                                     preview.get("ungoverned_candidate_bytes"),
                                 "schema": preview.get("schema"),
                                 "objects": preview.get("objects", {}),
                                 "would_compact": bool(preview.get("archived_segments")),
                                 "archived_segments": preview.get("archived_segments"),
                                 "model": model,
                                 "would_fit": preview.get("would_fit", size <= limit if replayed else False)}
    elif stub is None:
        result["next_commit"] = {"estimate_only": True, "unavailable": "v1 is read-only",
                                 "excludes_new_operation_metadata": True,
                                 "modelled": False, "would_fit": None}
    else:
        result["next_commit"] = _modelled_next_commit(lines, body, stub, meta)
        result["next_commit"]["estimate_only"] = True
        result["next_commit"]["excludes_new_operation_metadata"] = False
    if stub is not None:
        try:
            result["growth"] = _growth_report(root, meta, lines, body, stub)
        except (RelayError, p.Invalid, fs.Error, OSError, ValueError, KeyError) as exc:
            # Invalid messages carry no input values, so they are safe to name.
            detail = (exc.code if isinstance(exc, RelayError)
                      else "growth model unavailable: " + str(exc) if isinstance(exc, p.Invalid)
                      else "growth model unavailable")
            result["growth"] = {"error": detail}
    scan(json.dumps(result, ensure_ascii=False), enforce_limit=False)
    return result


def integrity_check(root, meta, stub, enabled, state=None):
    """A full object read is only performed when it is explicitly requested."""
    if not enabled:
        return {"checked": False, "state": "not_checked", "reason": "integrity_not_checked",
                "applicable": meta["schema"] in relay_v4.EXTERNAL_SCHEMAS,
                "objects_checked": 0, "verified": False}
    result = relay_v4.object_integrity(root, meta["project_id"], stub, meta["schema"])
    if _archive_info(root, stub, meta)["integrity"] == "invalid":
        result.update(state="degraded", verified=False, applicable=True, checked=True,
                      reason="receipt archive integrity check failed")
    return result


def markdown_view(args, root):
    """Read-only: the exact custom Markdown text of a document (v4 or v5).

    For a v5 document the text is reconstructed byte for byte from the bound,
    content-addressed objects, so externalising it never loses a byte and never
    silently drops a section.  Checksums are reported so the restored text can
    be verified without trusting this output.
    """
    document, _lines, _body, meta, stub, matches = read_envelope(root)
    p.require(stub is not None, "v1 is read-only; migrate before reading markdown")
    p.require(matches, "derived view conflict; review direct edits before reading markdown")
    selector = getattr(args, "section", None)
    if meta["schema"] not in p.MARKDOWN_SCHEMAS:
        p.require(selector is None, "sections are addressable only on a v5 or v6 document")
        text = relay_v4.resolve_markdown(document, root)
        return {"schema": meta["schema"], "revision": int(meta["revision"]),
                "external": False, "count": 0, "sections": [],
                "bytes": len(text.encode("utf-8")),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "text": text}
    records = relay_v4.collect_markdown(stub, root, meta["project_id"])
    sections = [{"id": record["id"], "ordinal": record["ordinal"], "title": record["title"],
                 "bytes": record["bytes"], "sha256": record["sha256"]} for record in records]
    if selector is not None:
        p.identifier(selector)
        chosen = [record for record in records if record["id"] == selector]
        p.require(len(chosen) == 1, "unknown markdown section")
        record = chosen[0]
        return {"schema": meta["schema"], "revision": int(meta["revision"]),
                "external": True, "section": record["id"], "title": record["title"],
                "bytes": record["bytes"], "sha256": record["sha256"], "text": record["content"]}
    text = p.join_markdown(records)
    return {"schema": meta["schema"], "revision": int(meta["revision"]),
            "external": True, "sections": sections, "count": len(sections),
            "bytes": len(text.encode("utf-8")),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "provenance": (stub.get("extensions", {}) or {}).get("external_markdown"),
            "provenance_meaning": {
                "source_revision": "the revision the text was FIRST externalised from; it is not the revision of the last content change",
                "content_identity": ["bytes", "sha256", "sections"],
                "freshness_rule": "compare sha256/bytes with the bound sections; source_revision alone never proves the text is stale"},
            "text": text}


def _check_task(root, meta, state, task):
    if task is not None and not any(t["id"] == task for t in state["tasks"]):
        if meta["schema"] in p.ARCHIVE_SCHEMAS and any(
                r["collection"] == "tasks" and r["record_id"] == task
                for r in relay_v4.collect_archive(state, root, meta["project_id"])):
            raise p.Invalid("task archived; use archive --id")
        raise p.Invalid("task not found")


def coverage_view(args, root):
    """Read-only evidence x acceptance-condition matrix.

    The current environment is captured here, exactly once, and compared with
    the recorded baseline.  Covered (L3) and verified (L4) stay orthogonal: a
    stale baseline never erases coverage and a complete coverage never stands
    in for a baseline check.
    """
    document, lines, body, meta, stub, matches = read_envelope(root)
    p.require(stub is not None, "v1 is read-only; migrate before coverage")
    p.require(matches, "derived view conflict; review direct edits before reading coverage")
    observed = capture_baseline(root)
    block = baseline_block(meta, observed)
    state = (relay_v4.expand(stub, root, meta["project_id"])
             if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS else stub)
    _check_task(root, meta, state, args.task)
    content_sha = hashlib.sha256(document.encode("utf-8")).hexdigest()
    result = relay_v4.coverage(state, meta["project_id"], getattr(args, "task", None),
                               getattr(args, "limit", None) or 20,
                               baseline=observed["baseline"],
                               current_sha256=content_sha,
                               cursor=getattr(args, "acceptance_cursor", None),
                               evidence_offset=args.evidence_offset,
                               revision=meta["revision"], schema_version=meta["schema"],
                               integrity=integrity_check(root, meta, stub,
                                                         bool(getattr(args, "verify_integrity",
                                                                  False)), state),
                               flags={"acknowledge_external":
                                      bool(getattr(args, "acknowledge_external", False)),
                                      "evidence_assurance": grade_references(root, state, meta["project_id"], args.task)},
                               block=block)
    # The CLI contributes only its own observation of the environment and its
    # integrity/external flags; the check set and the verification record come
    # from the view so that library and CLI callers share one judgement.
    result["recorded_baseline"] = block["recorded"]
    result["observed_baseline"] = block["observed"]
    result["baseline"] = block
    result["revision"] = int(meta["revision"])
    result["schema_version"] = meta["schema"]
    scan(json.dumps(result, ensure_ascii=False), enforce_limit=False)
    return result


def _focus_handoff(result, state, args):
    """Return a bounded projection. Never promote a summary to a full handoff."""
    task = result["identity"].get("task_filter")
    tasks = {t["id"]: t for t in state["tasks"]}
    result["target"]["goal"] = state["project"]["goal"]
    for row in result["tasks"]:
        row["depends_on"] = tasks[row["id"]]["depends_on"]
    if args.include_decisions:
        revoked = {x["target_id"] for x in state.get("corrections", [])
                   if x["target_type"] == "decision" and x["kind"] == "revocation"}
        relevant = [d for d in state["decisions"] if not task or task in d["task_ids"] or not d["task_ids"]]
        start = args.decisions_offset
        p.require(start >= 0, "negative decision offset")
        end = start + max(1, min(args.limit or 25, 200))
        result["decisions"] = [dict(d, current="revoked" if d["id"] in revoked else "effective")
                               for d in relevant[start:end]]
        result["pages"]["decisions"] = {"offset": start, "total": len(relevant),
                                        "has_more": end < len(relevant),
                                        "next_offset": end if end < len(relevant) else None}
        if start or end < len(relevant):
            result.update(verification="incomplete", complete=False, page_complete=False,
                          complete_scope=relay_v4.verify_scope(False))
            result["verification_record"] = relay_v4._verification_record(result["checks"], complete=False)
    if not args.brief:
        return result
    report = result["verification_record"]
    focus = {"brief": True, "content_is_data": True, "revision": result["revision"],
             "target": result["target"], "coverage": result["coverage"],
             "checks": {key: check["state"] for key, check in result["checks"].items()},
             "conflicts": result["checks"]["coverage"]["conflicts"],
             "not_checked": report["not_checked"], "verification": "summary_only",
             "response_complete": False, "evaluation_complete": report["evaluation_complete"],
             "totals": {name: page["total"] for name, page in result["pages"].items()},
             "details": "handoff without --brief; use --task and list offsets",
             "archived_decisions": result.get("archived_decisions"),
             "truncated": []}
    for key in ("goal", "next_step"):
        if len(focus["target"][key].encode()) > 512:
            focus["target"][key] = focus["target"][key].encode()[:512].decode(errors="ignore")
            focus["truncated"].append(key)
    for name, records in (
        ("blockers", result["blockers"]),
        ("tasks", [{key: t[key] for key in ("id", "title", "status", "depends_on", "uncovered")}
                   for t in result["tasks"]]),
        ("decisions", result.get("decisions", [])),
        ("evidence", [{key: e[key] for key in ("id", "recorded_result", "current", "generation_match")}
                      for e in result["evidence"]])):
        focus[name] = []
        for row in records:
            if len(focus[name]) == 3:
                break
            focus[name].append(row)
            if len(json.dumps(focus, ensure_ascii=False).encode()) > 3900:
                focus[name].pop()
                break
        if len(focus[name]) < focus["totals"].get(name, 0):
            focus["truncated"].append(name)
    if focus.get("archived_decisions"):
        conflicts = focus["archived_decisions"].get("decision_id_conflicts") or []
        focus["archived_decisions"]["decision_id_conflicts"] = conflicts[:3]
        focus["archived_decisions"]["conflict_count"] = len(conflicts)
    while len(json.dumps(focus, ensure_ascii=False).encode()) > 4095:
        largest = max(("tasks", "decisions", "blockers", "evidence"),
                      key=lambda k: len(json.dumps(focus[k], ensure_ascii=False).encode()))
        if not focus[largest]:
            break
        focus[largest].pop()
        if largest not in focus["truncated"]:
            focus["truncated"].append(largest)
    return focus


def handoff_view(args, root):
    """Read-only derived handoff; missing references fail, never succeed.

    Verification is derived from explicit checks.  A matching Git identity is a
    baseline check, never proof that an external reference, a seal, a test suite
    or a provider call was re-verified.
    """
    document, lines, body, meta, stub, matches = read_envelope(root)
    p.require(stub is not None, "v1 is read-only; migrate before a handoff")
    p.require(matches, "derived view conflict; review direct edits before a handoff")
    observed = capture_baseline(root)
    block = baseline_block(meta, observed)
    requested = getattr(args, "cursor", None)
    # One named refusal for every way a stale cursor can be detected: a token
    # minted for another document, for another revision, or for no page at all.
    page_error = RelayError(RELAY_PAGE_CURSOR_STALE, "acceptance cursor is stale for this document")
    try:
        relay_v4.check_page_cursor(requested, {"revision": int(meta["revision"]),
                                               "current_sha256":
                                                   hashlib.sha256(document.encode("utf-8")).hexdigest(),
                                               "schema_version": meta["schema"],
                                               "task_filter": getattr(args, "task", None)},
                                  meta["revision"], expected=None)
    except RelayError as exc:
        raise page_error from exc
    state = (relay_v4.expand(stub, root, meta["project_id"])
             if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS else stub)
    current = hashlib.sha256(document.encode("utf-8")).hexdigest()
    args.task = getattr(args, "task", None)
    _check_task(root, meta, state, args.task)
    try:
        result = relay_v4.handoff(
            state, meta, meta["project_id"], current,
            getattr(args, "task", None),
            getattr(args, "limit", None) or 25,
            getattr(args, "offset", None) or 0,
            baseline=observed["baseline"],
            uncovered_offset=getattr(args, "uncovered_offset", None),
            uncovered_limit=getattr(args, "uncovered_limit", None),
            cursor=getattr(args, "cursor", None),
            tasks_offset=getattr(args, "tasks_offset", None),
            evidence_offset=getattr(args, "evidence_offset", None),
            blockers_offset=getattr(args, "blockers_offset", None),
            evidence_limit=getattr(args, "evidence_limit", None),
            blockers_limit=getattr(args, "blockers_limit", None),
            integrity=integrity_check(root, meta, stub,
                                      bool(getattr(args, "verify_integrity", False)),
                                      state),
            flags={"acknowledge_external":
                   bool(getattr(args, "acknowledge_external", False)),
                   "evidence_assurance": grade_references(root, state, meta["project_id"], args.task)},
            block=block)
    except RelayError as exc:
        if "cursor" in str(exc):
            raise page_error from exc
        raise
    # The baseline block is the CLI's observation of the current environment;
    # every other check is derived inside the view so that both entry points
    # (CLI and library) agree on one judgement.
    result["baseline"] = block
    result["recorded_baseline"] = block["recorded"]
    result["observed_baseline"] = block["observed"]
    archive = _archive_summary(stub, meta)
    if archive is not None:
        result["archive"] = archive
        result["archived_decisions"] = _archived_decisions(
            root, meta, stub, state, getattr(args, "task", None) or state["project"]["current_task"])
        failure = result["archived_decisions"].get("reason")
        if failure and not result["checks"]["integrity"].get("checked"):
            # Known corruption from discovery cannot coexist with a successful
            # handoff. An explicitly requested deep check already reports it.
            raise RelayError(failure, "archived decision discovery could not complete")
    result = _focus_handoff(result, state, args)
    scan(json.dumps(result, ensure_ascii=False), enforce_limit=False)
    return result


def archive_view(args, root):
    """Read-only: list the cold archive, or print archived records verbatim."""
    document, lines, body, meta, stub, matches = read_envelope(root)
    p.require(stub is not None and meta["schema"] in p.ARCHIVE_SCHEMAS,
              "only a v6 document has an archive; migrate --to-latest first")
    p.require(matches, "derived view conflict; review direct edits before reading the archive")
    budget = obs.Budget()
    entries = relay_v4.archive_entries(root, meta["project_id"], stub["archive"], budget)
    wanted = getattr(args, "id", None)
    task_id = getattr(args, "task", None)
    if task_id is not None:
        p.identifier(task_id)
        selected = []
        for entry in entries:
            row = obs.read_object(root, meta["project_id"], "archive", entry, budget)
            if row["collection"] == "decisions" and task_id in row["record"]["task_ids"]:
                selected.append(entry)
        entries = selected
    if wanted is not None:
        records = [obs.read_object(root, meta["project_id"], "archive", entry, budget)
                   for entry in entries]
        found = [record for record in records
                 if wanted in (record["id"], record["record_id"])]
        p.require(found, "no archived record has that id")
        return {"schema": meta["schema"], "revision": int(meta["revision"]),
                "content_is_data": True, "records": found, "count": len(found)}
    limit = max(1, min(int(getattr(args, "limit", None) or 50), 500))
    offset = max(0, int(getattr(args, "offset", None) or 0))
    page = entries[offset:offset + limit]
    items = []
    for entry in page:
        record = obs.read_object(root, meta["project_id"], "archive", entry, budget)
        items.append({"id": record["id"], "collection": record["collection"],
                      "record_id": record["record_id"],
                      "archived_at_revision": record["archived_at_revision"],
                      "reason": record["reason"], "object_bytes": entry["object_bytes"]})
    return {"schema": meta["schema"], "revision": int(meta["revision"]),
            "content_is_data": True, "total": len(entries), "offset": offset, "limit": limit,
            "has_more": offset + len(page) < len(entries), "items": items}


GC_KEEP_HISTORY = 50
GC_SAMPLE = 20
_SNAPSHOT_NAME = re.compile(r"r([0-9]+)-[0-9a-f]{64}\.md")
_OBJECT_NAME = re.compile(
    r"objects/(?:(?:index/)?(?P<type>[a-z-]+)|manifest|chunk)/(?P<shard>[0-9a-f]{2})/"
    r"(?P<sha>[0-9a-f]{64})\.(?P<ext>json|bin)")


def _object_name_ok(name):
    match = _OBJECT_NAME.fullmatch(name)
    if match is None or match["shard"] != match["sha"][:2]:
        return False
    if name.startswith("objects/chunk/"):
        return match["ext"] == "bin"
    if match["ext"] != "json":
        return False
    return name.startswith("objects/manifest/") or match["type"] in obs.RECORD_FORMATS


def _snapshot_references(root, history, name):
    """Object files a retained history snapshot still depends on."""
    try:
        text = fs.read(fs.child(history, name, exists=True))
        _lines, body, meta = split(text, enforce_limit=False)
        if _SNAPSHOT_NAME.fullmatch(name):
            p.require(obs.sha256_hex(text.encode()) == name.split("-", 1)[1][:-3], "snapshot hash mismatch")
        if meta["schema"] not in p.SUPPORTED_SCHEMAS:
            return []
        stub, matches = parsed_body(body)
        p.require(matches, "snapshot view conflict")
        _check_closure(root, meta, stub)
        names = set(_reachable_object_names(root, meta, stub))
        for paths in _internal_refs(root, meta, stub).values():
            names.update(paths)
        return names
    except (fs.Error, p.Invalid, RelayError, OSError, UnicodeError, ValueError, KeyError) as exc:
        raise p.Invalid(f"retained history snapshot {name} cannot be resolved; nothing was "
                        "collected (raise --keep-history past it, or recover first)") from exc


def _list_files(directory):
    """Regular files below directory as (relative name, bytes); links are reported apart."""
    files, foreign = [], []
    if not directory.is_dir() or directory.is_symlink():
        return files, foreign
    for current, directories, names in os.walk(directory, followlinks=False):
        for name in [d for d in directories if os.path.islink(os.path.join(current, d))]:
            foreign.append(os.path.relpath(os.path.join(current, name), directory))
        directories[:] = [d for d in directories if not os.path.islink(os.path.join(current, d))]
        for name in names:
            path = Path(current) / name
            relative = path.relative_to(directory).as_posix()
            info = path.lstat()
            if path.is_symlink() or not path.is_file() or info.st_nlink != 1:
                foreign.append(relative)
            else:
                files.append((relative, info.st_size))
    return sorted(files), sorted(foreign)


def _plan_gc(root, keep_history):
    """Read-only garbage-collection plan: unreachable objects and old snapshots.

    Receipt segments are never candidates.  An object survives when CURRENT or
    any retained snapshot reaches it, so ``recover --snapshot`` keeps working
    for every snapshot that is kept.
    """
    _document, _lines, _body, meta, stub, _matches = read_envelope(root)
    relay = fs.child(root, ".relay", exists=True)
    history = relay / "history"
    snapshots, foreign_history = _list_files(history)
    named = []
    for name, size in snapshots:
        match = _SNAPSHOT_NAME.fullmatch(name)
        if match is None:
            foreign_history.append(name)
        else:
            named.append((int(match[1]), name, size))
    named.sort(reverse=True)
    retained, expired = named[:keep_history], named[keep_history:]
    reachable = set(_reachable_object_names(root, meta, stub))
    p.require(_matches and stub is not None, "gc needs a valid structured document")
    for path in reachable:
        p.require(fs.child(relay, *path.split("/")).exists(), "1 reachable object file(s) are missing")
    _check_closure(root, meta, stub)
    for paths in _internal_refs(root, meta, stub).values():
        reachable.update(paths)
    current_reachable = len(reachable)
    for _revision, name, _size in retained:
        reachable.update(_snapshot_references(root, history, name))
    # Hand-named copies are never collected; what they still resolve stays too.
    unresolved = 0
    for name, _size in snapshots:
        if _SNAPSHOT_NAME.fullmatch(name) is None and name.endswith(".md"):
            try:
                reachable.update(_snapshot_references(root, history, name))
            except p.Invalid:
                unresolved += 1
    objects, foreign_objects = _list_files(relay / "objects")
    present = {f"objects/{name}" for name, _size in objects}
    missing = sorted(reachable - present)
    p.require(not missing, f"{len(missing)} reachable object file(s) are missing; run "
              "validate --verify-integrity before collecting anything")
    garbage, unrecognized = [], list(f"objects/{name}" for name in foreign_objects)
    for name, size in objects:
        full = f"objects/{name}"
        if not _object_name_ok(full):
            unrecognized.append(full)
        elif full not in reachable:
            garbage.append((full, size))
    blocked = None
    if unresolved:
        # Their references cannot be read, so no object is provably unreachable.
        blocked = (f"{unresolved} hand-named history file(s) cannot be parsed; no object is "
                   "collected until they are moved out of .relay/history")
        garbage = []
    receipts = len(_list_files(relay / ARCHIVE_DIR)[0])
    targets = [("history/" + name, size) for _, name, size in expired] + garbage
    identities = [(name, size, obs.sha256_hex(fs.read_bytes(fs.child(relay, *name.split("/")),
                                                          max_bytes=obs.OBJECT_MAX_BYTES)))
                  for name, size in targets]
    plan_id = p.digest([meta["project_id"], _document, keep_history, retained, identities])
    return {
        "meta": meta, "expired": expired, "garbage": garbage, "targets": targets,
        "report": {"plan_id": plan_id,
            "schema": meta["schema"], "revision": int(meta["revision"]),
            "keep_history": keep_history,
            "history": {"total": len(named), "retained": len(retained),
                        "reclaimable": len(expired),
                        "reclaimable_bytes": sum(size for _r, _n, size in expired),
                        "oldest_retained_revision": retained[-1][0] if retained else None,
                        "sample": [name for _r, name, _s in expired[:GC_SAMPLE]],
                        "unrecognized": len(foreign_history),
                        "unrecognized_sample": sorted(foreign_history)[:GC_SAMPLE],
                        "unrecognized_unresolved": unresolved},
            "objects": {"total": len(objects), "reachable_from_current": current_reachable,
                        "reachable": len(reachable), "reclaimable": len(garbage),
                        "reclaimable_bytes": sum(size for _n, size in garbage),
                        "sample": [name for name, _s in garbage[:GC_SAMPLE]],
                        "unrecognized": sorted(unrecognized), "blocked": blocked},
            "receipt_segments": {"count": receipts, "policy": "never collected"},
        },
    }


def gc(args, root):
    """Explicit garbage collection; a preview unless --apply is given.

    --apply needs the live lease of --writer at --expected-revision and runs
    under the relay lock.  It never changes CURRENT.md, never touches receipt
    segments, unrecognized files or directories, and deletes only what the
    preview under the same lock names.
    """
    keep = args.keep_history
    p.require(isinstance(keep, int) and 1 <= keep <= 100000, "--keep-history must be 1 to 100000")
    if not args.apply:
        plan = _plan_gc(root, keep)
        p.require(args.offset >= 0 and 1 <= args.limit <= 200, "invalid gc page")
        end = args.offset + args.limit
        return {**plan["report"], "dry_run": True,
                "targets": plan["targets"][args.offset:end], "total": len(plan["targets"]),
                "next_offset": end if end < len(plan["targets"]) else None,
                "apply": f"gc --apply --keep-history {keep} --plan-id {plan['report']['plan_id']} "
                         "--writer <lease holder> --expected-revision <revision>"}
    p.require(args.writer is not None and args.expected_revision is not None,
              "gc --apply requires --writer and --expected-revision of the live lease")
    p.identifier(args.writer, "writer")
    fs.child(root, ".relay", "CURRENT.md", exists=True)
    with fs.locked(fs.child(root, ".relay", "CURRENT.md.lock")):
        plan = _plan_gc(root, keep)
        meta = plan["meta"]
        p.require(meta["schema"] in p.SUPPORTED_SCHEMAS,
                  "v1 is read-only; migrate before collecting garbage")
        p.require(int(meta["revision"]) == args.expected_revision, f"revision conflict; current_revision={meta['revision']}")
        p.require(meta["writer"] == args.writer and lease_active(meta),
                  f"missing, expired or conflicting lease; resume first; writer={meta['writer']}; lease_until={meta['lease_until']}")
        p.require(not plan["report"]["objects"]["blocked"], "unresolved retained history")
        p.require(args.plan_id == plan["report"]["plan_id"], "missing or changed gc plan; preview again")
        history = fs.child(root, ".relay", "history")
        for _revision, name, _size in plan["expired"]:
            fs.remove(fs.child(history, name, exists=True))
        for name, _size in plan["garbage"]:
            fs.remove(fs.child(root, ".relay", *name.split("/"), exists=True))
    report = plan["report"]
    return {**report, "dry_run": False,
            "deleted": {"history": report["history"]["reclaimable"],
                        "objects": report["objects"]["reclaimable"],
                        "bytes": report["history"]["reclaimable_bytes"]
                        + report["objects"]["reclaimable_bytes"]}}


def _archive_summary(stub, meta):
    if stub is None or meta["schema"] not in p.ARCHIVE_SCHEMAS:
        return None
    return {"count": stub["archive"]["count"], "index": stub["archive"]["index"],
            "read": "write_current.py archive --root <project> [--id <record id>]"}


def checked(document):
    scan(document)
    _, body, meta = split(document)
    if meta["schema"] in p.SUPPORTED_SCHEMAS:
        _, matches = parsed_body(body)
        p.require(matches, "generated view mismatch")
    return document


INIT_SCHEMAS = {"v2": p.SCHEMA_V2, "v6": p.SCHEMA_V6}


def initialize(args, root):
    project_id = args.project_id if args.project_id is not None else str(uuid.uuid4())
    p.identifier(project_id)
    schema = INIT_SCHEMAS[getattr(args, "schema", None) or "v6"]
    state = p.empty_state(args.name or "Project")
    current = fs.child(root, ".relay", "CURRENT.md")
    relay = fs.child(root, ".relay")
    current_git = git_state.capture(root)
    p.require(current_git["kind"] != "error", "Git inspection failed")
    plans = []
    body = p.render_body(state)
    if schema == p.SCHEMA_V6:
        # A new project starts on the latest schema directly: an empty object
        # store, an empty Markdown region and archive, and v6 receipt metadata.
        state["corrections"] = []
        state["extensions"]["compaction"] = {"schema": p.RECEIPT_SCHEMA, "head": None,
                                             "count": 0, "retained": p.receipt_keep(schema)}
        state, plans, texts = relay_v4.plan_full(state, root, project_id, markdown=[],
                                                 source_revision=0, archive=[])
        for text in texts:
            scan(text, enforce_limit=False)
        body = p.render_body(state, p.render_region(p.render_body(state),
                                                    p.render_markdown_stub([])))
    doc = checked(metadata([], {"schema": schema, "project_id": project_id, "revision": "0",
                  "updated_at": iso(now()), "writer": "null", "lease_until": "null", "status": "active",
                  **git_fields(current_git)}) + body)
    p.require(len(doc.encode()) <= p.budget(schema)[0], "initial document exceeds schema limit")
    relay.mkdir(mode=0o700, exist_ok=True)
    with fs.locked(fs.child(root, ".relay", "CURRENT.md.lock")):
        p.require(not current.exists(), "CURRENT.md already exists")
        for name in ("history", "inbox"):
            fs.child(root, ".relay", name).mkdir(mode=0o700, exist_ok=True)
        ignore = fs.child(root, ".relay", ".gitignore")
        if not ignore.exists():
            fs.atomic(ignore, "# Local by default. For v4+ transfer use export/verify; review protocol.md before intentional Git sharing.\n*\n")
        ignore_warning = []
        if current_git["kind"] == "git" and not git_state.runtime_ignored(root):
            ignore_warning.append("Review Git ignore rules: Relay runtime files may be shared")
        published = obs.publish(root, plans) if plans else {"warnings": []}
        warnings = ignore_warning + published["warnings"] + fs.atomic(current, doc)
    return {"revision": 0, "schema": schema, "warnings": warnings}


def _objects_info(root, meta, stub):
    """Object-store identity for status/capacity output (no writes)."""
    stats = obs.store_stats(root)
    evidence = stub.get("evidence") if isinstance(stub, dict) else None
    corrections = stub.get("corrections") if isinstance(stub, dict) else None
    return {"integrity": ("ok" if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS
                          else "not_configured"),
            "files": stats["files"], "bytes": stats["bytes"],
            "index": evidence.get("index") if isinstance(evidence, dict) else None,
            "corrections_index": corrections.get("index") if isinstance(corrections, dict) else None,
            "evidence_count": evidence.get("count") if isinstance(evidence, dict) else 0,
            "soft_quota_bytes": obs.OBJECT_SOFT_QUOTA_BYTES,
            "hard_quota_bytes": obs.OBJECT_HARD_QUOTA_BYTES,
            "disk_free_bytes": obs.disk_free(root),
            "reserve_bytes": obs.DISK_RESERVE_BYTES}


def _resolve_for_read(root, meta, stub, budget=None):
    """Resolve external objects; return (state, named_error).

    Resolving is itself a full read of every reachable object, so the caller
    receives the budget actually consumed and can report how many objects were
    checked instead of claiming an unknown.
    """
    if stub is None or meta["schema"] not in relay_v4.EXTERNAL_SCHEMAS:
        return stub, None
    budget = budget if budget is not None else obs.Budget()
    try:
        return relay_v4.expand(stub, root, meta["project_id"], budget), None
    except RelayError as exc:
        return stub, exc
    except (p.Invalid, fs.Error, OSError, UnicodeError, ValueError) as exc:
        return stub, RelayError(RELAY_OBJECT_SCHEMA_INVALID, "v4 state could not be resolved")


def _extension_governance(state, schema, limit=10):
    """Advisory metadata only; no values, files or archive targets are changed."""
    extensions = state.get("extensions", {})
    users = {key: value for key, value in extensions.items()
             if key not in p.MANAGED_EXTENSIONS and not key.startswith("migration")}
    shaped = {key: value for key, value in extensions.items()
              if isinstance(value, dict) and set(value) == {"archived", "archive_ref"}
              and value["archived"] is True and isinstance(value["archive_ref"], str)
              and bool(value["archive_ref"].strip())}
    referenced = {value["archive_ref"] for value in shaped.values()}
    candidates = sorted(key for key in shaped if key in users and key not in referenced)
    sizes = {key: len(json.dumps({key: value}, ensure_ascii=False).encode("utf-8"))
             for key, value in users.items()}
    result = {"largest": [{"key": key, "bytes": size} for key, size in
                           sorted(sizes.items(), key=lambda item: (-item[1], item[0]))[:limit]],
              "tombstones": {"count": len(candidates), "bytes": sum(sizes[key] for key in candidates),
                             "keys": candidates,
                             "dangling_keys": [key for key in candidates
                                               if shaped[key]["archive_ref"] not in extensions]},
              "preserve_keys": sorted(referenced & set(extensions)),
              "read_only": True,
              "note": "Keep referenced target keys; cold archive preserves only the tombstone, not external manifest contents."}
    if schema in p.ARCHIVE_SCHEMAS:
        result["archive_patch"] = {"extensions": {key: None for key in candidates}}
    else:
        result["recommendation"] = "migrate --to-latest before archiving extension keys; null is not archival on this schema"
    return result


def _progress_summary(state, baseline):
    """Counters share the completion/coverage judgement, never a new gate."""
    result = {"current_task": None, "current_task_uncovered": None,
              "uncovered_acceptance": None, "gap_count": None,
              "recent_evidence": [], "handoff_hint": "handoff (coverage and integrity details; brief is not a completion gate)"}
    if state is None:
        return result
    view = p.evidence_view(state, baseline)
    current_id = state["project"]["current_task"]
    uncovered = 0
    for task in state["tasks"]:
        count = sum(not row["covered"] for row in p.acceptance_coverage(state, task, view=view))
        uncovered += count
        if task["id"] == current_id:
            result["current_task"] = {"id": task["id"], "status": task["status"]}
            result["current_task_uncovered"] = count
    result["uncovered_acceptance"] = uncovered
    # A gap is an uncovered acceptance row, as in handoff.unverified.
    result["gap_count"] = uncovered
    records = sorted(enumerate(state["evidence"]), key=lambda pair: (datetime.fromisoformat(pair[1]["at"].replace("Z", "+00:00")), pair[0]))
    result["recent_evidence"] = [{"id": e["id"], "result": e["result"],
                                  "current": view["by_id"][e["id"]]["current"],
                                  "generation_match": view["by_id"][e["id"]]["generation_match"]}
                                 for _, e in records[-3:]]
    result["handoff_hint"] = "handoff" + (" --task " + current_id if current_id else "") + " --limit 5"
    result["archived_decisions_hint"] = "archive" + (" --task " + current_id if current_id else "")
    return result


def status(args, root):
    path = fs.child(root, ".relay", "CURRENT.md")
    if not path.exists():
        return {"exists": False, "verification": "UNVERIFIED"}
    doc, lines, body, meta, stub, matches = read_envelope(root)
    # One read-only baseline collection per command.  The captured environment is
    # the only source of "now"; the recorded baseline is compared against it and is
    # never promoted to a current check.
    observed = capture_baseline(root)
    block = baseline_block(meta, observed)
    git = observed["baseline"] if observed["state"] == BASELINE_OK else observed
    size = len(doc.encode("utf-8"))
    limit, trigger, target = p.budget(meta["schema"])
    archive = _archive_info(root, stub, meta)
    objects = ({"integrity": "ok" if meta["schema"] in p.EXTERNAL_SCHEMAS else "not_configured"}
               if getattr(args, "brief", False) else _objects_info(root, meta, stub))
    read_budget = obs.Budget()
    state, object_error = _resolve_for_read(root, meta, stub, read_budget)
    objects["objects_checked"] = (read_budget.files
                                  if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS else 0)
    resolved = state is not None and object_error is None
    if object_error is not None:
        objects["integrity"] = ("budget_exceeded"
                                if object_error.code == RELAY_VALIDATION_BUDGET_EXCEEDED
                                else "degraded")
    checks = {
        "baseline": {"checked": block["check"]["checked"], "state": block["check"]["state"],
                     "reason": block["check"]["reason"], "verified": block["check"]["verified"],
                     "applicable": True, "scope": block["check"]["scope"],
                     "does_not_cover": block["check"]["does_not_cover"]},
        "integrity": ({"checked": objects["integrity"] not in ("degraded", "budget_exceeded"),
                       "state": ("not_applicable" if meta["schema"] not in relay_v4.EXTERNAL_SCHEMAS
                                 else "verified" if objects["integrity"] == "ok" else
                                 "budget_exceeded" if objects["integrity"] == "budget_exceeded" else
                                 "degraded"),
                       "reason": None if objects["integrity"] in ("ok", "not_configured")
                                 else (object_error.code if object_error is not None
                                       else "RELAY_OBJECT_INTEGRITY_DEGRADED"),
                       "applicable": meta["schema"] in relay_v4.EXTERNAL_SCHEMAS,
                       "objects_checked": objects["objects_checked"],
                       "verified": (objects["integrity"] in ("ok", "not_configured")
                                     and archive["integrity"] != "invalid")}),
        "external": external_check(args),
    }
    result = {"exists": True, "schema": meta["schema"], "revision": int(meta["revision"]),
              "status": meta["status"], "writer": p.meta_value(meta["writer"]),
              "lease_until": p.meta_value(meta["lease_until"]),
              "lease_active": lease_active(meta), "git": git,
              "drift": block["check"]["state"] == CHECK_STALE,
              "verification": "CONFLICT" if not matches else
              "DEGRADED" if archive["integrity"] == "invalid" or objects["integrity"] == "degraded" else
              "UNVERIFIED" if (git["kind"] != "git" or objects["integrity"] == "budget_exceeded"
                               or object_error is not None) else "structurally_valid",
              "bytes": size, "near_limit": size >= trigger,
              "capacity": {"bytes": size, "max_bytes": p.MAX_BYTES,
                           "limit_bytes": limit, "ratio": round(size / p.MAX_BYTES, 4),
                           "limit_ratio": round(size / limit, 4),
                           "trigger_bytes": trigger, "target_bytes": target,
                           "observation_bytes": p.V4_OBSERVATION_BYTES,
                           "sections": _capacity_sections(doc, body)},
              "receipts": archive,
              "objects": objects,
              "objects_integrity": objects["integrity"],
              "archive_integrity": archive["integrity"],
              "current_receipts": archive["current"],
              "archived_receipts": archive["archived"],
              "document_valid": bool(matches),
              "migration_required": meta["schema"] not in p.SUPPORTED_SCHEMAS,
              "mapping_review_required": None,
              "mapping_review_reason": "mapping_state_unresolved",
              "requires_drift_review": block["check"]["state"] in (CHECK_STALE, CHECK_UNCHECKED),
              "git_check_status": observed["state"],
              "drift_check_status": block["check"]["state"],
              "capacity_status": "over_limit" if size > limit else
                                 "near_limit" if size >= trigger else "available",
              # Write readiness requires a *verified current* environment: an
              # unavailable capture or a stale comparison is not readiness.
              "write_ready": resolved and matches and block["check"]["verified"] and
                             archive["integrity"] != "invalid" and
                             objects["integrity"] not in ("degraded", "budget_exceeded") and
                             size <= limit,
              "warnings": []}
    result["baseline"] = block
    result["recorded_baseline"] = block["recorded"]
    result["observed_baseline"] = block["observed"]
    result["cold_payload_check"] = "not_checked" if meta["schema"] in p.ARCHIVE_SCHEMAS else "not_applicable"
    if getattr(args, "verify_integrity", False):
        checks["integrity"] = integrity_check(root, meta, stub, True, state)
        if meta["schema"] in p.ARCHIVE_SCHEMAS:
            result["cold_payload_check"] = checks["integrity"]["state"]
        if resolved and meta["schema"] in p.MARKDOWN_SCHEMAS:
            records = relay_v4.collect_markdown(stub, root, meta["project_id"])
            p.require(p.custom_region(body).replace("\r\n", "\n") == p.render_markdown_stub(records),
                      "custom Markdown stub mismatch")
    result["checks"] = checks
    checks["mapping"] = relay_v4._mapping_check(state) if resolved else {
        "state": "unknown", "verified": False, "checked": False}
    checks["receipts"] = {"state": archive["integrity"], "verified": archive["integrity"] != "invalid"}
    result["verification_record"] = relay_v4._verification_record(
        checks, complete=bool(matches), required=("baseline", "integrity", "mapping", "receipts"))
    result["verification"] = ("verified" if result["verification_record"]["verified"]
                              else "unverified")

    if object_error is not None:
        result["object_error"] = {"error": object_error.code, "message": object_error.detail}
    inbox = fs.child(root, ".relay", "inbox")
    result["pending_inbox"] = len(list(inbox.iterdir())) if inbox.exists() else 0
    archive_summary = _archive_summary(stub, meta)
    if archive_summary is not None:
        result["archive"] = archive_summary
    if resolved:
        if not getattr(args, "brief", False):
            result.update(p.summary(state, git))
        schema = (meta["schema"] if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS
                  else p.SCHEMA_V3)
        preview_state, planned, would_compact = _plan_compaction(stub, meta["project_id"],
                                                                 schema=schema)
        if would_compact:
            preview = metadata(lines, {"schema": schema}) + p.render_body(preview_state, body)
            projected = len(preview.encode("utf-8"))
        else:
            projected = size
        result["receipts"].update({"reclaimable_bytes": max(0, size - projected),
                                   "projected_bytes": projected,
                                   "planned_segments": len(planned)})
        result["compact_recommended"] = bool(size >= trigger or projected > limit)
        result["compact_fits"] = projected <= limit
        result["write_ready"] = result["write_ready"] and result["compact_fits"]
        if result["compact_recommended"]:
            result["warnings"].append(_capacity_advice(
                meta["schema"], _collection_occupancy(body, size), _decision_candidates(state)))
        if not result["compact_fits"]:
            result["warnings"].append("receipt compaction cannot fit the current business content under the document limit")
        pending = not checks["mapping"]["verified"]
        result["mapping_review_required"] = bool(pending)
        result["mapping_review_reason"] = "field_mapping_and_reader_cutover_pending" if pending else None
        if pending and matches:
            result["write_ready"] = False
            result["verification"] = "UNVERIFIED"
    elif stub is None:
        result["migration_required"] = True
    history = fs.child(root, ".relay", "history")
    if history.is_dir() and not history.is_symlink():
        snapshots = sum(1 for item in history.iterdir() if re.fullmatch(r"r[0-9]+-[0-9a-f]{64}\.md", item.name)
                        and item.is_file() and not item.is_symlink())
        if snapshots > 2 * GC_KEEP_HISTORY:
            result["warnings"].append("history exceeds twice the default retention; run gc for a read-only preview")
    if resolved:
        governance = _extension_governance(state, meta["schema"])
        tombstones = governance["tombstones"]
        if tombstones["count"] and (tombstones["bytes"] >= 1024 or size > trigger):
            result["warnings"].append(
                'extensions tombstones can be archived with {"key": null}; inspect capacity and preserve referenced targets'
                if meta["schema"] in p.ARCHIVE_SCHEMAS else
                'extensions tombstones found; migrate --to-latest before archival')
    result["progress_summary"] = _progress_summary(state if resolved else None, git)
    if resolved:
        occupancy = _collection_occupancy(body, size)
        if occupancy["decisions"]["ratio"] > 0.4:
            result["warnings"].append("decisions exceed 40% of CURRENT; keep concise conclusions and evidence pointers")
    result["capacity"]["headroom_bytes"] = limit - size
    if getattr(args, "brief", False):
        return {"brief": True, **{key: result[key] for key in (
            "exists", "schema", "revision", "status", "writer", "lease_until", "lease_active",
            "drift", "git_check_status", "drift_check_status", "verification", "write_ready",
            "document_valid", "objects_integrity", "archive_integrity", "cold_payload_check", "mapping_review_required",
            "migration_required", "mapping_review_reason", "capacity", "warnings", "progress_summary")}}
    if args.command == "validate":
        p.require(matches, "derived view conflict")
        if archive["integrity"] == "invalid":
            p.require(False, "receipt archive integrity check failed")
        if object_error is not None:
            raise object_error
        if getattr(args, "verify_integrity", False):
            check = checks["integrity"]
            p.require(not check.get("applicable", True) or check.get("verified"),
                      "integrity check did not pass; " + str(check.get("reason") or check["state"]))
    return result


def migration(document, body, meta, to_v3=False, state=None):
    if to_v3:
        p.require(meta["schema"] == p.SCHEMA_V2 and state is not None, "v2 to v3 migration requires a v2 document")
        out = copy.deepcopy(state)
        compaction = out["extensions"].get("compaction")
        # Leave an over-retained v2 operation list unmarked for the caller's
        # normal post-revision compaction pass; marking it first would make the
        # v3 validator reject the candidate before it can archive anything.
        if compaction is None and len(out["operations"]) <= p.RECEIPT_KEEP:
            out["extensions"]["compaction"] = {"schema": p.RECEIPT_SCHEMA, "head": None,
                                                   "count": 0, "retained": p.RECEIPT_KEEP}
        p.validate(out)
        return out, body, True
    p.require(meta["schema"] == "project-continuity/v1", "migration requires v1")
    state = p.empty_state("Migrated project")
    # Never infer a business lifecycle or verification claim from legacy prose.
    state["project"]["status"] = "paused"
    state["project"]["next_step"] = "Review preserved v1 sections and explicitly map current tasks."
    state["extensions"]["migration"] = {"source_sha256": hashlib.sha256(document.encode()).hexdigest(),
                                          "source_status": meta["status"], "mapping_review_required": True}
    return state, body.rstrip("\n") + "\n\n" + p.render_body(state), False


def input_patch(args):
    if not getattr(args, "input", None):
        return {}
    if args.input == "-":
        raw = sys.stdin.buffer.read(p.MAX_BYTES + 1)
        p.require(len(raw) <= p.MAX_BYTES, "input exceeds 64 KiB")
        data = raw.decode("utf-8")
    else:
        data = fs.read(Path(args.input).expanduser().absolute())
    scan(data)
    patch = p.loads(data)
    scan(json.dumps(patch, ensure_ascii=False))
    return patch


def _operation_identity(args, patch):
    """Reuse the historical receipt fingerprint, not a competing hash contract."""
    hash_input = {"command": args.command, "writer": args.writer, "patch": patch,
                  "expected_revision": args.expected_revision, "lease_minutes": args.lease_minutes,
                  "allow_drift": bool(getattr(args, "allow_drift", False)),
                  "reason": getattr(args, "reason", None),
                  "snapshot": getattr(args, "snapshot", None), "source_sha256": getattr(args, "source_sha256", None)}
    # Preserve the v2 receipt hash for existing commands.  The opt-out is a
    # new input only when explicitly requested; compact has no v2 equivalent.
    if getattr(args, "no_auto_compact", False) or args.command == "compact":
        hash_input["no_auto_compact"] = bool(getattr(args, "no_auto_compact", False))
    if getattr(args, "confirm_mapping", False):
        hash_input["confirm_mapping"] = True
    if getattr(args, "to_v3", False):
        hash_input["to_v3"] = True
    if getattr(args, "to_v4", False):
        hash_input["to_v4"] = True
    if getattr(args, "to_v5", False):
        hash_input["to_v5"] = True
    if getattr(args, "to_v6", False):
        hash_input["to_v6"] = True
    if getattr(args, "acquire", False):
        hash_input["acquire"] = True
    operation_hash = p.digest(hash_input)
    operation_id = getattr(args, "operation_id", None)
    if operation_id is None and args.command in ("resume", "update", "save"):
        operation_id = "auto-" + operation_hash[:24]
    p.require(operation_id is not None, "operation id required")
    p.identifier(operation_id)
    return operation_id, operation_hash


def mutate(args, root, dry_run=False):
    acquire = args.command == "save" and bool(getattr(args, "acquire", False))
    patch = (input_patch(args)
             if args.command in ("update", "save", "prune")
             and getattr(args, "input", None) else {})
    # The custom Markdown of a v5 document is a managed, externalised collection:
    # it is applied here (the state has to be resolved first) and never reaches
    # the generic upsert, which only knows the v2/v3/v4 collections.
    markdown_patch = patch.get("markdown") if isinstance(patch, dict) else None
    if markdown_patch is not None:
        apply_patch = {key: value for key, value in patch.items() if key != "markdown"}
    else:
        apply_patch = patch
    p.require(args.expected_revision is not None and args.expected_revision >= 0, "expected revision required")
    p.identifier(args.writer)
    p.require(0 < args.lease_minutes <= 1440, "lease must be 1 to 1440 minutes")
    args.operation_id, operation_hash = _operation_identity(args, patch)
    # Never create relay or lock if CURRENT is absent.
    fs.child(root, ".relay", "CURRENT.md", exists=True)
    with (nullcontext() if dry_run else fs.locked(fs.child(root, ".relay", "CURRENT.md.lock"))):
        old, lines, body, meta, state, matches = read_envelope(root)
        full = state
        # The custom Markdown records travel with the transaction: for a v5
        # document they are read from the store, and a v4 to v5 migration
        # derives them from the document's own region before anything is
        # published.
        markdown_records = None
        stub_regenerated = False
        markdown_change = None
        snapshot_recovery = args.command == "recover" and bool(args.snapshot)
        if state is not None and meta["schema"] in relay_v4.EXTERNAL_SCHEMAS and not snapshot_recovery:
            full = relay_v4.expand(state, root, meta["project_id"])
            if meta["schema"] in p.MARKDOWN_SCHEMAS:
                markdown_records = relay_v4.collect_markdown(state, root, meta["project_id"])
                if markdown_patch is not None:
                    markdown_records, markdown_change = p.merge_markdown(
                        markdown_records, markdown_patch)
                # The stub is generated from the bound records.  A hand edit is
                # regenerated rather than honoured (the edited bytes remain in
                # the history snapshot of the revision being replaced) and the
                # write reports that it happened instead of hiding it.
                stub_regenerated = (p.custom_region(body)
                                    != p.render_markdown_stub(markdown_records))
        # A correction target whose bytes live on disk is only ever bound after
        # this root-bound resolver has verified it.  Without one, such a target
        # is refused by name rather than accepted on its syntax.
        target_resolver = relay_v4.make_target_resolver(root, meta["project_id"], state)
        archived = []
        extension_records = []
        if state:
            # A receipt still inline is sufficient to answer an idempotent
            # retry even if an unrelated old archive is degraded.
            for operation in state["operations"]:
                if operation["id"] == args.operation_id:
                    p.require(operation["hash"] == operation_hash, "operation ID reused with different input")
                    replayed_bytes = len(old.encode("utf-8"))
                    return {"revision": operation["revision"], "current_revision": int(meta["revision"]),
                            "replayed": True, "operation_id": args.operation_id,
                            "writer": p.meta_value(meta["writer"]), "lease_until": p.meta_value(meta["lease_until"]),
                            "capacity": _capacity_receipt(
                                meta["schema"], replayed_bytes, replayed_bytes,
                                committed=False, replayed=True,
                                next_cycle_reason="a replay commits no new state")}
        if state is not None and state["extensions"].get("compaction") is not None:
            # A damaged archive may still be displayed, but no mutation can
            # proceed because idempotent retry cannot be proven safely.
            try:
                archived = _archive_chain(root, state, meta)
            except (fs.Error, p.Invalid, OSError, UnicodeError, ValueError, TypeError, KeyError):
                p.require(False, "receipt archive integrity check failed; read-only recovery required")
        if state:
            for operation in archived:
                if operation["id"] == args.operation_id:
                    p.require(operation["hash"] == operation_hash, "operation ID reused with different input")
                    replayed_bytes = len(old.encode("utf-8"))
                    return {"revision": operation["revision"], "current_revision": int(meta["revision"]),
                            "replayed": True, "archived": True, "operation_id": args.operation_id,
                            "writer": p.meta_value(meta["writer"]), "lease_until": p.meta_value(meta["lease_until"]),
                            "capacity": _capacity_receipt(
                                meta["schema"], replayed_bytes, replayed_bytes,
                                committed=False, replayed=True,
                                next_cycle_reason="a replay commits no new state")}
        p.require(int(meta["revision"]) == args.expected_revision, f"revision conflict; current_revision={meta['revision']}")
        p.require(matches or args.command == "recover", "derived view conflict; review direct edits before writing")
        git = git_state.capture(root)
        p.require(git["kind"] != "error", "Git inspection failed")
        old_git = baseline(meta)
        changed_branch = old_git.get("kind") == "git" and (git.get("kind") != "git" or old_git.get("branch") != git.get("branch"))
        if (((args.command == "resume" or acquire) or (args.command == "migrate" and meta["schema"] in p.SUPPORTED_SCHEMAS)) and old_git != git) or changed_branch:
            p.require(getattr(args, "allow_drift", False),
                      "Git drift detected; review before --allow-drift")
        migrate_to_v3 = args.command == "migrate" and getattr(args, "to_v3", False)
        migrate_to_v4 = args.command == "migrate" and getattr(args, "to_v4", False)
        migrate_to_v5 = args.command == "migrate" and getattr(args, "to_v5", False)
        migrate_to_v6 = args.command == "migrate" and getattr(args, "to_v6", False)
        p.require(sum((bool(migrate_to_v3), bool(migrate_to_v4), bool(migrate_to_v5),
                       bool(migrate_to_v6))) <= 1,
                  "choose one migration target")
        p.require(markdown_patch is None or meta["schema"] in p.MARKDOWN_SCHEMAS,
                  "markdown changes require a v5 document (or v6)")
        if args.command == "migrate":
            p.require(not lease_active(meta), "active lease prevents migration")
            p.require(args.source_sha256 == hashlib.sha256(old.encode()).hexdigest(), "migration source hash changed or missing")
            if args.confirm_mapping:
                info = full["extensions"].get("migration") if full else None
                p.require(isinstance(info, dict) and info.get("mapping_review_required") is True,
                          "no pending mapping review")
                p.text(args.reason, "mapping review reason")
                info.update(mapping_review_required=False,
                            review={"reason": args.reason, "writer": args.writer,
                                    "source_sha256": args.source_sha256})
            elif migrate_to_v6:
                p.require(meta["schema"] == p.SCHEMA_V5,
                          "v6 migration requires a v5 document; run --to-latest from older schemas")
                full = relay_v4.expand(state, root, meta["project_id"])
                markdown_records = relay_v4.collect_markdown(state, root, meta["project_id"])
            elif migrate_to_v5:
                p.require(meta["schema"] == p.SCHEMA_V4,
                          "v5 migration requires a v4 document; the v4 migration is already done")
                full = relay_v4.expand(state, root, meta["project_id"])
                markdown_records = p.split_markdown(p.custom_region(body))
            elif migrate_to_v4:
                p.require(meta["schema"] in (p.SCHEMA_V2, p.SCHEMA_V3),
                          "v4 migration requires a v2 or v3 document")
                full = p.validate(copy.deepcopy(state))
            else:
                state, body, migrated_to_v3 = migration(old, body, meta, to_v3=migrate_to_v3, state=state)
                migrate_to_v3 = migrate_to_v3 or migrated_to_v3
                full = state
        else:
            p.require(state is not None, "v1 is read-only; run migrate preview and explicit --apply")
        if args.command == "resume":
            p.require(not lease_active(meta) or meta["writer"] == args.writer, f"lease conflict; writer={meta['writer']}; lease_until={meta['lease_until']}")
            if full["project"]["status"] == "paused":
                full["project"]["status"] = "active"
        elif args.command in ("update", "save", "compact", "prune"):
            if acquire:
                p.require(not lease_active(meta) or meta["writer"] == args.writer,
                          f"lease conflict; writer={meta['writer']}; lease_until={meta['lease_until']}")
                if full["project"]["status"] == "paused":
                    full["project"]["status"] = "active"
            else:
                p.require(meta["writer"] == args.writer and lease_active(meta), f"missing, expired or conflicting lease; resume first; writer={meta['writer']}; lease_until={meta['lease_until']}")
            if args.command in ("update", "save"):
                full, extension_records = _apply_progress_patch(
                    full, apply_patch, git, root, meta, int(meta["revision"]) + 1,
                    target_resolver)
            elif args.command == "prune":
                p.require(set(patch) == {"prune", "project"},
                          "prune input must contain exactly prune and project")
                full = p.prune(full, patch["prune"], expected_revision=args.expected_revision)
                p.text(patch["project"].get("next_step"), "next_step", empty=True)
                full["project"]["next_step"] = patch["project"]["next_step"]
            if args.command == "save" and "status" not in patch.get("project", {}) and full["project"]["status"] == "active":
                full["project"]["status"] = "paused"
        elif args.command == "recover":
            p.require(not lease_active(meta), "active lease prevents recovery")
            p.text(args.reason, "recovery reason")
            p.require(args.snapshot or meta["writer"] != "null" or not matches or stub_regenerated,
                      "recovery requires expired lease, damaged view or snapshot")
            if old_git != git:
                p.require(args.allow_drift, "Git drift detected; review before --allow-drift")
            receipts = copy.deepcopy(state["operations"])
            current_extensions = copy.deepcopy(state["extensions"])
            if args.snapshot:
                p.require(re.fullmatch(r"r[0-9]+-[0-9a-f]{64}\.md", args.snapshot), "invalid snapshot filename")
                snap = fs.read(fs.child(root, ".relay", "history", args.snapshot, exists=True))
                p.require(hashlib.sha256(snap.encode()).hexdigest() == args.snapshot.split("-", 1)[1][:-3], "snapshot hash mismatch")
                snap_lines, snap_body, snap_meta = split(snap)
                p.require(snap_meta["project_id"] == meta["project_id"] and
                          snap_meta["schema"] in p.SUPPORTED_SCHEMAS, "snapshot project or schema mismatch")
                if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS:
                    p.require(snap_meta["schema"] == meta["schema"],
                              "recovery requires a snapshot of the same external schema")
                    snap_state, snap_matches = parsed_body(snap_body)
                    # A snapshot is the repair source, not the damaged CURRENT's
                    # objects. CAS, lease and receipt-chain checks above still apply.
                    check = relay_v4.object_integrity(
                        root, snap_meta["project_id"], snap_state, snap_meta["schema"])
                    p.require(check["verified"], "snapshot integrity check failed; "
                              + str(check.get("reason") or check["state"]))
                    full = relay_v4.expand(snap_state, root, snap_meta["project_id"])
                    target_resolver = relay_v4.make_target_resolver(root, meta["project_id"], snap_state)
                    if snap_meta["schema"] in p.MARKDOWN_SCHEMAS:
                        markdown_records = relay_v4.collect_markdown(snap_state, root, meta["project_id"])
                else:
                    full, snap_matches = parsed_body(snap_body)
                p.require(snap_matches, "snapshot view conflict")
                # Preserve current user extensions/metadata text, replace only managed progress.
                full["operations"] = receipts
                for key, value in current_extensions.items():
                    if key not in ("blocker_scope", "ac_map", "external_markdown"):
                        full["extensions"][key] = value
            full["extensions"].setdefault("recovery_log", []).append({"reason": args.reason, "from_revision": int(meta["revision"]), "snapshot": args.snapshot})
        revision = int(meta["revision"]) + 1
        full["operations"].append({"id": args.operation_id, "hash": operation_hash, "revision": revision})
        before_bytes = len(old.encode("utf-8"))
        auto_enabled = not getattr(args, "no_auto_compact", False)
        compacted = False
        segments = []
        if migrate_to_v6 or meta["schema"] == p.SCHEMA_V6:
            schema = p.SCHEMA_V6
        elif migrate_to_v5 or meta["schema"] == p.SCHEMA_V5:
            schema = p.SCHEMA_V5
        elif migrate_to_v4 or meta["schema"] == p.SCHEMA_V4:
            schema = p.SCHEMA_V4
        elif meta["schema"] == p.SCHEMA_V3 or migrate_to_v3:
            schema = p.SCHEMA_V3
        else:
            schema = p.SCHEMA
        limit, trigger, target = p.budget(schema)
        if args.command == "compact":
            p.require(schema in p.RECEIPT_SCHEMAS,
                      "v2 requires explicit migrate --to-v3 before compact")
        keep_lease = args.command in ("resume", "update", "prune", "compact")
        timestamp = now()
        if migrate_to_v6:
            full["extensions"]["migration_v6"] = {
                "source_schema": meta["schema"],
                "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                "to_schema": p.SCHEMA_V6,
                "migrated_at": iso(timestamp),
                "record_mapping": {"tasks": len(full["tasks"]),
                                   "blockers": len(full["blockers"]),
                                   "decisions": len(full["decisions"])},
                "mapping_review_required": False}
        if migrate_to_v5:
            # Additive provenance: the v3 to v4 record in extensions.migration is
            # never rewritten, and the new step is recorded separately.
            full["extensions"]["migration_v5"] = {
                "source_schema": meta["schema"],
                "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                "to_schema": p.SCHEMA_V5,
                "migrated_at": iso(timestamp),
                "record_mapping": {"markdown_sections": len(markdown_records or []),
                                   "markdown_bytes": sum(r["bytes"] for r in markdown_records or []),
                                   "tasks": len(full["tasks"]),
                                   "acceptance_map": len(p.build_ac_map(full["tasks"])["entries"])},
                "mapping_review_required": False}
        if migrate_to_v4:
            full.setdefault("corrections", [])
            if "migration" in full["extensions"]:
                full["extensions"]["migration_v1"] = full["extensions"]["migration"]
            full["extensions"]["migration"] = {
                "source_schema": meta["schema"],
                "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                "to_schema": p.SCHEMA_V4,
                "migrated_at": iso(timestamp),
                "record_mapping": {"evidence": len(full["evidence"]),
                                   "tasks": len(full["tasks"]),
                                   "blockers": len(full["blockers"]),
                                   "decisions": len(full["decisions"])},
                "mapping_review_required": True}
            full["extensions"]["ac_map"] = p.build_ac_map(full["tasks"])
        updates = {"schema": schema, "revision": str(revision), "updated_at": iso(timestamp),
                   "writer": args.writer if keep_lease else "null",
                   "lease_until": iso(timestamp + timedelta(minutes=args.lease_minutes)) if keep_lease else "null",
                   "status": full["project"]["status"], **git_fields(git)}
        # A v5/v6 candidate is rendered from the same records that were just
        # planned into objects, so the document can never disagree with the
        # objects its index reference names.
        (full, document_state, plans, scan_texts, candidate, segments, compacted, preview_size,
         final_bytes, auto_archived, before_archive) = _plan_document(
            full, root, meta, schema, lines, body, updates, targets=target_resolver,
            markdown=markdown_records, source_revision=int(meta["revision"]),
            force=(args.command == "compact" or migrate_to_v4 or migrate_to_v3
                   or migrate_to_v5 or migrate_to_v6),
            automatic=auto_enabled, archive=extension_records,
            unchanged=state if args.command in ("save", "update") and set(patch) <= {"project"} else None)
        # Every new persistence path is secret scanned before anything is
        # published: object payloads, index nodes and manifests.
        for scan_text in scan_texts:
            scan(scan_text, enforce_limit=False)
        if final_bytes > limit:
            if schema in relay_v4.EXTERNAL_SCHEMAS:
                raise RelayError(RELAY_CURRENT_CAPACITY_EXCEEDED,
                                 "candidate is " + str(final_bytes) + " bytes; the limit is "
                                 + str(limit) + "; " + _capacity_advice(
                                     schema, _collection_occupancy(split(candidate, enforce_limit=False)[1], final_bytes),
                                     _decision_candidates(full)))
            hint = "explicit migrate --to-v3 is required" if schema == p.SCHEMA_V2 else "business capacity requires review"
            p.require(False, f"document exceeds 64 KiB; candidate={preview_size}, after={final_bytes}, "
                      f"excess={final_bytes - p.MAX_BYTES}; {hint}; no content was truncated")
        new = checked(candidate)
        planned_object_bytes = obs.plan_bytes(plans)
        archive_report = ({"archived": len(auto_archived) + len(extension_records),
                           "automatic": len(auto_archived),
                           "explicit": len(extension_records),
                           "before_bytes": before_archive,
                           "count": document_state["archive"]["count"]}
                          if schema in p.ARCHIVE_SCHEMAS else None)
        if dry_run:
            return {"dry_run": True, "estimate_only": False, "would_fit": True, "operation_id": args.operation_id,
                    "archive": archive_report,
                    "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                    "revision": int(meta["revision"]), "candidate_revision": revision,
                    "candidate_bytes": final_bytes, "ungoverned_candidate_bytes": preview_size,
                    "archived_segments": len(segments), "schema": schema,
                    "objects": {"planned": len(plans), "unique_new_bytes": planned_object_bytes},
                    "recheck_on_apply": True}
        # Pre-write budget for the unique new objects, the history snapshot and
        # the candidate CURRENT.md, checked under the single-writer lock.  A
        # refusal here leaves the committed CURRENT.md untouched and publishes
        # no object at all.
        receipt_bytes = sum(len(payload.encode()) for _, payload in segments)
        storage = obs.check_write_budget(root, planned_object_bytes + before_bytes + final_bytes + receipt_bytes)
        # New objects are published (immutable, fsynced, directory-fsynced)
        # before the history snapshot and the atomic CURRENT replacement.
        # Re-verify root-bound correction targets immediately before the commit
        # so that verification and commit cannot drift apart.
        for correction in (full.get("corrections", [])
                           if isinstance(full.get("corrections"), list) else []):
            if correction.get("target_type") in p.RESOLVED_CORRECTION_TARGETS:
                if target_resolver(correction) != correction["target_sha256"]:
                    raise RelayError(RELAY_CORRECTION_TARGET_UNREACHABLE,
                                     "correction target changed between verification and commit")
        published = obs.publish(root, plans) if plans else {"created": 0, "bytes_written": 0, "warnings": []}
        # Archive segments are published before the history snapshot and the
        # CURRENT replacement.  Unreachable files after a precommit failure are
        # harmless and are never treated as committed receipts.
        archive_warnings = _store_archive_segments(root, segments)
        fs.child(root, ".relay", "history").mkdir(mode=0o700, exist_ok=True)
        result = fs.commit(fs.child(root, ".relay", "CURRENT.md", exists=True),
                           fs.child(root, ".relay", "history", exists=True), old, new, int(meta["revision"]))
        # Do not disclose a user's absolute path or reject a successful commit
        # merely because their directory name resembles sensitive content.
        result["history"] = Path(result["history"]).name
        if args.command == "migrate":
            result["committed_source"] = obs.sha256_hex(new.encode())
        result["warnings"] = published["warnings"] + archive_warnings + result.get("warnings", [])
        if stub_regenerated:
            result["warnings"].append(
                "custom markdown stub was regenerated from the bound objects")
        if markdown_change is not None:
            result["markdown"] = {**markdown_change, "sections": len(markdown_records)}
        if final_bytes >= trigger:
            result["warnings"].append("capacity remains at or above the compaction trigger")
        if compacted and final_bytes > target:
            result["warnings"].append("compaction target was not reached; business content remains near the limit")
        result["compaction"] = {"applied": compacted, "before_bytes": before_bytes,
                                 "after_bytes": final_bytes, "ungoverned_candidate_bytes": preview_size,
                                 "archived_receipts": sum(len(payload.splitlines()) - 1 for _, payload in segments),
                                 "archived_segments": len(segments),
                                 "retained_receipts": len(document_state["operations"]),
                                 "target_bytes": target,
                                 "target_reached": final_bytes <= target,
                                 "near_limit": final_bytes >= trigger}
        result["objects"] = {"planned": len(plans), "created": published["created"],
                             "bytes_written": published["bytes_written"],
                             "unique_new_bytes": planned_object_bytes,
                             "object_files": storage["object_files"],
                             "object_bytes": storage["object_bytes"],
                             "soft_quota_bytes": storage["soft_quota_bytes"],
                             "hard_quota_bytes": storage["hard_quota_bytes"],
                             "disk_free_bytes": storage["disk_free_bytes"]}
        # A best-effort, additive capacity receipt.  It never turns a committed
        # write into a failure: if the next-cycle model cannot be built the
        # estimate is named as not computed.
        try:
            nlines, nbody, nmeta = split(new, enforce_limit=False)
            next_cycle = _next_save_cycle(nlines, nbody, document_state, nmeta, schema,
                                          revision)
        except (RelayError, p.Invalid, fs.Error, OSError, ValueError, KeyError, TypeError) as exc:
            next_cycle = {"status": "not_computed",
                          "reason": exc.code if isinstance(exc, RelayError) else "model unavailable"}
        if archive_report is not None:
            result["archive"] = archive_report
        result["capacity"] = _capacity_receipt(
            schema, before_bytes, final_bytes, committed=True,
            object_store_new_bytes=published["bytes_written"],
            archived_segments=len(segments), next_save_cycle=next_cycle)
        return {**result, "revision": revision, "schema": schema,
                "writer": p.meta_value(updates["writer"]),
                "lease_until": p.meta_value(updates["lease_until"]),
                "replayed": False, "operation_id": args.operation_id}


def parser():
    from package_skill import VERSION
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--version", action="version", version="project-continuity " + VERSION + " (v2-v6)")
    sub = result.add_subparsers(dest="command", required=True)
    for command in ("init", "status", "validate", "resume", "update", "save", "prune", "compact",
                    "migrate", "recover", "export", "verify", "capacity", "coverage", "handoff",
                    "markdown", "archive", "gc"):
        cmd = sub.add_parser(command)
        cmd.add_argument("--root", default=".")
        if command == "validate":
            cmd.add_argument("--verify-integrity", action="store_true",
                             help="read every reachable object; inspect checks.integrity separately from progress verification")
        if command == "status":
            cmd.add_argument("--brief", action="store_true", help="bounded read-only summary; use handoff for details")
        if command == "init":
            cmd.add_argument("--project-id")
            cmd.add_argument("--name")
            cmd.add_argument("--schema", choices=sorted(INIT_SCHEMAS), default="v6",
                             help="v6 (default) starts on the latest schema; v2 keeps the legacy inline format")
        if command in ("resume", "update", "save", "prune", "compact", "migrate", "recover"):
            required = command not in ("migrate", "compact")
            cmd.add_argument("--writer", required=required)
            cmd.add_argument("--expected-revision", type=int, required=required)
            cmd.add_argument("--operation-id", required=required and command not in ("resume", "update", "save"))
            cmd.add_argument("--lease-minutes", type=int, default=30)
            cmd.add_argument("--allow-drift", action="store_true")
        if command in ("resume", "update", "save", "recover"):
            cmd.add_argument("--no-auto-compact", action="store_true",
                             help="disable automatic receipt compaction for this write")
        if command in ("update", "save", "prune"):
            cmd.add_argument("--input", help="JSON change file, or - for standard input")
        if command in ("save", "capacity"):
            cmd.add_argument("--acquire", action="store_true", help="save in one commit, acquiring and releasing the lease atomically")
        if command == "prune":
            cmd.add_argument("--apply", action="store_true",
                             help="commit the validated cascade; otherwise preview only")
        if command == "compact":
            cmd.add_argument("--apply", action="store_true", help="commit the compaction; otherwise preview only")
        if command == "migrate":
            cmd.add_argument("--apply", action="store_true")
            cmd.add_argument("--confirm-mapping", action="store_true",
                             help="record explicit human review of mapping and reader cutover")
            cmd.add_argument("--reason")
            cmd.add_argument("--to-v3", action="store_true", help="upgrade a v2 document to the receipt-aware v3 format")
            cmd.add_argument("--to-v4", action="store_true", help="explicitly externalize evidence into the v4 object store")
            cmd.add_argument("--to-v5", action="store_true",
                             help="externalize custom Markdown and the acceptance map into the v5 object store")
            cmd.add_argument("--to-v6", action="store_true",
                             help="add the v6 cold archive to a v5 document")
            cmd.add_argument("--to-latest", action="store_true",
                             help="run every remaining migration step in order, each as its own commit")
            cmd.add_argument("--source-sha256")
        if command == "capacity":
            cmd.add_argument("--cycle", action="store_true", help="model multi-step lease work")
            cmd.add_argument("--extension-limit", type=int, default=10, help="largest user extension keys to list (1 to 100)")
            cmd.add_argument("--writer")
            cmd.add_argument("--expected-revision", type=int)
            cmd.add_argument("--operation-id")
            cmd.add_argument("--lease-minutes", type=int, default=30)
            cmd.add_argument("--allow-drift", action="store_true")
            cmd.add_argument("--input", help="JSON change file, or - for standard input; read-only patch preview")
            cmd.add_argument("--long-record-threshold", type=int, default=None,
                             help="UTF-8 byte threshold for the non-blocking long-record hint")
        if command == "coverage":
            cmd.add_argument("--evidence-offset", type=int, default=0)
            cmd.add_argument("--task")
            cmd.add_argument("--limit", type=int, default=20)
            cmd.add_argument("--acceptance-cursor", default=None,
                             help="acceptance cursor <task_id>:<offset> (independent of --limit)")
            cmd.add_argument("--verify-integrity", action="store_true",
                             help="also read and re-hash every reachable object (slower)")
            cmd.add_argument("--acknowledge-external", action="store_true",
                             help="declare that external references were checked outside the CLI")
        if command == "handoff":
            cmd.add_argument("--brief", action="store_true", help="bounded task handoff")
            cmd.add_argument("--include-decisions", action="store_true")
            cmd.add_argument("--decisions-offset", type=int, default=0)
            cmd.add_argument("--task")
            cmd.add_argument("--limit", type=int, default=25)
            cmd.add_argument("--offset", type=int, default=0)
            cmd.add_argument("--cursor", default=None,
                             help="acceptance cursor <task_id>:<offset>; not a task filter")
            cmd.add_argument("--uncovered-limit", type=int, default=None,
                             help="page size for the uncovered acceptance list (default: --limit)")
            cmd.add_argument("--uncovered-offset", type=int, default=None,
                             help="page offset for the uncovered acceptance list (default: --offset)")
            cmd.add_argument("--tasks-offset", type=int, default=None,
                             help="page offset for the task list (default: --offset)")
            cmd.add_argument("--evidence-offset", type=int, default=None,
                             help="page offset for the evidence list (default: --offset)")
            cmd.add_argument("--blockers-offset", type=int, default=None,
                             help="page offset for the blocker list (default: --offset)")
            cmd.add_argument("--evidence-limit", type=int, default=None,
                             help="page size for the evidence list (default: --limit)")
            cmd.add_argument("--blockers-limit", type=int, default=None,
                             help="page size for the blocker list (default: --limit)")
            cmd.add_argument("--verify-integrity", action="store_true",
                             help="also read and re-hash every reachable object (slower)")
            cmd.add_argument("--acknowledge-external", action="store_true",
                             help="declare that external references were checked outside the CLI")
        if command == "recover":
            cmd.add_argument("--reason", required=True)
            cmd.add_argument("--snapshot")
        if command == "export":
            cmd.add_argument("--output", help="new .zip destination; existing files are refused")
            cmd.add_argument("--dry-run", action="store_true")
            cmd.add_argument("--include-ref", action="append", default=[], metavar="EVIDENCE_ID")
        if command == "verify":
            cmd.add_argument("--bundle", required=True, help="handoff .zip to validate")
        if command == "markdown":
            cmd.add_argument("--section", default=None,
                             help="print one external Markdown section by its stable id")
        if command == "gc":
            cmd.add_argument("--plan-id")
            cmd.add_argument("--offset", type=int, default=0)
            cmd.add_argument("--limit", type=int, default=50)
            cmd.add_argument("--apply", action="store_true",
                             help="delete what the preview names; otherwise preview only")
            cmd.add_argument("--keep-history", type=int, default=GC_KEEP_HISTORY,
                             help="newest history snapshots to keep (default 50)")
            cmd.add_argument("--writer")
            cmd.add_argument("--expected-revision", type=int)
        if command == "archive":
            cmd.add_argument("--task", help="list archived decisions associated with this task")
            cmd.add_argument("--id", default=None,
                             help="print archived records by archive id or original record id")
            cmd.add_argument("--limit", type=int, default=50)
            cmd.add_argument("--offset", type=int, default=0)
    return result


MIGRATION_STEP_FLAGS = ("to_v3", "to_v4", "to_v5", "to_v6")
# The next explicit step from each schema; v1 converts with the flagless migrate.
NEXT_MIGRATION = {"project-continuity/v1": None, p.SCHEMA_V2: "to_v4", p.SCHEMA_V3: "to_v4",
                  p.SCHEMA_V4: "to_v5", p.SCHEMA_V5: "to_v6"}
MIGRATION_TARGET = {None: p.SCHEMA_V2, "to_v4": p.SCHEMA_V4, "to_v5": p.SCHEMA_V5,
                    "to_v6": p.SCHEMA_V6}


def _migration_chain(schema):
    chain = []
    while schema in NEXT_MIGRATION:
        step = NEXT_MIGRATION[schema]
        chain.append({"from_schema": schema, "to_schema": MIGRATION_TARGET[step],
                      "flag": "--" + step.replace("_", "-") if step else None})
        schema = MIGRATION_TARGET[step]
    return chain


def _step_args(args, step, **overrides):
    step_args = argparse.Namespace(**vars(args))
    step_args.to_latest = False
    for flag in MIGRATION_STEP_FLAGS:
        setattr(step_args, flag, flag == step)
    for key, value in overrides.items():
        setattr(step_args, key, value)
    return step_args


def migrate_latest(args, root):
    """Run every remaining migration step in order, each as its own commit.

    Every step is the same explicit, verified migration a caller could run by
    hand.  --source-sha256 and --expected-revision bind the first step to the
    document the caller previewed; later steps bind to the document the previous
    step just committed.  A failure leaves the last committed (valid) schema.
    """
    p.require(not any(getattr(args, flag, False) for flag in MIGRATION_STEP_FLAGS),
              "--to-latest replaces the per-step migration flags")
    old, _lines, _body, meta, _state, _ = read_envelope(root)
    chain = _migration_chain(meta["schema"])
    if not args.apply:
        if not chain:
            return {"migration_required": False, "schema": meta["schema"],
                    "revision": int(meta["revision"])}
        first = dispatch(_step_args(args, NEXT_MIGRATION[meta["schema"]]), root)
        return {"dry_run": True, "steps": chain, "first_step": first,
                "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                "revision": int(meta["revision"]),
                "note": "first step size is estimated without full transaction arguments; "
                        "each step checks its approved source"}
    p.require(args.operation_id is not None, "operation id required")
    steps = []
    expected = args.source_sha256
    revision = args.expected_revision
    for stage in chain:
        step = NEXT_MIGRATION[stage["from_schema"]]
        overrides = {"operation_id": args.operation_id + "." + (step or "to_v2")}
        overrides.update(source_sha256=expected, expected_revision=revision)
        result = mutate(_step_args(args, step, **overrides), root)
        steps.append({"from_schema": stage["from_schema"], "to_schema": result.get("schema"),
                      "revision": result.get("revision"), "replayed": result.get("replayed"),
                      "archive": result.get("archive"),
                      "capacity": result.get("capacity")})
        p.require(not result.get("replayed"), "migration already applied; preview again")
        expected = result["committed_source"]
        revision = result["revision"]
    with fs.locked(fs.child(root, ".relay", "CURRENT.md.lock")):
        observed, _, _, final, _, _ = read_envelope(root)
        p.require(int(final["revision"]) == revision and obs.sha256_hex(observed.encode()) == expected,
                  "migration source hash or revision changed; preview again")
    return {"migrated": bool(steps), "steps": steps, "schema": final["schema"],
            "revision": int(final["revision"])}


def dispatch(args, root):
    if args.command == "init":
        result = initialize(args, root)
    elif args.command == "export":
        result = export_bundle(args, root)
    elif args.command == "verify":
        result = verify_bundle(args, root)
    elif args.command in ("status", "validate"):
        result = status(args, root)
    elif args.command == "capacity":
        result = capacity_view(args, root)
    elif args.command == "coverage":
        result = coverage_view(args, root)
    elif args.command == "handoff":
        result = handoff_view(args, root)
    elif args.command == "markdown":
        result = markdown_view(args, root)
    elif args.command == "archive":
        result = archive_view(args, root)
    elif args.command == "gc":
        result = gc(args, root)
    elif args.command == "migrate" and args.confirm_mapping:
        p.require(not args.to_latest and not any(getattr(args, flag) for flag in MIGRATION_STEP_FLAGS),
                  "mapping review cannot change schema")
        if args.apply:
            p.require(args.writer and args.operation_id, "writer and operation id required")
            return mutate(args, root)
        old, _, _, meta, state, _ = read_envelope(root)
        info = state["extensions"].get("migration") if state else None
        p.require(isinstance(info, dict) and info.get("mapping_review_required") is True,
                  "no pending mapping review")
        return {"dry_run": True, "source_sha256": hashlib.sha256(old.encode()).hexdigest(),
                "revision": int(meta["revision"]), "mapping": info}
    elif args.command == "migrate" and getattr(args, "to_latest", False):
        result = migrate_latest(args, root)
    elif args.command in ("compact", "migrate", "prune") and not args.apply and all(
            value is not None for value in (args.writer, args.expected_revision, args.operation_id)):
        result = mutate(args, root, dry_run=True)
    elif args.command == "compact" and not args.apply:
        old, lines, body, meta, stub, matches = read_envelope(root)
        p.require(stub is not None, "v1 is read-only; run migrate preview and explicit --apply")
        p.require(matches, "derived view conflict; review direct edits before compacting")
        archive = _archive_info(root, stub, meta)
        p.require(archive["integrity"] != "invalid", "receipt archive integrity check failed")
        schema = (meta["schema"] if meta["schema"] in relay_v4.EXTERNAL_SCHEMAS
                  else p.SCHEMA_V3)
        limit, _trigger, target = p.budget(schema)
        candidate_state, candidate, segments, would_compact, _, projected = _plan_candidate(
            lines, body, stub, {"schema": schema}, meta["project_id"], force=True)
        result = {"dry_run": True, "schema": meta["schema"], "target_schema": schema,
                  "revision": int(meta["revision"]), "before_bytes": len(old.encode()),
                  "candidate_bytes": projected, "would_compact": would_compact,
                  "archived_segments": len(segments), "retained_receipts": len(candidate_state["operations"]),
                  "target_bytes": target,
                  "target_reached": projected <= target,
                  "estimate_only": True, "excludes_new_operation_metadata": True,
                  "would_fit": projected <= limit, "archive_integrity": archive["integrity"]}
    elif args.command == "migrate" and not args.apply:
        old, lines, body, meta, state, _ = read_envelope(root)
        if getattr(args, "to_v6", False):
            if meta["schema"] == p.SCHEMA_V6:
                result = {"migration_required": False, "schema": p.SCHEMA_V6,
                          "revision": int(meta["revision"])}
            else:
                p.require(meta["schema"] == p.SCHEMA_V5,
                          "v6 migration requires a v5 document; use --to-latest")
                source = relay_v4.expand(state, root, meta["project_id"])
                records = relay_v4.collect_markdown(state, root, meta["project_id"])
                resolver = relay_v4.make_target_resolver(root, meta["project_id"], state)
                revision = int(meta["revision"]) + 1
                (_full, _doc, plans, _texts, candidate, planned_segments, _wc, _ung, projected,
                 moved, _before) = _plan_document(
                    source, root, meta, p.SCHEMA_V6, lines, body,
                    {"schema": p.SCHEMA_V6, "revision": str(revision)},
                    targets=resolver, markdown=records, force=True)
                checked(candidate)
                result = {"dry_run": True,
                          "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                          "from_schema": meta["schema"], "to_schema": p.SCHEMA_V6,
                          "revision": int(meta["revision"]),
                          "candidate_bytes": projected, "estimate_only": True,
                          "excludes_new_operation_metadata": True,
                          "planned_segments": len(planned_segments),
                          "archive": {"automatic": len(moved)},
                          "objects": {"planned": len(plans),
                                      "unique_new_bytes": obs.plan_bytes(plans)},
                          "mapping_review_required": False}
        elif getattr(args, "to_v5", False):
            if meta["schema"] == p.SCHEMA_V5:
                result = {"migration_required": False, "schema": p.SCHEMA_V5,
                          "revision": int(meta["revision"])}
            else:
                p.require(meta["schema"] == p.SCHEMA_V4,
                          "v5 migration requires a v4 document; run --to-v4 first")
                source = relay_v4.expand(state, root, meta["project_id"])
                records = p.split_markdown(p.custom_region(body))
                resolver = relay_v4.make_target_resolver(root, meta["project_id"], state)
                stub, plans, _texts = relay_v4.plan_full(
                    source, root, meta["project_id"], resolver,
                    markdown=records, source_revision=int(meta["revision"]))
                _st, candidate, planned_segments, _wc, _ung, projected = _plan_candidate(
                    lines, body, stub, {"schema": p.SCHEMA_V5}, meta["project_id"],
                    force=True, markdown=records)
                checked(candidate)
                result = {"dry_run": True,
                          "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                          "from_schema": meta["schema"], "to_schema": p.SCHEMA_V5,
                          "revision": int(meta["revision"]),
                          "candidate_bytes": projected,
                          "planned_segments": len(planned_segments),
                          "markdown_sections": len(records),
                          "markdown_bytes": sum(r["bytes"] for r in records),
                          "objects": {"planned": len(plans),
                                      "unique_new_bytes": obs.plan_bytes(plans)},
                          "mapping_review_required": False}
        elif getattr(args, "to_v4", False):
            if meta["schema"] == p.SCHEMA_V4:
                result = {"migration_required": False, "schema": p.SCHEMA_V4,
                          "revision": int(meta["revision"])}
            else:
                p.require(meta["schema"] in (p.SCHEMA_V2, p.SCHEMA_V3),
                          "v4 migration requires a v2 or v3 document")
                source = p.validate(copy.deepcopy(state))
                stub, plans, _texts = relay_v4.plan_full(source, root, meta["project_id"])
                _st, candidate, planned_segments, _wc, _ung, projected = _plan_candidate(
                    lines, body, stub, {"schema": p.SCHEMA_V4}, meta["project_id"],
                    force=True)
                checked(candidate)
                result = {"dry_run": True,
                          "source_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                          "from_schema": meta["schema"], "to_schema": p.SCHEMA_V4,
                          "revision": int(meta["revision"]),
                          "candidate_bytes": projected,
                          "planned_segments": len(planned_segments),
                          "objects": {"planned": len(plans),
                                      "unique_new_bytes": obs.plan_bytes(plans)},
                          "mapping_review_required": True}
        elif getattr(args, "to_v3", False):
            p.require(state is not None, "v2 to v3 migration requires a v2 document")
            if meta["schema"] == p.SCHEMA_V3:
                result = {"migration_required": False, "schema": p.SCHEMA_V3,
                          "revision": int(meta["revision"])}
            else:
                p.require(meta["schema"] == p.SCHEMA_V2, "v2 to v3 migration requires a v2 document")
                candidate_state, _, _ = migration(old, body, meta, to_v3=True, state=state)
                candidate_state, candidate, planned_segments, _, _, projected = _plan_candidate(
                    lines, body, candidate_state, {"schema": p.SCHEMA_V3}, meta["project_id"], force=True)
                checked(candidate)
                result = {"dry_run": True, "source_sha256": hashlib.sha256(old.encode()).hexdigest(),
                          "from_schema": meta["schema"], "to_schema": p.SCHEMA_V3,
                          "revision": int(meta["revision"]), "candidate_bytes": len(candidate.encode()),
                          "planned_segments": len(planned_segments), "mapping_review_required": False}
        elif state is not None:
            result = {"migration_required": False, "revision": int(meta["revision"]), "schema": meta["schema"]}
        else:
            state, body, _ = migration(old, body, meta)
            candidate = checked(metadata(lines, {"schema": p.SCHEMA, "status": "paused",
                                                 "writer": meta["writer"],
                                                 "lease_until": meta["lease_until"]}) + body)
            result = {"dry_run": True, "source_sha256": hashlib.sha256(old.encode()).hexdigest(),
                      "revision": int(meta["revision"]), "candidate_bytes": len(candidate.encode()),
                      "mapping_review_required": True}
    else:
        result = mutate(args, root)
    return result


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        root = fs.root_path(args.root)
        # Successful writes report a history path; reject sensitive roots before
        # creating any state, rather than discovering unsafe output postcommit.
        scan(str(root))
        with (obs.read_session() if args.command in ("handoff", "coverage", "validate", "status")
              else nullcontext()):
            result = dispatch(args, root)
        output = json.dumps(result, ensure_ascii=False)
        # CLI diagnostics may legitimately be larger than CURRENT.md (for
        # example status includes task summaries); the relay document limit
        # applies only to the committed file, not stdout.
        scan(output, enforce_limit=False)
        print(output)
        return 0
    except RelayError as exc:
        print(json.dumps(exc.as_result(), ensure_ascii=False), file=sys.stderr)
        return 2
    except (fs.Error, p.Invalid) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, RecursionError):
        # Do not leak arbitrary filenames, subprocess output, or input fragments.
        print('{"error":"invalid input or unavailable local resource"}', file=sys.stderr)
        return 2
