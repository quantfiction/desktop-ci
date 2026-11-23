# Receipt v4: carried reports, forced full runs, nightly cold run (proposal, no code)

Tasks 3c9d94a8 (desktop-ci: receipt v4, forced full runs, nightly cold run) and 676cab30 (nightly must force the
gate test; the desktop backend must honour `--force-tests`), both MindHive project. Branch
`receipt-v4-3c9d94a8`, base main c59f0d9. Status: PROPOSAL. Nothing below is built. Written to be read by the
MindHive lead and the Argus lead before any code is written.

Read first: `docs/DESIGN.md` (Guest Turbo cache, Known limits), `docs/cache-DESIGN.md`, `docs/cache-stage1-report.md`,
`docs/trusted-evidence-DESIGN.md`, and the two 2026-11-16 briefs. Facts below were checked against the code at
c59f0d9 and against the Argus lead's checkout (`desktop-receipt.mjs`, `desktop-ci.mjs`) and MindHive's `batch-gate.sh`.

## 0. The problem in one paragraph

With the cache on, a Turbo HIT on a test task replays the log and writes **no Vitest report**. The census needs one
report per required suite and a floor on the total, so a HIT job fails its own census. The cache already keeps what
is needed: when a green job promotes a test task, the writer stores `evidence/<profile>/<hash>.json` =
`{schema:1, task, hash, report:{the green Vitest report}, origin:{job_id, commit, tree, finished_at}}`. Task C makes
the receipt of a HIT job prove the same tests as the cold job that produced the entry, says in the receipt which
reports were carried and from where, and adds the controls (forced runs, `max_carried`, nightly cold run) that keep
"carried" from becoming "stale".

## 1. Decisions at a glance (my leans; the "Needs you" list in §9 asks you to confirm)

| # | Decision | Lean |
|---|---|---|
| D1 | `report_counts` stays the union of run + carried reports; a new top-level `carried` map says which names were carried | union (callers' census code does not change) |
| D2 | Schema stays **3** for every job without the cache or a force, byte-identical; **4** only for cache jobs and forced jobs | per job |
| D3 | One new `verify-receipt` cause: `carried_refused` (covers `max_carried` and a stale carried origin) | one cause |
| D4 | The cache server serves an entry only if its evidence file exists ("an entry proves itself or is a miss") | yes (small) |
| D5 | The controller decides "forced" from a host-side ledger of the last **promote-confirmed** green, plus the profile's `force_full_paths`; a forced green **replaces** existing entries | yes |
| D6 | `verify-receipt` re-checks `force_full_paths` against each carried entry's own origin commit (needs `--repo`; fails closed if the origin commit is unknown) | yes |
| D7 | `forced_env` lives in the project's `[cache]` table; `--force` needs `[cache]` | yes |
| D8 | Nightly disagreement marks the cache distrusted (next gate job is forced); no automatic wipe | yes |

## 2. (a) Carried reports

### 2.1 What the writer stores

Nothing new is needed for the report itself: stage 1's writer already stores, for every test task it promotes, the
envelope above, keyed by the 16-hex Turbo hash inside the profile's directory (so a toolchain, OS or Turbo-version
change is a different directory, never a cross-profile hit). It only promotes a report that is green (`report_ok`)
from a job whose own census was green (so the report already passed the strict counter/assertion tally, floors and
critical-skip rules). Two small additions (D4/D5):

- the writer also writes an evidence record for **non-test** entries (`{schema:2, task, hash, kind:"other", origin}`,
  no report), so that "has evidence" is a property of every entry, not just test entries. Schema-1 records stay
  readable.
- a `replace` flag (set by a forced job, §3) makes the writer overwrite an existing entry instead of keeping it.
  Without it a forced green could not refresh a stale entry, because stage 1 keeps whatever is already there.

### 2.2 When is a test task "carried"

