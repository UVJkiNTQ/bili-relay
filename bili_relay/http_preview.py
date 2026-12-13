from __future__ import annotations

import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _PreviewHub:
    def __init__(self):
        self._subscribers: set[queue.Queue] = set()
        self._lock = threading.Lock()
        self._closed = False

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def subscribe(self) -> queue.Queue | None:
        with self._lock:
            if self._closed:
                return None
            client: queue.Queue = queue.Queue(maxsize=512)
            self._subscribers.add(client)
            return client

    def unsubscribe(self, client: queue.Queue):
        with self._lock:
            self._subscribers.discard(client)

    @staticmethod
    def _finish_client(client: queue.Queue):
        # Discard backlog if full so the end-of-stream marker always fits;
        # otherwise the handler would drain the backlog and then block in get()
        # forever, leaving the player connected to a frozen stream.
        try:
            client.put_nowait(None)
            return
        except queue.Full:
            pass
        while True:
            try:
                client.get_nowait()
            except queue.Empty:
                break
        try:
            client.put_nowait(None)
        except queue.Full:
            pass

    def publish(self, chunk: bytes):
        with self._lock:
            clients = list(self._subscribers)
        for client in clients:
            try:
                client.put_nowait(chunk)
            except queue.Full:
                self.unsubscribe(client)
                self._finish_client(client)

    def close(self):
        with self._lock:
            self._closed = True
            clients = list(self._subscribers)
            self._subscribers.clear()
        for client in clients:
            self._finish_client(client)


class _PreviewHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    disable_nagle_algorithm = True

    def log_message(self, *_args):
        pass

    def _send_stream_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self):
        if self.path not in ("/", "/stream.ts"):
            self.send_error(404)
            return
        if self.server.hub.is_closed:
            self.send_error(503)
            return
        self._send_stream_headers()

    def do_GET(self):
        if self.path not in ("/", "/stream.ts"):
            self.send_error(404)
            return
        client = self.server.hub.subscribe()
        if client is None:
            self.send_error(503)
            return
        self._send_stream_headers()
        try:
            while True:
                chunk = client.get()
                if chunk is None:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (queue.Empty, BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.hub.unsubscribe(client)


class PreviewHttpServer:
    def __init__(self):
        self.hub = _PreviewHub()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _PreviewHandler)
        self.server.daemon_threads = True
        self.server.hub = self.hub
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._stop_lock = threading.Lock()
        self._stopped = False
        self.port = int(self.server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/stream.ts"

    def start(self):
        self._thread.start()

    def publish(self, chunk: bytes):
        self.hub.publish(chunk)

    def stop(self):
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        self.hub.close()
        try:
            self.server.shutdown()
        except OSError:
            pass
        self.server.server_close()
