# desktop-ci

Run a repository's checks for one exact commit on a CI VM on a spare desktop,
and get back a validated result. One workflow for every project: the repo
brings its mise tasks and a small `.desktop-ci.toml`.

```bash
bin/desktop-ci run --repo . --commit "$(git rev-parse HEAD)"      # exit 0 green, 1 red, 2 refused/usage, 3 desktop unavailable/invalid
bin/desktop-ci run --repo . --commit SHA --result result.json     # validated result to a file (default: stdout)
bin/desktop-ci logs --job JOB --step application-checks           # scrubbed tail of a guest log
bin/desktop-ci config --repo . --commit SHA                       # validate the config and list its steps
bin/desktop-ci verify-receipt --receipt result.json --require required.json --project NAME --commit SHA [--repo .] [--json]
                                                                  # valid green receipt for SHA? exit 0 green, 1 red, 2 usage, 3 invalid
mise run test                                                     # this repo's own tests
```

- The project a repo runs as is bound by you, not by the commit: `--project NAME` or a
  `[projects.NAME]` table in `~/.config/desktop-ci/config.toml` (`paths`/`remotes`). `--require FILE` is a
  trusted profile of what a green `checks`/`warm` must prove (`examples/monorepo-postgres.desktop-required.json`).
- Design, trust boundary, per-project config and the guest's setup: `docs/DESIGN.md`.
- Config examples (a Postgres-backed pnpm/Turbo monorepo, a pnpm/Turbo service): `examples/`.
- Stdlib-only Python 3.12; the controller needs `tailscale` and `git`.

## How it fits together

- **Controller** (your dev machine or an agent host): `bin/desktop-ci`, stdlib-only Python. It exports one commit's
  tracked files and sends them over Tailscale SSH to the desktop host.
- **Desktop host**: a spare machine running a libvirt VM (the CI guest). The host only relays; nothing runs on it.
- **Guest**: a VM provisioned once by `guest/provision.sh`. Each project gets its own unprivileged account, a fresh
  throwaway database per job, no production secrets, and no network except what the project's setup steps ask for.
- **One lock** per machine keeps jobs from colliding across repos and agents; an optional cache keeps repeat runs
  fast; a nightly cold run catches cache drift.

Set the desktop and guest coordinates before the first run (they have no defaults):

```toml
# ~/.config/desktop-ci/config.toml
host = "user@desktop-host"            # Tailscale SSH target
runner_id = "<guest VM product_uuid>" # sudo cat /sys/class/dmi/id/product_uuid inside the guest VM
guest = "ci-admin@<guest address>"
# What a job must prove it cannot reach: the VM's host, its other addresses, the LAN's router (IP addresses only).
unreachable = [["<IP address>", 22]]
```

or `DESKTOP_CI_HOST`, `DESKTOP_CI_RUNNER_ID`, `DESKTOP_CI_GUEST`, `DESKTOP_CI_UNREACHABLE` (JSON). Keep these keys
above any `[table]` in the file. Without the `unreachable` list no job is sent. See `docs/DESIGN.md` for the trust boundary and the
guest setup, and `docs/host-reboot.md` for keeping the VM up.

Two more settings have neutral defaults, so an existing installation must set them to the names it already uses:
`hostname` (`DESKTOP_CI_HOSTNAME`, default `desktop-ci`), the guest's hostname, and `broker_dir`
(`DESKTOP_CI_BROKER_DIR`, default `desktop-ci-provision`), the directory under `$HOME` on the desktop that holds the
guest key and pinned `known_hosts`.

The trust boundary is the point: no production secrets on the VM, only the
commit's tracked tree goes out, only a validated result comes back, and an
unavailable desktop fails visibly with no local fallback.

## Before you push

This repository is public, and a pushed commit stays public. In a clone you push from, install the check once:

```bash
python3 scripts/pre_push.py install
```

Every push then reads each commit it may send (files, file names, message, author and committer) and is refused if it holds a
value of yours: `host`, `runner_id`, `guest`, `hostname` or an `unreachable` address from the config file, a name listed
in `~/.config/desktop-ci/private-names.txt` (one per line), an email address other than a noreply or example one, or
your home path. It leaves out only what the remote names as already there for the refs being pushed, so a new branch or
tag reads the whole history. A host name counts in contents as a word of its own, not as part of a longer name or of a
path; in branch, tag and file names it is refused anywhere. All five settings and the names file must be there, or nothing is pushed. The search is literal, so
still read the diff.
