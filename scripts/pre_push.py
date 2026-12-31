#!/usr/bin/env python3
"""Refuses a push that would publish a private value. What is pushed to a public repo stays public, so every commit the
push may send is read: its files, file names, message, author and committer, and the names of the ref and of annotated
tags. Only what the remote itself named for this push is left out; the clone's tracking refs can be out of date.

    python3 scripts/pre_push.py install     puts the hook in this clone
    (git runs it as: pre_push.py REMOTE URL, with the refs on stdin)

What must not be published is read from beside the controller's config, never from this repo:
~/.config/desktop-ci/config.toml (host, runner_id, guest, hostname, unreachable) and private-names.txt (one name per
line, # starts a comment). The push is refused if either is missing or malformed. The search is literal: a split or
encoded value passes, so read the diff too.
"""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desktop_ci import config as project_config  # noqa: E402
from desktop_ci import remote, source  # noqa: E402

KEYS = ('host', 'runner_id', 'guest', 'hostname')
NAMES_FILE = 'private-names.txt'
EMAIL = re.compile(r'([A-Za-z0-9._%+-]+)@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})')
RESERVED_DOMAIN = re.compile(r'(^|\.)(example|invalid|test|localhost)$|(^|\.)example\.(com|net|org)$')  # RFC 2606
IPV4 = re.compile(r'(?<![0-9])(?=((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?![0-9]))')
IPV6_RUN = re.compile(r'[0-9A-Fa-f:.]+')
UNSEARCHABLE = 'not UTF-8 text, so it cannot be searched'


class Refused(Exception):
    """Why the push stops. Its lines name commits, files and kinds of finding, never a value."""


def private_values() -> tuple[dict, list, list[str]]:
    """(coordinates, unreachable targets, names), validated as the controller validates them."""
    config = remote.user_config()
    missing = [key for key in KEYS if type(config.get(key)) is not str or not config[key]]
    missing += [] if 'unreachable' in config else ['unreachable']
    if missing:
        raise Refused(f'the private config lacks {", ".join(missing)}, so what must not be published is unknown')
    effective = remote.settings()  # exits on a bad value
    try:
        unreachable = project_config.validate_unreachable(config['unreachable'])
    except project_config.ConfigError as error:
        raise Refused(f'the private config: {error}') from None
    written = {key: config[key].lower() if key == 'runner_id' else config[key] for key in KEYS}
    if {key: effective[key] for key in KEYS} != written or remote.unreachable_targets() != unreachable:
        raise Refused('a DESKTOP_CI_* environment variable differs from the config file; unset it to push')
    path = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'desktop-ci' / NAMES_FILE
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeDecodeError):
        raise Refused(f'{path} is missing or not UTF-8 text') from None
    names = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')]
    if not names:
        raise Refused(f'{path} lists no name')
    return written, unreachable, names


def addresses_in(text: str):
    """Every IP address written in TEXT, parsed, so another spelling of one is still that one."""
    for match in IPV4.finditer(text):
        yield from parsed('.'.join(str(int(part)) for part in match[1].split('.')))
    for run in IPV6_RUN.findall(text):
        if run.count(':') < 2:
            continue
        # A port, a label or a full stop may cling to an address: try every stretch between separators.
        starts = [0] + [i + 1 for i, char in enumerate(run) if char in ':.']
        ends = [i for i, char in enumerate(run) if char in ':.'] + [len(run)]
        for start in starts:
            for end in ends:
                if 1 < end - start <= 45:
                    yield from parsed(run[start:end])


def parsed(candidate: str):
    try:
        yield ipaddress.ip_address(candidate)
    except ValueError:
        return


def public_email(user: str, domain: str) -> bool:
    domain = domain.lower()
    return (user.lower() in ('noreply', 'no-reply') or f'{user}@{domain}' == 'git@github.com'
            or domain == 'users.noreply.github.com' or domain.endswith('.users.noreply.github.com')
            or bool(RESERVED_DOMAIN.search(domain)))


def searcher():
    """A function from a text to the kinds of private value in it."""
    coordinates, unreachable, names = private_values()
    hosts = [coordinates['host'].rpartition('@')[2], coordinates['guest'].rpartition('@')[2], coordinates['hostname'],
             *(address for address, _ in unreachable)]
    addresses, host_names = set(), []
    for host in hosts:
        found = list(parsed(host))
        if not found:
            host_names.append(host)
            continue
        addresses.add(found[0])
        if found[0].version == 4 and found[0].is_private:  # and its subnet, written out
            addresses.add(ipaddress.ip_network(f'{found[0]}/24', strict=False).network_address)
    # In contents a host name counts as a word of its own: a longer name or a directory of a path that contains it is not
    # the host. A branch, tag or file name is refused if it holds the host name anywhere.
    host_part = re.compile('|'.join(map(re.escape, host_names)), re.I)
    host_word = re.compile('|'.join(r'(?<![a-z0-9_-])(?<![a-z0-9_.-]/)' + re.escape(name) + r'(?![a-z0-9_-])'
                                    for name in host_names), re.I)
    runner_id = coordinates['runner_id']
    runner = re.compile(f'{re.escape(runner_id)}|{re.escape(runner_id.replace("-", ""))}', re.I)
    home = str(Path.home())

    def kinds(text: str, is_name: bool = False) -> list[str]:
        found = []
        if any(address in addresses for address in addresses_in(text)) or (host_names and (host_part if is_name else host_word).search(text)):
            found.append('a real address or host name')
        if runner.search(text):
            found.append('the runner id')
        if not all(public_email(*email) for email in EMAIL.findall(text)):
            found.append('an email address')
        if home in text:
            found.append('a home path of this machine')
        if any(name.casefold() in text.casefold() for name in names):
            found.append('a listed name')
        return found

    return kinds


