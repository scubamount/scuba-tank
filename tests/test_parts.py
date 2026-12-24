"""What can be shown without a server: which paths are games, the lists of Linux, the card, a long wait, and tank.json."""
from contextlib import redirect_stdout
import ctypes
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from helpers import system
from scuba_tank import __main__ as commands, config, games


class WhatIsAGame(unittest.TestCase):
    def test_paths(self):
        known = games.Games({"game_folders": ["E:\\Old Games\\"], "game_programs": ["mygame.exe"],
                             "not_games": ["Blender"]})
        for path, name in {
            r"D:\SteamLibrary\steamapps\common\My Game\x64\Game.exe": "My Game (Game.exe)",
            r"C:\Program Files\Epic Games\My Game\Win64\Client.exe": "My Game (Client.exe)",
            r"F:\XboxGames\My Game\Content\game.exe": "My Game (game.exe)",
            r"e:\old games\My Game\game.exe": "My Game (game.exe)",
            r"E:\Old Games\patience.exe": "patience.exe",
            r"D:\dev\MyGame.exe": "MyGame.exe",
            "/home/me/.local/share/Steam/steamapps/common/My Game/game": "My Game (game)",
            r"C:\Program Files (x86)\Steam\steam.exe": None,
            r"C:\Program Files (x86)\Epic Games\Launcher\Portal\EpicGamesLauncher.exe": None,
            r"C:\Riot Games\Riot Client\RiotClientServices.exe": None,
            r"C:\Program Files\Rockstar Games\Social Club\SocialClubHelper.exe": None,
            r"D:\SteamLibrary\steamapps\common\wallpaper_engine\wallpaper64.exe": None,
            r"D:\SteamLibrary\steamapps\common\Blender\blender.exe": None,
            r"D:\not steamapps\common\My Game\Game.exe": None,
            "/home/me/.local/share/Steam/steamapps/common/Proton 9.0/files/bin/wine64": None,
            r"C:\Windows\explorer.exe": None,
            "": None,
        }.items():
            self.assertEqual(known.game(path), name, path)

    def test_nothing_loads_when_the_programs_can_not_be_listed(self):
        def broken():
            raise OSError
        watch = games.Games(config.DEFAULTS, broken)
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(games.refusal(Path(home), watch)[0], "cannot_look")
            games.write_mode(Path(home), "agents")
            self.assertIsNone(games.refusal(Path(home), watch))

    @unittest.skipIf(system.WINDOWS, "The listing of Linux needs links")
    def test_linux_finds_a_windows_game_under_proton(self):
        library = "/home/me/.local/share/Steam/steamapps/common/"
        with tempfile.TemporaryDirectory() as folder:
            for number, program, arguments in (
                ("1", "/usr/lib/systemd/systemd", ["/sbin/init"]),
                ("20", "/usr/bin/tail", ["tail", library + "My Game/log.exe"]),
                ("31", library + "Proton 9.0/files/bin/wine64-preloader",
                 ["Z:" + (library + "My Game/x64/Game.exe").replace("/", "\\"), "-window"]),
            ):
                entry = Path(folder) / number
                entry.mkdir()
                (entry / "exe").symlink_to(program)
                (entry / "cmdline").write_bytes("\0".join(arguments).encode() + b"\0")
            (Path(folder) / "40").mkdir()  # has ended, or belongs to somebody else
            found = system._linux_programs(Path(folder))
        named = {name for name in map(games.Games(config.DEFAULTS).game, found) if name}
        self.assertEqual(named, {"My Game (Game.exe)"})


