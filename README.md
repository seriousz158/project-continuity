<h1 align="center">Project Continuity</h1>

<p align="center"><strong>One project. One current state. Any coding agent.</strong></p>

<p align="center">
  A local-first Agent Skill and CLI for reliable project progress across Codex, Claude Code, Kimi Code, ZCode, OpenCode, and other compatible agents.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="https://github.com/seriousz158/project-continuity/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/seriousz158/project-continuity/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/seriousz158/project-continuity/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/seriousz158/project-continuity"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg">
  <img alt="Standard library only" src="https://img.shields.io/badge/dependencies-stdlib--only-success.svg">
</p>

---

`project-continuity` keeps the current project goal, tasks, blockers, evidence,
decisions, and exact next step in one reviewable file:

```text
.relay/CURRENT.md
```

The file contains authoritative structured JSON and a generated Markdown view.
Agents read the same state, writes use revision checks and a writer lease, and a
formal handoff releases that lease for the next agent. When the file approaches
its schema limit (32 KiB for v4+), old operation receipts are archived synchronously and
losslessly; project records are never truncated. No chat replay, daemon,
database, cloud service, or model call is required.

## Why it exists

Coding agents are good at reading code, but chat history is not durable project
state:

- a new session may not know what was actually completed;
- prose notes can claim success without acceptance evidence;
- two agents can overwrite each other's updates;
- a finished task can be confused with merge, release, deployment, or an
  external experiment;
- multiple checkpoint files become competing sources of truth.

Project Continuity turns those failure modes into explicit protocol checks while
keeping the project state small enough for humans to review.

## What it maintains

```text
.relay/
├── CURRENT.md    # sole authority for current project progress after cutover
├── .gitignore    # keeps local runtime data local by default
├── history/      # immutable prior revisions
├── receipts/     # content-addressed receipt segments (v3+, local by default)
├── objects/      # content-addressed evidence, Markdown and cold archive (v4+)
└── inbox/        # optional, unmerged agent input
```

Inside `CURRENT.md`:

| Record | Purpose |
| --- | --- |
| Project | Goal, lifecycle state, current task, exact next step, and separate outcome fields |
| Tasks | Stable IDs, owner, dependencies, acceptance conditions, and lifecycle status |
| Blockers | Open or resolved blockers with an explicit resolution |
| Evidence | Immutable checks tied to task acceptance and a captured code baseline |
| Decisions | Immutable conclusion, rationale, and related task IDs |
| Extensions | Namespaced project-specific current fields |

Task status is deliberately small: `todo`, `doing`, `blocked`, `done`, or
`cancelled`. A task cannot become `done` without current-generation passing
evidence for every acceptance condition.

## How it works

```mermaid
flowchart LR
    A[Agent A] -->|status --brief| C[.relay/CURRENT.md]
    C -->|read-only context| W[Work and verify]
    W -->|save --acquire at a checkpoint| C
    W -->|share recorded state| H[Handoff]
    H -->|continue read-only| B[Agent B]
    B -->|status --brief| C
```

1. **Inspect** — start with read-only `status --brief`. It gives a `drift` flag,
   `current_task`, uncovered acceptance counts, and up to three recent evidence
   IDs/results. For `next_step`, the blocker list, or Git baseline details, go
   straight to full `status` or `handoff`. `status` and `validate` never initialize
   a project.
2. **Work and verify** — continue from the recorded state without taking a
   lease just to start. Read-only continuation makes no writes.
3. **Group changes** — combine task status, evidence, decisions, blockers, and
   related `next_step` from the same event into one checkpoint patch. Honor
   project-required checkpoints and manual-only overrides. No per-message
   writes, watchers, Git commits, or external actions.
4. **Save** — `save --acquire` checks the expected revision and rechecks Git
   drift in the write transaction. It refuses a live foreign lease and names
   its holder. On success it acquires, writes, and releases in one revision:
   the prior state is snapshotted and capacity governance runs under the same
   lock before atomic replacement.
