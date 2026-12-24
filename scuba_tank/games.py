"""Who may use the card now: the mode the owner chose, and whether a game runs."""
import os
import time

from . import system

MODES = {
    "auto": "models load on request, and leave when a game starts",
    "gaming": "no model is loaded, and none will load",
    "agents": "models load on request, also while a game runs",
}

# Folders in which the launchers keep one folder for each game, on any drive.
GAME_FOLDERS = ("steamapps/common", "Epic Games", "XboxGames", "GOG Games", "GOG Galaxy/Games", "EA Games",
                "Ubisoft Game Launcher/games", "Riot Games", "Rockstar Games", "Roberts Space Industries")

# What lies in those folders and is no game: launchers, shared parts, and tools that people keep running.
NOT_GAMES = ("Launcher", "Epic Online Services", "Riot Client", "RSI Launcher", "Social Club", "Steamworks Shared",
             "Proton*", "SteamLinuxRuntime*", "wallpaper_engine", "Lossless Scaling", "DSX", "Soundpad")


def _parts(path):
    return path.replace("\\", "/").rstrip("/").split("/")


class Games:
    def __init__(self, config, programs=system.programs):
        self.programs = programs
        self.folders = [[part.lower() for part in _parts(folder)]
                        for folder in (*GAME_FOLDERS, *config["game_folders"])]
        self.names = {name.lower() for name in config["game_programs"]}
        self.not_games = [name.lower() for name in (*NOT_GAMES, *config["not_games"])]

    def game(self, path):
        """'My Game (game.exe)' for a program that belongs to a game, or None."""
        parts = _parts(path)
        lower = [part.lower() for part in parts]
        if lower[-1] in self.names:
            return parts[-1]
        for folder in self.folders:
            for start in range(len(parts) - len(folder)):
                end = start + len(folder)
                if lower[start:end] == folder:
                    if any(lower[end] == name or name[-1] == "*" and lower[end].startswith(name[:-1])
                           for name in self.not_games):
                        return None
                    return parts[-1] if end == len(parts) - 1 else f"{parts[end]} ({parts[-1]})"
        return None

    def running(self):
        """The first game that runs now, or None."""
        return next(filter(None, map(self.game, self.programs())), None)


def read_mode(folder):
    """The chosen mode. A file that can not be read or understood counts as gaming: the card stays free."""
    try:
        mode = (folder / "mode.txt").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "auto"
    except (OSError, UnicodeError):
        return "gaming"
    return mode if mode in MODES else "gaming"


def write_mode(folder, mode):
    new = folder / f"mode-{os.getpid()}.tmp"
    new.write_text(mode + "\n", encoding="utf-8")
    for attempt in range(50):
        try:
            os.replace(new, folder / "mode.txt")
            return
        except PermissionError:  # Windows: the server reads the file at this moment.
            if attempt == 49:
                new.unlink()
                raise
            time.sleep(0.02)


def refusal(folder, games):
    """Why no model may be on the card now, as (code, sentence), or None."""
    mode = read_mode(folder)
    if mode == "gaming":
        return "gaming_mode", "Gaming mode is on, so no local model runs. The owner of this PC can change that."
    if mode == "auto":
        try:
            game = games.running()
        except Exception as error:
            # Without an answer the promise to the player can not be kept, so nothing loads.
            return "cannot_look", f"Can not see which programs run ({type(error).__name__}), so no local model runs."
        if game:
            return "game_running", f"A game is running: {game}. No local model runs until it ends."
    return None
