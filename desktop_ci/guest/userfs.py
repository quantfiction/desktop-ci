"""Filesystem changes inside a project's workspace, done as that project's user.

The guest worker runs as root, but a project's directories are writable by the
project's unprivileged account, so a job can leave a symlink anywhere in them.
Root must never write, chown or create through such a path. Every change under
a project directory therefore goes through this helper, which the worker runs
with the project account's credentials (never as root), and which itself
refuses to follow a symlink at any component below BASE.

    userfs.py mkdirs  BASE REL...            create directories (mode 0700)
    userfs.py write   BASE REL MODE [excl]   stdin -> file; `excl` fails if it exists
    userfs.py symlink BASE REL TARGET        create a symlink; fails if REL exists
    userfs.py absent  BASE REL               exit 0 only if nothing is at REL
    userfs.py remove  BASE REL               unlink a file or symlink if present
    userfs.py heal    BASE REL...            unlink the first symlink along each REL (a job's leftover)

BASE is a trusted absolute directory (the project's own root). REL is a
relative path of plain components, resolved one `openat` at a time with
O_NOFOLLOW from BASE.
"""
import os
import re
import stat
import sys

COMPONENT = re.compile(r'[A-Za-z0-9@+#:_-][A-Za-z0-9@+#:._-]{0,199}|\.[A-Za-z0-9@+#:_-][A-Za-z0-9@+#:._-]{0,198}')
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
CHUNK = 1 << 20
MAX_BYTES = 300 * 1024 * 1024


def parts(rel):
    if rel.startswith('/') or not rel:
        raise ValueError('relative path required')
    names = rel.split('/')
    if not all(COMPONENT.fullmatch(name) for name in names):
        raise ValueError('invalid path component')
    return names


def walk(base, names, create):
    """Open BASE, then each of NAMES beneath it; a symlink anywhere is an error."""
    fd = os.open(base, DIR)
    try:
        for name in names:
            try:
                child = os.open(name, DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, 0o700, dir_fd=fd)
                child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def mkdirs(base, *rels):
    for rel in rels:
        os.close(walk(base, parts(rel), True))


def write(base, rel, mode, exclusive=False):
    names = parts(rel)
    parent = walk(base, names[:-1], True)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_EXCL if exclusive else os.O_TRUNC)
        fd = os.open(names[-1], flags, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, 'wb') as out:
        os.fchmod(out.fileno(), int(mode, 8))
        total = 0
        while True:
            block = sys.stdin.buffer.read(CHUNK)
            if not block:
                break
            total += len(block)
            if total > MAX_BYTES:
                raise ValueError('too large')
            out.write(block)


def symlink(base, rel, target):
    names = parts(rel)
    parent = walk(base, names[:-1], False)
    try:
        os.symlink(target, names[-1], dir_fd=parent)
    finally:
        os.close(parent)


def absent(base, rel):
    names = parts(rel)
    try:
        parent = walk(base, names[:-1], False)
    except FileNotFoundError:
        return
    try:
        os.lstat(names[-1], dir_fd=parent)
    except FileNotFoundError:
        return
    finally:
        os.close(parent)
    raise FileExistsError(rel)


def remove(base, rel):
    names = parts(rel)
    try:
        parent = walk(base, names[:-1], False)
    except FileNotFoundError:
        return
    try:
        os.unlink(names[-1], dir_fd=parent)
    except FileNotFoundError:
        pass
    finally:
        os.close(parent)


def heal(base, *rels):
    """Remove a symlink a job left at any component of REL, so the next change can proceed.

    Refusing is not enough on its own: a leftover link in HOME would otherwise
    fail every later job of the project until someone cleaned it by hand. The
    link is unlinked, never followed."""
    for rel in rels:
        fd = os.open(base, DIR)
        try:
            for name in parts(rel):
                try:
                    info = os.lstat(name, dir_fd=fd)
                except FileNotFoundError:
                    break
                if stat.S_ISLNK(info.st_mode):
                    os.unlink(name, dir_fd=fd)
                    break
                child = os.open(name, DIR, dir_fd=fd)
                os.close(fd)
                fd = child
        except NotADirectoryError:
            pass  # a plain file where a directory belongs: the change that follows refuses it
        finally:
            os.close(fd)


def main(argv):
    command, base, *rest = argv
    if not os.path.isabs(base):
        raise ValueError('absolute base required')
    if command == 'mkdirs':
        mkdirs(base, *rest)
    elif command == 'write':
        write(base, rest[0], rest[1], exclusive=rest[2:] == ['excl'])
    elif command == 'symlink':
        symlink(base, rest[0], rest[1])
    elif command == 'absent':
        absent(base, rest[0])
    elif command == 'remove':
        remove(base, rest[0])
    elif command == 'heal':
        heal(base, *rest)
    else:
        raise ValueError('unknown command')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as error:
        print('userfs: ' + type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
