"""A read-only Turbo remote-cache server for one job.

The worker (as root) binds a unix socket in the job's root-only directory and starts this file as the project's
cache account (`cc-<project>`, in an empty network namespace, so with no network at all) with that
listening socket inherited. It answers the three requests Turbo's remote cache makes of a reader:

    GET  /v8/artifacts/status        {"status": "enabled"}
    GET  /v8/artifacts/<hash>        the archive `<store>/turbo/<profile>/<hash>.tar.zst`
    HEAD the same two, without a body

and nothing else: every other method is refused (405) and every other path is not found (404). It never
writes a file. The one change it makes to the store is to record a hit on an archive it served, with a single
`futimens` on the descriptor it already holds, so the archive's mtime is its last hit (`cache_promote.py evict`
reads it).

Everything is bounded and nothing here raises to the caller: the request head is read against one deadline and
a size cap, a hash is exactly 16 lowercase hex characters and is never turned into a path any other way, files
are opened `O_NOFOLLOW|O_NONBLOCK` below a directory descriptor and must be regular files under a size cap,
and the number of concurrent connections is capped. Stdlib only. Whatever a client sends, the worst outcome
is a closed connection.
"""
import json
import os
import re
import socket
import socketserver
import stat
import sys
import threading
import time

PREFIX = '/v8/artifacts/'
HASH = re.compile(r'[0-9a-f]{16}')
PROFILE = re.compile(r'[0-9a-f]{16}')
HEAD_END = re.compile(rb'\r?\n\r?\n')
MAX_HEAD_BYTES = 16384
MAX_HEADERS = 64
MAX_TARGET = 512
MAX_ARTIFACT = 256 << 20
MAX_META = 4096
MAX_EVIDENCE = (8 << 20) + 8192  # cache_promote.MAX_EVIDENCE: a report in its envelope
MAX_CONNECTIONS = 32
HEAD_SECONDS = 10.0  # the whole request head, however slowly it arrives
SEND_SECONDS = 60.0  # one send, so a client that stops reading cannot hold a thread
CHUNK = 64 * 1024
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
METHOD = re.compile(rb'[A-Z]{1,16}')
REASONS = {200: 'OK', 400: 'Bad Request', 404: 'Not Found', 405: 'Method Not Allowed', 414: 'URI Too Long',
           431: 'Request Header Fields Too Large', 503: 'Service Unavailable'}
STATUS_BODY = b'{"status":"enabled"}'


def open_store(path):
    """The directory descriptor for the absolute PATH, opened one component at a time; a symlink anywhere is an error."""
    fd = os.open('/', DIR)
    try:
        for name in [part for part in path.split('/') if part]:
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_regular(directory, name, limit):
    """(descriptor, size) of a regular file below DIRECTORY no larger than LIMIT, or None. Never blocks, never follows a link."""
    try:
        fd = os.open(name, FILE, dir_fd=directory)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        os.close(fd)
        return None
    return fd, info.st_size


def read_meta_duration(directory, name):
    """The `duration` Turbo recorded with an entry (milliseconds saved), or None when absent or not plausible."""
    opened = open_regular(directory, name, MAX_META)
    if opened is None:
        return None
    fd, size = opened
    try:
        with os.fdopen(fd, 'rb') as handle:
            meta = json.loads(handle.read(MAX_META + 1))
    except (OSError, ValueError, RecursionError):
        return None
    duration = meta.get('duration') if type(meta) is dict else None
    return duration if type(duration) is int and 0 <= duration <= 10**9 else None


def has_evidence(store, profile, name):
    """Whether the entry NAME has its evidence file: a regular file under evidence/<profile>. An entry proves itself:
    without evidence a later job could not show the tests a hit stands for, so the entry is not served."""
    try:
        directory = open_store(f'{store}/evidence/{profile}')
    except OSError:
        return False
    try:
        opened = open_regular(directory, name + '.json', MAX_EVIDENCE)
    finally:
        os.close(directory)
    if opened is None:
        return False
    os.close(opened[0])
    return True


def lookup(store, profile, name):
    """(fd, size, duration) for the archive of hash NAME in this profile, or None. The caller closes fd.

    None too when the entry has no evidence (see has_evidence): Turbo sees a miss and runs the task."""
    try:
        directory = open_store(f'{store}/turbo/{profile}')
    except OSError:
        return None
    try:
        if not has_evidence(store, profile, name):
            return None
        opened = open_regular(directory, name + '.tar.zst', MAX_ARTIFACT)
        if opened is None:
            return None
        return opened[0], opened[1], read_meta_duration(directory, name + '-meta.json')
    finally:
        os.close(directory)


