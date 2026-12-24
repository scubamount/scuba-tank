# Security

**What it reads.** The paths of the running programs, once a second while a model is loaded and at each request. They stay in memory. Only the folder and file name of a running game are shown: in the server window, in `/status` and in the refusal that a client gets. It does not read window titles, command lines or the memory of other programs. On Linux it reads the first two arguments of a Wine program, because the game is named there. To end an engine on Linux or a Mac, it reads which program started which.

**What it writes.** `tank.json`, `mode.txt` and `engine.log`, in its own folder. `engine.log` holds what the engine prints since its last start. llama-server prints no prompts unless you tell it to.

**What leaves the PC.** Nothing. The server listens on 127.0.0.1 and talks to the engine on the same PC. It has no update check and no telemetry.

**What it ends.** Only the engine, with all that its command started. It never ends a game or another program.

**Web pages.** A page in your browser can send requests to your own PC. The server refuses a request with a foreign `Host` or `Origin`. The engine gets a random key at each start of the server, so a page that finds its port gets no answer.

**What it does not protect from.**

- Other programs on this PC. They can use the model: there is no password. Nobody can change the mode over HTTP, but a program that runs as you can change the file.
- The engine and the model. They run with your rights, so take them from a source that you trust.

**Report a problem** in private: [open a report](https://github.com/scubamount/scuba-tank/security/advisories/new). The newest commit on `main` gets the fixes.
