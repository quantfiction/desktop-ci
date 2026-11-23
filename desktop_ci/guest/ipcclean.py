"""Remove the SysV IPC objects (shared memory, message queues, semaphores) a project's account owns.

They outlive their processes, so killing an account's processes does not clear them, and the next job of the
same account could read what a fixture-bearing step left there. Each job runs in its own IPC namespace
(PrivateIPC=yes on its unit); this is the second layer, run as root before any networked step and again by
the receiver, and it refuses (IpcError) rather than carry on if anything is left.

    ipcclean.py UID        remove every object whose owner or creator is UID
"""
import subprocess
import sys

# /proc/sysvipc file -> (ipcrm flag, id column)
KINDS = {'shm': ('-m', 'shmid'), 'msg': ('-q', 'msqid'), 'sem': ('-s', 'semid')}
IPCRM = '/usr/bin/ipcrm'


class IpcError(Exception):
    pass


def owned(uid, proc='/proc/sysvipc'):
    """[(kind, id)] for every object UID owns or created."""
    found = []
    for kind, (_, id_column) in KINDS.items():
        try:
            with open(f'{proc}/{kind}') as handle:
                lines = handle.read().splitlines()
        except OSError as error:
            raise IpcError(f'cannot read the {kind} listing ({type(error).__name__})') from error
        header = lines[0].split() if lines else []
        if not {id_column, 'uid', 'cuid'} <= set(header):
            raise IpcError(f'the {kind} listing has unexpected columns')
        for line in lines[1:]:
            row = dict(zip(header, line.split()))
            try:
                if uid in (int(row['uid']), int(row['cuid'])):
                    found.append((kind, str(int(row[id_column]))))
            except (KeyError, ValueError) as error:
                raise IpcError(f'a malformed {kind} row') from error
    return found


def remove_owned(uid, proc='/proc/sysvipc'):
    for kind, ident in owned(uid, proc):
        done = subprocess.run([IPCRM, KINDS[kind][0], ident], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=30, check=False)
        if done.returncode:
            raise IpcError(f'could not remove {kind} {ident}')
    left = owned(uid, proc)
    if left:
        raise IpcError(f'could not remove {len(left)} IPC object(s) still owned by the account')


def main(argv):
    remove_owned(int(argv[0]))


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as error:
        print('ipcclean: ' + type(error).__name__ + (': ' + str(error) if isinstance(error, IpcError) else ''),
              file=sys.stderr)
        raise SystemExit(1)