def parse_head(head):
    """(method, target) from a request head, or an HTTP status for a head that cannot be served."""
    lines = head.replace(b'\r\n', b'\n').split(b'\n')
    request = lines[0].split(b' ')
    if len(request) != 3 or request[2] not in (b'HTTP/1.0', b'HTTP/1.1') or not METHOD.fullmatch(request[0]):
        return 400
    if len(request[1]) > MAX_TARGET:
        return 414
    if len([line for line in lines[1:] if line]) > MAX_HEADERS:
        return 431
    try:
        return request[0].decode('ascii'), request[1].decode('ascii')
    except UnicodeDecodeError:
        return 400


def route(method, target):
    """('status',), ('artifact', hash) or an HTTP status for a request that is refused or not found."""
    if method not in ('GET', 'HEAD'):
        return 405
    path = target.split('?', 1)[0]
    if not path.startswith(PREFIX):
        return 404
    tail = path[len(PREFIX):]
    if tail == 'status':
        return ('status',)
    if HASH.fullmatch(tail):
        return ('artifact', tail)
    return 404


def head_bytes(status, length, extra=()):
    lines = [f'HTTP/1.1 {status} {REASONS[status]}', 'Connection: close', f'Content-Length: {length}']
    if status == 405:
        lines.append('Allow: GET, HEAD')
    lines += extra
    return ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')


def read_head(conn):
    """The request head (up to a blank line), or an HTTP status, or None if the client sent nothing or went away."""
    deadline = time.monotonic() + HEAD_SECONDS
    data = b''
    while True:
        end = HEAD_END.search(data)
        if end:
            return data[:end.start()]
        if len(data) > MAX_HEAD_BYTES:
            return 431
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        conn.settimeout(left)
        try:
            block = conn.recv(4096)
        except OSError:
            return None
        if not block:
            return None
        data += block


def serve(conn, store, profile):
    head = read_head(conn)
    if head is None:
        return
    parsed = head if type(head) is int else parse_head(head)
    routed = parsed if type(parsed) is int else route(*parsed)
    conn.settimeout(SEND_SECONDS)
    if type(routed) is int:
        conn.sendall(head_bytes(routed, 0))
        return
    send_body = parsed[0] == 'GET'
    if routed[0] == 'status':
        conn.sendall(head_bytes(200, len(STATUS_BODY), ['Content-Type: application/json']) + (STATUS_BODY if send_body else b''))
        return
    found = lookup(store, profile, routed[1])
    if found is None:
        conn.sendall(head_bytes(404, 0))
        return
    fd, size, duration = found
    try:
        extra = ['Content-Type: application/octet-stream']
        if duration is not None:
            extra.append(f'x-artifact-duration: {duration}')
        conn.sendall(head_bytes(200, size, extra))
        if not send_body:
            return
        sent = 0
        while sent < size:
            block = os.read(fd, min(CHUNK, size - sent))
            if not block:
                return  # the file shrank under us: close short, which Turbo reads as a failed fetch
            conn.sendall(block)
            sent += len(block)
        try:
            os.utime(fd, None)  # a hit: the archive's mtime is its last use
        except OSError:
            pass
    finally:
        os.close(fd)


class Server(socketserver.ThreadingMixIn, socketserver.BaseServer):
    """Serves a listening unix socket handed in by the parent; it never binds or opens a port itself."""
    daemon_threads = True
    block_on_close = False

    def __init__(self, listener, store, profile):
        super().__init__(listener.getsockname(), None)
        self.socket = listener
        self.store = store
        self.profile = profile
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def fileno(self):
        return self.socket.fileno()

    def server_activate(self):
        pass

    def server_bind(self):
        pass

    def server_close(self):
        self.socket.close()

    def get_request(self):
        conn, _ = self.socket.accept()
        return conn, ('unix', 0)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(head_bytes(503, 0))
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except BaseException:  # noqa: BLE001  (a hostile request must never take the server, or a thread, down)
            pass
        finally:
            self.shutdown_request(request)
            self.slots.release()

    def finish_request(self, request, client_address):
        serve(request, self.store, self.profile)

    def shutdown_request(self, request):
        try:
            request.close()
        except OSError:
            pass

    def handle_error(self, request, client_address):
        pass


def main(argv):
    spec = json.loads(argv[0])
    fd, store, profile = spec['fd'], spec['store'], spec['profile']
    if type(fd) is not int or not store.startswith('/') or not PROFILE.fullmatch(profile):
        raise SystemExit(2)
    listener = socket.socket(fileno=fd)
    Server(listener, store, profile).serve_forever()


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as error:  # noqa: BLE001
        print('cache-server: ' + type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