All of these, per task, read by the census (as the project account, from the job's `.turbo/runs/*.json`
summaries, with the census's existing safe-read rules):

- `taskId` matches the test-task pattern the promote already uses (`<pkg>#test`, `#test:db`, `#test:live`,
  `//#test:scripts`, ...);
- `cache.status == "HIT"` and `cache.source == "REMOTE"` (a replay from the job's own local directory is not the
  store; it is real Turbo behaviour that `source` and `remote` say which; checked against a real summary on this host);
- `execution.exitCode` is 0 or absent, `hash` is 16 hex, the task is listed once, and no summary shows it executing;
- the job wrote **no** report for that task's name (`taskId` with `/` replaced by `+`, plus `.json`: the same rule
  MindHive and Argus already use and the promote reader uses). A report the job did write wins and is counted as
  run; a task is never both.

This covers every HIT test task, not only the profile's required ones, so a carried job's total equals the cold
job's total (a new suite not yet in the profile still counts).

### 2.3 How the census restores and re-validates it

Order matters here, because the validator of a carried report must not be the job:

1. **Census (project account, as today), "carry mode".** Only for a green, cache-used, non-forced job. It reads
   the run reports and the summaries, does **not** yet judge required presence, still judges that every *run*
   report is green, and returns, in addition to the metrics, `carry: {hits: [{task, hash}], reports: {name:
   summary}}` (the strict per-report summary it already computes). For every other job the census request and
   output are exactly as today.
2. **Restore (root worker, via the cache account).** The worker runs a new `restore` mode of `cache_promote.py` as
   `cc-<project>` (same `python -I -B -c`, empty network namespace, no job path), with `{store, profile,
   wanted:[[task, hash]]}` (at most 64). It opens each `evidence/<profile>/<hash>.json` with the cache's safe-read
   rules (no symlink, no FIFO, size cap) and streams back only records whose envelope is valid: `schema` known,
   `task` and `hash` equal the ones asked for, `origin` passes the writer's own `check_origin`, `report` is an
   object. A missing, unreadable or mismatching record is reported by name, never skipped.