5. **Recover** — only an expired lease or supported history repair can enter the
   explicit recovery path.

## Quick start

Run the bundled script from a checkout or installed Skill directory.

```bash
# Explicit initialization is the only operation that creates .relay/
python scripts/write_current.py init --root /path/to/project --name "My Project"

# Read-only overview
python scripts/write_current.py status --brief --root /path/to/project

# Optional read-only structure check
python scripts/write_current.py validate --root /path/to/project
```

Use the revision you read (0 after `init` here) to write a standalone
checkpoint with one structured patch:

```bash
python scripts/write_current.py save --acquire --root /path/to/project \
  --writer agent-a --expected-revision 0 --input examples/change.json
```

A clean drift check at the start does not cover later edits. If the save
reports drift, review the recorded and observed Git baselines and the changes.
Only a human may authorize `--allow-drift` after review; agents must not add
it automatically.

Use `resume` → `update` → ordinary `save` only when you need to hold Relay write
ownership across steps. The lease protects Relay writes, not the working tree.
Do not `resume` merely to take a lease or as a prelude to `save --acquire`.
The default lease lasts 30 minutes. This alternative starts at revision 0 on
a fresh relay:

```bash
python scripts/write_current.py resume --root /path/to/project \
  --writer agent-a --expected-revision 0 --operation-id resume-001

python scripts/write_current.py update --root /path/to/project \
  --writer agent-a --expected-revision 1 --operation-id update-001 \
  --input examples/change.json

# Record the next step and release the lease, keeping the project active
python scripts/write_current.py save --root /path/to/project \
  --writer agent-a --expected-revision 2 --operation-id save-001 --input - <<'JSON'
{"project":{"status":"active","next_step":"Add an empty-input regression case"}}
JSON
```

Unlike `update`, either form of `save` releases the lease and changes an
`active` project to `paused` unless the patch sets `project.status`.

In the same continuous context, reuse the returned `revision` and `lease_until`.
On replay, use `current_revision` and the returned current `writer` and
`lease_until`, not the receipt's historical revision. Retry an operation ID
only with identical arguments and input. On conflict, read the current state
and confirm the patch still applies; don't just change the expected revision.

Capacity is handled automatically. A new project starts on v6, whose document
limit is 32 KiB. At 80% of the limit older operation receipts move losslessly to
`.relay/receipts/` in batches of at least 16 (16 stay inline). If the document
is still above that line, finished tasks, resolved blockers and the evidence and
decisions bound only to them move into a lossless cold archive under
`.relay/objects/`; `archive --id <record-id>` prints any of them verbatim.
Preview receipt compaction, or apply it with an owned live lease and its
current revision:

```bash
python scripts/write_current.py compact --root /path/to/project
python scripts/write_current.py compact --apply --root /path/to/project \
  --writer agent-a --expected-revision <n> --operation-id compact-001
```

`compact` without `--apply` is read-only. A one-off `--no-auto-compact` option
is available on `resume`, `update`, and `save`; it never bypasses the hard
limit. History snapshots and unreferenced objects are never deleted
automatically; `gc` reports what could be freed and `gc --apply --plan-id <id>` (with the live
lease) deletes snapshots beyond the newest 50 and objects nothing kept reaches.

For an explicit cross-client transfer, export and verify a controlled bundle;
history, inbox, locks, and backups remain local:

```bash
python scripts/write_current.py export --root /path/to/project \
  --output /tmp/project-continuity-handoff.zip
python scripts/write_current.py verify --bundle /tmp/project-continuity-handoff.zip
```

See the [command reference](references/commands.md) for migration, recovery,
custom lease duration, standard-input changes, capacity preview/compaction, and
reviewed Git drift.

## Common workflows

