#!/usr/bin/env python3
"""Export/import an exact shallow Git snapshot, without history or credentials.

This is a source transport component, NOT an authoritative gate.
Only current tracked objects and the selected commit enter the pack. There
is no fetch, production environment copying, or release/cache import here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
from typing import Any

MAX_PACK_BYTES = 256 * 1024 * 1024
MAX_MANIFEST_BYTES = 8192
FIELDS = {'schema', 'commit', 'tree', 'lock_sha256', 'pack_sha256', 'pack_bytes', 'object_count'}
HEX40 = re.compile(r'[0-9a-f]{40}')
HEX64 = re.compile(r'[0-9a-f]{64}')
DEFAULT_LOCKFILE = 'pnpm-lock.yaml'
SAFE_ENV_FIXTURES = {'.env.example', '.env.sample', '.env.test.example'}
SAFE_DIRENV_LOADERS = {
    'use mise', 'dotenv', 'dotenv_if_exists', 'dotenv .env',
    'dotenv_if_exists .env', 'watch_file mise.toml', 'watch_file .env',
    'watch_file .tool-versions', 'eval "$(mise direnv activate)"',
    'dotenv_if_exists .env.local', 'watch_file .env.local',
}
SAFE_DIRENV_TOKENS = {tuple(shlex.split(line)) for line in SAFE_DIRENV_LOADERS}


def safe_loader_line(line: str, extra_allowed: frozenset[str] | set[str] = frozenset()) -> bool:
    """True for a blank line, a comment, a known-safe direnv loader, or an exact line
    a project's config admitted. The file is inspected as data, never executed."""
    # A shell comment starts a word, not midway through an unquoted word.
    # shlex's comments=True would incorrectly bless `use mise#; command`.
    quote = None
    escaped = False
    word_start = True
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            word_start = False
        elif char == '\\' and quote != "'":
            escaped = True
            word_start = False
        elif quote:
            if char == quote:
                quote = None
        elif char in {'"', "'"}:
            quote = char
            word_start = False
        elif char == '#' and word_start:
            line = line[:index]
            break
        else:
            word_start = char.isspace()
    try:
        tokens = tuple(shlex.split(line, comments=False))
    except ValueError:
        return False
    if not tokens or tokens in SAFE_DIRENV_TOKENS:
        return True
    # Exact reviewed lines from the project's config (e.g. a boolean tool toggle):
    # compared as token tuples, never as patterns.
    return tokens in {tuple(shlex.split(allowed, comments=False)) for allowed in extra_allowed}


class SnapshotError(Exception):
    """Invalid or unsafe source snapshot; never a successful gate result."""


