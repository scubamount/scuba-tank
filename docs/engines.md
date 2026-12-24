# Another engine

`tank.json` holds the whole command for each model. An engine fits when it listens on a port and speaks the OpenAI or the Anthropic API. The command can be a script that starts the engine and waits for it. An engine that runs in WSL, in a container or as a service does not fit, because Scuba Tank can not end it by force.

Scuba Tank replaces two words in the command:

- `{port}`: the port on which the engine must listen. Every start gets a free one.
- `{key}`: a random key that Scuba Tank sends with each request.

`ready` is the address that answers 200 as soon as the model is loaded. Clients must use the name under `models`, and the engine must accept it.

When Scuba Tank unloads, it asks the engine to end: Ctrl+Break on Windows, SIGTERM elsewhere. After 8 seconds it ends by force all that the command started. When a game needs the card, it waits 2 seconds only.

## NInfer

[NInfer](https://github.com/iamwavecut/ninfer-all) (Apache-2.0) is an engine for NVIDIA cards with a model format of its own. An entry for it:

```json
"my-ninfer-model": {
  "command": [
    "C:\\path\\to\\ninfer-serve.exe", "C:\\path\\to\\model.ninfer",
    "--model-id", "my-ninfer-model", "--host", "127.0.0.1", "--port", "{port}", "--api-key", "{key}",
    "--max-concurrency", "1", "--max-context", "131072", "--kv-capacity", "131072",
    "--host-cache-mib", "4096", "--prefix-cache-file", "C:\\path\\to\\prefix.bin"
  ],
  "ready": "/health"
}
```

The last line helps agents, which send the same long beginning with every request. At a clean end NInfer writes what it has read to the prefix cache file, and it reads the file at the next start. The file can reach some GB. See [its page on the context cache](https://iamwavecut.github.io/ninfer-all/docs/context-cache.html).

The tests of Scuba Tank do not run NInfer.
