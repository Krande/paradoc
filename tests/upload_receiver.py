"""A small HTTP server that ``paradoc publish`` can send a document to."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class Receiver:
    """A server that notes what it gets. ``info`` is its answer to /api/info, None for a 404.

    ``requests`` has the method, the file or address, and the upload id of each request; ``published`` the JSON of
    each request to make a version live. ``refusal`` answers every upload, ``refused`` chosen files or "publish".
    """

    def __init__(self):
        self.info = None
        self.refusal = None
        self.refused = {}
        self.ignores_ids = False
        self.got = {}
        self.requests = []
        self.published = []
        self.under_way = self.most_at_once = 0
        self.lock = threading.Lock()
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
                address = urlsplit(self.path)
                rel, upload = address.path.partition("/bundle/")[2], parse_qs(address.query).get("upload", [None])[0]
                with receiver.lock:
                    receiver.requests.append(("PUT", rel, upload))
                    receiver.under_way += 1
                    receiver.most_at_once = max(receiver.most_at_once, receiver.under_way)
                left = size = int(self.headers["Content-Length"])
                while left:
                    left -= len(self.rfile.read(min(left, 64 * 1024)))
                receiver.got[rel] = size
                with receiver.lock:
                    receiver.under_way -= 1
                known = b"publishes_versions" in (receiver.info or b"") and upload and not receiver.ignores_ids
                taken = json.dumps({"upload": upload} if known else {}).encode()
                self._answer(*(receiver.refused.get(rel) or receiver.refusal or (200, taken)))

            def do_POST(self):
                receiver.requests.append(("POST", self.path, None))
                receiver.published.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self._answer(*(receiver.refused.get("publish") or (200, b"{}")))

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
