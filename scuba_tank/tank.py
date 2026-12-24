"""The one engine. A single thread, the keeper, starts and stops it. Requests wait in line for it."""
from contextlib import contextmanager
import http.client
import secrets
import socket
import threading
import time

from . import system
from .games import Games, read_mode, refusal

RETRY_AFTER = 30   # after a failed load, refuse the same model for this time
PATIENCE = 8       # an engine may use this time to end by itself, for example to save a cache
GAME_PATIENCE = 2  # the same when somebody wants to play
STOPPING = "stopping", "The server is stopping."


class Refused(Exception):
    """A request that gets no answer from a model: an HTTP status, a short code and a sentence."""

    def __init__(self, status, code, text):
        super().__init__(text)
        self.status, self.code, self.text = status, code, text


class Turn:
    """One request, from its arrival to its end."""

    def __init__(self, model):
        self.model = model
        self.port = None     # set when the engine is ready for this request
        self.refused = None  # set when it gets no engine, or when the engine was taken away


class Tank:
    def __init__(self, home, config, say):
        self.home, self.config, self.say = home, config, say
        self.games = Games(config)
        self.change = threading.Condition()  # guards everything below
        self.line = []                       # turns in order of arrival; the first one has the engine
        self.engine = self.model = self.port = None
        self.ready = self.closing = False
        self.last_use = 0.0
        self.failed = {}                     # model: (until when, what went wrong)
        # Without a key llama-server answers every web page that finds its port.
        self.key = secrets.token_hex(16)
        self.keeper = threading.Thread(target=self._keep, name="keeper")
        self.keeper.start()

    # For the threads that carry a request.

    @contextmanager
    def turn(self, model):
        """Wait in line and for the model, then lend the engine to one request."""
        me = Turn(model)
        with self.change:
            if len(self.line) > self.config["max_waiting"]:
                raise Refused(429, "queue_full", "Too many requests are waiting.")
            self.line.append(me)
            self.change.notify_all()
            self.change.wait_for(lambda: me.port or me.refused)
        try:
            if me.refused:
                raise me.refused
            yield me
        finally:
            with self.change:
                self.line.remove(me)
                self.last_use = time.monotonic()
                self.change.notify_all()

    def status(self):
        why = refusal(self.home, self.games)
        with self.change:
            state = "empty" if self.engine is None else "ready" if self.ready else "loading"
            idle = state == "ready" and not self.line
            left = max(0, self.config["idle_seconds"] - (time.monotonic() - self.last_use))
            return {"mode": read_mode(self.home), "state": state, "model": self.model,
                    "requests": len(self.line), "unloads_in_seconds": round(left) if idle else None,
                    "refuses": why and {"code": why[0], "reason": why[1]},
                    "models": list(self.config["models"])}

    def close(self):
        with self.change:
            self.closing = True
            self.change.notify_all()
        self.keeper.join()

    # Only the keeper runs what follows.

    def _next(self):
        return next((turn for turn in self.line if not turn.refused), None)

    def _called(self):
        first = self._next()
        return self.closing or first is not None and first.port is None

    def _keep(self):
        while True:
            with self.change:
                self.change.wait_for(self._called, self.config["check_seconds"] if self.engine else None)
                first = self._next()
            if self.closing:
                break
            why = refusal(self.home, self.games)
            if why:
                self._refuse(why)
            elif self.engine and self.ready and self.engine.poll() is not None:
                self._unload("it had ended by itself")
            elif first is None:
                if self.engine and time.monotonic() - self.last_use >= self.config["idle_seconds"]:
                    self._unload("no request came")
            elif first.port is None:
                self._serve(first)
        self._refuse(STOPPING, PATIENCE)

    def _refuse(self, why, patience=GAME_PATIENCE):
        """Turn everybody away and free the card. A running answer is cut."""
        with self.change:
            for turn in self.line:
                turn.refused = turn.refused or Refused(503, *why)
            self.change.notify_all()
        if self.engine:
            self._unload(why[1], patience)

    def _serve(self, turn):
        loaded = False
        try:
            if self.engine is None or self.model != turn.model:
                if self.engine:
                    self._unload(f"{turn.model} is next")
                loaded = self._load(turn.model)
        except Refused as refused:
            turn.refused = refused
        else:
            turn.port = self.port
        with self.change:
            self.change.notify_all()
        if loaded:
            self.say(f"{turn.model}: ready after {loaded:.1f} s.", with_memory=True)

    def _load(self, name):
        """Start the engine and return how many seconds it took to get ready."""
        until, problem = self.failed.get(name, (0, None))
        if time.monotonic() < until:
            raise Refused(503, "engine_failed", problem)
        model = self.config["models"][name]
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.say(f"{name}: loading")
        began = looked = time.monotonic()
        command = [part.replace("{port}", str(port)).replace("{key}", self.key) for part in model["command"]]
        try:
            with open(self.home / "engine.log", "wb") as log:
                engine = system.start(command, log)
        except OSError as error:
            raise self._failure(name, f"did not start ({error.strerror})") from None
        with self.change:
            self.engine, self.model, self.port, self.ready = engine, name, port, False
        while not self._answers(port, model["ready"]):
            now = time.monotonic()
            if engine.poll() is not None:
                problem = f"ended with code {engine.returncode} while it loaded"
            elif now - began > self.config["load_seconds"]:
                problem = f"was not ready after {self.config['load_seconds']} s"
            else:
                if self.closing or now - looked >= self.config["check_seconds"]:
                    looked = now
                    why = STOPPING if self.closing else refusal(self.home, self.games)
                    if why:
                        self._refuse(why)
                        raise Refused(503, *why)
                time.sleep(0.05)
                continue
            self._unload("the load failed")
            raise self._failure(name, problem)
        with self.change:
            self.ready = True
        return time.monotonic() - began

    def _failure(self, name, problem):
        """Remember a failed load, so that a client that asks again and again does not load again and again."""
        text = f"The engine for {name} {problem}. Its output is in engine.log."
        self.failed[name] = time.monotonic() + RETRY_AFTER, text
        self.say(f"{text} The next try is possible in {RETRY_AFTER} s.")
        return Refused(503, "engine_failed", text)

    def _answers(self, port, path):
        # Windows needs two seconds to report a closed port, so do not wait for that.
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            connection.request("GET", path, headers={"Authorization": f"Bearer {self.key}"})
            return connection.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()

    def _unload(self, why, patience=PATIENCE):
        began = time.monotonic()
        system.stop(self.engine, patience)
        took, name = time.monotonic() - began, self.model
        with self.change:
            self.engine = self.model = self.port = None
            self.ready = False
        self.say(f"{name}: stopped in {took:.1f} s. {why[0].upper()}{why[1:].rstrip('.')}.", with_memory=True)
