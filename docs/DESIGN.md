# desktop-ci design

`desktop-ci` runs a repository's checks for one exact commit on a CI VM on
a spare desktop, and returns a validated result. It was extracted from
a private project's desktop gate backend; the trust decisions below are the
original ones.

One workflow for every project: monorepos, services, and PR-based
collaborative repos. A project contributes its own mise tasks and one small
file, `.desktop-ci.toml`.

## Trust boundary (unchanged)

- The VM never holds production secrets or deploy reach. Fixture credentials
  are fresh, guest-generated and test-only.
- Only the exact commit's tracked tree goes out (no history, untracked files,
  `.env`, Git config or hooks). The original commit and tree IDs are kept.
- Only a validated result comes back (step exits and timings, failed tasks,
  failed test names, test counts). No artifact, cache entry or log is pulled.
  A transport exit of zero is never green by itself.
- An unreachable desktop, a timeout or an invalid result is exit 3, visibly.
  Nothing falls back to running the checks on the caller's host.
- Jobs are serialized: a controller-side `flock` (all projects share one
  machine-wide lock, plus any `--lock FILE` the caller names) and a kernel
  lock on the guest.
- Every step runs as the project's own unprivileged account (`ci-<project>`,
  one UID per project) with no supplementary groups, no capabilities, and
  `no-new-privs`. After the setup phase the only network is a fresh
  loopback-only namespace whose few ports bridge to guest-local test services.
- The caller, never the commit, decides which project a job is and what a
  green must prove (next section). A commit can narrow how its checks run; it
  cannot pick another project's identity or relax the requirements.
