"""A real server in a folder of its own, a real "game", and small questions to both."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scuba_tank import system  # noqa: E402


def fake(*options):
    """A model entry for tank.json that starts the stand-in engine."""
    engine = [sys.executable, str(ROOT / "tests" / "fake_engine.py"), "--port", "{port}", *map(str, options)]
    return {"command": engine, "ready": "/health"}


def by_script(entry, apart=False):
    """The same engine, but a script starts it and waits for it. Apart: where no signal for the script reaches it."""
    how = {}
    if apart:
        how = {"creationflags": subprocess.CREATE_NO_WINDOW} if system.WINDOWS else {"start_new_session": True}
    # It names its output, because Windows gives none to an engine without a window.
    script = f"import subprocess, sys; subprocess.run(sys.argv[1:], stdout=sys.stdout, stderr=sys.stderr, **{how})"
    return {**entry, "command": [sys.executable, "-c", script, *entry["command"]]}


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def until(check, seconds=10):
    end = time.monotonic() + seconds
    while not check():
        if time.monotonic() > end:
            raise AssertionError("It did not happen in time")
        time.sleep(0.03)


class ServerCase(unittest.TestCase):
    models = {"one": fake(), "two": fake()}
    settings = {}

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.port = free_port()
        self.write_config(self.models)
        self.serve()

    def write_config(self, models):
        config = {"port": self.port, "check_seconds": 0.2, "models": models, **self.settings}
        (self.home / "tank.json").write_text(json.dumps(config), encoding="utf-8")

    def command(self, *words):
        environment = {**os.environ, "SCUBA_TANK_HOME": str(self.home), "PYTHONPATH": str(ROOT)}
        return {"args": [sys.executable, "-m", "scuba_tank", *words], "env": environment, "cwd": str(self.home)}

    def run_command(self, *words):
        done = subprocess.run(**self.command(*words), capture_output=True, text=True, timeout=40)
        return done.returncode, done.stdout + done.stderr

    def serve(self):
        with open(self.home / "server.txt", "wb") as output:
            self.server = subprocess.Popen(**self.command("serve"), stdout=output, stderr=output)
        self.addCleanup(self.end, self.server)
        until(lambda: "Listening" in self.said())

    @staticmethod
    def end(process):
        if process.poll() is None:
            process.terminate()
        process.wait(15)

    def said(self):
        return (self.home / "server.txt").read_text(encoding="utf-8")

    def engine_said(self):
        return (self.home / "engine.log").read_text(encoding="utf-8")

    def engine_port(self):
        return int(self.engine_said().split()[1])

    @staticmethod
    def listens(port):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            connection.request("GET", "/health")
            return connection.getresponse().status == 200
        except OSError:
            return False
        finally:
            connection.close()

    def request(self, method, path, body=None, headers=None):
        """Send a request and return the answer, unread."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        self.addCleanup(connection.close)
        connection.request(method, path, body and json.dumps(body), headers or {})
        return connection.getresponse()

    def chat(self, model="one", **more):
        answer = self.request("POST", "/v1/chat/completions", {"model": model, **more})
        return answer.status, json.load(answer)

    def status(self):
        return json.load(self.request("GET", "/status"))

    def wait_for(self, state):
        until(lambda: self.status()["state"] == state)

    def expect_steps(self, *steps):
        """The server window shows exactly these steps after its first line. It may show them a little later."""
        def shown():
            return tuple(" ".join(line.split()[1:3]) for line in self.said().splitlines()[1:])
        until(lambda: shown() == steps)

    def play(self):
        """Start a program that lies in a Steam library, as a game does."""
        folder = self.home / "steamapps" / "common" / "Test Game"
        folder.mkdir(parents=True, exist_ok=True)
        program = folder / ("game.exe" if system.WINDOWS else "game")
        # Each of these waits, also under another name. On some Linux systems "sleep" does not run as "game".
        if system.WINDOWS:
            source, arguments = os.environ["COMSPEC"], ["cmd", "/k"]
        elif system.LINUX:
            source, arguments = shutil.which("bash"), ["game", "-c", "read -r line"]
        else:
            source, arguments = shutil.which("sleep"), [str(program), "60"]
        if not program.exists():
            # A Mac does not run a copy of its own programs. Elsewhere only a copy has a path of its own.
            (shutil.copy if system.WINDOWS or system.LINUX else os.symlink)(source, program)
        game = subprocess.Popen(arguments, executable=str(program), stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(game.stdin.close)
        self.addCleanup(self.end, game)
        return game