def git_env() -> dict[str, str]:
    # Do not inherit production credentials, Git overrides or personal config.
    return {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'}


def git_args(repo: Path, *args: str) -> list[str]:
    return ['git', '--no-pager', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
            '-c', 'core.fsmonitor=false', *args]


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(git_args(repo, *args), input=data,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=git_env(), timeout=60, check=False)
    if result.returncode:
        # Avoid echoing arbitrary repository configuration or source contents.
        raise SnapshotError(f'Git {args[0]} failed (exit {result.returncode})')
    return result.stdout


def committed_file(repo: Path, commit: str, path: str, limit: int = 65536) -> bytes | None:
    """The bytes of PATH at COMMIT, or None when the commit has no such regular file."""
    require_commit(commit)
    listing = git(repo, 'ls-tree', '-z', '--full-tree', commit, '--', path)
    if not listing:
        return None
    meta, _, name = listing.rstrip(b'\0').partition(b'\t')
    mode, kind, oid = meta.decode('ascii').split()
    if name.decode('utf-8', 'replace') != path or kind != 'blob' or mode not in ('100644', '100755'):
        return None
    data = git(repo, 'cat-file', 'blob', oid)
    if len(data) > limit:
        raise SnapshotError(f'{path} is larger than {limit} bytes')
    return data


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def require_commit(value: str) -> None:
    if not HEX40.fullmatch(value):
        raise SnapshotError('Commit must be a full lowercase SHA-1 object ID')


def tree_objects(repo: Path, commit: str) -> set[str]:
    objects = git(repo, 'rev-list', '--objects', '--no-object-names', f'{commit}^{{tree}}')
    result = set(objects.decode('ascii').splitlines())
    if not result or any(not HEX40.fullmatch(oid) for oid in result):
        raise SnapshotError('Invalid tree object enumeration')
    return result


def check_tree(repo: Path, commit: str, lockfile: str = DEFAULT_LOCKFILE,
               envrc_allow: frozenset[str] | set[str] = frozenset()) -> str:
    lock_oid = None
    for entry in git(repo, 'ls-tree', '-rz', '--full-tree', commit).split(b'\0'):
        if not entry:
            continue
        meta, name_bytes = entry.split(b'\t', 1)
        mode, kind, oid = meta.decode('ascii').split()
        try:
            name = name_bytes.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise SnapshotError('Non-UTF8 source path is unsupported') from exc
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or '.git' in path.parts:
            raise SnapshotError('Unsafe tracked path')
        if mode not in ('100644', '100755', '120000') or kind != 'blob':
            raise SnapshotError('Submodules and unsupported source modes are refused')
        if path.name == '.envrc':
            # Review the tracked loader as code without printing any contents.
            # This does not allow dotenv files, inline values or arbitrary eval.
            try:
                loader = git(repo, 'cat-file', 'blob', oid).decode('utf-8')
            except UnicodeDecodeError as exc:
                raise SnapshotError('Invalid direnv loader encoding') from exc
            if any(not safe_loader_line(line, envrc_allow) for line in loader.splitlines()):
                raise SnapshotError('Unrecognized direnv loader requires explicit review')
        elif path.name.startswith('.env') and path.name not in SAFE_ENV_FIXTURES:
            raise SnapshotError('Tracked environment file requires explicit review')
        if name == lockfile:
            if mode not in ('100644', '100755'):
                raise SnapshotError('Lockfile must be a regular tracked file')
            lock_oid = oid
    if lock_oid is None:
        raise SnapshotError(f'Tracked {lockfile} is required')
    return hashlib.sha256(git(repo, 'cat-file', 'blob', lock_oid)).hexdigest()


def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SnapshotError('Duplicate manifest field')
        result[key] = value
    return result


def read_manifest(path: Path) -> dict[str, Any]:
    if path.stat().st_size > MAX_MANIFEST_BYTES:
        raise SnapshotError('Oversized source manifest')
    try:
        value = json.loads(path.read_bytes(), object_pairs_hook=no_duplicates)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise SnapshotError('Malformed source manifest') from exc
    if type(value) is not dict or set(value) != FIELDS:
        raise SnapshotError('Unexpected source manifest fields')
    if type(value['schema']) is not int or value['schema'] != 1:
        raise SnapshotError('Unsupported source schema')
    for name in ('commit', 'tree'):
        if type(value[name]) is not str or not HEX40.fullmatch(value[name]):
            raise SnapshotError(f'Invalid {name} identity')
    for name in ('lock_sha256', 'pack_sha256'):
        if type(value[name]) is not str or not HEX64.fullmatch(value[name]):
            raise SnapshotError(f'Invalid {name} identity')
    for name, maximum in (('pack_bytes', MAX_PACK_BYTES), ('object_count', 100000)):
        if type(value[name]) is not int or not 0 < value[name] <= maximum:
            raise SnapshotError(f'Invalid {name} limit')
    return value


def export_snapshot(repo: Path, commit: str, output: Path, lockfile: str = DEFAULT_LOCKFILE,
                    envrc_allow: frozenset[str] | set[str] = frozenset()) -> dict[str, Any]:
    require_commit(commit)
    if git(repo, 'rev-parse', '--verify', f'{commit}^{{commit}}').decode().strip() != commit:
        raise SnapshotError('Commit identity mismatch')
    tree = git(repo, 'rev-parse', f'{commit}^{{tree}}').decode().strip()
    lock_hash = check_tree(repo, commit, lockfile, envrc_allow)
    objects = tree_objects(repo, commit) | {commit}
    if len(objects) > 100000:
        raise SnapshotError('Too many source objects')
    output.mkdir(mode=0o700)  # Refuse existing output; never overwrite user data.
    pack = output / 'source.pack'
    fd = os.open(pack, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as target:
        result = subprocess.run(git_args(repo, 'pack-objects', '--stdout', '--threads=1',
                                        '--window=0', '--compression=1'),
                                input=('\n'.join(sorted(objects)) + '\n').encode('ascii'),
                                stdout=target, stderr=subprocess.PIPE, env=git_env(),
                                timeout=60, check=False)
    if result.returncode:
        raise SnapshotError(f'Git source packing failed (exit {result.returncode})')
    if not 0 < pack.stat().st_size <= MAX_PACK_BYTES:
        raise SnapshotError('Source pack exceeds limit')
    manifest = {'schema': 1, 'commit': commit, 'tree': tree, 'lock_sha256': lock_hash,
                'pack_sha256': digest(pack), 'pack_bytes': pack.stat().st_size,
                'object_count': len(objects)}
    with (output / 'manifest.json').open('x') as target:
        json.dump(manifest, target, sort_keys=True)
        target.write('\n')
    return manifest


def import_snapshot(bundle: Path, destination: Path, expected_commit: str, lockfile: str = DEFAULT_LOCKFILE,
                    envrc_allow: frozenset[str] | set[str] = frozenset()) -> dict[str, Any]:
    require_commit(expected_commit)
    manifest = read_manifest(bundle / 'manifest.json')
    if manifest['commit'] != expected_commit:
        raise SnapshotError('Source commit differs from controller request')
    pack = bundle / 'source.pack'
    if pack.stat().st_size != manifest['pack_bytes'] or digest(pack) != manifest['pack_sha256']:
        raise SnapshotError('Source pack integrity mismatch')
    destination.mkdir(mode=0o700)  # Fresh destination only; no resets or deletion.
    git(destination, 'init', '--quiet', '--template=', '--initial-branch=ci-snapshot')
    with pack.open('rb') as source:
        result = subprocess.run(git_args(destination, 'index-pack', '--stdin'), stdin=source,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=git_env(), timeout=60, check=False)
    if result.returncode:
        raise SnapshotError('Git pack validation failed')
    if git(destination, 'rev-parse', f'{expected_commit}^{{tree}}').decode().strip() != manifest['tree']:
        raise SnapshotError('Source tree mismatch')
    if check_tree(destination, expected_commit, lockfile, envrc_allow) != manifest['lock_sha256']:
        raise SnapshotError('Source lockfile mismatch')
    expected_objects = tree_objects(destination, expected_commit) | {expected_commit}
    actual = git(destination, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname)')
    if set(actual.decode('ascii').splitlines()) != expected_objects or len(expected_objects) != manifest['object_count']:
        raise SnapshotError('Unexpected history or extra objects in source pack')
    (destination / '.git' / 'shallow').write_text(expected_commit + '\n')
    git(destination, 'checkout', '--quiet', '--detach', expected_commit)
    if git(destination, 'rev-parse', 'HEAD').decode().strip() != expected_commit:
        raise SnapshotError('Checked-out source identity mismatch')
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    export = commands.add_parser('export')
    export.add_argument('--repo', required=True, type=Path)
    export.add_argument('--commit', required=True)
    export.add_argument('--output', required=True, type=Path)
    export.add_argument('--lockfile', default=DEFAULT_LOCKFILE)
    export.add_argument('--envrc-allow', action='append', default=[])
    receive = commands.add_parser('import')
    receive.add_argument('--bundle', required=True, type=Path)
    receive.add_argument('--destination', required=True, type=Path)
    receive.add_argument('--commit', required=True)
    receive.add_argument('--lockfile', default=DEFAULT_LOCKFILE)
    receive.add_argument('--envrc-allow', action='append', default=[])
    args = parser.parse_args(argv)
    try:
        if args.action == 'export':
            result = export_snapshot(args.repo, args.commit, args.output, args.lockfile, set(args.envrc_allow))
        else:
            result = import_snapshot(args.bundle, args.destination, args.commit, args.lockfile, set(args.envrc_allow))
        print(json.dumps(result, sort_keys=True))
        return 0
    except (SnapshotError, OSError, subprocess.TimeoutExpired) as exc:
        print(f'Source snapshot refused: {exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
