"""A TCP proxy in front of the test Redis, used to simulate outages."""

import socket
import threading


class Proxy:
    def __init__(self, host, port):
        self._target = (host, port)
        self._lock = threading.Lock()
        self._sockets = set()
        self._down = False
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.refused = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def down(self):
        """Cut every open connection and drop new ones."""
        with self._lock:
            self._down = True
            self._close_all()

    def up(self):
        with self._lock:
            self._down = False

    def close(self):
        self.down()
        self._listener.close()

    def _close_all(self):
        for sock in self._sockets:
            _close(sock)
        self._sockets.clear()

    def _accept(self):
        while True:
            try:
                downstream, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                if self._down:
                    self.refused += 1
                    _close(downstream)
                    continue
                upstream = socket.create_connection(self._target)
                self._sockets.update((downstream, upstream))
            for source, sink in ((downstream, upstream), (upstream, downstream)):
                threading.Thread(target=_pump, args=(source, sink), daemon=True).start()


def _pump(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
    _close(source)
    _close(sink)


def _close(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
