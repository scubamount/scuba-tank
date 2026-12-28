"""The commands. Each one does one thing and says what happened."""
import argparse
import http.client
import json
import queue
import signal
import sys
import threading
import time

from . import config as settings, system
from .games import MODES, read_mode, write_mode
from .server import Server
from .tank import Tank

HOME = settings.HOME


def printer():
    """Print from a thread of its own. Text that is selected in a Windows console stops the output, and
    nvidia-smi can be slow. The thread that frees the card must wait for neither."""
    lines = queue.SimpleQueue()

    def work():
        for text, with_memory in iter(lines.get, None):
            card = system.card() if with_memory else None
            if card:
                text += f" Card memory in use: {card['used_mib']} of {card['total_mib']} MiB."
            print(text, flush=True)

    def say(text, with_memory=False):
        lines.put((f"{time.strftime('%H:%M:%S')}  {text}", with_memory))

    def finish():
        lines.put(None)
        thread.join(3)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return say, finish


def serve(config):
    if not config["models"]:
        sys.exit("There is no model yet. Add one: python -m scuba_tank add ENGINE MODEL")
    try:
        server = Server(config["port"])
    except OSError as error:
        sys.exit(f"Can not use port {config['port']}: {error.strerror}. Does Scuba Tank run already?")
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)
    say, finish = printer()
    server.tank = Tank(HOME, config, say)
    say(f"Listening on http://127.0.0.1:{config['port']}/v1, mode {read_mode(HOME)}, "
        f"models: {', '.join(config['models'])}")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.tank.close()
        finish()


def fetch(config, method, path, body=None):
    """Ask the running server. None when it does not run."""
    connection = http.client.HTTPConnection("127.0.0.1", config["port"])
    try:
        connection.request(method, path, body and json.dumps(body), {"Content-Type": "application/json"})
        return connection.getresponse()
    except ConnectionError:
        return None


def _object(answer):
    try:
        body = json.load(answer)
    except (ValueError, RecursionError):
        return {}
    return body if isinstance(body, dict) else {}


def get_status(config):
    answer = fetch(config, "GET", "/status")
    if answer is None:
        return None
    status = _object(answer)
    if not status.get("state"):
        sys.exit(f"What answers on port {config['port']} is not Scuba Tank.")
    return status


def show_status(config):
    now = get_status(config)
    mode = read_mode(HOME)
    print(f"mode    {mode}: {MODES[mode]}")
    if now is None:
        print("server  does not run. Start it: python -m scuba_tank serve")
        return
    left = now["unloads_in_seconds"]
    print(f"server  http://127.0.0.1:{config['port']}/v1")
    print("engine  " + ("no model is loaded" if now["state"] == "empty" else f"{now['model']} is {now['state']}")
          + (f", unloads in {left} s" if left is not None else ""))
    if now["refuses"]:
        print(f"        {now['refuses']['reason']}")
    print(f"models  {', '.join(now['models'])}")
    card = system.card()
    if card:
        print("card    {name}: {used_mib} of {total_mib} MiB in use".format(**card))


def show_mode(config, mode):
    if mode == "gaming":
        # Come back only when the card is free. The server looks at the mode every check_seconds.
        until = time.monotonic() + config["check_seconds"] + 30
        while (now := get_status(config)) and now["state"] != "empty":
            if time.monotonic() > until:
                sys.exit("The mode is saved, but the engine still runs.")
            time.sleep(0.1)
    print(f"{mode}: {MODES[mode]}")


def ask(config, text, model):
    model = model or next(iter(config["models"]), None)
    began, first = time.monotonic(), None
    answer = fetch(config, "POST", "/v1/chat/completions",
                   {"model": model, "stream": True, "messages": [{"role": "user", "content": text}]})
    if answer is None:
        sys.exit("The server does not run. Start it: python -m scuba_tank serve")
    if answer.status != 200:
        error = _object(answer).get("error")
        if isinstance(error, dict) and error.get("message"):
            sys.exit(error["message"])
        sys.exit(f"The server answered with status {answer.status}.")
    complete = False
    for line in answer:
        if not line.startswith(b"data:"):
            continue
        if line[5:].strip() == b"[DONE]":
            complete = True
            continue
        event = json.loads(line[5:])
        if event.get("error"):
            sys.exit("\n" + event["error"]["message"])
        for choice in event.get("choices", ()):
            if choice.get("finish_reason"):
                complete = True
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece or delta.get("reasoning_content"):
                first = first or time.monotonic()
            print(piece or "", end="", flush=True)
    if not complete:
        sys.exit("\nThe server ended before the answer was complete.")
    end = time.monotonic()
    print(f"\n[{model}: first word after {(first or end) - began:.1f} s, all after {end - began:.1f} s]")


def main():
    parser = argparse.ArgumentParser(prog="python -m scuba_tank", description="One graphics card for agents and games.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    adding = commands.add_parser("add", help="add a model: the llama-server program and a GGUF file",
                                 usage="%(prog)s [-h] [--name NAME] engine model [-- more arguments for the engine]")
    adding.add_argument("engine", help="path of llama-server, or its name when it is on the PATH")
    adding.add_argument("model", help="path of the GGUF file")
    adding.add_argument("--name", help="how clients call the model (default: the file name)")
    commands.add_parser("serve", help="run the server in this window")
    commands.add_parser("status", help="show the mode, the engine and the card")
    asking = commands.add_parser("ask", help="send one question and time the answer")
    asking.add_argument("text")
    asking.add_argument("--model", help="default: the first model")
    for mode, meaning in MODES.items():
        commands.add_parser(mode, help=meaning)
    words, extra = sys.argv[1:], []
    if words[:1] == ["add"] and "--" in words:
        # The parser of Python 3.11 refuses what stands after -- when --name comes after the model.
        cut = words.index("--")
        words, extra = words[:cut], words[cut + 1:]
    given = parser.parse_args(words)
    sys.stdout.reconfigure(errors="replace")  # A console may lack a letter in the name of a game.
    try:
        if given.command == "add":
            name = settings.add(given.engine, given.model, given.name, extra)
            print(f"Added {name}. Run the server: python -m scuba_tank serve")
            return
        if given.command in MODES:
            write_mode(HOME, given.command)  # First of all: this must work with a damaged tank.json too.
        config = settings.load()
    except settings.ConfigError as error:
        sys.exit(str(error))
    if given.command == "serve":
        serve(config)
    elif given.command == "status":
        show_status(config)
    elif given.command == "ask":
        ask(config, given.text, given.model)
    else:
        show_mode(config, given.command)


if __name__ == "__main__":
    main()
