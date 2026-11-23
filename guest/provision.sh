#!/usr/bin/env bash
# One-time guest provisioning for desktop-ci. Run as root on the CI VM
# (ci-admin, via sudo). Idempotent. Take a `virsh snapshot-create-as` first.
#
# Adds: mise (checksum-verified); PGDG PostgreSQL 18 binaries (no cluster, no
# service); the layout under /var/lib/desktop-ci (root-owned, with one 0700
# directory per project owned by that project's own account); one unprivileged
# account per project (`ci-<project>`, no supplementary groups, no shell); the
# root-owned per-project policy files; and root-only fixture files for projects
# that keep a long-lived guest test cluster.
#
# A project listed in CACHE_PROJECTS (default: none) also gets a cache account `cc-<project>` (no shell, no
# groups, never networked) that alone owns /var/lib/desktop-ci/cache/<project>/{turbo,evidence}, and `"cache": true`
# in its policy file. Without CACHE_PROJECTS this script changes nothing for the cache and writes the policy files
# exactly as before.
#
# Adds no secrets and no deploy reach: every credential written here is a
# random test-cluster value that already lived on the guest.
set -euo pipefail

PROJECTS=${PROJECTS:-"mindhive argus"}
MISE_VERSION=${MISE_VERSION:-2026.10.21}
MISE_SHA256=${MISE_SHA256:-ccfe12d7a62c6fb9def2a20db1f210f13a51de881f21fd8c85db4b6312405d07}
ROOT=/var/lib/desktop-ci
CACHE_PROJECTS=${CACHE_PROJECTS:-""}
MAX_CACHE_PROJECT=28  # Linux caps user names at 32: `cc-` plus a project name of at most 28 fits

# Root runs this script against directories a CI job can write to, so it never follows what it finds there.
# ensure_dir creates a directory or verifies an existing one; it refuses a symlink or a non-directory and
# never chowns, chmods or descends into anything that already exists.
ensure_dir() {  # ensure_dir MODE OWNER PATH
    local mode=$1 owner=$2 path=$3
    if [ -L "$path" ]; then echo "refusing $path: it is a symlink" >&2; return 1; fi
    if [ -e "$path" ]; then
        [ -d "$path" ] || { echo "refusing $path: it is not a directory" >&2; return 1; }
        local have
        have=$(stat -c '%U %a' -- "$path")
        [ "$have" = "$owner ${mode#0}" ] || { echo "refusing $path: owner and mode are '$have', expected '$owner ${mode#0}'" >&2; return 1; }
        return 0
    fi
    install -d -m "$mode" -o "$owner" -g "$(id -gn "$owner")" -- "$path"
}

# The layout root creates: root-owned parents, then each project's own 0700 directory. Everything below a
# project directory (home, tmp, the workspace) belongs to its account and is made by it (userfs, run by the
# worker and by the controller's receiver); root only checks that `tmp`, which a job can replace, is not
# something to be bound blindly.
ensure_layout() {  # ensure_layout ROOT PROJECT USER ROOT_OWNER
    local root=$1 project=$2 user=$3 owner=$4
    ensure_dir 0755 "$owner" "$root"
    ensure_dir 0755 "$owner" "$root/projects"
    ensure_dir 0700 "$user" "$root/projects/$project"
    if [ -L "$root/projects/$project/tmp" ]; then
        echo "refusing $root/projects/$project/tmp: it is a symlink (the next job unlinks it as the account)" >&2
        return 1
    fi
    if [ -e "$root/projects/$project/tmp" ] && [ ! -d "$root/projects/$project/tmp" ]; then
        echo "refusing $root/projects/$project/tmp: it is not a directory" >&2
        return 1
    fi
}

# The cache store: root-owned parent, then the project's cache directory and its two trees, each 0700 and owned by
# the cache account alone (the project's own account gets no access, so a job cannot write what it later reads back).
ensure_cache_layout() {  # ensure_cache_layout ROOT PROJECT CACHE_USER ROOT_OWNER
    local root=$1 project=$2 user=$3 owner=$4
    ensure_dir 0755 "$owner" "$root/cache"
    ensure_dir 0700 "$user" "$root/cache/$project"
    ensure_dir 0700 "$user" "$root/cache/$project/turbo"
    ensure_dir 0700 "$user" "$root/cache/$project/evidence"
}

# The cache account of a project is `cc-<project>`; a project's execution account is `ci-<project>`. The prefixes
# differ, so no cache account can ever be an execution account's name (a `-cache` suffix would let projects `p` and
# `p-cache` both claim `ci-p-cache`). An account that already exists is verified, never trusted: it must have no login
# shell and no supplementary groups, and its uid and gid must belong to no execution account.
ensure_cache_account() {  # ensure_cache_account PROJECT
    local project=$1 user="cc-$1" line uid gid shell name other_uid other_gid
    [ "${#project}" -le "$MAX_CACHE_PROJECT" ] || { echo "$project is too long for a cache account" >&2; return 1; }
    if ! getent passwd "$user" >/dev/null; then
        useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
    fi
    line=$(getent passwd "$user")
    IFS=: read -r _ _ uid gid _ _ shell <<<"$line"
    case "$shell" in
        /usr/sbin/nologin|/sbin/nologin|/usr/bin/nologin|/bin/false|/usr/bin/false) ;;
        *) echo "$user has a login shell: $shell" >&2; return 1 ;;
    esac
    [ "$(id -nG "$user")" = "$user" ] || { echo "$user has supplementary groups: $(id -nG "$user")" >&2; return 1; }
    while IFS=: read -r name _ other_uid other_gid _; do
        case "$name" in
            ci-*) if [ "$other_uid" = "$uid" ] || [ "$other_gid" = "$gid" ]; then
                      echo "$user shares an id with the execution account $name" >&2; return 1
                  fi ;;
        esac
    done < <(getent passwd)
}

