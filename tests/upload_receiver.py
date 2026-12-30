"""A small HTTP server that ``paradoc publish`` can send a document to."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Receiver:
    """A server that notes what it gets. ``info`` is its answer to /api/info, None for a 404."""

    def __init__(self):
        self.info = None
        self.refusal = None
        self.got = {}
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, status, body):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                known = self.path == "/api/info" and receiver.info is not None
                self._answer(200 if known else 404, receiver.info if known else b"{}")

            def do_PUT(self):
                left = size = int(self.headers["Content-Length"])
                while left:
                    left -= len(self.rfile.read(min(left, 64 * 1024)))
                receiver.got[self.path.partition("/bundle/")[2]] = size
                self._answer(*(receiver.refusal or (200, b"{}")))

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