- Root never writes, chowns or creates anything beneath a project directory
  (the project's account can leave symlinks there). Those changes go through
  `guest/userfs.py`, which the worker runs as the project account and which
  refuses a symlink at any component (and unlinks one a job left behind, so
  a poisoned HOME cannot fail every later job); test evidence is read the same
  way by `guest/census.py`.

## Who decides what

| Decision | Decided by | Where |
|---|---|---|
| Which project a repo is (guest account, policy, fixtures, cache, tmp) | the caller: `--project NAME`, or the `[projects.NAME]` tables in `~/.config/desktop-ci/config.toml` that map a repo's main-checkout path or remote URL to a name. A worktree maps to its main checkout. | `remote.bound_project` |
| That the commit's config agrees | the controller refuses (exit 2, nothing sent) a config whose `project` differs; the guest refuses it again | `remote.run`, `worker.check_request_binding` |
| What a green `checks`/`warm` must prove | the caller's required profile, `--require FILE` (JSON): the phases, `min_tests_passed`, `required_reports` (name -> minimum passed, from a trusted list), a critical-suite pattern, matched against each suite's repo-relative path or its basename (so `(^|/)ledger/` names a directory and `(^|[-_.])auth([-_.]|$)` still names a file). Skipped critical suites are always refused. | `config.validate_required`, `protocol._required_evidence`, `census.py` |
| Which tasks run and how | the commit's `.desktop-ci.toml` | `config.py` |
| Whether a project's jobs use the guest Turbo cache | both the guest admin (`"cache": true` in the root-owned `/etc/desktop-ci/<project>.json`) and the project's `[cache]` table: a config that asks without the policy is refused, a policy without the table changes nothing | `worker.configure_for` |
| What may enter the cache | nothing the job says: the reader (as the project account) keeps only hashes its own Turbo summaries show executed with exit 0 in a green full job (plus a green Vitest report for test tasks); the writer (as the cache account, no job path) validates and installs | `guest/cache_promote.py` |
| Who can write the cache | the cache account `cc-<project>` alone, only through the writer, only from a green job; the project account has no access; the server is read-only | `guest/provision.sh`, `worker.verify_cache_roots` |

The profile wins over the config: the census runs even when the config says
`census = "none"`, and the config's phase names must equal the profile's. The
request carries the validated profile and the SHA-256 of its file; the guest
checks it again, and the result echoes `project` and `required_sha256`, so a
receipt can only satisfy the profile the caller handed over. The controller
rejects a receipt that lacks the evidence, and a caller can re-check the
receipt itself (MindHive's batch-gate does, before it writes a green row).

The census proves a complete, self-consistent record of what the job's own
checks reported. It cannot prove the tests are honest: a commit whose test code
forges its own reports defeats any census, and the answer to that is review,
not this tool.

## Per-project contract

`.desktop-ci.toml` at the repo root, read from the commit under test (so an
unpushed commit carries its own config); `--config FILE` overrides it for a
trial. It names:

| Section | Meaning |
|---|---|
| `project` | Must equal the project the caller bound the repo to (see above); it names the guest account and the namespace for the workspace, caches, mise data and fixture/policy files. At most 28 characters. |
| `[source]` | `lockfile` (tracked file whose hash is the job's lock identity), `envrc_allow` (extra exact `.envrc` lines the snapshot check admits; never executed). |
| `[toolchain].pins` | Tool versions the job must run (`node = "24.19.0"`). The worker writes them into the project's own mise config, runs `mise install`, and fails if the resolved versions differ. A pin change is a new cache profile. |
| `[env]` | Static, test-only fixture env (committed, so never a secret). |
| `[fixture]` | `env_file` (write the job's fixture env to this path in the checkout, e.g. `.env`) and `guest_env` (names whose values come from the guest's per-project fixture file, e.g. generated passwords). |
| `[[service]]` | Test services and their fixed loopback ports, from a closed catalog (below). |
| `[[setup]]` | Ordered steps before services exist. A step is `task = "<mise task>"` or `run = ["argv", ...]` (run under `mise exec --`). `network = true` steps get public network and never see fixture env or the fixture file; the rest get none. **Every network step must come before every step without network** (validation refuses the config otherwise, exit 2). |
| `[[prepare]]` | Ordered steps after services are up, inside the bridged namespace (e.g. migrations). |
| `[checks]` | `[[checks.phase]]` entries (`task` or `run`, optional `warm_run`) run in order as one `application-checks` step; fail-fast for a gate, run-everything for `warm`. `census` is `none` or `preflight-history`; a caller's required profile overrides it. |
| `[bisect]` | Optional argv template with `{package}` and `{task}`. |
| `[limits]` | `job_seconds` (default 1500, at most 3600). `cpu_percent` (the job unit's CPU cap, 100 to 800, default 800) and `memory_gb` (its memory cap, 4 to 16, default 14); see Job unit limits. |

Service catalog (the repo asks, the guest admin allows):

- `tcp`: a persistent guest-local loopback service (`ports`, optional
  `health_http`), e.g. Qdrant.
- `postgres`, `mode = "persistent"`: the guest's long-lived test cluster on
  one port; optional `job_database` creates a fresh database per job owned by a
  non-superuser runner role, exports its URLs under the names the config
  gives, and drops it afterwards.
- `postgres`, `mode = "container"`: a fresh `postgres:<major>` container per
  job, started by the root worker (never by the sandbox) with `--network none`
  and only a unix socket in the job directory. It is bridged to one fixed
  loopback port in the job namespace, and its URL is exported as `url_env`.
  Destroyed with its volume at job end. The image must already be on the
  guest; a job never pulls.

Guest-held policy, outside the repo's reach and root-owned:
`/etc/desktop-ci/<project>.json` lists the persistent ports the project may
bridge and the Postgres majors it may start; `/etc/desktop-ci/fixtures/<project>.env`
(root-only, mode 0600) holds the guest-generated fixture values, which the
worker copies into the workspace only for steps that may see them. A config
asking for more than its policy is refused.

### Job unit limits

The job runs in one transient systemd unit with `CPUQuota` and `MemoryMax`. With nothing asked for, the unit gets
800% and 14G (400% before 2026-11-20; measured on the same jobs at 800%, Argus verify ran 420 s against 537 to 580 s
and MindHive's cold forced job 852 s against 1,238 s, both green, no OOM at 14G). `[limits] cpu_percent` and `memory_gb` ask for another value inside the bounds above (the
guest has 8 vCPU and 19 GiB, so 800% is the most it can give and 16G leaves it 3 GiB). Any project's own config may
ask, like `job_seconds`: the bound, not a list of projects, is the control, and one guest job runs at a time.

- **Both sides check.** The controller's request carries `unit` (only the keys the config set, and only when it set
  one: every other request is unchanged). The root receiver on the guest checks `unit` itself, before it takes the
  admission lock or runs anything, and refuses a malformed or out-of-range value; the worker checks that `unit` is
  exactly what its own validation of the config gives.
- **Recorded.** The result's `metrics.unit` repeats the asked-for keys, and the controller refuses a result whose
  `unit` differs from what it sent (or has one it did not ask for). So a job that sets 400% names it in its
  receipt, and a default job's receipt (now run at 800%) is byte-for-byte what it was. The config hash covers the values.
- **Ships per request.** The receiver is the script `desktop-ci` sends with every job and the worker and `ci_config.py`
  are in the files it sends, so there is nothing to install on the guest.
- **Measuring without committing.** `desktop-ci run --config FILE` takes a config from outside the repo, so a
  measurement can set the limits without a commit to the project.

## Step order

`source-import`, `toolchain-install` (public network), `toolchain-verify`,
the `[[setup]]` steps, then in the bridged namespace `network-proof`,
`fixture-database` (persistent Postgres with `job_database`), the
`[[prepare]]` steps, `fixture-environment` (when `env_file` is set),
`application-checks` (or `task-run` for a bisect), `source-identity`,
`tracked-source-unchanged`. Controller and worker compute the list from the
same code, and the controller rejects a result whose steps differ. MindHive's
gate rows read `application-checks` timing and `steps[-1].name`, so those
names are fixed.

`network-proof` runs as the project account in the job namespace. The test
services must answer, and these must not: two public addresses, two loopback
ports, and every `[IP address, port]` pair of the caller's `unreachable` list
(the VM's host, its other addresses, the LAN). That list is private and lives
only in the caller's `~/.config/desktop-ci/config.toml` (or
`DESKTOP_CI_UNREACHABLE`). A job without it is refused before anything is sent
(exit 2), and the guest refuses it again. The list travels in the request, which
the guest keeps in the job's root-only directory; no receipt, step log, error
message or ledger shows an entry.

## Networked steps

`toolchain-install` and `network = true` setup steps run on the guest's own
network, where the guest's persistent test services listen on loopback. So
before the first one the worker installs an nftables table (`inet desktop_ci`)
that rejects that account's connections out of `lo` (except DNS to the
`127.0.0.53` stub) and to the private ranges (the VM's host and LAN), then
proves it with a real connection to a root-owned listener; any doubt fails the
job. Public egress stays open for package installs. A networked step also gets
no fixture file or link on disk and no fixture env, and its leftover processes
are killed afterwards, so nothing can wait for the fixture to appear.

Order is enforced, not just cleaned up after: all networked steps
(`toolchain-install`, then every `network = true` setup step) run first. The
fixture is written once, after the last of them and after its processes are
killed, and from then on no step has network. A fixture-bearing step can copy
the fixture anywhere its account can write, and no cleanup of a shared account
is airtight, so a config with a networked setup step after a step without
network is refused at validation (controller and guest). Between jobs
(`reset_workspace`) the account's processes are killed and its HOME, tmp,
checkout, Turbo cache and every file it owns in the guest's shared scratch
(`/var/tmp`, `/dev/shm`, `/run/lock`; for every project account) are removed,
so a copy from job N is not there for job N+1's networked steps. SysV IPC (shared memory, queues, semaphores)
survives its processes, so each job's unit has a private IPC namespace
(`PrivateIPC=yes`, inherited by every phase, destroyed with the unit); as a
second layer the worker removes every object the account owns or created
(`guest/ipcclean.py`, from `/proc/sysvipc`) before the first networked step and
refuses to go on if one is left. The controller's root receiver takes a
per-project admission lock first (a second job for the project is refused
with status 75, so nothing of the project runs while it works), kills the
account's processes, clears its IPC, and only then heals, checks and binds
`tmp`; the lock is held until the unit ends. Nothing is
kept as a cache, because the account can write to any cache and no fixture
step can be stopped from doing so; each job installs its toolchain and
packages cold.

## Census

`census = "preflight-history"` (or a caller's profile) reads the phase history
and the Vitest JSON reports the checks wrote, as the project's account, and
fails closed: a missing, symlinked, oversized, malformed or inconsistent report
is an error, never a skip; every counter must be present and agree with the
report's `assertionResults` (Vitest's JSON semantics: `numPassedTests` is the
number of `passed` records, `numFailedTests` of `failed`, `numPendingTests` of
`skipped`, `numTodoTests` of `todo`, and `numTotalTests` all records, including
`pending` ones, which are tests that never finished: a green job may contain none,
and a report whose counters include them fails the tally, fail closed); an unknown or malformed record, a failed
assertion or a failed suite is red; more than 64 reports is an error; and every report the profile names must exist with at
least its minimum passed. The result carries `report_counts` (report name ->
passed) as the manifest.

### Per-task times (optional)

The census also reads the job's Turbo `--summarize` run summaries, `<checkout>/.turbo/runs/<id>.json`, and reports
`metrics.task_times`: a list of `{task, cache, seconds, exit_code}`, slowest first, at most 128 entries (and 16 KiB
of JSON), so the slowest task of a job can be found without the job's logs. `task` is Turbo's task id
(`@scope/pkg#test`, `//#test:scripts`), `cache` is `HIT` or `MISS`, `seconds` the task's wall time rounded to a whole
second (a `HIT` is the replay, about zero), and `exit_code` Turbo's, or `null`.

- **Where they can be read.** Turbo writes a summary into the checkout, which the next job's `reset_workspace`
  deletes, and the job logs keep only preflight's own printed summary. The census runs as the project account
  right after `application-checks`, while the checkout is still there, so that is the one place to read them. The
  directory holds exactly this job's runs (the checkout is fresh), which for MindHive are the lint, typecheck and
  test phases and any `--summarize` run of a setup step. A task in more than one summary is listed once, as the
  slower run.
- **Optional on both sides.** It is measurement, not evidence: nothing about it can fail a job. No `.turbo/runs`, a
  symlink, an oversized or malformed summary, or a task without a timing is left out, and with nothing to report the
  key is absent. `protocol.validate_shape` (so the writer and `verify-receipt`) accepts a receipt with or without
  it, and checks it when present. A receipt that predates it stays valid, and no existing metric changed.
- **Not part of any floor.** Nothing in a required profile reads it.

## Result and compatibility

Result schema 3 (identity echo plus `project` and `required_sha256`, ordered
steps, bounded metrics with `report_counts` and the optional `task_times`). MindHive's gate rows keep their
fields. A green full check needs a positive, failure-free census when the
config selects one or a profile requires it; a project with `census = "none"`
and no profile is judged on step exits alone.

## Keeping every test's time (optional)

`record_runs = "/folder"`, a top-level key in the controller's `config.toml`, makes each job with a valid result leave
`desktop-<job id>/` in that folder on the controller's machine: the job with its steps and task times, and one file per
test report with each test's file, name, result and time (`desktop_ci/recording.py` has the layout). Without the key
nothing below happens.

- It is measurement. It runs last, after the result is written and the ledger settled, and nothing reads it back: no
  receipt, verdict or exit code can depend on it, and any failure is one line on stderr. It can hold the locks for up to
  about 50 s more; a few seconds is normal.
- The job, its request and its pinned code are the same with and without it. The rows come from a second, read-only
  command: root on the guest only drops to the project's account, without a network, which reads the reports of its last
  job (`guest/test_rows.py`). It takes no lock there, so a job that starts meanwhile simply ends it.
- A project whose checks don't run through Turbo can name its own steps: an object `steps` in a history row, name to
  milliseconds (`{"types": 3100, "build": 2400}`, at most 64). The census ignores it; only this copy keeps it.
- The reports and those steps are the job's own writing. The controller checks type, range and count of every field, caps the size, takes
  secrets out of names, and never keeps failure messages or output.

## Verifying a receipt

`desktop-ci verify-receipt` (`desktop_ci/receipt.py`) is the one definition of a valid receipt, so a caller
re-checks a result file here instead of in its own code. It is versioned with the writer and follows
`protocol.py`'s schema; `tests/test_receipt.py` builds its receipts through `protocol.validate_result`.

    desktop-ci verify-receipt --receipt FILE --require FILE --project NAME --commit SHA [--repo DIR]
                              [--operation checks|warm] [--json]

`--commit` is a full commit id and always checked: the receipt's commit must equal it and its tree must equal
`git rev-parse <commit>^{tree}` in `--repo` (default: the current directory). `--require` is the trusted
profile; the receipt must echo the SHA-256 of its bytes and meet its floors. Checks, first failure wins:
every field is the writer's kind of field (`protocol.validate_shape`, the same function `validate_result`
starts with, so a red cannot carry malformed fields either); the operation (default `checks`); project;
commit; tree; pin; then a red or failed step (and failed tasks on a green); the step sequence
(`config.step_order_problem`, built from the same constants as `step_names`: the three leading steps,
`network-proof`, the check step and `source-identity`, `tracked-source-unchanged`, each once and in order;
a red is a prefix of that and may not skip a mandatory step before the last one it reached; and, when the
commit has a usable `.desktop-ci.toml`, exactly `step_names` of it, or a prefix for a red, which is what
catches a skipped project step); and the census (the phases timed, the test count at its floor, nothing
failed or skipped in a critical suite, the report manifest adding up and every required report present at
its floor, with `protocol.validate_green_census` for the writer's own rules).

Last, `protocol.validate_result`, the function the controller applies to a job it just ran, is called on the
receipt (`receipt.writer_accepts`), with the commit, tree, project, pin, operation and step list the caller
supplied and the job's own identity echoed from the file. So exit 0 or 1 never covers a receipt the writer
would refuse; `WriterParityTests` checks that over thousands of damaged receipts by calling the writer's
function, not a copy of its rules.

Exit 0 valid and green; 1 valid but red (a coherent red of this commit, profile and project; kept apart from 3
so a caller that falls back to a local run on 3 stops on a real red); 2 usage, including an unusable
`--require`; 3 invalid or unavailable. stderr is always one line naming the cause; `--json` prints
`{"status", "exit", "cause", ...}` on stdout for exits 0, 1 and 3, with `cause` one of the stable set
`commit_mismatch`, `tree_mismatch`, `pin_mismatch`, `project_mismatch`, `missing_step`, `step_failed`,
`census_floor`, `schema`. Extending that set is a contract change for every caller. The command never remaps a
runner's exit status: a caller that ran the job and got 0 but verify-receipt 1 decides what that means.

What stays with the caller: which receipt file and profile to read, the policy around them (a profile whose
phases must be a fixed list, docs-only inheritance, fallback runs), and where the pinned profile lives.

## Guest namespacing

Per project, under `/var/lib/desktop-ci/projects/<project>/` (mode 0700, owned
by `ci-<project>`; its parents are root-owned): `profiles/<hash>/` (checkout,
job Turbo cache; the hash covers OS/arch, pins, worker code and project),
`home/` (HOME: mise installs, the pnpm store) and `tmp/`, which the job's unit
bind-mounts over `/tmp` so no project shares a `/tmp` with another. All of it
is deleted before every job (see Networked steps), so nothing is cached between
jobs and nothing leaves the guest. Root creates only `/var/lib/desktop-ci`,
`projects/` and the project's own 0700 directory (`guest/provision.sh`,
`ensure_dir`: it refuses a symlink or non-directory and never chowns or
chmods what exists); everything below is made by the account (`userfs`), the
controller's receiver doing the same for `tmp` before it is bound.
`/var/lib/mindhive-ci-validation/<job>/` keeps the job logs (path kept so
earlier job IDs stay readable).

## Guest Turbo cache (opt-in, per project)

Off unless the project's policy and config both turn it on; for every other project the worker behaves exactly as
before (a recorded-trace test proves it). Full reference and the build plan: `docs/cache-DESIGN.md`.

- **Why an account of its own.** A cache the job's account can write is a cache a job can poison, and the three
  path-poisoning incidents were failed or stale entries replayed in another checkout. `cc-<project>` (no shell,
  no groups, never networked: everything of it runs in an empty network namespace) alone owns
  `/var/lib/desktop-ci/cache/<project>/{turbo,evidence}`, mode 0700.
- **Read path.** A per-job read-only server (stdlib; `GET`/`HEAD` of `/v8/artifacts/<hash>` and `/status`, 405 for
  every other method, 404 for any other path) runs as the cache account on a unix socket the worker binds in the job's
  root-only directory, and is bridged to one fixed loopback port only in the no-network inside phase, after every
  networked step has ended. There is no guest TCP port for a networked step to reach. The inside phase gets
  `TURBO_CACHE=local:rw,remote:r`, `TURBO_API`, a fixed non-secret `TURBO_TEAM`/`TURBO_TOKEN`; the job's Turbo directory
  stays its own. A server that does not answer is dropped and the job runs without the remote.
- **Write path.** After a GREEN `checks`/`warm` job, once the verdict is printed and before the admission lock is
  released, a reader running as the project account lists what may be promoted, and a writer running as the cache
  account installs it: evidence, then meta, then the archive, each by rename, with provenance
  `{job_id, commit, tree, finished_at}`. A red, failed, cancelled or bisect job promotes nothing. Un-landed green
  jobs are promoted (the cache key is the task's content hash, not a landed commit).
- **Hostile reader.** The reader runs as the project account, so its code is the job's. Every cache program starts
  as `python -I -B -c` from `/` with only `PATH` and `LANG`, and the writer believes nothing it is sent: its own
  stream and entry budgets, one open entry, the test/build decision made by the writer, every record re-validated. The
  cache account is `cc-<project>`, never an execution account's name or ids (`ci-<project>`).
- **Accounting.** The writer refuses to promote into a store it cannot measure completely (bounded scan hit, or an
  unreadable name); admission counts archive, meta and evidence before writing, so the store never ends over its cap.
- **Profile.** The cache key space is project, OS/arch, toolchain pins and the declared Turbo version
  (`[cache] turbo`), not the worker's code, and the checkout lives at the fixed path
  `profiles/cache-<profile16>/work/repo` because task hashes and cached output carry the path.
- **Bounds.** 10 GB per project, entries not hit for 14 days evicted first (the server records a hit with one
  `futimens` on the archive it serves), then the oldest, plus stale temp files and orphan halves, at the start of each
  cache job. `desktop-ci cache wipe --project P` empties both trees under the project's admission lock.

## What changes on the guest

Done once by the guest admin, after a `virsh snapshot-create-as` of the VM:

1. mise (`/usr/local/bin/mise`, pinned release).
2. One account per project, `ci-<project>` (for example `ci-app` and `ci-service`): system users with no
   shell and no supplementary groups (the old shared `ci` account was in the
   `docker` group; these are not), and `/var/lib/desktop-ci/projects/<p>/`
   plus `tmp/`, 0700 and owned by that account, under root-owned parents.
3. `/etc/desktop-ci/<project>.json` policy for `mindhive` and `argus`.
4. MindHive's existing fixture values copied to
   `/etc/desktop-ci/fixtures/mindhive.env`, root-only (the old
   `/home/ci/...` copies stay, unused).
5. PGDG PostgreSQL 18 binaries (`postgresql-18`, service disabled, no cluster):
   Argus's harness starts its own throwaway clusters from them.
6. Only for projects named in `CACHE_PROJECTS` (default none): the cache account
   `cc-<project>` (no shell, no groups, no home), `/var/lib/desktop-ci/cache/`
   (root, 0755) with `<project>/{turbo,evidence}` (0700, that account), and
   `"cache": true` added to that project's policy file. Nothing else changes.

`guest/provision.sh` does all of it, idempotently. Nothing else of the old
shared `ci` layout is used: the old `/home/ci/gate` cache is abandoned, so the
first job per project runs cold.

Node and pnpm stop being global: each project's pins come through mise. The
sandbox still has no Docker access; the Docker group is only the root
worker's.

## How MindHive maps

Its former hard-coded profile becomes `.desktop-ci.toml`: pins node 24.19.0 and
pnpm 10.33.4; setup steps `frozen-install` (network), `local-esm-patch`,
`ci-dependency-bootstrap`; one persistent Postgres on 5450 with a per-job
database and `scripts/migrate.sh` as the `fixture-migrations` prepare step;
Qdrant `tcp` on 6335 and 6336; `.env` as the fixture env file; three check
phases through `scripts/preflight.sh`; `census = "preflight-history"`; and a
`turbo run` bisect template. `batch-gate.sh --backend desktop` calls
`desktop-ci run --project mindhive --require scripts/overseer/desktop-required.json`;
gate and warm rows are built from the same result fields. That profile (the
phases, a floor of 1000 passed tests, the 33 Vitest reports a full MindHive run
writes, no skipped auth/migration suites) lives in the overseer's trusted
tree, not in the gated commit, and `batch-gate.sh` re-checks every green
receipt against it before it writes a row.

## How Argus maps

Argus's `packages/db/test/global-setup.ts` starts a `postgres:18` container
per test run with `docker run`, and turbo runs several packages' `test:db`
buckets at once, each with its own run. Options:

- **Docker for the sandbox:** needs the Docker socket, which is
  guest-root-equivalent and the thing the isolation proof forbids.
- **One per-job cluster from the worker (tried first):** the sandbox would get
  a Postgres through `ARGUS_TEST_POSTGRES_URL`. It failed on its first real run:
  the concurrent runs share one cluster, and Argus's migrations create
  cluster-wide roles unguarded (`role "argus_backup" already exists`), so runs
  collide. The harness needs a cluster per run, not per job.
- **Guest-native binaries plus an env override (chosen):** the guest holds
  PostgreSQL 18 (PGDG) binaries, no cluster and no service. With
  `ARGUS_TEST_POSTGRES_BIN` set, `global-setup.ts` runs `initdb`/`pg_ctl` as
  `ci` in a temp directory on a free loopback port, same settings as the
  container, and tears it down. Same engine major as production, a fresh
  cluster per run, no Docker, no guest port, no worker-side service code. The
  guest change is one apt package set (about 60 MB) instead of an image plus a
  socket bridge. The Argus change is one branch (`global-setup.ts`, a turbo
  pass-through for the variable, `.desktop-ci.toml`).

Argus's config pins node and pnpm (dbmate, bats, shellcheck and gitleaks come
from its own `mise.toml`), runs one check phase (`mise run verify`), sets
`ARGUS_TEST_POSTGRES_BIN` as static env and declares no service. `census =
"none"`. The `container` service kind stays in the tool for projects whose
harness wants one cluster per job.

## Known limits

- The snapshot is one commit with no history. A check that scans history
  (Argus's gitleaks pass) cannot match history-keyed ignore fingerprints, so
  the worker sets `DESKTOP_CI=1` and such a check skips itself on the guest
  (it still runs on the host and in CI). Projects must not rely on the guest
  for history-based assurance.
- Without a cache profile no cache survives a job: every job installs mise
  tools and the package store cold (a few minutes for MindHive). With one, only
  the Turbo task cache survives, in the cache account's store (see Guest Turbo
  cache); the pnpm store and mise tools are still cold every job.
- The cache holds what a green job executed and passed. It cannot prove a hash
  is truthful. A commit whose task output is wrong but exits 0 (and, for tests,
  writes a green report) is cached like any other, and a later job in the same
  profile replays it. Stronger: a commit's own code runs as the project account
  and writes the Turbo summaries and the cache files the reader reads, so a
  commit that forges both can plant an entry under a hash it chose, including
  the hash a future task will have. The promote rules stop a failed, replayed,
  stale or non-green job from entering the cache and stop the path-poisoning
  incidents (those were honest failures); they do not stop a hostile commit in a
  project that runs untrusted commits. Review answers that. The profile bounds
  the blast radius to one project, OS/arch, toolchain and Turbo version, and
  `desktop-ci cache wipe` is the remedy. Do not enable the cache for a project
  whose commits are not reviewed before they run on the guest.
- A cache HIT does not yet carry the original test evidence into the receipt
  (task C); until it does, a HIT job's census sees fewer test reports than the
  cold job that made them, so the project must not enable the cache for
  census-gated jobs before that lands.
- The cache server, the reader and the writer are small unaudited stdlib
  programs; their refusals are unit-tested, the privilege drop around them is
  proven on the guest in the provisioning stage, not in the unit suite.
- Abstract Unix sockets of an account are not swept between jobs (killing its
  processes releases them).

## Not done here

- Posting a GitHub commit status for PR-based repos (optional in the task).
- Employer-policy check before running work (The Tie) repos on this desktop.
- Argus deploy reach (separate task).