def read(repo: Path, *args: str) -> bytes:
    return source.git(repo, '--no-replace-objects', *args)  # what is pushed is the object itself, not a replacement


def decode(data: bytes) -> str | None:
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return None
    return None if '\0' in text else text


def on_remote(repo: Path, ids: list[str]) -> list[str]:
    """The commits among the ids the remote sent for this push that this clone has. One it has not fetched leaves
    nothing out."""
    present = []
    for oid in ids:
        if oid.strip('0'):
            try:
                read(repo, 'cat-file', '-e', f'{oid}^{{commit}}')
                present.append(oid)
            except source.SnapshotError:
                pass
    return present


def findings_in(repo: Path, updates: list[str], kinds) -> list[str]:
    findings, seen_commits, seen_files = [], set(), set()

    def look(where: str, data: bytes, is_name: bool = False) -> None:
        text = decode(data)
        findings.extend(f'{where}: {kind}' for kind in ([UNSEARCHABLE] if text is None else kinds(text, is_name)))

    rows = [update.split() for update in updates]
    public = on_remote(repo, [theirs for _, _, _, theirs in rows])
    for _, tip, ref, _ in rows:
        if not tip.strip('0'):  # a deletion publishes nothing
            continue
        look('the ref name', ref.encode(), is_name=True)
        while (kind := read(repo, 'cat-file', '-t', tip).strip()) == b'tag':
            tag = read(repo, 'cat-file', 'tag', tip)
            look(f'tag object {tip[:9]}', tag)
            tip = tag.split()[1].decode()
        if kind != b'commit':
            raise Refused('a pushed ref does not point at a commit, so it cannot be searched')
        for commit in read(repo, 'rev-list', '--reverse', tip, '--not', *public).decode().split():
            if commit in seen_commits:
                continue
            seen_commits.add(commit)
            look(f'commit {commit[:9]}, its message or author', read(repo, 'cat-file', 'commit', commit))
            for row in read(repo, 'ls-tree', '-r', '-z', '--full-tree', commit).split(b'\0'):
                if not row:
                    continue
                meta, _, path = row.partition(b'\t')
                mode, _, oid = meta.split()
                if (path, oid) in seen_files:
                    continue
                seen_files.add((path, oid))
                name = decode(path)
                in_name = [UNSEARCHABLE] if name is None else kinds(name, is_name=True)
                findings.extend(f'commit {commit[:9]}, a file name (withheld): {kind}' for kind in in_name)
                where = f'commit {commit[:9]}, {"a file whose name is withheld" if in_name else ascii(name)}'
                if mode == b'160000':
                    findings.append(f'{where}: a submodule, which cannot be searched')
                else:
                    look(where, read(repo, 'cat-file', 'blob', oid.decode()))
    return findings


def install() -> int:
    def git(*args: str) -> str:
        return subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True, text=True, check=False).stdout.strip()

    if git('config', '--get', 'core.hooksPath'):
        raise Refused('core.hooksPath is set: add this check to that hook directory by hand')
    hook = ROOT / git('rev-parse', '--git-path', 'hooks/pre-push')
    text = (f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B '
            '"$(git rev-parse --show-toplevel)/scripts/pre_push.py" "$@"\n')
    if hook.exists() and hook.read_text() != text:
        raise Refused(f'{hook} already exists and is not this hook')
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(text)
    hook.chmod(0o755)
    print(f'installed {hook}')
    return 0


def main(argv: list[str]) -> int:
    try:
        if argv == ['install']:
            return install()
        if len(argv) != 2:
            raise Refused('usage: pre_push.py install (git runs it as: pre_push.py REMOTE URL)')
        findings = findings_in(Path.cwd(), sys.stdin.read().splitlines(), searcher())
        if findings:
            raise Refused('private values in what would be pushed:', *dict.fromkeys(findings))
        return 0
    except Refused as refusal:
        print('push refused:', '\n'.join(refusal.args), file=sys.stderr)
    except Exception as error:  # noqa: BLE001  (fail closed; a message could carry a value, the type cannot)
        print(f'push refused: the check failed ({type(error).__name__})', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
