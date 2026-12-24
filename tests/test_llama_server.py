"""The quick start with a real llama-server and a tiny model that is made here. Skipped when llama-server is missing."""
import json
import shutil
import unittest

from helpers import ServerCase
import tiny_model


@unittest.skipUnless(shutil.which("llama-server"), "llama-server is not on the PATH")
class LlamaServer(ServerCase):
    def write_config(self, _):
        super().write_config({})
        weights = self.home / "Tiny Model.gguf"
        tiny_model.write(weights)
        code, said = self.run_command("add", "llama-server", str(weights), "--", "--ctx-size", "32768")
        self.assertEqual((code, said.split(".")[0]), (0, "Added tiny-model"))

    def test_quick_start(self):
        code, said = self.run_command("ask", "Hi")
        self.assertEqual(code, 0, said)
        self.assertIn(" ".join(tiny_model.SENTENCE), said)
        for path, body in (("/v1/responses", {"input": "Hi"}),
                           ("/v1/messages?beta=true", {"max_tokens": 9, "messages": [{"role": "user", "content": "Hi"}]})):
            answer = self.request("POST", path, {"model": "tiny-model", **body})
            self.assertIn(" ".join(tiny_model.SENTENCE), answer.read().decode())
        self.expect_steps("tiny-model: loading", "tiny-model: ready")

    def test_a_game_takes_the_card(self):
        answer = self.request("POST", "/v1/completions", {"model": "tiny-model", "prompt": "+", "stream": True})
        self.assertIn("more", answer.readline().decode())
        self.play()
        rest = answer.read().decode()
        self.assertIn("A game is running", rest)
        self.assertNotIn("shutting down", rest)
        self.expect_steps("tiny-model: loading", "tiny-model: ready", "tiny-model: stopped")
        self.assertRegex(self.said(), r"stopped in [01]\.\d s")

    def test_the_engine_answers_this_server_only(self):
        self.run_command("ask", "Hi")
        self.port = int(self.engine_said().split("http://127.0.0.1:")[1].split()[0])
        answer = self.request("POST", "/v1/completions", {"model": "tiny-model", "prompt": "Hi"})
        self.assertEqual((answer.status, "key" in json.dumps(json.load(answer)).lower()), (401, True))


if __name__ == "__main__":
    unittest.main()
