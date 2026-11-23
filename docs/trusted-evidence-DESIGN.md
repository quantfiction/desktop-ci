# Trusted evidence: design only (not built)

Status: proposal (not built). From an external review, finding P1.

## The gap

Today the repo's own wrapper runs the checks **and** writes the evidence the census reads:
Argus `packages/test-run-log/src/desktop-phase.ts` and MindHive `scripts/preflight.sh` both run the
commands, append the `.preflight-history.jsonl` phase rows, and point `log_dir` at the Vitest reports. The
job account can write all of it. The census (`guest/census.py`) therefore proves the record is complete and
self-consistent, not that the commands ran. A commit could skip verification and write consistent rows and
reports that pass the trusted floors.

The threat that matters today is an agent accidentally dropping a suite, not forgery, so this is hardening.

## Proposal

The runner (guest worker, root side) takes over three things; the repo keeps only the test code.

1. **The profile pins what actually runs, not just a command name.** An approved `argv` is not enough: `pnpm run
   verify:lint` runs whatever the commit's `package.json` says, so a commit that rewrites that script to `true`
   would earn trusted phase evidence without running lint. The same goes for a turbo, eslint, tsconfig or
   vitest config that is emptied. So the v2 profile (`~/.config/desktop-ci/<project>.desktop-required.json`)
   gains `phases` with, per `lint`, `typecheck` and `test`, an argv the runner executes under `mise exec --`
   with its own environment, **plus a pin on every repo file that decides what that argv does** (see
   "Pinning what runs" below). The runner checks the pins on the checkout before any phase and refuses the job
   on a mismatch. A commit's own `.desktop-ci.toml` `[[checks.phase]]` entries are ignored for a profiled
   project, or refused if they differ. The pins are part of the profile's hash (`required_sha256`), so a
   receipt binds them.
2. **The runner writes the phase rows.** The worker runs each approved command itself, times it, records exit
   status, SHA and mode, and writes the history rows to a root-owned file outside the checkout
   (e.g. `/var/lib/desktop-ci/jobs/<job>/history.jsonl`). The repo can no longer pre-seed or edit them. The
   census reads that file, not `<repo>/.preflight-history.jsonl`. `failed_tasks` and `failed_tests` come from
   the runner's own parse of the reports.
3. **Reports from a directory the repo cannot pre-seed.** The runner creates a fresh, empty, per-job report
   directory (new inode, removed afterwards) and passes it to the approved commands through one env var
   (`DESKTOP_CI_REPORT_DIR`). Nothing in the checkout or an earlier phase can name a path that already holds a
   report. After each phase the runner snapshots the directory listing and hashes, and refuses reports that
   appear after the phase ended or change afterwards. Report names stay checked against the profile's
   `required_reports`.

Net effect: skipping a phase or a package becomes a missing or short report, which the existing floors
(`required_reports`, `min_tests_passed`, critical-skip) already refuse, and the repo can no longer
manufacture the phase rows that say it ran.

## Pinning what runs

Two ways to make the profile control the executed behaviour. They are not equivalent.

**A. Bind contents (recommended).** The profile lists, per phase, the argv and the pinned inputs, and the
runner recomputes every hash on the checked-out commit and refuses on any difference, extra match of a pinned
glob, or missing file. Pinning scripts and configs is not enough: `pnpm exec eslint` resolves through the
checkout, so a commit can swap eslint for a local dependency with a no-op bin (`--ignore-scripts` does not
stop that). The pin has to cover the **tool resolution closure**:

1. *Scripts and configs:* the root `package.json` `scripts` subtree (canonical JSON, so dependency edits do not
   churn it), `turbo.json`, `eslint.config.*`, every `tsconfig*.json`, every `vitest.config.*`, setup files and
   any wrapper script the argv names, plus every file they import or `extends`.
2. *Resolution inputs:* the lockfile (`pnpm-lock.yaml`), `.npmrc`, `pnpm-workspace.yaml`, and the `overrides`,
   `patchedDependencies` and `pnpm.*` fields of `package.json`, with the `patches/` files.
3. *The binaries actually run:* either the runner installs dependencies from a caller-side copy of the lock
   (`pnpm install --frozen-lockfile --ignore-scripts` in a fresh tree) and invokes `node_modules/.bin/<tool>`
   by absolute path, or it hashes the resolved bin and its package directory before each phase. Installing from
   the caller-side lock is the stronger form and is recommended; hashing `node_modules` is slow and brittle.
4. *Environment:* the runner supplies it (clears `NODE_OPTIONS`, `VITEST_*`, `ARGUS_*` and the like, sets only
   what the profile lists). Tools that load env files themselves (dotenv in a vitest config, turbo) ignore
   that clearing, so the runner either pins the contents of every `.env*` file they read or refuses to
   run while one exists in the tree. Pinning only the config that loads them does not pin their contents.