| Situation | Recommended flow |
| --- | --- |
| Start a new project | Explicit `init`, then inspect the generated state |
| Begin or resume work | `status --brief`, or full `status` / `handoff` if you need details |
| Record task or blocker progress | One typed checkpoint patch with `save --acquire` |
| Hand work to another agent | Save a new checkpoint if needed (`save --acquire`, or ordinary `save` to close a multi-step lease); the recipient reads without writing |
| Continue in a fresh session | Read-only `status --brief` or go straight to `status` / `handoff` for the next step and blockers |
| Hold the Relay lease across steps | `resume` → `update` with progress → ordinary `save` to release the lease |
| Upgrade an existing relay | Back up `.relay/` → `migrate --to-latest` dry run → review steps and source hash → explicit apply |
| Convert a v1 relay document | `migrate --to-latest` (or `migrate`) → review `mapping_review_required` before cutover |
| Read archived history | `archive` to list, `archive --id <record-id>` for one record verbatim |
| Reclaim disk space | `gc` report → review → `gc --apply --plan-id <id>` with the live lease |
| Check how strong the evidence is | `coverage`: `assurance` per row; `verified` needs references that resolve |
| Repair after interruption | `status` + `validate` → `recover` only after lease expiry |

## Core guarantees

| Guarantee | Enforcement |
| --- | --- |
| One current-progress authority | One managed JSON block in `.relay/CURRENT.md`; Markdown is derived |
| No accidental initialization | Only explicit `init` creates relay state |
| No stale overwrite | Revision compare-and-swap on every mutation |
| One active submitter | Writer lease plus local OS file lock |
| Safe retries | Operation ID and input hash produce an idempotent receipt |
| Evidence-backed completion | Acceptance coverage and task generation are validated |
| Crash-safe commit | Prior-version snapshot, temporary file, sync, and atomic replacement |
| Bounded protocol growth | At 80% capacity receipts move to a content-addressed chain in batches; on v6 finished records move to a lossless cold archive |
| Honest verification | Each evidence reference is graded `claimed` to `ref_bound`; `verified` is never claimed for self-reported references |
| Git-aware resume | Branch, HEAD, index, tracked bytes, dirty and untracked state are distinguished |
| Conservative input handling | Path/link checks, 32 KiB from v4, and common-secret detection |

These protections coordinate cooperating local processes. They do **not** form a
distributed lock against another machine or a malicious process with equal OS
permissions.

## One authority, not one data warehouse

After explicit initialization of a new project, `CURRENT.md` is the sole
authority for **current project progress**. Existing projects keep their prior
business authority until field mapping and every active reader have been
reviewed and cut over.

Historical test reports, source code, experiment artifacts, release records,
and domain-specific evidence remain in their owning locations. Continuity
references them instead of copying everything into the relay file.

A task marked `done` never implies that code was merged, released, deployed, or
executed externally. Those outcomes are recorded separately.

## Migration

Unflagged migration converts v1 to v2; use --to-latest for later steps. It does not infer an
arbitrary project schema or rewrite project verifier logic.

```bash
# Preview: no writes
python scripts/write_current.py migrate --root /path/to/project

# Apply only after reviewing the preview and exact source hash
python scripts/write_current.py migrate --root /path/to/project --apply \
  --source-sha256 <hash-from-preview> \
  --writer agent-a --expected-revision <n> --operation-id migrate-001
```

Applied migration sets `mapping_review_required=true`. Keep it `UNVERIFIED`
until project-specific mapping and reader cutover are complete. Pause progress
edits during cutover and never dual-write the old and new authorities.

## Safety and scope

Project Continuity intentionally does not:

- capture or replay complete conversations;
- start a watcher, background scan, scheduler, or model;
- execute commands stored inside relay content;
- commit, push, merge, release, deploy, or run external experiments;
- silently take over an active writer;
- automatically resolve Git conflicts or choose the newest timestamp as truth;
- claim that best-effort secret detection is complete redaction.

Runtime data stays local by default. If a team explicitly chooses Git sharing,
v2/v3 inline progress can use `CURRENT.md` plus its intentional ignore rules
(and any reachable receipt segments). v4+ CURRENT is an entrypoint, not a
self-contained copy: transfer with `export` / `verify`, or deliberately share
CURRENT with all reachable objects and receipt segments. Do not share unrelated
history, inbox, locks or the whole `.relay/` directory. Review conflicts by stable record ID.

