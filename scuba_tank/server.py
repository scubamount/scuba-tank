"""The address for clients: it passes requests on to the engine and never loads a model for a look."""
from contextlib import suppress
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import select
import socket
from socketserver import TCPServer

from . import system
from .tank import Refused

# What engines with an OpenAI-style or Anthropic-style API answer.
PATHS = {"/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/embeddings",
         "/v1/messages", "/v1/messages/count_tokens"}
MOST = 64 * 1024 * 1024  # bytes in one request


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows "reuse" would let a second program take over the port.
    allow_reuse_address = not system.WINDOWS
    tank = None  # set before the first request

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self):
        if system.WINDOWS:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Not the version of HTTPServer: it asks the name service for the name of this PC.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60  # for a client that stops in the middle
    disable_nagle_algorithm = True  # send each word when it comes

    def log_message(self, *_):
        pass  # Requests are nobody's business.

    def do_GET(self):
        self._answer(self._get)

    def do_POST(self):
        self._answer(self._post)

    def _answer(self, work):
        with suppress(OSError):  # The client has hung up.
            try:
                self._check_caller()
                work()
            except Refused as refused:
                self._reply(refused.status, self._error(refused))

    def _check_caller(self):
        """Only programs on this PC: a web page in a browser must not use the card."""
        hosts = {f"{name}:{self.server.server_port}" for name in ("127.0.0.1", "localhost")}
        origin = self.headers.get("Origin")
        if self.headers.get("Host") not in hosts or origin and origin not in {f"http://{host}" for host in hosts}:
            raise Refused(403, "not_local", "Only programs on this PC may use this address.")

    def _get(self):
        tank = self.server.tank
        if self.path == "/status":
            self._reply(200, tank.status())
        elif self.path == "/v1/models":
            self._reply(200, {"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "local"} for name in tank.config["models"]]})
        else:
            raise Refused(404, "not_found", "There is /v1/models, /status and the usual POST addresses under /v1.")

    def _post(self):
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal():
            raise Refused(411, "length_required", "A request needs a Content-Length.")
        if int(length) > MOST:
            raise Refused(413, "too_large", f"A request may have at most {MOST} bytes.")
        body = self.rfile.read(int(length))
        if self.path.split("?")[0] not in PATHS:
            raise Refused(404, "not_found", "Known addresses: " + ", ".join(sorted(PATHS)))
        try:
            model = json.loads(body)["model"]
        except (ValueError, TypeError, KeyError, RecursionError):
            raise Refused(400, "bad_request", 'The body must be a JSON object with a "model".') from None
        models = self.server.tank.config["models"]
        if not isinstance(model, str) or model not in models:
            raise Refused(404, "unknown_model", "Known models: " + ", ".join(models))
        with self.server.tank.turn(model) as turn:
            self._forward(turn, body)

    def _forward(self, turn, body):
        started = False
        engine = http.client.HTTPConnection("127.0.0.1", turn.port)
        try:
            engine.request("POST", self.path, body, {"Content-Type": "application/json",
                                                     "Authorization": f"Bearer {self.server.tank.key}"})
            if not self._wait(engine.sock):
                return  # The client has hung up. Closing the connection stops the engine's work.
            answer = engine.getresponse()
            kind = answer.getheader("Content-Type", "application/json")
            if kind.startswith("text/event-stream"):
                self._head(answer.status, kind)
                started = True
                for event in self._events(answer):
                    if turn.refused:
                        break
                    self.wfile.write(event)
            else:
                whole = answer.read()
                if not turn.refused:
                    self._reply(answer.status, whole, kind)
            if turn.refused:  # An engine that ends says so itself. The client needs the real reason.
                raise turn.refused
        except (OSError, http.client.HTTPException, Refused):
            # The engine was taken away or has ended. When it was the client, nobody reads this.
            why = turn.refused or Refused(502, "engine_ended", "The engine ended before the answer was complete. "
                                                         "Its output is in engine.log.")
            if started:
                self.wfile.write(b"event: error\ndata: " + json.dumps(self._error(why)).encode() + b"\n\n")
            else:
                raise why from None
        finally:
            engine.close()

    @staticmethod
    def _events(answer):
        """The events of a stream, each as a whole: after half of one, no client can read the reason for a cut."""
        event = b""
        for line in answer:
            event += line
            if not line.strip():  # A blank line ends an event.
                yield event
                event = b""
        yield event

    def _wait(self, engine):
        """Wait for the first byte of the answer. False when the client hangs up before that."""
        client, watched = self.connection, [engine, self.connection]
        while True:
            ready = select.select(watched, [], [])[0]
            if engine in ready:
                return True
            if client.recv(1, socket.MSG_PEEK) == b"":
                return False
            watched.remove(client)  # It has sent more than it should. It is still there.

    @staticmethod
    def _error(why):
        # OpenAI clients read "error", Anthropic clients read "type" as well.
        return {"type": "error", "error": {"type": why.code, "code": why.code, "message": why.text}}

    def _head(self, status, kind, length=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Connection", "close")
        if length is not None:
            self.send_header("Content-Length", str(length))
        if status >= 500:
            self.send_header("x-should-retry", "false")  # The usual client libraries then stop trying.
        self.end_headers()

    def _reply(self, status, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self._head(status, kind, len(body))
        self.wfile.write(body)