3. **Re-validation (root worker).** For each restored report the worker calls the **census's own** strict function
   (`census.report_summary`: counters against assertion records, no `pending`, skipped in a critical suite counted
   with the profile's *current* critical pattern, failed suites) — one definition, not a copy. A restored report that
   fails it is an error, not a skip (it passed the same tally at its origin, so a failure means corruption).
4. **Merge and judge (root worker).** Run summaries + carried summaries go into the one `census.judge_reports`
   call a cold job makes: every required report present at its floor, no failure, none unrun. `tests_passed`,
   `tests_pending`, `critical_skipped`, `reports` and `report_counts` are the sums/union over run **and** carried.
   A missing required report is the same error as today; so is a HIT test task whose evidence is missing.

Why root does the merge: carried numbers never pass through anything the job can write. A job can still forge its
**own** run reports (the documented census limit); it cannot change a carried number, only plant a cache entry via a
forged summary at promote time, which is the stage-1 "Known limit" already documented, unchanged in kind.

### 2.4 The record

Top-level in a schema-4 result (D1):

```json
"cache": "used",
"carried": {"@second-brain+web#test.json": {"hash": "9fb6db39ac2c17cb",
                                            "origin_job": "<32 hex>", "origin_commit": "<40 hex>"}}
```

`origin_job`/`origin_commit` come from the evidence's `origin`, which the root worker supplied when the entry was
promoted, not from anything the later job wrote. `carried` is `{}` for a cold or forced job. Size: at most 64 entries
at about 170 bytes is under 11 KB; the result cap is 64 KiB and `fit_task_times` already trims the optional task times
first (a test builds the worst-case result and asserts it fits).

### 2.5 How floors count run + carried; how `max_carried` bounds it

- Floors need no new logic: carried names are in `report_counts`, so `min_tests_passed`, `required_reports`, the
  "manifest adds up" rule and `critical_skipped` (re-evaluated, §2.3) all see run + carried. Callers' own jq
  (`census_ok` in MindHive's batch-gate) keeps working on `.metrics`.
- `max_carried` (optional field of the trusted profile, an integer 0 to 64): `len(carried) > max_carried` is
  refused. `0` means "a fully cold receipt". Enforced in two places that share one function: the controller's
  `protocol.validate_result` (exit 3, as for any invalid result) and `verify-receipt` (`carried_refused`). The
  controller also treats `max_carried == 0` as "force this job" (§3), so the limit does not cost a wasted run.
- `verify-receipt --max-carried N` lets a caller tighten the profile's bound for one check (for example before a
  deploy) without a second profile file, which would need a second pin. It can only lower the bound.

## 3. (b) Forced full runs

**What forces a job.** The controller (host side, where full git history is) decides; the commit never does.

1. `--force` on `desktop-ci run` (the MindHive `--force-tests` path, 676cab30, and the nightly), or the profile's
   `max_carried == 0`, or no usable ledger entry, or the ledger's base commit is not in the repo, or the ledger is
   marked distrusted (§4);
2. otherwise `git diff --name-only <base> <commit> -- <force_full_paths>` is non-empty;
3. otherwise the required profile does not state all four carry bounds (`force_full_paths`, `max_carried`,
   `max_unforced_age_hours`, `max_unforced_greens`; `cachejob.CARRY_BOUNDS`). They stay optional, so a profile written
   before the cache still validates and pins as it did, but a cache job under it is always forced: a pin that predates
   a `[cache]` table can never let a job carry (Argus c337d288 review, 2026-11-20). Host-side only; no guest file changes.

`force_full_paths` is a new optional field of the trusted profile: at most 32 git pathspecs (letters, digits, `._/*@+-`,
relative, no `..`, none starting with `:`). It belongs to the caller's profile, so a commit cannot turn it off.
Suggested lists (the callers' call): MindHive lockfile, `turbo.json`, root `package.json`, `.desktop-ci.toml`,
`mise.toml`, root `tsconfig*.json`, `tooling/test-setup/`; Argus the same plus `db/`.

**The ledger.** A small host-side file per project, `<state>/desktop-ci/ledger/<project>.json` (same state
directory the machine lock uses, 0600, written by rename while the machine lock is held):
`{schema, identity, green:{commit, tree, job_id, finished_at, cache, tests_passed, report_counts}, history:[last 20
greens], distrusted:null|reason}`. `identity` = SHA-256 of project + toolchain pins + the declared Turbo version
(the same inputs as the guest's cache profile), so a pin or Turbo change is "no ledger" and forces once.

**When the ledger advances.** Only on a **confirmed promote**: after the verdict line, the worker prints one more
line when its promote ends, `CI_DESKTOP_PROMOTE: {"job_id", "ok": true|false}` (today the promote's outcome is
visible only in a root-only log; the controller already reads until the unit exits, so it sees the line; older
controllers ignore unknown lines). A green job with `ok: true` becomes the new base. A promote that failed or was
skipped for lack of time leaves the ledger on the older base, which is safe: the next diff is against an older base,
so it forces at least as often.

**Why that base is the right one (an argument, and a test).** Invariant: every entry in the store was executed at
a commit with no `force_full_paths` change between it and the ledger's base. A forced green re-executes everything
and (with `replace`) refreshes every entry it ran, so the invariant holds with base = that job; a non-forced green
had no force-path change since the previous base, so it holds with base = that job; red, unpromoted and failed
promotes change neither store nor ledger. Eviction and wipe only remove entries. A property test replays random
histories of commits, force-path edits, reds and failed promotes against a model store and asserts no stale entry is
ever replayed. Stated limit: one controller per project. A second controller with its own ledger could base on a
different commit; the verify-time check (D6, §5) and the nightly bound that.

**What the guest does with `force: true`** (request field, present only when true, so ordinary requests are
byte-identical): no cache server is started and no bridge or `TURBO_API` is set, so every task executes (the job's
own directory is empty); the config's `[cache] forced_env` (static test-only names, for MindHive
`GATE_TEST_FULL = "1"` and `PREFLIGHT_FORCE_TESTS = "1"`, validated like `[env]`) is added to the inside phase; and
the result records `cache: "forced"`, `carried: {}`. On a green forced job the promote runs with `replace: true`.
Note for MindHive: `turbo.json` lists those two names in `//#test:scripts` `env`, so they change that task's hash; its
forced entry is separate from the normal one and the nightly does not refresh the normal one. Declared inputs
still miss on their own; this only affects tasks that declare the forcing variables.

The controller also checks the result's `cache` field against what it asked: a forced request must come back
`forced`, a non-forced cache job `used` or `unavailable` (the server did not answer; then `carried` must be `{}`).

**Bounding drift without a nightly: `max_unforced_age_hours`, `max_unforced_greens`.** Two more optional integer fields of the
trusted profile (`1` to `720` hours, `1` to `20` greens; the ledger keeps 20 greens, so a larger count could never be reached).
Without them nothing below applies and a job decides exactly as before; a profile that omits them normalizes and hashes as it
always did (a test pins the MindHive example profile's file hash and normalized hash). With either one set, the controller
looks at the newest **forced** green in the ledger history (`cache: "forced"`; `used` and `unavailable` are not cold runs) and
forces the job when:

- the history holds **no forced green** (never one, or trimmed off by the 20-entry or the byte cap): the ledger cannot show when
  the store was last cold, so it reads as "long ago". Trimming therefore only makes it force sooner;
- that green's `finished_at` is **older than** `max_unforced_age_hours` (strictly: exactly that old is not older); or
- `max_unforced_greens` greens were recorded **after** it (so at most that many unforced greens in a row).

The reasons are `no forced green in the ledger history, ...`, `the newest forced green is older than N hours ...` and
`N greens followed the last forced green ...`. They come after `requested`, `max_carried == 0`, no ledger, distrusted, an
unfinished forced job and no base, and before the git checks (so a bound hit costs no git call). A forced green resets both.

*Clock.* `decide` takes the time from its optional `at` argument (seconds since the epoch; tests inject it) and from
`time.time()` otherwise. A forced green dated in the future by up to an hour (the clock stepped back) has age zero, so it
counts as not old only until the clock passes it. One dated further ahead is not believed and forces, so a clock that was once
far ahead cannot switch the age bound off. A date that cannot be parsed forces as well. A forced green costs one cold run;
the next green carries a sane date.

*Proof.* Unit tests for the history edges (empty, exactly 20 greens, the age at `==` and `+1 s`, distrusted, pending, a forced
green that fell off the history, skew), and the ledger property test's second run with a model clock: no job is carried more
than `max_unforced_greens` unforced greens, or more than `max_unforced_age_hours`, after the newest forced green, and no store
entry that is carried is older than the age bound. The model fails when the bound is removed or made one step looser.
The rule is part of the controller only: `verify-receipt` and the receipt are unchanged, and a job without `[cache]` never reaches
it.

### 3.1 What "one controller per project" means: one host and state directory, not one program

The unit is **a host plus its desktop-ci state directory** (`$XDG_STATE_HOME/desktop-ci`, default
`~/.local/state/desktop-ci`; the directory that already holds `desktop.lock`). It is not one calling program. The
ledger is keyed by **project**, not by caller, repo path or worktree, and lives in that directory, so every caller on
the host that shares the directory shares one ledger per project.

Argus today has two callers of `desktop-ci run` for project `argus`: the poller (`argus-desktop-ci.service`) and
`mise run desktop-gate`. Both run on the controller host as the same user with the same state directory, so they share one
`ledger/argus.json` and see each other's greens. That is what we want, because they also share one guest cache store
(`/var/lib/desktop-ci/cache/argus/`): the ledger has to describe the same population of entries the store holds.
MindHive's gate is a third caller, of project `mindhive`, with its own ledger file; `nightly` is another caller of
whichever project it names.

**The ledger write is safe with two callers.** `run` takes the machine-wide lock (`desktop.lock`, plus any `--lock`
files) before anything else and holds it until `run_locked` returns. The whole sequence is one critical section under
that lock: read the ledger, decide forced or not, run the job, read the promote line, write the ledger. A second caller
blocks on the same lock (as every second job does today), so it cannot read a ledger that a running job is about to
change, and it never decides from a base the first caller's job has already moved. The write is a temp file in the same
directory, `fsync`, then `rename`, so a crash or kill leaves the old ledger or the new one, never half of one, and the
ledger only advances after the confirmed promote line, so a caller killed mid-job changes nothing. `cache wipe` takes
the same machine lock and deletes the project's ledger (an empty store has nothing stale in it, and "no ledger" forces
the next job once). What each caller sees: its own exit codes, result file and stdout, exactly as before; plus one new
stderr line, `forced: <reason>` or `cache: carry allowed (base <sha>)`, and the other caller's last confirmed green as its
diff base. A caller that has not got the base commit in its repo (a different clone of the same project) forces once and
re-bases.

**If two state directories ever exist** (a second user or host, or `XDG_STATE_HOME` set differently for one caller), they
have two ledgers and two machine locks (the guest's admission lock still serialises the jobs, a second job is refused
with status 75, but the host-side critical section no longer covers both). That is unsupported, but it fails safe, in
three layers: (1) a new directory has no ledger, so its first job is forced, which re-executes every task and replaces
the entries it ran; (2) each ledger can be older or newer than the store, so a non-forced job may carry an entry that
was executed at a commit that does not match its own base: `verify-receipt` re-checks every carried entry's own origin
commit against `force_full_paths` (D6) and refuses with `carried_refused` if a forced path changed between that origin
and the commit; (3) the nightly cold run re-executes and replaces everything it can once a day, so undeclared-input
staleness is bounded by a day. The setup guidance is to give every caller the same state directory. The ledger stores its own absolute path
(`state_dir`); a ledger that was copied or moved is treated as absent, so it forces once rather than being believed.

## 4. (c) The nightly cold run

`desktop-ci nightly --repo DIR --branch NAME --project P --require FILE [--result FILE] [--lock F]`

**What it runs.** One `checks` job at the tip of `NAME` (as the caller's repo has it; no fetch) with `force: true`,
the caller's profile, and the same locks as `run`. Same validation as `run`, then the full `verify-receipt` check on
the result. A green cold job re-proves the head with nothing carried, refreshes the cache's entries (replace), and
becomes the ledger's base.

**How it compares.** The ledger history holds, per recent green, its commit, tree, `cache` mode and
`report_counts`. The nightly looks for the latest confirmed green on the **same tree** as the tip:

| Cold result | Earlier same-tree green | Outcome | Exit |
|---|---|---|---|
| green | none, or cold, same counts | agrees | 0 |
| green | cached, report counts differ | `count_drift` (evidence disagreement) | 4 |
| red | none | ordinary red (a new commit may simply be broken) | 1 |
| red | cold (forced) | flaky test, not a cache fault; recorded as such | 1 |
| red | **cached** | **green-cached vs red-cold: DISAGREEMENT** | 4 |

Exit 3 (desktop unavailable) records nothing. A one-line JSON summary goes to stdout; a record goes to
`<state>/desktop-ci/nightly/<project>.jsonl`.

**On a disagreement.** The ledger is marked `distrusted` with the reason, so the **next gate job is forced** and, if
green, replaces every entry and clears the mark. No automatic wipe (a flaky test would otherwise wipe daily); the
operator's tools stay `desktop-ci cache wipe` and `--force`. The Argus and MindHive sides decide how to alert on exit 4.

**676cab30 (MindHive side), built in phase 2 as a separate MindHive commit (in the MindHive worktree I was given), not in this repo:**
`batch-gate.sh gate --force-tests` passes `--force` to `desktop-ci` (today the desktop backend ignores it, the
local backend exports `PREFLIGHT_FORCE_TESTS`); the nightly recipe is `desktop-ci nightly --repo ... --branch
develop --require scripts/overseer/desktop-required.json`; MindHive's `.desktop-ci.toml` gets `[cache] turbo =
"2.9.12"` plus `forced_env` only at stage 3, which is not this task. Until stage 3 there is no cache table, so
`--force` is refused (D7) rather than silently doing nothing.

## 5. (d) Receipt schema and `verify-receipt`

### 5.1 Exactly which fields change

| Where | Change | Old receipts |
|---|---|---|
| Result, top level | schema **4** adds `cache` (`"used"`, `"forced"` or `"unavailable"`) and `carried` (object). Schema 3 has neither. `validate_shape` accepts exactly one of the two field sets, chosen by `schema` | a schema-3 result is not changed by one byte |
| Result `metrics` | unchanged fields; `report_counts`, `tests_passed`, `reports` now include carried reports | n/a |
| Request | `force: true` only when forced; none otherwise | unchanged |
| `expected` (controller) | optional keys `schema` and `force`, passed only for cache/forced jobs; absent means "schema 3" | unchanged |
| Required profile | optional `force_full_paths` (list) and `max_carried` (int); omitted keys are omitted from the normalized form, so an old profile normalizes to the same dict and hashes the same | unchanged (note: editing a profile file changes its pin, as it always has) |
| `.desktop-ci.toml` | `[cache]` gains optional `forced_env`; a config without it normalizes and hashes as before | unchanged |
| `verify-receipt` | schema-4 path; new cause `carried_refused`; `--max-carried N`; per-origin `force_full_paths` check | schema-3 path identical, same messages |

Schema-4 extra checks in `protocol.validate_shape`/`validate_result`: `cache` in the three values; `carried` names
match the report-name pattern and are a subset of `report_counts`; hashes 16 hex, jobs 32 hex, commits 40 hex; at most
64; `cache != "used"` or the job red implies `carried == {}`; the controller's expected schema/force match; and the
shared `max_carried` check.

### 5.2 New `verify-receipt` cause

`carried_refused`: the receipt carries more reports than the profile (or `--max-carried`) allows, or a carried
entry's origin commit predates a change to a `force_full_paths` path (checked with `git diff --name-only <origin>
<commit> -- <paths>` in `--repo`; an origin commit the repo does not have is refused, fail closed). Exit 3, like
`census_floor`. It comes after `census_floor` in the check order. The stable set becomes the existing eight plus this
one. Callers: MindHive's `receipt_cause` already truncates unknown causes to a safe word for the gate row; Argus's
`checkReceipt` throws the verdict's message on any non-zero exit. Neither needs a change to keep working.

### 5.3 What stays byte-identical, and how it is proved (written first, green on base)

All of these are recorded from **c59f0d9** before any code changes, committed as the first commit, and must pass
unchanged at the end:

1. **Verdict corpus.** A set of schema-3 receipts (green, red at each step, each existing cause, thin census, bad
   pin/tree/commit/project, malformed fields) in **both shapes**: Argus's (16 reports, `census=preflight-history`,
   the real `required.json` shape, plus one of the Argus lead's real receipts as a fixture) and MindHive's (33 reports
   from `examples/mindhive.desktop-required.json`). For each, the recorded `--json` stdout, stderr line and exit status
   of `verify-receipt`, and the writer's `validate_result` accept/refuse. The new code must reproduce them byte for
   byte, including the message strings (the schema-3 path keeps "schema 3" in its text).
2. **Census golden.** Recorded `census.collect` outputs for green, red, and warm jobs with and without Turbo summaries
   and `task_times`, both shapes, from a fixture checkout; the request has no `carry` key, so output must not change.
3. **Worker recorded trace.** `tests/test_cache_inert.py` and its `golden/inert-worker-trace.json` already replay
   `worker.main()` for seven scenarios (Argus example, MindHive-shaped green/red/warm/bisect, tcp services). They stay,
   gain an Argus-shaped `preflight-history` scenario with summaries, and must still match: a project without `[cache]`
   gets schema 3, no `cache`/`carried`, no new output line, no promote, no new request key. The same test still makes
   every cache function raise if an uncached job touches it, now including `restore`.
4. **Controller recorded request.** `run_locked` with a stubbed transport for a no-cache config: the request's key set
   and the `expected` dict equal the base's.

### 5.4 What Argus callers must change

Nothing to keep working. `run --require --result` and `verify-receipt --json` have the same arguments, and a project
with no `[cache]` table (Argus today) produces schema-3 receipts. When Argus adopts the cache its side is: a `[cache]`
table; `force_full_paths` (and optionally `max_carried`) in `required.json`, which re-pins the profile exactly as a
floor edit does today, so schedule it with the receipts walk in mind; run the phases with `--summarize`; stop passing a
no-cache flag on the gate path; a nightly timer for `desktop-ci nightly`. `desktop-ci.mjs profile --from <result>`
should be fed a forced/cold result, because a cached result's `report_counts` is the union (still correct, but not a
fresh measurement).

### 5.5 Binding condition for step 6: schema 4 is accepted only for a cache-enabled job

Added 2026-11-17 on the overseer's condition, which the lead accepts. Once `verify-receipt` accepts schema 4 it accepts
it **only for a cache-enabled job**: the commit's `.desktop-ci.toml` (read from `--repo`, which `verify-receipt`
already does for the tree and the steps) has a `[cache]` table, or the caller's expectation says schema 4 (a
`--schema 4` argument, which a caller that has no repo checkout uses; the profile alone never turns it on). For a
project or commit **without** `[cache]`, which is every Argus commit, a schema 4 receipt stays refused, exactly as
today. Reason: `cache: used` with a non-empty `carried` counts test reports that never ran at that commit. No legitimate
Argus schema 4 receipt exists, so accepting one there could only be an error or a forgery.

Consequences for the goldens, all decided now:

- the recorded case `extra-carried-field` stays **refused in the Argus-shaped world**, forever;
- it may flip to accepted **only in a cache-enabled, MindHive-shaped case** (a commit whose toml has `[cache]`), and only
  with the lead's approval at step 6;
- one more Argus-shaped case is added now (before step 6), recorded from c59f0d9 as refused: "schema 4 with a
  non-empty `carried`, no `[cache]`". It must stay refused after step 6, with the same verdict.
- the refusal for a schema 4 receipt without `[cache]` is the first check after the shape check and carries the
  existing `schema` cause (no new cause for it), so an Argus caller sees one of the verdicts it already handles.

## 6. (e) Failure modes

| Case | What happens |
|---|---|
| Tampered report in the store | Only `cc-<project>` writes the store, so it takes the cache account or root. A damaged file fails JSON, envelope, counter-tally or hash/task match at restore: **error, no green**; remedy `cache wipe`. A *consistent* forgery cannot be detected without a MAC (not proposed: same trust level as the account that holds the store). |
| Forged promote (hostile commit plants an entry by forging summaries) | Unchanged stage-1 Known limit, documented in DESIGN.md; carried does not widen it (the job still cannot alter a carried number). Review, the nightly cold run and `cache wipe` are the answers. |
| Stale carried report | Two layers: the controller forces when the base diff touches `force_full_paths` (§3), and `verify-receipt` re-checks every carried origin (§5.2). The nightly bounds undeclared-input staleness to a day, because it re-executes and replaces every entry it can. |
| Cache entry without evidence | D4: the server does not serve it, Turbo misses and re-executes the task. Backstop: if one is served anyway (evidence deleted mid-job by root), the restore reports the missing task by name and the job fails closed (exit 3, message names the task; remedy `desktop-ci run --force` or `cache wipe`). |
| Evidence present, entry gone | Orphan evidence is already removed by `evict`; evidence without an archive is never used. |
| Cache wipe mid-flight | Wipe holds the project's admission lock, as a job does, so it cannot overlap one. Between jobs, a wiped store means all MISS: a cold, valid schema-4 job with `carried: {}`; the ledger is untouched and harmless. |
| Cache server did not start | Job runs cold, `cache: "unavailable"`, `carried: {}`. Not a failure (an optimisation failed), as today. |
| More than 64 hits, or oversize evidence | Fail closed with a clear message. |
| Promote fails after a green | Verdict unchanged; ledger does not advance (safe, §3). |
| Controller has no/old/corrupt ledger, new host, or pins changed | Forced once. Safe, costs one cold run. |
| Two controllers for one project | Not supported by the ledger (stated limit); D6 and the nightly cover it. |
| Level-1 switch-off | I read "Level-1" as the cheapest switch: take `[cache]` out of the job. Controller-side, `desktop-ci run --no-cache` (and `DESKTOP_CI_CACHE=off`) strips the table from the config it sends, so the job is a plain cold schema-3 job with the full census and no commit is needed. Removing `[cache]` from `.desktop-ci.toml` does the same durably. Higher levels, unchanged: guest policy `"cache": false` (jobs with the table are then refused) and `cache wipe`. **Tell me if "Level-1" meant something else.** |
| Old verifier, new receipt | Verification is versioned with the writer in this checkout (`desktop-ci verify-receipt` is the only definition), so there is no older verifier in use; a schema-4 file given to older code fails its schema check, closed. |

## 7. Not in scope

Guest provisioning (no change: restore reads the store as the existing cache account, code ships per job), enabling
the cache for MindHive (stage 3), Argus's own changes, the pnpm-store account, and the HMAC idea above. A forged
carried report from outside the store is not a goal beyond what the census already guarantees.

## 8. (f) Build plan

Order (each step test-first; every commit keeps `mise run test` green):

1. **Goldens (tests only, recorded on c59f0d9).** verdict corpus in both shapes, census golden, controller-request
   golden, Argus-shaped inert scenario. ~350 lines of tests and fixtures.
2. **Config/profile/protocol.** `[cache] forced_env`; profile `force_full_paths`/`max_carried`; schema 4 shape and
   `carried`/`cache` rules; optional expected keys; shared `max_carried` check; cache identity function.
   ~140 lines + ~35 tests.
3. **Census carry mode.** hits from summaries, deferred required-judging, `carry` output. ~90 lines + ~25 tests
   (HIT local vs remote, missing report, report present wins, duplicate/conflicting summaries, bounds, no-summary).
4. **Cache programs.** `restore` mode; writer `replace` and evidence for non-test entries; server evidence gate.
   ~170 lines + ~35 tests (symlink/FIFO/oversize/mismatch/schema, replace semantics, server 404 without evidence).
5. **Worker.** `force`, forced env, no server when forced, restore + root merge + `judge_reports`, schema-4 result,
   `CI_DESKTOP_PROMOTE` line, promote `replace`. ~170 lines + ~30 tests (merge arithmetic, tamper/mismatch/missing,
   floors run+carried, size).
6. **verify-receipt.** schema-4 path, accepted only for a cache-enabled job (§5.5: `[cache]` in the commit's toml, or
   `--schema 4`; refused otherwise, with the Argus-shaped goldens unchanged), `carried_refused`, `--max-carried`,
   per-origin diff. ~140 lines + ~35 tests, and `WriterParityTests` extended to schema 4.
7. **Controller.** `--force`, `--no-cache`, force decision, ledger, trailer parse, expected schema/force. New
   `ledger.py`; `nightly.py` (comparison table above). ~330 lines + ~45 tests including the stale-entry property
   test, and a mutation pass (about 25 mutants of the new rules, as in stage 1).
8. **Docs.** `DESIGN.md` (trust table, Known limits item removed, verify section), `cache-DESIGN.md`, a stage report.
   Then the MindHive-side edits for 676cab30 in a separate MindHive commit.

Estimate: about 1,100 lines of code and 1,900 of tests; 1.5 to 2 days (the task's estimate), about 40% of it the goldens
and the mutation pass. Unit suite grows from 395 to about 600 tests, still under two minutes.

**Final proof (needs the lead's go, and I will ask first):** with the guest cache enabled on a throwaway
config, one cold forced MindHive job, then one cached job at a nearby commit; `verify-receipt` green on both; compare
`tests_passed` and `report_counts` of the cached job against the cold one; then a deliberately damaged evidence file on
a scratch store to see the fail-closed message. One desktop job at a time, both locks probed free, Argus first.
I will not touch the guest snapshot, the prod DB or push anything.

## 9. Needs you (my leans in brackets)

1. D1 union `report_counts` plus a separate `carried` map [yes].
2. D2 schema 3 unchanged for non-cache jobs, schema 4 for cache and forced jobs [yes].
3. D3 one new cause `carried_refused` [yes], and `verify-receipt --max-carried` [yes].
4. D4 serve only entries with evidence (touches the reviewed stage-1 server and writer, about 40 lines) [yes; the
   fallback is fail-closed-only, which wastes a job and needs a wipe].
5. D5/D6 ledger of the last promote-confirmed green, forced greens replace entries, and verify re-checks each origin
   against `force_full_paths`, refusing an origin the repo lacks [yes; the strict part is the one that can refuse a
   receipt, say if you want it softer].
6. D7 `forced_env` in `[cache]`, `--force` needs the cache [yes].
7. D8 disagreement marks the cache distrusted rather than wiping [yes].
8. Confirm my reading of "Level-1 switch-off" (§6).
9. The Argus lead: any objection to schema 4 existing only for cache/forced jobs, the single new cause, and
   `force_full_paths`/`max_carried` being optional profile fields (adding them re-pins, as any profile edit does)?
