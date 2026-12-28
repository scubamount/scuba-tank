"""The promises of the README, each shown with real processes: the server, an engine and a "game"."""
import http.client
import http.server
import json
import sys
import threading
import time
import unittest

from helpers import ServerCase, by_script, fake, system, until


class OnDemand(ServerCase):
    settings = {"idle_seconds": 1}

    def test_loads_on_the_first_request_and_unloads_when_idle(self):
        listed = json.load(self.request("GET", "/v1/models"))
        self.assertEqual([model["id"] for model in listed["data"]], ["one", "two"])
        self.assertEqual(self.status()["state"], "empty")

        self.assertEqual(self.chat()[0], 200)
        self.assertEqual(self.chat()[0], 200)
        self.assertEqual(self.status()["state"], "ready")

        self.wait_for("empty")
        self.assertIn("asked to end", self.engine_said())
        self.assertEqual(self.chat()[0], 200)
        self.expect_steps("one: loading", "one: ready", "one: stopped", "one: loading", "one: ready")


class Games(ServerCase):
    def stream(self, **more):
        body = {"model": "one", "stream": True, "words": 200, "pause": 0.05, **more}
        answer = self.request("POST", "/v1/chat/completions", body)
        self.assertEqual(answer.status, 200)
        answer.readline()  # The answer has begun.
        return answer

    def test_a_game_takes_the_card_at_once_and_gives_it_back(self):
        answer = self.stream()
        port = self.engine_port()
        self.assertTrue(self.listens(port))
        game = self.play()
        rest = answer.read().decode()
        self.assertIn("event: error", rest)
        self.assertIn("A game is running: Test Game (game", rest)
        self.assertNotIn("goodbye", rest)
        self.assertNotIn("[DONE]", rest)
        self.wait_for("empty")
        self.assertFalse(self.listens(port), "The old engine still answers during a game")

        status, refused = self.chat()
        self.assertEqual((status, refused["error"]["code"]), (503, "game_running"))
        self.expect_steps("one: loading", "one: ready", "one: stopped")

        self.end(game)
        self.assertEqual(self.status()["state"], "empty")
        self.assertEqual(self.chat(), (200, {"text": "word word word "}))
        self.assertEqual(self.status()["state"], "ready")
        self.assertTrue(self.listens(self.engine_port()))
        self.play()  # A model that waits for the next request leaves as well.
        self.wait_for("empty")

    def test_a_cut_inside_an_event_leaves_only_whole_events(self):
        answer = self.stream(half=True)
        self.play()
        events = answer.read().decode().strip().split("\n\n")
        data = ["".join(line[5:] for line in event.splitlines() if line.startswith("data:")) for event in events]
        self.assertEqual(list(map(json.loads, data))[-1]["error"]["code"], "game_running")

    def test_a_whole_answer_that_is_cut_becomes_an_error(self):
        answers = []
        asking = threading.Thread(target=lambda: answers.append(self.chat(words=10, pause=1)))
        asking.start()
        self.wait_for("ready")
        self.play()
        asking.join(5)
        self.assertEqual((answers[0][0], answers[0][1]["error"]["code"]), (503, "game_running"))

    def test_gaming_mode_frees_the_card_before_the_command_ends(self):
        answer = self.stream()
        self.assertEqual(self.run_command("gaming")[0], 0)
        self.assertEqual(self.status()["state"], "empty")
        self.assertIn("Gaming mode is on", answer.read().decode())
        self.assertEqual(self.chat()[1]["error"]["code"], "gaming_mode")

        self.run_command("agents")
        self.play()
        self.assertEqual(self.chat()[0], 200)

    def test_the_mode_outlives_the_server_and_a_damaged_file_means_gaming(self):
        self.run_command("gaming")
        self.end(self.server)
        self.serve()
        self.assertEqual(self.chat()[1]["error"]["code"], "gaming_mode")
        self.run_command("auto")
        self.assertEqual(self.chat()[0], 200)
        (self.home / "mode.txt").write_text("aut", encoding="utf-8")
        self.assertEqual(self.chat()[1]["error"]["code"], "gaming_mode")


