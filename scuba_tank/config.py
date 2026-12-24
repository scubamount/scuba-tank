"""tank.json: the models and the few settings. Everything lies in one folder, the "home"."""
import json
import os
from pathlib import Path
import re
import shutil

HOME = Path(os.environ.get("SCUBA_TANK_HOME") or Path(__file__).resolve().parent.parent)

DEFAULTS = {
    "port": 18265,         # where clients connect, on this PC only
    "idle_seconds": 300,   # unload after this time without a request
    "check_seconds": 1,    # look for games this often while a model is loaded
    "load_seconds": 300,   # give up when a model is not ready after this time
    "max_waiting": 8,      # requests that may wait behind the running one
    "game_folders": [],    # more folders in which every program is a game
    "game_programs": [],   # programs that are games wherever they lie
    "not_games": [],       # folder names inside a game folder that are no games
    "models": {},
}


class ConfigError(Exception):
    pass


def load(home=HOME):
    """Read and check tank.json. Every fault is named, with the setting that has it."""
    try:
        given = json.loads((home / "tank.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        given = {}
    except ValueError as error:
        raise ConfigError(f"tank.json is not valid JSON: {error}") from None
    if not isinstance(given, dict):
        raise ConfigError("tank.json must hold one JSON object")
    unknown = set(given) - set(DEFAULTS)
    if unknown:
        raise ConfigError(f"tank.json has an unknown setting: {sorted(unknown)[0]}")
    config = {**DEFAULTS, **given}
    for name, default in DEFAULTS.items():
        value = config[name]
        if isinstance(default, int) and (type(value) not in (int, float) or not 0 < value < 1e6):
            raise ConfigError(f"{name} must be a number above 0")
        if isinstance(default, list) and not (isinstance(value, list) and all(isinstance(v, str) and v for v in value)):
            raise ConfigError(f"{name} must be a list of names")
    if type(config["port"]) is not int or not 1024 <= config["port"] <= 65535:
        raise ConfigError("port must be a whole number from 1024 to 65535")
    if not isinstance(config["models"], dict):
        raise ConfigError("models must be an object")
    for name, model in config["models"].items():
        if not isinstance(model, dict) or set(model) != {"command", "ready"}:
            raise ConfigError(f'model {name} needs "command" and "ready", and nothing else')
        command = model["command"]
        if not (isinstance(command, list) and command and all(isinstance(part, str) for part in command)
                and any("{port}" in part for part in command)):
            raise ConfigError(f"model {name}: command must be a list of texts, and one of them must contain {{port}}")
        if not isinstance(model["ready"], str) or not model["ready"].startswith("/"):
            raise ConfigError(f'model {name}: ready must be a path such as "/health"')
    return config


def add(engine, model, name=None, extra=(), home=HOME):
    """Write a llama-server model into tank.json and return its name."""
    program, weights = shutil.which(engine), Path(model).resolve()
    if program is None:
        raise ConfigError(f"No program found at {engine}")
    if not weights.is_file():
        raise ConfigError(f"No model file found at {model}")
    name = name or re.sub(r"[^a-z0-9._-]+", "-", weights.stem.lower())
    load(home)  # Do not write into a file that has a fault.
    path = home / "tank.json"
    config = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    config.setdefault("models", {})[name] = {
        "command": [os.path.abspath(program), "--model", str(weights), "--alias", name,
                    "--host", "127.0.0.1", "--port", "{port}", "--api-key", "{key}", "--parallel", "1", *extra],
        "ready": "/health",
    }
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return name
