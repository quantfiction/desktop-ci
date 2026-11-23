"""Guest-only fixed socket-activation bridges; no general egress or routing.

Reuse Ubuntu's systemd-socket-proxyd instead of implementing a TCP relay.
Outside: private AF_UNIX -> a fixed guest target (a loopback TCP port of a
persistent service, or the unix socket of a per-job container).
Inside a NEW network namespace: loopback TCP -> those private AF_UNIX sockets.
The application runs without root/caps/groups and cannot open the private sockets.

A bridge is (port, target): the port the job sees on its own loopback, and
the target the outside proxy forwards to ("127.0.0.1:PORT" or an absolute
unix socket path).
"""
import os
from pathlib import Path
import socket
import subprocess

PROXY = '/usr/lib/systemd/systemd-socket-proxyd'
JOB_ROOT = Path('/var/lib/mindhive-ci-validation')
ACTIVATE = '''
import os,sys
fd=int(sys.argv[1])
os.dup2(fd,3,inheritable=True)
os.set_inheritable(3,True)
if fd!=3:os.close(fd)
env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','LISTEN_FDS':'1','LISTEN_PID':str(os.getpid())}
os.execve('/usr/lib/systemd/systemd-socket-proxyd',['systemd-socket-proxyd','--connections-max=128',sys.argv[2]],env)
'''


def guard(root, runner_id, hostname):
    assert Path('/etc/hostname').read_text().strip() == hostname
    assert Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() == runner_id
    assert root.parent == JOB_ROOT
    assert root.is_dir() and not root.is_symlink() and root.stat().st_uid == 0
    assert (root.stat().st_mode & 0o777) == 0o700
    assert os.getuid() == 0 and Path(PROXY).is_file()


def launch(sock, target, log):
    sock.listen(128)
    sock.setblocking(False)
    with open(log, 'xb', opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
        child = subprocess.Popen(['/usr/bin/python3', '-B', '-c', ACTIVATE, str(sock.fileno()), target],
                                 pass_fds=(sock.fileno(),), stdout=out, stderr=subprocess.STDOUT,
                                 env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
    sock.close()
    return child


def start_outside(root, runner_id, hostname, bridges):
    guard(root, runner_id, hostname)
    children = []
    try:
        for port, target in bridges:
            path = root / ('service-' + str(port) + '.sock')
            assert not path.exists()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(path))
            os.chmod(path, 0o600)
            children.append(launch(sock, target, root / ('proxy-out-' + str(port) + '.log')))
        return children
    except BaseException:
        stop(children)
        raise


def start_inside(root, runner_id, hostname, ports):
    guard(root, runner_id, hostname)
    # Fail if the caller forgot unshare: never bind the VM's real loopback ports.
    assert os.readlink('/proc/self/ns/net') != os.readlink('/proc/1/ns/net')
    subprocess.run(['/usr/sbin/ip', 'link', 'set', 'lo', 'up'], check=True, timeout=5,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert socket.if_nameindex() == [(1, 'lo')]
    children = []
    try:
        for port in ports:
            target = root / ('service-' + str(port) + '.sock')
            assert target.is_socket() and target.stat().st_uid == 0
            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            sock.bind(('::', port))  # This namespace contains ONLY loopback.
            children.append(launch(sock, str(target), root / ('proxy-in-' + str(port) + '.log')))
        return children
    except BaseException:
        stop(children)
        raise


def stop(children):
    for child in children:
        if child.poll() is None:
            child.terminate()
    for child in children:
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
