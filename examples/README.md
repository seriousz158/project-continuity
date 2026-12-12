# Examples

`change.json` is a minimal typed partial update. It intentionally does not mark
the task done: completion also requires immutable passing evidence covering its
acceptance condition at the task's current generation.

Record the checkpoint with the revision from your current context:

```bash
python scripts/write_current.py save --acquire --root <project> \
  --writer agent-a --expected-revision <n> --operation-id <unique-id> \
  --input examples/change.json
```

`evidence.json` follows it: one passing evidence record that covers the
acceptance condition, plus the task marked `done` in the same change. Evidence
takes exactly `id`, `task_id`, `check`, `result` (`pass`, `fail` or `not_run`),
`at` (a timestamp with a timezone), `ref` and `acceptance`; the CLI records the
Git baseline and the task generation itself.

This example does not run tests. Without tests/test_parser.py the recorded
pass is self-reported, not verified. In a real project run the test first,
check the actual result and cite the local report, not this example.

Optional read-only preview:

```bash
python scripts/write_current.py capacity --acquire --expected-revision <n> --root <project> \
  --writer agent-a --input examples/change.json
```

## Pointers, not payloads

`CURRENT.md` stays small by keeping identity and short summaries, not logs. Put
the detail in an evidence root and reference it:

```json
{
  "evidence": [
    {
      "id": "ev-r10-matrix",
      "task_id": "parser-tests",
      "check": "180-cell acceptance matrix",
      "result": "pass",
      "at": "2026-09-21T00:00:00Z",
      "ref": "r10/evidence/matrix/REPORT.md",
      "acceptance": ["Malformed input is rejected"]
    }
  ]
}
```

A relay object reference (for example `objects/evidence/<aa>/<sha>.json`) is
provable by the resolver; a plain path such as `r10/evidence/...` is only a
pointer and does not prove the content was verified. Keep test matrices, full
report bodies and seal member lists in the evidence root, and reference the
seal/manifest by identity. `capacity --long-record-threshold <bytes>` reports a
large field by collection/id/field/size without echoing its value.