class WhatStillRuns(unittest.TestCase):
    def test_linux_finds_all_that_came_from_the_engine(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(system, "LINUX", True):
            for number, name, state, parent, group in (
                (1, "init", "S", 0, 1), (20, "a script", "S", 1, 20), (21, "engine (x) S 1", "R", 20, 20),
                (22, "part", "D", 21, 22), (23, "part of a part", "S", 22, 22), (40, "game", "R", 1, 40),
            ):
                (Path(folder) / str(number)).mkdir()
                (Path(folder) / str(number) / "stat").write_text(f"{number} ({name}) {state} {parent} {group} 20 0 -1")
            (Path(folder) / "50").mkdir()  # has just ended
            self.assertEqual(system._groups({"20"}, Path(folder)), {"20", "22"})
            for number in (20, 21):  # Both have ended, and nobody has read their results. The part is an orphan.
                (Path(folder) / str(number) / "stat").write_text(f"{number} (x) Z 1 20 20 0 -1")
            self.assertEqual(system._groups({"20", "22"}, Path(folder)), {"22"})


class TheCard(unittest.TestCase):
    @unittest.skipIf(system.WINDOWS, "Windows does not run a script as nvidia-smi.exe")
    def test_reads_nvidia_smi(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, PATH=folder):
            self.assertIsNone(system.card())
            script = Path(folder) / "nvidia-smi"
            script.write_text("#!/bin/sh\necho 'NVIDIA GeForce RTX 5070 Ti, 1310, 16303'\n")
            script.chmod(0o755)
            self.assertEqual(system.card(), {"name": "NVIDIA GeForce RTX 5070 Ti", "used_mib": 1310, "total_mib": 16303})

    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "64 bit")
    def test_the_windows_job_structures_have_their_documented_layout(self):
        self.assertEqual((ctypes.sizeof(system._Limits), system._ProcessIds.ProcessIdList.offset), (144, 8))


class Gaming(unittest.TestCase):
    def test_waits_for_a_server_that_looks_once_a_minute(self):
        now = [0.0]
        clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.append(now.pop() + seconds))
        with mock.patch.object(commands, "time", clock), redirect_stdout(io.StringIO()), \
                mock.patch.object(commands, "get_status", lambda _: {"state": "ready" if now[0] < 62 else "empty"}):
            commands.show_mode({"check_seconds": 60}, "gaming")
        self.assertGreater(now[0], 60)


class TankJson(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.engine, self.weights = self.home / "llama-server.exe", self.home / "My Model Q4_K_M.gguf"
        self.engine.touch(0o755)
        self.weights.touch()

    def test_add_writes_a_model_and_keeps_the_rest(self):
        (self.home / "tank.json").write_text('{"idle_seconds": 60}')
        name = config.add(str(self.engine), str(self.weights), home=self.home)
        config.add(str(self.engine), str(self.weights), "second", ["--ctx-size", "32768"], self.home)
        loaded = config.load(self.home)
        self.assertEqual(name, "my-model-q4_k_m")
        self.assertEqual((loaded["idle_seconds"], list(loaded["models"])), (60, [name, "second"]))
        self.assertEqual(loaded["models"]["second"]["command"][-2:], ["--ctx-size", "32768"])

    def test_faults_are_named(self):
        model = {"command": ["engine", "{port}"], "ready": "/health"}
        for given, words in (
            ("{", "not valid JSON"), ([], "one JSON object"), ({"idle_second": 5}, "idle_second"),
            ({"idle_seconds": 0}, "idle_seconds"), ({"check_seconds": True}, "check_seconds"),
            ({"port": 80}, "port"), ({"game_folders": "D:\\Games"}, "game_folders"),
            ({"models": {"a": {"command": ["engine"], "ready": "/"}}}, "{port}"),
            ({"models": {"a": {**model, "ready": "health"}}}, "ready"), ({"models": {"a": {}}}, "model a"),
        ):
            (self.home / "tank.json").write_text(given if isinstance(given, str) else json.dumps(given))
            with self.assertRaises(config.ConfigError) as caught:
                config.load(self.home)
            self.assertIn(words, str(caught.exception))
        for engine, weights in (("no-such-engine", self.weights), (self.engine, self.home / "no.gguf")):
            with self.assertRaisesRegex(config.ConfigError, "found at"):
                config.add(str(engine), str(weights), home=self.home)


if __name__ == "__main__":
    unittest.main()
