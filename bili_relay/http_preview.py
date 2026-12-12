from __future__ import annotations

import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _PreviewHub:
    def __init__(self):
        self._subscribers: set[queue.Queue] = set()
        self._lock = threading.Lock()
        self._closed = False

    def subscribe(self) -> queue.Queue | None:
        with self._lock:
            if self._closed:
                return None
            client: queue.Queue = queue.Queue(maxsize=256)
            self._subscribers.add(client)
            return client

    def unsubscribe(self, client: queue.Queue):
        with self._lock:
            self._subscribers.discard(client)

    def publish(self, chunk: bytes):
        with self._lock:
            clients = list(self._subscribers)
        for client in clients:
            try:
                client.put_nowait(chunk)
            except queue.Full:
                try:
                    client.put_nowait(None)
                except queue.Full:
                    pass
                self.unsubscribe(client)

    def close(self):
        with self._lock:
            self._closed = True
            clients = list(self._subscribers)
            self._subscribers.clear()
        for client in clients:
            try:
                client.put_nowait(None)
            except queue.Full:
                pass


class _PreviewHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path not in ("/", "/stream.ts"):
            self.send_error(404)
            return
        client = self.server.hub.subscribe()
        if client is None:
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.end_headers()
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