class StartedByAScript(ServerCase):
    """The command of a model can be a script. When the server says "stopped", the engine behind it has ended too."""
    models = {"slow": by_script(fake("--end", 0.5)), "stubborn": by_script(fake("--end", 60)),
              "apart": by_script(fake("--end", 60), apart=True)}

    def test_the_engine_has_ended_when_the_card_is_free(self):
        for model in self.models:
            with self.subTest(model):
                self.run_command("auto")
                self.assertEqual(self.chat(model)[0], 200)
                self.assertEqual(self.run_command("gaming")[0], 0)
                self.assertFalse(self.listens(self.engine_port()), "The engine still runs")
                self.assertEqual("has ended" in self.engine_said(), model == "slow")  # It got its time.

    def test_the_engine_ends_when_its_script_has_ended(self):
        self.assertEqual(self.chat("slow", orphan=True)[0], 200)
        self.wait_for("empty")
        self.assertFalse(self.listens(self.engine_port()), "The engine still runs")
        self.expect_steps("slow: loading", "slow: ready", "slow: stopped")
        self.assertIn("It had ended by itself", self.said())


class GameWhileLoading(ServerCase):
    models = {"one": fake("--load", 30)}

    def test_a_game_stops_a_load(self):
        answers = []
        asking = threading.Thread(target=lambda: answers.append(self.chat()))
        asking.start()
        self.wait_for("loading")
        self.play()
        asking.join(5)
        self.assertEqual(answers[0][1]["error"]["code"], "game_running")
        self.wait_for("empty")


class OneAtATime(ServerCase):
    def test_requests_wait_in_line_and_models_take_turns(self):
        order = [("one", "a"), ("two", "b"), ("one", "c")]
        threads = []
        for place, (model, tag) in enumerate(order):
            threads.append(threading.Thread(target=self.chat, args=(model,), kwargs={"tag": tag, "words": 1, "pause": 0.3}))
            threads[-1].start()
            until(lambda: self.status()["requests"] == place + 1)
        for thread in threads:
            thread.join()
        self.expect_steps("one: loading", "one: ready", "one: stopped", "two: loading", "two: ready", "two: stopped",
                          "one: loading", "one: ready")
        self.assertIn("Two is next", self.said())

    def test_a_client_that_leaves_stops_the_work(self):
        self.chat()
        connection = http.client.HTTPConnection("127.0.0.1", self.port)
        connection.request("POST", "/v1/chat/completions",
                           json.dumps({"model": "one", "words": 1, "pause": 60, "tag": "long"}))
        until(lambda: "request long" in self.engine_said())
        connection.close()
        began = time.monotonic()
        self.assertEqual(self.chat()[0], 200)
        self.assertLess(time.monotonic() - began, 5)


class FullLine(ServerCase):
    settings = {"max_waiting": 1}

    def test_a_full_line_turns_the_next_request_away(self):
        for number in (1, 2):
            threading.Thread(target=self.chat, kwargs={"words": 1, "pause": 1}).start()
            until(lambda: self.status()["requests"] == number)
        self.assertEqual(self.chat()[0], 429)


