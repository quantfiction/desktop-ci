# Guest Turbo cache (stage 1 design)

Task 7f70acb6 (MindHive project, shared desktop-ci). Source of the idea: the overseer's
`desktop-ci-cache-and-affected-scoping-2026-11-16.md`, Part 1. This file is the build plan and, once the
code lands, the reference for it. `DESIGN.md` carries the trust table and "Known limits".

## Inert by default

Nothing changes for a project unless BOTH of these hold:

1. its guest policy (`/etc/desktop-ci/<project>.json`, root-owned) says `"cache": true`, and
2. its `.desktop-ci.toml` has a `[cache]` table.

A config with `[cache]` against a policy without it is refused before any work, like any config that asks for
more than its policy. A policy with `"cache": true` and a config without `[cache]` changes nothing.
`provision.sh` creates no cache account unless `CACHE_PROJECTS` names the project, and the default is empty.
`tests/test_cache_inert.py` plays `worker.main()` against the scripted guest of `tests/inert_harness.py` for an
Argus-shaped config and MindHive-shaped configs without the table (green, red, warm, bisect, with services) and
compares every step's argv, environment, working directory, timeout and network mode, every request to the project
account, every bridge, the runtime file, the printed result and the result file with the trace recorded from the
base worker (`tests/golden/inert-worker-trace.json`, base commit 41dd7ec). A second test makes every cache function
raise if such a job touches it.

## Pieces

| Piece | Where | Runs as |
|---|---|---|
| Cache account `cc-<p>` (no shell, no groups, never networked) and `/var/lib/desktop-ci/cache/<p>/{turbo,evidence}` (0700, owned by it) | `guest/provision.sh` | root, once |
| Read-only Turbo remote-cache server | `desktop_ci/guest/cache_server.py` | `cc-<p>`, in an empty network namespace, one per job |
| Promote reader, writer, evict, wipe | `desktop_ci/guest/cache_promote.py` | reader as `ci-<p>`; the rest as `cc-<p>` |
| Wiring: profile, env, server start, promote, evict | `desktop_ci/guest/worker.py` (`configure_for`, `start_cache_server`, `promote_green_job`, `evict_cache`) | root |
| `[cache]` table, name limit | `desktop_ci/config.py` | controller and guest |
| `desktop-ci cache wipe --project P` | `desktop_ci/remote.py` (`cache_wipe`, `WIPE`) | controller, then root on the guest, which runs the wipe as the cache account |

## Account names

Execution account `ci-<project>`, cache account `cc-<project>` (user and group, no shell, no home, no supplementary
groups, uid and gid shared with no `ci-*` account). A `-cache` suffix was rejected after review: projects `p` and
`p-cache` would both own `ci-p-cache`. Provisioning (`ensure_cache_account`), the worker (`cache_account`) and the
`cache wipe` root script each refuse a cache account with a login shell, groups, or an execution account's ids.

## Trust in the promote pipe

The reader runs as the project account, so its code is whatever the job leaves it. Every cache program starts as
`python -I -B -c` from `/` with only `PATH` and `LANG` set; the writer treats the stream as hostile: its own stream and
entry budgets, one open entry, the test/build decision made by the writer, every record re-validated, and a store that
cannot be measured completely (`tree_size` incomplete) refuses the promote. Admission counts archive + meta + evidence.

## Deviations from the brief, and why

- **The server has no TCP port on the guest.** The worker binds a unix socket in the job's root-only directory,
  starts the server as `cc-<p>` with that socket inherited, and bridges it with the existing
  `systemd-socket-proxyd` machinery to one loopback port inside the no-network phase. There is nothing for a
  networked step to connect to, and the nftables rule needs no change. (A `tcp` catalog service would need a
  real guest loopback listener.) It is declared by the policy's `cache` key and the config's `[cache]`
  table instead of a `[[service]]`.
- **A broken cache never reds a job.** If the server does not answer its start-up probe the job runs without
  the remote and without the bridge. A guest that fails the cache's own checks (account missing, store owned by
  the wrong user) refuses the job instead: that is a trust failure, not an optimisation failure.

## Flow of a cache-enabled job