Not cheaply pinnable, and so left to the residual boundary below: anything a pinned config loads
*dynamically* (a `vitest.config.ts` that `import()`s a path computed at run time, or reads a file the repo
generates), plugins that execute repo code, and install-time behaviour of dependencies the lock allows. The
pins cover the static closure; code that runs inside the tools is the repo's.

- *Cost, Argus:* moderate. Its lint, typecheck and test configs are few and change rarely; each legitimate
  edit means re-pinning the profile, which is one reviewed step by the overseer, not a code change. A new
  package adds files under a pinned glob and needs the same step.
- *Cost, MindHive:* higher. Its config surface is wide (many per-workspace vitest configs and a large
  `preflight.sh`). Pin the configs and bypass `preflight.sh` for the desktop path (argv calls turbo/vitest
  directly), or pin `preflight.sh` itself and accept a re-pin on each edit. Prefer the first; `preflight.sh`
  stays the local-run tool.
- *Cost of the closure:* the lockfile and `.npmrc` change on every dependency bump, so each bump is also a
  re-pin (or, with a caller-side lock, a lock update on the caller side). Installing from that lock adds a
  fresh `pnpm install` per job (cached by lock hash). This is the main ongoing cost for both repos.
- *Reaches:* a swapped script, an emptied lint config, a narrowed `tsconfig` `include`, a widened vitest
  `exclude`, a changed `testTimeout` or reporter, and a swapped tool or dependency.

**B. Invoke tools directly with protected config.** The runner runs `eslint`, `tsc` and `vitest` itself
with configs and flags taken from the caller side, never from the checkout.
- *Cost, Argus:* high. Per-package `vitest.config.ts` (aliases, setup files, pool and DB settings) are part
  of how the tests run, so the caller side would have to reproduce them and track every change. Equivalent
  for MindHive, which also drives turbo's task graph and caching. The profile becomes a second copy of the
  build configuration, and it drifts.
- *Reaches:* the same set as A, with no pin to maintain, because the checkout never supplies the config.
  Only worth the price for lint and typecheck, whose configs are small.

**Recommendation:** A for all phases, with B's approach (direct tool argv, runner-owned env) applied to lint
and typecheck where the repo already runs them that way. B for `test` would copy the repo's test
configuration into the profile, so a drift there is a bigger risk than the hole it closes.

## What changes per repo

- **desktop-ci:** profile v2 schema and validation (`config.validate_required`); a runner phase executor in the
  worker; root-owned history path; `census.collect` reads it; report-dir allocation and post-phase freeze.
  v1 profiles keep today's behaviour until retired.
- **Argus `desktop-phase.ts`:** stops writing history rows and stops choosing `log_dir`. The
  `ARGUS_TEST_REPORT_DIR` reporter hook stays but reads `DESKTOP_CI_REPORT_DIR`. `.desktop-ci.toml`
  `[[checks.phase]]` is replaced by the profile's argv and pins; the `verify:*` scripts stay for local runs
  but the desktop path no longer trusts them unpinned.
- **MindHive `scripts/preflight.sh`:** the desktop path no longer appends to `.preflight-history.jsonl` or
  sets `log_dir`; only the Vitest JSON reporter pointed at `DESKTOP_CI_REPORT_DIR` remains. The desktop
  path stops going through `preflight.sh` (see Pinning, cost for MindHive). Local
  (non-desktop) runs keep their own history and are unaffected. The batch-gate's receipt re-check keeps
  working, since it reads the controller's result, not the repo file.

## Migration order

1. desktop-ci: ship profile v2 and the runner-side path, accepting v1 and v2 side by side. No caller change.
2. Argus (the smaller repo): move its profile to v2, drop the history writing from `desktop-phase.ts`, switch
   `.desktop-ci.toml` to the profile's commands. Run a verify gate and compare against a v1 run.
3. MindHive: same, after Argus has soaked a few gates. `preflight.sh` is large and shared with local runs, so
   change only the desktop branch.
4. desktop-ci: retire v1 once both profiles are v2.

Callers never move before the runner supports them, and each step reverts on its own.

## Remaining boundary

With the pins, the repo can no longer change **which tools run, how they resolve, or with what configuration
and environment**, nor write the phase rows or pre-seed the reports. What it still controls is the **code those
tools run**: the test files and source under test (executed as the job account, writing the Vitest reports)
and the dynamic part of the closure listed under A. A test can forge a passing report, skip real assertions
(`it.skip`, early return, `process.exit` after writing a canned JSON), or edit a pinned file for a *later*
phase (the runner re-hashes the pinned set before each phase to narrow that, but a test can still act within
its own phase). Validating the reports harder cannot fix any of this. Only review of the commit, or running
tests from a tree the commit cannot alter, can. The design closes fabricated phase rows, pre-seeded or
replayed reports, a swapped command, script, config or tool, and nothing beyond that. The floors
(`required_reports`, `min_tests_passed`, critical-skip) keep catching accidental drops, which remains the
realistic threat.