class Failures(ServerCase):
    models = {"one": fake(), "broken": fake("--broken"), "missing": {"command": ["no-such-engine", "{port}"], "ready": "/"}}

    def test_a_failed_load_is_explained_and_not_repeated_at_once(self):
        for _ in range(2):
            status, refused = self.chat("broken")
            self.assertEqual((status, refused["error"]["code"]), (503, "engine_failed"))
            self.assertIn("ended with code 1", refused["error"]["message"])
        self.expect_steps("broken: loading", "broken: stopped", "The engine")
        self.assertEqual(self.chat("missing")[1]["error"]["code"], "engine_failed")
        self.assertEqual(self.chat("one")[0], 200)

    def test_an_engine_that_ends_is_started_again(self):
        self.assertEqual(self.chat(crash=True)[1]["error"]["code"], "engine_ended")
        self.assertEqual(self.chat()[0], 200)

    def test_deeply_nested_json_gets_a_bad_request_without_loading(self):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(client.close)
        client.request("POST", "/v1/chat/completions", b"[" * 200_000)
        answer = client.getresponse()
        self.assertEqual(answer.status, 400)
        self.assertEqual(json.load(answer)["error"]["code"], "bad_request")
        self.expect_steps()

    def test_what_it_does_not_accept(self):
        self.assertEqual(self.chat("three")[1]["error"]["code"], "unknown_model")
        self.assertEqual(self.request("POST", "/v1/chat/completions", ["one"]).status, 400)
        self.assertEqual(self.request("POST", "/v1/other", {"model": "one"}).status, 404)
        for headers in ({"Host": "example.com"}, {"Origin": "https://example.com"}):
            self.assertEqual(self.request("POST", "/v1/chat/completions", {"model": "one"}, headers).status, 403)
            self.assertEqual(self.request("GET", "/status", headers=headers).status, 403)
        self.expect_steps()

    def test_a_second_server_does_not_start(self):
        code, said = self.run_command("serve")
        self.assertEqual(code, 1)
        self.assertIn("Does Scuba Tank run already?", said)

    @unittest.skipUnless(system.WINDOWS or system.LINUX, "Only Windows and Linux can tie the engine to the server")
    def test_the_engine_ends_with_a_server_that_is_killed(self):
        self.chat()
        self.server.kill()
        self.server.wait()
        until(lambda: not self.listens(self.engine_port()))


class InterruptedAnswer(ServerCase):
    models = {"one": fake("--incomplete")}

    def test_ask_does_not_report_a_partial_answer_as_complete(self):
        code, said = self.run_command("ask", "Hello?")
        self.assertIn("word word word", said)
        self.assertEqual(code, 1, said)
        self.assertIn("before the answer was complete", said)
        self.assertNotIn("all after", said)


class Commands(ServerCase):
    def test_another_program_on_the_port_is_named(self):
        class Other(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Other) as server:
            self.port = server.server_port
            self.write_config(self.models)
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                for command in (["status"], ["gaming"], ["ask", "Hello?"]):
                    with self.subTest(command=command):
                        code, said = self.run_command(*command)
                        expected = ("The server answered with status 501." if command[0] == "ask"
                                    else f"What answers on port {self.port} is not Scuba Tank.")
                        self.assertEqual((code, said.strip()), (1, expected))
            finally:
                server.shutdown()
                thread.join()

    def test_ask_and_status(self):
        code, said = self.run_command("ask", "Hello?")
        self.assertEqual(code, 0, said)
        self.assertIn("word word word", said)
        self.assertIn("[one: first word after", said)
        code, said = self.run_command("status")
        self.assertIn("one is ready, unloads in", said)
        self.run_command("gaming")
        code, said = self.run_command("ask", "Hello?")
        self.assertEqual(code, 1)
        self.assertIn("Gaming mode is on", said)

    def test_add_takes_a_name_and_the_arguments_of_the_engine(self):
        (self.home / "model.gguf").touch()
        more = ["--ctx-size", "65536", "-ngl", "99"]
        code, said = self.run_command("add", sys.executable, "model.gguf", "--name", "big", "--", *more)
        self.assertEqual(code, 0, said)
        command = json.loads((self.home / "tank.json").read_text(encoding="utf-8"))["models"]["big"]["command"]
        self.assertEqual(command[-4:], more)

    def test_the_commands_without_a_server(self):
        self.end(self.server)
        self.assertEqual(self.run_command("agents")[0], 0)
        (self.home / "tank.json").write_text("{", encoding="utf-8")
        self.assertIn("tank.json is not valid JSON", self.run_command("gaming")[1])
        self.assertEqual((self.home / "mode.txt").read_text().strip(), "gaming")
        self.write_config(self.models)
        self.assertIn("does not run", self.run_command("status")[1])
        self.assertIn("does not run", self.run_command("ask", "Hello?")[1])


if __name__ == "__main__":
    unittest.main()