Git fingerprinting is bounded to 256 MiB of tracked worktree content and fails
closed on unsupported links, submodules, non-regular files, unmerged indexes,
or unavailable data. Repositories that rely on line-ending conversion or clean
filters may be conservatively reported as dirty.

## Compatibility

The Skill follows the open [`SKILL.md` Agent Skills
format](https://agentskills.io/specification). It is designed for Codex, Claude
Code, Kimi Code, ZCode, OpenCode, and other clients that can discover Agent
Skills or repository instructions. Discovery paths and reload behavior vary by
client, so installation, discovery, script invocation, and real cross-session
behavior must be verified separately.

The CLI supports macOS, Linux, and Windows on Python 3.11, 3.12, 3.13, and 3.14.
GitHub Actions runs all twelve OS/Python combinations.

## Installation

Download the complete archive from the [latest
release](https://github.com/seriousz158/project-continuity/releases/latest), or
clone the repository:

```bash
git clone https://github.com/seriousz158/project-continuity.git
cd project-continuity
python scripts/write_current.py --help
```

Copy the **complete** `project-continuity` directory to the Skill destination
used by your client; do not copy only `SKILL.md` or the entry script. If an
installation already exists, inspect and back it up before replacement. Reload
or restart a client only when it is safe, then verify discovery and run tests
from the installed directory.

## Verification

The `v0.6.0` suite covers the v6 cold archive and its
lossless migration, receipt batching, garbage collection, evidence assurance,
archived retries, injected storage failures, and clean package execution.
The [CI matrix](https://github.com/seriousz158/project-continuity/actions/workflows/ci.yml)
covers macOS, Linux and Windows on Python 3.11–3.14. See the release notes for
commit-specific results. A private historical-snapshot capacity rehearsal
preserved project records and custom Markdown; it did not apply pending
business changes or authorize live project cutover. Client discovery, script
execution and actual model-session reload are separate verification levels.

```bash
python -m unittest discover -s tests -v
python scripts/package_skill.py /tmp/project-continuity-v0.6.0.zip
```

The deterministic packager includes only its allowlisted source files and produces a
SHA-256 sidecar. It refuses to overwrite an existing archive or checksum.

## Documentation

- [Command reference](references/commands.md)
- [Protocol and data model](references/protocol.md)
- [Chinese README](README.zh-CN.md)
- [Changelog](CHANGELOG.md)
- [Security policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md)

## Project status

- Latest stable release: [`v0.5.0`](https://github.com/seriousz158/project-continuity/releases/tag/v0.5.0)
- Runtime dependencies: Python standard library only
- Default mode: local, explicit, no background service
- License: [MIT](LICENSE)

Copyright (c) 2026 seriousz158. [NOTICE](NOTICE) preserves applicable attribution
for portions influenced by `liu676767/codex-project-checkpoint-memory`.


## v0.6 low-cost sessions

```bash
python scripts/write_current.py status --brief --root <project>
python scripts/write_current.py save --acquire --root <project> \
  --writer <writer-id> --expected-revision <n> --input change.json
python scripts/write_current.py capacity --acquire --root <project> \
  --writer <writer-id> --expected-revision <n> --input change.json
```

Resume/update/save derive an automatic operation ID when omitted. Retry with
exactly the same inputs; explicit IDs still win. Reuse the returned revision
(and current_revision on replay), rather than rereading status after each write.
Other mutating commands still require explicit operation IDs where applicable.
Brief reduces output, not integrity I/O; it cannot replace completion gates.
Capacity extension/tombstone hints never archive or delete anything. Existing
relay discovery does not prove automatic loading in every client. The 12-job CI
matrix is a configured target, not a claim that an unpublished build passed it.

Use `--version` to identify the CLI. For task context, use `handoff --task <id> --brief --include-decisions`. Follow truncation hints before drawing conclusions. Use `capacity --cycle` for a multi-step lease preview.
