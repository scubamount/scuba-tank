"""A stand-in for llama-server: the same addresses, no model, slow on purpose. It prints what happens to it."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import sys
import threading
import time

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--load", type=float, default=0.2, help="seconds until it is ready")
parser.add_argument("--broken", action="store_true", help="end while it loads")
parser.add_argument("--incomplete", action="store_true", help="end the stream without a final event")
parser.add_argument("--end", type=float, default=0.1, help="seconds until it has ended when it is asked to")
options = parser.parse_args()
ready_at = time.monotonic() + options.load
ending = threading.Event()
GOODBYE = b'{"error": {"message": "goodbye"}}'


def end(*_):
    """As llama-server does: tell the clients, then end."""
    print("asked to end", flush=True)
    ending.set()
    threading.Timer(options.end, leave).start()


def leave():
    print("has ended", flush=True)
    os._exit(0)


for name in ("SIGTERM", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), end)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def send(self, status, data, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        ready = self.path == "/health" and time.monotonic() > ready_at
        self.send(200 if ready else 503, b"{}")

    def do_POST(self):
        """Answer with "words" words, one every "pause" seconds, all at once or as a stream."""
        given = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        words, pause = given.get("words", 3), given.get("pause", 0)
        print("request", given.get("tag", ""), flush=True)
        if given.get("crash"):
            os._exit(3)
        if not given.get("stream"):
            if ending.wait(words * pause):
                self.send(503, GOODBYE)
            else:
                self.send(200, json.dumps({"text": "word " * words}).encode())
            if given.get("orphan"):
                os.kill(os.getppid(), signal.SIGTERM)  # What started it ends. It stays.
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for _ in range(words):
                if ending.wait(pause):
                    self.chunk(b"data: " + GOODBYE + b"\n\n")
                    return
                self.chunk(b'data: {"choices": [{"delta": {"content": "word "}}]}\n\n')
                if given.get("half"):  # One whole line of an event, and the beginning of the next one.
                    self.chunk(b'data: {"choices":\ndata: [{"del')
                    ending.wait()
                    return
            if not options.incomplete:
                self.chunk(b"data: [DONE]\n\n")
            self.chunk(b"")
        except OSError:
            print("cancelled", given.get("tag", ""), flush=True)
            self.close_connection = True

    def chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))


print("port", options.port, flush=True)
if options.broken:
    time.sleep(options.load)
    sys.exit("out of memory")
ThreadingHTTPServer(("127.0.0.1", options.port), Handler).serve_forever()
