<a href="https://scubalabs.pages.dev/"><img src="docs/header.png" width="1280" alt="Scuba Tank: Local models on demand. A small orange cylinder with a valve."></a>
# Scuba Tank

**One graphics card for your agents and your games.** Scuba Tank loads a local model on the first request and unloads it when idle. In the default `auto` mode, detecting a game interrupts the answer and stops the model engine. Other programs keep their GPU memory.

[Follow three requests](#example): one before a game, one during it and one after. The example uses a tiny test model and a stand-in for the game, so its timings won’t tell you how fast your model loads.

## What you get

- **One address for your agents:** `http://127.0.0.1:18265`. It takes requests in the OpenAI and the Anthropic format and passes them on to the engine.
- **Idle timeout.** The model loads with the first request and leaves after five minutes without one.
- **In `auto` mode, the game comes first.** While a model is loaded, the server looks for a running game once a second. When it finds one, it cuts the running answer and ends the engine. Agents get the reason.
- **A switch.** `auto` is the default. `gaming` keeps the card free, `agents` ignores games.
- **Nothing to install** except Python and an engine. The server uses the Python standard library only.

## Quick start

You need a Windows PC with an NVIDIA card, [Git](https://git-scm.com/downloads/win), [Python](https://www.python.org/downloads/) 3.11 or newer, a model as a GGUF file, and `llama-server` from [llama.cpp](https://github.com/ggml-org/llama.cpp): `winget install llama.cpp`, or the CUDA build and its CUDA DLLs from the [releases](https://github.com/ggml-org/llama.cpp/releases), unpacked into one folder.

Replace `C:\path\to\model.gguf` with your model's path. Put quotes around it if it contains spaces.

```powershell
git clone https://github.com/scubamount/scuba-tank
cd scuba-tank
python -m scuba_tank add llama-server C:\path\to\model.gguf
python -m scuba_tank serve
```

When `llama-server` is not on the PATH, write its whole path. In a second window, in the same folder:

```powershell
python -m scuba_tank ask "Who are you?"
```

The first answer includes the load. Now start a game and ask again. If the game is detected, the command names it instead of answering. Quit the game and ask again to reload the model.

If Tank misses your game, add its executable name to `game_programs` in `tank.json` and restart the server. Or run `python -m scuba_tank gaming` before you play and `python -m scuba_tank auto` afterwards.

## Example

The window of the server. One question came before the game, one during it and one after it:

```text
18:55:19  Listening on http://127.0.0.1:18265/v1, mode auto, models: tiny
18:55:20  tiny: loading
18:55:21  tiny: ready after 0.5 s.
18:55:23  tiny: stopped in 0.1 s. A game is running: My Game (game.exe). No local model runs until it ends.
18:55:30  tiny: loading
18:55:30  tiny: ready after 0.3 s.
```

The question during the game:

```text
> python -m scuba_tank ask "Who are you?"
A game is running: My Game (game.exe). No local model runs until it ends.
```

This is a real run of llama-server on a Mac, with the 2 MB model of the tests and a stand-in for the game. A big model takes longer. With an NVIDIA card the lines "ready" and "stopped" also show how much of its memory is in use, so you see what your game gets back.

## Connect an agent

| Setting | Value |
| --- | --- |
| Base URL, OpenAI clients | `http://127.0.0.1:18265/v1` |
| Base URL, Anthropic clients | `http://127.0.0.1:18265` |
| Key | anything, it is not read |
| Model | the name that `add` printed |

Agents need room for long prompts. Arguments after `--` go to the engine: `add llama-server model.gguf -- --ctx-size 65536`.

## Commands

| `python -m scuba_tank` | |
| --- | --- |
| `add ENGINE MODEL` | adds a model, `--name` gives it another name |
| `serve` | runs the server in this window, Ctrl+C ends it |
| `status` | shows the mode, the engine and the card |
| `ask TEXT` | sends one question and times the answer |
| `gaming` | frees the card and keeps it free, and returns when the engine has ended |
| `auto` | models load on request and unload when the server detects a game |
| `agents` | models load on request, also while a game runs |

For a double click there are `Start.cmd`, `Gaming.cmd` and `Auto.cmd`. The mode stays when you restart.

## How it works

One thread starts and stops the engine, and every request waits in line for it. Before each load, before each request and once a second while a model is loaded, that thread lists the running programs. A program is a game when it lies in the game folder of Steam, Epic Games, Xbox, GOG, EA, Ubisoft, Riot, Rockstar or Roberts Space Industries, on any drive. Launchers and a few tools do not count.

The engine is a program of its own, so its memory is free when it has ended. Windows ends it together with the server, even when the server is killed.

## Settings

All of them are optional and stand in `tank.json`, next to `models`. Restart the server after a change.

| Name | Default | |
| --- | --- | --- |
| `port` | 18265 | the address for clients |
| `idle_seconds` | 300 | unload after this time without a request |
| `check_seconds` | 1 | how often to look for a game |
| `load_seconds` | 300 | give up a load after this time |
| `max_waiting` | 8 | how many requests may wait in line |
| `game_folders` | `[]` | more folders with games, such as `"D:\\Games"` |
| `game_programs` | `[]` | names of programs that are games, such as `"game.exe"` |
| `not_games` | `[]` | folder names that are not games, such as `"Blender"` |

`SCUBA_TANK_HOME` can name another folder for `tank.json`, the mode and the log of the engine. [docs/engines.md](docs/engines.md) shows how to use another engine, with NInfer as the example.

## Limits

- One model and one request at a time.
- It frees what its own engine uses. A browser or another AI program on the card stays there.
- Battle.net has no common folder for its games. Add yours to `game_folders`, or use `gaming`.
- After an unload the engine reads the whole prompt again. For long prompts raise `idle_seconds`.
- It does not start with Windows by itself.
- The memory of the card is shown for NVIDIA only. The rest works with any card that your engine supports.
- There are no times from a real gaming PC here. The window of the server shows them for yours.
- On Linux it finds Steam games, also under Proton. That part has tests, but nobody has tried it with a real game.
- If you never play on this PC, llama-server alone is enough: `--sleep-idle-seconds` unloads it when idle.

## What changed

If a game cuts an answer short, `ask` now tells you it stopped and exits with an error. If another program uses the server port, `status` tells you. On a Mac you can also [run Tank with Blood](#on-a-mac-with-blood).

## Tests

```sh
python -m unittest discover -s tests
```

Close your games first, because the tests look for real ones. They need no network, no account and no graphics card, and take less than a minute. They start the real server, a stand-in engine and a stand-in for a game. When `llama-server` is on the PATH, they also run the quick start with it and a 2 MB model that they make themselves.

## On a Mac, with Blood

There is a second way to run the commands and the server. With Blood 0.0.30 and the command line tools of Xcode:

```sh
(cd native && blood build tank.main -o "$PWD/../scuba-tank")
./scuba-tank status
./scuba-tank serve
```

Put `tank.json` next to the program or set `SCUBA_TANK_HOME`. Stop the other server first. For Windows use the Python program above. It uses a job object so the engine ends even if the server is killed.

On a Mac with an M4 Pro, the time in milliseconds with Blood 0.0.23 was:

| What you wait for | Python 3.15.3 | Blood |
| --- | ---: | ---: |
| Start until the server lists the models | 50.62 | 5.08 |
| List about 940 running programs | 32.73 | 4.67 |
| `status` | 120.05 | 24.16 |
| Three words, with the engine already running | 40.02 | 6.54 |
| The same three words as a stream, to the end | 39.28 | 5.89 |

The server still looks for a game on each request in `auto`. On the Mac it asks the system itself instead of starting `ps`. These are the middle times of seven pairs after one practice run, with a load of 21.67. The stand-in engine answered at once. They tell you nothing about how fast a model writes.

`python3 -B native/compare.py ./scuba-tank` runs the server tests on this version. To time both versions and compare their replies to 320 requests, run:

```sh
(cd native && blood build bench.main -o "$PWD/../bench")
python3 -B native/compare.py ./scuba-tank ./bench
```

## Licence

Apache-2.0, see [LICENSE](LICENSE). What it reads and what it does not protect from is in [SECURITY.md](SECURITY.md). llama.cpp has the MIT License and is not part of this repository, nor is any model.

Scuba Tank is not affiliated with NVIDIA, with llama.cpp or with the makers of the launchers and games that it finds.

Part of [Scuba Labs](https://scubalabs.pages.dev/).

The code is open under the Apache License 2.0. The Scuba Labs name, signs, pictures, films and design are not part of that license.