1. `main()`: the policy must allow the cache; the cache account and store are checked (owner, mode, no groups,
   not the project's uid).
2. `reset_workspace()` as today, with the checkout at a fixed path: `profiles/cache-<profile16>/work/repo`,
   where the cache profile covers project, OS/arch, toolchain pins and the declared Turbo version, not the
   worker's code.
3. Evict (as the cache account): entries not hit for 14 days, then the oldest until the project is under 10 GB.
4. All networked steps run as before. Then the services start, the server starts, and its port is bridged with
   the others.
5. The inside phase gets `TURBO_CACHE=local:rw,remote:r`, `TURBO_API=http://127.0.0.1:<port>`, fixed non-secret
   `TURBO_TEAM` and `TURBO_TOKEN`, and `TURBO_CACHE_DIR` = the per-job directory.
6. The result is decided and printed exactly as today. Then, only for a green `checks` or `warm` job, the promote
   runs (at most 300 s and never past the job's own deadline), and its failure is logged to the root-only
   `cache-promote.log` and nothing else: no exception, no exit code, no change to the printed result.

## Nightly env

`[cache] forced_env` is set for every forced job. `[cache] nightly_env` is a second table, validated the same way
(at most 8 entries, each name claimed once against `[env]`, `forced_env` and the service exports), omitted from the
normal form when absent so the hash of an existing config does not change. `desktop-ci nightly` marks its job
`nightly`: the request carries `nightly: true` (no other request does, `run --force` included), the expectation
carries it only with schema 4 and `force`, and the guest asserts it is exactly true and comes with `force` and a cache
config. Only then does the `application-checks` step run with `forced_env | nightly_env`; no other step and no other job
sees `nightly_env`. The result still says `forced`, and the values are bound to the receipt through the config hash.

## Promote

Reader (as `ci-<p>`) reads the job's `.turbo/runs/*.json` summaries with the census's safe-read rules and keeps a
hash only if a summary shows it executed (`MISS`) with exit 0, no summary shows it failing, and one task id owns
it. For each it opens `<hash>.tar.zst` and `<hash>-meta.json` in the job's cache directory (no listing, `O_NOFOLLOW|O_NONBLOCK`,
regular files only, size caps). A test task (`#test...`) also needs its Vitest report (`<task id, / as +>.json`
in the `vitest` directory of the test phase's log directory) to be a green report; without it neither is promoted.
It streams a framed record list on stdout.

Writer (as `cc-<p>`, empty network namespace) reads the stream on stdin and never sees a job path.
It checks names (`^[0-9a-f]{16}$` hashes), sizes, the zstd magic and the meta JSON, writes temporary files
with `O_EXCL|O_NOFOLLOW`, and installs evidence, then meta, then the archive, each by rename, so an archive
is only ever visible with everything it needs. An existing entry is kept. Evidence is
`{schema, task, hash, report, origin: {job_id, commit, tree, finished_at}}`, with `origin` supplied by the root worker.

Not promoted, whatever the files say: anything from a red, failed, cancelled or non-`checks`/`warm` job, a hash
no summary shows as executed, a `HIT` replay, a symlink, FIFO or oversize file, a bad name.

## Cap, eviction, wipe

The server updates an archive's mtime when it serves it (one `futimens` on the opened file; the only write it
can make), so mtime is the last hit. `evict` removes entries by last hit older than 14 days, then oldest first
until the project's `turbo` and `evidence` trees are under 10 GB, plus stale temp files and orphans. The writer
refuses an entry that would pass the cap. `desktop-ci cache wipe --project P` takes the machine lock, the
project's admission lock on the guest, and empties both trees as the cache account.

## Out of scope here

Receipt schema 4 and carried reports on a HIT (task C), forced full runs, the nightly cold run, enabling the
profile for MindHive (stage 3), the pnpm-store account.

## Interop check (Turbo 2.9.12, no guest)

A throwaway repo was built once with `TURBO_CACHE=local:rw`, its `<hash>.tar.zst` and `<hash>-meta.json` copied into a
store, and the server (run exactly as the worker runs it, behind a TCP-to-unix forwarder) answered a second run with
`TURBO_CACHE=local:rw,remote:r TURBO_API=... TURBO_TEAM=... TURBO_TOKEN=...`: `cache hit, replaying logs`. The requests were
`GET /v8/artifacts/status?slug=...`, `GET /v8/artifacts/<hash>?slug=...` and `POST /v8/artifacts/events?slug=...` (analytics; refused with 405 and
ignored by Turbo). Turbo 2.9.12 also writes `<hash>-manifest.json` and puts `sha` and `dirty_hash` in the meta file; the remote
hit needs neither the manifest nor those keys, so the promote copies the archive and the meta and tolerates extra meta keys.