in_list() {  # in_list WORD LIST...
    local word=$1 item
    shift
    for item in "$@"; do [ "$item" = "$word" ] && return 0; done
    return 1
}

# The text of a project's policy file: BASE (the legacy JSON, unchanged) plus `"cache": true` for a cache project.
policy_text() {  # policy_text PROJECT BASE_JSON
    # shellcheck disable=SC2086
    if in_list "$1" $CACHE_PROJECTS; then printf '%s, "cache": true}' "${2%\}}"; else printf '%s' "$2"; fi
}

# Tests source this file for the functions above.
if [ "${PROVISION_LIB_ONLY:-}" = 1 ]; then return 0 2>/dev/null || exit 0; fi

if [ "$(/usr/local/bin/mise --version 2>/dev/null | cut -d' ' -f1)" != "$MISE_VERSION" ]; then
    tmp=$(mktemp)
    curl -fsSL -o "$tmp" "https://github.com/jdx/mise/releases/download/v${MISE_VERSION}/mise-v${MISE_VERSION}-linux-x64"
    echo "$MISE_SHA256  $tmp" | sha256sum -c -
    install -m 0755 "$tmp" /usr/local/bin/mise
    rm -f "$tmp"
fi

if ! dpkg-query -W -f='${Status}' postgresql-18 2>/dev/null | grep -q 'install ok installed'; then
    # Server and client binaries only: no cluster, no running service. A project's
    # test harness runs its own throwaway clusters from /usr/lib/postgresql/18/bin
    # inside its sandbox (initdb, pg_ctl as the project's account), so each run is isolated.
    install -d /etc/postgresql-common /usr/share/postgresql-common/pgdg
    echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf
    curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc
    echo 'deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt noble-pgdg main' \
        > /etc/apt/sources.list.d/pgdg.list
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends postgresql-18 postgresql-client-18
    systemctl disable --now postgresql.service 2>/dev/null || true
fi

# The worker blocks a project account's loopback and private-range connections
# with nftables while a networked step runs; without nft it refuses to run one.
command -v nft >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nftables

# Root owns the layout. A project's directory belongs to its own account, mode 0700,
# so one project's code cannot read or write another's workspace, cache or tmp.
ensure_dir 0755 root "$ROOT"
ensure_dir 0755 root "$ROOT/projects"
ensure_dir 0755 root /etc/desktop-ci
ensure_dir 0755 root /etc/desktop-ci/fixtures
for project in $PROJECTS; do
    user="ci-$project"
    if ! id "$user" >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home --home-dir "$ROOT/projects/$project/home" \
            --shell /usr/sbin/nologin "$user"
    fi
    [ "$(id -nG "$user")" = "$user" ] || { echo "$user has supplementary groups: $(id -nG "$user")" >&2; exit 1; }
    ensure_layout "$ROOT" "$project" "$user" root
done

# The cache accounts, only for the projects named in CACHE_PROJECTS: their own user and group, no shell, no home
# directory, no supplementary groups. The worker runs everything of theirs with no network at all (an empty network
# namespace), and the project's own account has no way to write what they own.
for project in $CACHE_PROJECTS; do
    in_list "$project" $PROJECTS || { echo "CACHE_PROJECTS names $project, which is not in PROJECTS" >&2; exit 1; }
    ensure_cache_account "$project" || exit 1
    ensure_cache_layout "$ROOT" "$project" "cc-$project" root
done

# What each project may ask of the guest; a repo's .desktop-ci.toml cannot widen it.
write_policy() { printf '%s\n' "$2" > "/etc/desktop-ci/$1.json"; chmod 0644 "/etc/desktop-ci/$1.json"; chown root:root "/etc/desktop-ci/$1.json"; }
write_policy mindhive "$(policy_text mindhive '{"persistent_ports": [5450, 6335, 6336], "postgres_majors": []}')"
write_policy argus "$(policy_text argus '{"persistent_ports": [], "postgres_majors": []}')"


# MindHive's guest-generated fixture (the long-lived test cluster's credentials): root-only,
# copied into a project's workspace by the worker after its networked setup has ended.
fixture=/etc/desktop-ci/fixtures/mindhive.env
for old in /home/ci/.config/desktop-ci/mindhive/fixture.env /home/ci/.config/mindhive-ci/test.env; do
    if [ ! -f "$fixture" ] && [ -f "$old" ]; then
        grep -E '^(POSTGRES_PASSWORD|MINDHIVE_TEST_RUNNER_PASSWORD|DATABASE_URL|ADMIN_DATABASE_URL|AUTH_SECRET)=' "$old" > "$fixture"
    fi
done
if [ -f "$fixture" ]; then chown root:root "$fixture"; chmod 0600 "$fixture"; fi
echo "provisioned: mise $(/usr/local/bin/mise --version | cut -d' ' -f1), $(/usr/bin/psql --version), projects: $PROJECTS, cache: ${CACHE_PROJECTS:-none}"
