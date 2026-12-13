import json
import socket
import struct
import time
import threading

MAX_FRAME = 65536

def encode(obj):
    return json.dumps(obj, separators=(',', ':'), allow_nan=False).encode()

def read_exact(sock, n):
    data = bytearray()
    while len(data) < n:
        chunk = sock.recv(n-len(data))
        if not chunk:
            raise EOFError('connection closed')
        data.extend(chunk)
    return bytes(data)

def receive(sock):
    n, = struct.unpack('!I', read_exact(sock, 4))
    if not 0 < n <= MAX_FRAME:
        raise ValueError('invalid frame length')
    return read_exact(sock, n)

def send(sock, body):
    if not 0 < len(body) <= MAX_FRAME:
        raise ValueError('invalid frame length')
    sock.sendall(struct.pack('!I', len(body)) + body)

class CloudClient:
    """One persistent connection per calling thread; never replay a failed request."""
    def __init__(self, host, port, timeout=30):
        self.host, self.port, self.timeout = host, port, timeout
        self.local = threading.local()
        self.lock = threading.Lock()
        self.sockets = set()

    def close_current(self):
        sock = getattr(self.local, 'sock', None)
        self.local.sock = None
        if sock is not None:
            with self.lock:
                self.sockets.discard(sock)
            sock.close()

    def close(self):
        # Call after all users have stopped.
        with self.lock:
            sockets = list(self.sockets)
            self.sockets.clear()
        for sock in sockets:
            sock.close()
        self.local.sock = None

    def exchange(self, body):
        connect_ms = 0.0
        try:
            sock = getattr(self.local, 'sock', None)
            if sock is None:
                start = time.perf_counter()
                sock = socket.create_connection((self.host, self.port), self.timeout)
                self.local.sock = sock
                with self.lock:
                    self.sockets.add(sock)
                sock.settimeout(self.timeout)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                connect_ms = (time.perf_counter()-start)*1000
            start = time.perf_counter()
            send(sock, body)
            reply = receive(sock)
            end = time.perf_counter()
            response = json.loads(reply)
            self.local.connect_ms = connect_ms
            return response, len(body)+4, len(reply)+4, (end-start)*1000, end
        except BaseException:
            self.close_current()
            raise

    def call(self, obj):
        return self.exchange(encode(obj))
