import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import providers
from models import Endpoint


class ProviderTests(unittest.TestCase):
    def test_fresh_windows_offers_web_handoffs_and_identifies_absent_clients(self):
        with patch.object(providers, "_dirs", return_value=[]), patch.object(providers, "_app_table", return_value={}), \
                patch.object(providers, "_agy_models") as models, patch.object(providers, "_local_models") as ollama:
            entries = providers.discover()
        self.assertEqual(len({e.id for e in entries}), len(entries))
        self.assertTrue(all(e.available == (e.channel == "网页") and not e.can_execute for e in entries))
        self.assertTrue(all(e.launch_target.startswith("https://") for e in entries if e.available))
        families = {e.id.split("-")[0] for e in entries}
        self.assertTrue({"codex", "claude", "gemini", "antigravity", "hermes", "grok", "copilot", "kiro", "amazonq", "ollama"} <= families)
        models.assert_not_called()
        ollama.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows shell registration")
    def test_localized_codex_and_grokbot_do_not_impersonate_other_desktop_apps(self):
        registrations = [{"Name":"ChatGPT", "AppID":"OpenAI.Codex_2p2nqsd0c76g0!App"},
                         {"Name":"ChatGPT", "AppID":"OpenAI.ChatGPT-Desktop_2p2nqsd0c76g0!ChatGPT"},
                         {"Name":"Grok Bot", "AppID":"electron.app.Grok Bot"},
                         {"Name":"Fake", "AppID":"https://example.invalid"},
                         {"Name":"Fake2", "AppID":"file:C:/not-an-app"}]
        with patch.object(providers, "_desktop_cache", (0, {})), \
                patch.object(providers, "_dirs", return_value=[]), \
                patch.object(providers, "_execute", return_value=json.dumps(registrations)):
            entries = {e.id:e for e in providers.discover()}
        self.assertIn("OpenAI.Codex_", entries["codex-desktop"].launch_target)
        self.assertIn("OpenAI.ChatGPT-Desktop_", entries["chatgpt-desktop"].launch_target)
        self.assertTrue(entries["grokbot-desktop"].available)
        self.assertFalse(entries["grok-desktop"].available)

    def test_ollama_rejects_remote_aliases_and_embedding_only_models(self):
        data = {"models":[{"name":"local:small", "capabilities":["completion"]}, {"name":"legacy:latest"},
                          {"name":"embed:latest","capabilities":["embedding"]}, {"name":"remote","remote_host":"cloud"},
                          {"name":"cloud-alias","remote_model":"other"}, {"name":"latest:cloud"}, {"name":"oops","capabilities":1},
                          {"name":"double space"}, {"name":"local:small"}, None]}
        self.assertEqual(providers._chat_models(data), ["legacy:latest", "local:small"])
        self.assertEqual(providers._chat_models({"models": None}), [])

    def test_path_shims_are_not_machine_runtime_binaries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shim = root / "copilot-shim"
            real = root / "GitHubCopilotCLI"
            shim.mkdir()
            real.mkdir()
            (shim / "copilot.exe").touch()
            (real / "copilot.exe").touch()
            self.assertEqual(providers._exe([shim], "copilot.exe"), "")
            self.assertEqual(providers._exe([shim, real], "copilot.exe"), str(real / "copilot.exe"))

    def test_known_global_npm_layouts_and_failed_install_placeholders(self):
        with tempfile.TemporaryDirectory() as temp, patch("providers.platform.machine", return_value="AMD64"):
            root = Path(temp)
            modules = root / "node_modules"
            packages = {
                "codex":"@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe",
                "copilot":"@github/copilot-win32-x64/copilot.exe",
                "claude":"@anthropic-ai/claude-code/bin/claude.exe",
            }
            for key, relative in packages.items():
                exe = modules / relative
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"incomplete installation")
                self.assertEqual(providers._npm_binary([root], key), "")
                exe.write_bytes(b"MZ fixture")
                self.assertEqual(providers._npm_binary([root], key), str(exe))

    def test_catalog_selects_only_real_ids_and_prefers_medium(self):
        rows = "\n".join([
            "alpha-low\tAlpha (Low)", "alpha-medium\tAlpha (Medium)",
            "orch\tOrchestrator (Neon)", "bad && cmd\tFake", "invalid", "empty\t",
        ])
        self.assertEqual(providers._parse_agy_models(rows),
                         [("alpha-medium", "Alpha (Medium)", "Alpha"), ("orch", "Orchestrator (Neon)", "Orchestrator (Neon)")])

    def test_prompt_is_a_single_data_value_and_not_a_command(self):
        prompt = "--help\n试验 👩‍💻 'a\" & $(nothing) trailing\\"
        t = providers._Target("antigravity-cli:model-a", "CLI", "agy.exe", model="model-a")
        args, data = providers._invocation(t, prompt)
        self.assertEqual(args[:3], ["agy.exe", "--model", "model-a"])
        self.assertNotIn(prompt, args)
        self.assertEqual(json.loads(data)["message"]["content"], prompt)
        for id_ in ["codex-cli", "claude-cli", "gemini-cli", "hermes-cli"]:
            args, data = providers._invocation(providers._Target(id_, "CLI", "cli.exe"), prompt)
            self.assertNotIn(prompt, args)
            self.assertEqual(data, prompt)
        for id_ in ["grok-cli", "copilot-cli", "kiro-cli", "amazonq-cli"]:
            args, _ = providers._invocation(providers._Target(id_, "CLI", "cli.exe"), prompt)
            self.assertEqual(len([a for a in args if prompt in a]), 1)

    def test_antigravity_requires_a_final_response(self):
        self.assertEqual(providers._agy_answer('{"event":"init"}\n{"event":"result","result":{"status":"SUCCESS","response":"你好"}}'), "你好")
        for result in ['{"event":"init"}', '{"event":"result","result":{"status":"ERROR","error":"unavailable"}}']:
            with self.assertRaises(RuntimeError):
                providers._agy_answer(result)

    def test_codex_uses_only_a_final_agent_message_in_a_completed_turn(self):
        events = [
            {"type":"turn.started"},
            {"type":"item.completed", "item":{"type":"command_execution", "aggregated_output":"command log"}},
            {"type":"item.completed", "item":{"type":"agent_message", "phase":"commentary", "text":"still working"}},
            {"type":"item.completed", "item":{"type":"agent_message", "text":"final text"}},
            {"type":"turn.completed","usage":{"input_tokens":10}},
        ]
        encode = lambda rows: "\n".join(json.dumps(row) for row in rows)
        self.assertEqual(providers._codex_answer(encode(events)), "final text")
        with self.assertRaises(RuntimeError):
            providers._codex_answer(encode(events[:-1]))
        with self.assertRaisesRegex(RuntimeError, "limit"):
            providers._codex_answer(encode(events[:-1] + [{"type":"turn.failed","error":{"message":"limit"}}]))
        with self.assertRaises(RuntimeError):
            providers._codex_answer(encode(events[:3] + events[-1:]))

    def test_llm_result_reads_only_the_public_text_and_fails_closed_on_errors(self):
        success = {"type":"result","subtype":"success","is_error":False,"text":"answer",
                   "thought":"hidden reasoning","usage":{"cost":10},"session_id":"session"}
        self.assertEqual(providers._result_answer(json.dumps(success)), "answer")
        self.assertEqual(providers._result_answer(json.dumps({**success,"result":"final"})), "final")
        for item in [{**success,"is_error":True,"result":"rate limit"}, {"type":"progress","text":"diagnostic"}]:
            with self.assertRaises(RuntimeError):
                providers._result_answer(json.dumps(item))
        self.assertEqual(providers._gemini_answer('{"response":"answer","stats":{}}'), "answer")
        with self.assertRaisesRegex(RuntimeError, "limit"):
            providers._gemini_answer('{"response":"old","error":{"message":"limit"}}')

    @unittest.skipUnless(os.name == "nt", "Windows subprocess diagnostics")
    def test_structured_failure_overrides_unrelated_stderr_without_echoing_the_task(self):
        task = '内部设计草稿\\draft "专用标记" 😀\n客户测试数据只保留在请求中'
        with tempfile.TemporaryDirectory() as temp:
            fixture = Path(temp) / "structured_error.py"
            fixture.write_text(
                "import json,sys\n"
                "task=sys.stdin.buffer.read().decode('utf-8').rstrip('\\n')\n"
                "reason='Request rejected AQ-177: '+task+' '+('x'*2000)\n"
                "print(json.dumps({'type':'turn.failed','error':{'message':reason}}))\n"
                "print('warning: terminal is noninteractive',file=sys.stderr)\n"
                "raise SystemExit(37)\n", encoding="utf-8")
            t = providers._Target("codex-cli", "CLI", sys.executable, script=str(fixture))
            with patch.dict(providers._TARGETS, {t.id:t}, clear=True):
                with self.assertRaises(RuntimeError) as raised:
                    providers.run(Endpoint(t.id), task, threading.Event())
            message = str(raised.exception)
            self.assertIn("37", message)
            self.assertIn("Request rejected AQ-177", message)
            self.assertNotIn("terminal is noninteractive", message)
            self.assertNotIn("专用标记", message)
            self.assertNotIn("客户测试数据", message)
            self.assertLessEqual(len(message), 1024)

    @unittest.skipUnless(os.name == "nt", "Windows subprocess diagnostics")
    def test_pre_start_stderr_remains_visible_when_no_vendor_error_exists(self):
        task = "private task alpha\nprivate task beta"
        with tempfile.TemporaryDirectory() as temp:
            code = ("import sys;print('unrecognized output');"
                    "print('Launcher missing package QA-12 / private task beta',file=sys.stderr);raise SystemExit(2)")
            with self.assertRaises(RuntimeError) as raised:
                providers._execute([sys.executable, "-c", code], None, None, 5, workdir=temp,
                                   parse=providers._codex_answer, prompt=task)
        message = str(raised.exception)
        self.assertIn("Launcher missing package QA-12", message)
        self.assertNotIn("unrecognized output", message)
        self.assertNotIn("private task beta", message)

    def test_long_diagnostic_keeps_public_head_and_tail_without_echoed_document(self):
        task = "\n".join(f"private line {i}: 客户条目" for i in range(30000))
        error = "Public cause AQ-177\n" + task + "\n" + "unused detail\n"*250000 + "\n" + task + "\nPublic recovery Q-END"
        diagnostic = providers._diagnostic(error, task)
        self.assertIn("Public cause AQ-177", diagnostic)
        self.assertIn("Public recovery Q-END", diagnostic)
        self.assertNotIn("private line", diagnostic)
        self.assertNotIn("客户条目", diagnostic)
        self.assertLessEqual(len(diagnostic), 1000)

    def test_caller_cannot_inject_an_arbitrary_launch_target(self):
        actual = providers._Target("real-web", "网页", "https://example.invalid/")
        spoof = Endpoint(id="real-web", channel="CLI", launch_target="untrusted.exe", available=True, can_execute=True)
        with patch.dict(providers._TARGETS, {"real-web": actual}, clear=True):
            self.assertEqual(providers._resolve(spoof), actual)
            with self.assertRaises(RuntimeError):
                providers._resolve(Endpoint("invented"))
            with self.assertRaises(RuntimeError):
                providers._invocation(providers._resolve(spoof), "test")

    @unittest.skipUnless(os.name == "nt", "Windows subprocess adapter")
    def test_real_process_round_trips_utf8_and_reports_exit(self):
        prompt = '--version\n中文 "quoted" & whoami 👋'
        with tempfile.TemporaryDirectory() as folder:
            # Use the installed Python runtime as a deterministic fake CLI.
            utf8 = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())"]
            self.assertEqual(providers._execute(utf8, prompt, None, 5, workdir=folder), prompt)
            with self.assertRaisesRegex(RuntimeError, "31"):
                providers._execute([sys.executable, "-c", "raise SystemExit(31)"], None, None, 5, workdir=folder)

    @unittest.skipUnless(os.name == "nt", "Windows subprocess capture")
    def test_chat_keeps_final_events_after_verbose_progress_and_caps_probe_output(self):
        with tempfile.TemporaryDirectory() as folder:
            script = """import json
print("x"*8192)
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"verified"}}))
print(json.dumps({"type":"turn.completed"}))"""
            captured = providers._execute([sys.executable, "-c", script], None, None, 5, workdir=folder,
                                          tail_stdout=True, output_limit=1024)
            self.assertEqual(providers._codex_answer(captured), "verified")
            metadata = providers.read_cli_output([sys.executable, "-c", "print('x'*300000)"],
                                                  timeout=5, workdir=folder)
            self.assertLess(len(metadata.encode("utf-8")), 256*1024+100)
            self.assertIn("截断", metadata)

    @unittest.skipUnless(os.name == "nt", "Windows job object")
    def test_cancel_terminates_our_descendant(self):
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "pid.txt"
            marker = Path(folder) / "unexpected.txt"
            child = "import pathlib,time;time.sleep(1.2);pathlib.Path('unexpected.txt').write_text('alive')"
            parent = ("import pathlib,subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c',%r]);"
                      "pathlib.Path('pid.txt').write_text(str(p.pid));time.sleep(6)") % child
            cancel = threading.Event()
            errors = []

            def run_process():
                try:
                    providers._execute([sys.executable, "-c", parent], None, cancel, 8, workdir=folder)
                except Exception as error:
                    errors.append(error)

            t = threading.Thread(target=run_process, daemon=True)
            t.start()
            deadline = time.monotonic() + 4
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            cancel.set()
            t.join(5)
            self.assertTrue(pid_file.exists())
            self.assertFalse(t.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], InterruptedError)
            time.sleep(1.3)
            self.assertFalse(marker.exists(), "cancelled descendant survived its job")

    @unittest.skipUnless(os.name == "nt", "Windows timeout")
    def test_timeout_and_pre_cancel(self):
        with tempfile.TemporaryDirectory() as folder:
            command = [sys.executable, "-c", "import time;time.sleep(8)"]
            with self.assertRaises(TimeoutError):
                providers._execute(command, None, None, .1, workdir=folder)
            stop = threading.Event()
            stop.set()
            with self.assertRaises(InterruptedError):
                providers._execute(["nonexistent.exe"], None, stop, 3, workdir=folder)


if __name__ == "__main__":
    unittest.main()
