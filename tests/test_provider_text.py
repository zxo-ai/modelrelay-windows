import ast
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import domain
import i18n
import provider_text
import providers
from models import Endpoint, Quota
from router import Router


class ProviderTextTests(unittest.TestCase):
    def test_discovery_descriptions_and_channels_have_english_display_text(self):
        for installed in (False, True):
            binary = "cli.exe" if installed else ""
            class AllApps(dict):
                def __contains__(self, key):
                    return installed

                def __getitem__(self, key):
                    return "shell:AppsFolder\\Fixture"

            with patch.object(providers, "_dirs", return_value=[]), patch.object(providers, "_exe", return_value=binary), \
                    patch.object(providers, "_gemini", return_value=(binary, "")), patch.object(providers, "_app_table", return_value=AllApps()), \
                    patch.object(providers, "_agy_models", return_value=[("test-model", "Fixture", "Fixture")]), \
                    patch.object(providers, "_local_models", return_value=["fixture:latest"]), patch.dict(providers._TARGETS, {}, clear=True):
                endpoints = providers.discover()
            for e in endpoints:
                for value in [e.channel, e.description]:
                    with self.subTest(endpoint=e.id, value=value):
                        rendered = provider_text.translate(value)
                        self.assertIsNotNone(rendered)
                        self.assertNotRegex(rendered, r"[\u3400-\u9fff]")
            self.assertEqual(provider_text.translate("豆包"), "Doubao")
            self.assertEqual(provider_text.translate("字节跳动"), "ByteDance")
        self.assertIn("test-model", provider_text.translate("Antigravity 官方目录中的模型 test-model。"))
        self.assertIn("fixture:latest", provider_text.translate("使用本机已安装的模型 fixture:latest。"))

    def test_every_router_reason_combination_and_task_domain(self):
        now = datetime.now(UTC)
        endpoints = [
            Endpoint("cli", strengths=domain.KEYS, available=True, can_execute=True),
            Endpoint("web", available=True), Endpoint("absent"),
        ]
        q = Quota(remaining_percent=0, observed_utc=now, expires_utc=now+timedelta(hours=1))
        with tempfile.TemporaryDirectory() as folder:
            router = Router(Path(folder)/"prefs.json", lambda: now, lambda:endpoints, lambda _:{"cli":q})
            router.refresh()
            router.report_failure("web")
            for topic in domain.KEYS:
                self.assertIsNotNone(provider_text.translate(topic))
                for choice in router.rank(topic):
                    translated = provider_text.translate(choice.reason)
                    self.assertIsNotNone(translated, choice.reason)
                    self.assertNotRegex(translated, r"[\u3400-\u9fff]")
                    self.assertEqual(translated.count(" · "), choice.reason.count(" · "))
        for n in ("<0.1%", ">99.9%", "86.8%", "100%"):
            self.assertEqual(provider_text.translate("剩余 " + n), n + " remaining")

    def test_static_application_errors_are_covered(self):
        for module in ("providers.py", "router.py"):
            source = ast.parse((SRC / module).read_text("utf-8-sig"))
            for expr in ast.walk(source):
                if not (isinstance(expr, ast.Raise) and isinstance(expr.exc, ast.Call) and expr.exc.args):
                    continue
                argument = expr.exc.args[0]
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str) and re.search(r"[\u3400-\u9fff]", argument.value):
                    with self.subTest(source=module, line=expr.lineno):
                        self.assertIsNotNone(provider_text.translate(argument.value))

    def test_cli_error_preserves_every_character_of_the_raw_vendor_message(self):
        original = "额度未知\n已派发 · 未知\n另一个账户 · raw 👋"
        self.assertEqual(provider_text.translate("CLI 退出码 37\n" + original), "CLI exit code 37\n" + original)
        self.assertEqual(provider_text.translate("供应商返回错误。\n" + original), "The provider returned an error.\n" + original)
        self.assertEqual(provider_text.translate("CLI 已退出，未返回文本。\n" + original),
                         "The CLI exited without returning text.\n" + original)
        self.assertEqual(provider_text.translate("CLI 退出码 -7 · Codex 未返回已完成的最终回答。"),
                         "CLI exit code -7 · Codex did not return a completed final answer.")
        for header in ("CLI 退出码 37", "供应商返回错误。", "CLI 已退出，未返回文本。"):
            message = header + "\n" + original
            self.assertEqual(i18n.tr(message, "en"), provider_text.translate(message))
            self.assertEqual(i18n.tr(message, "zh"), message)

    @unittest.skipUnless(os.name == "nt", "Windows subprocess adapter")
    def test_real_child_output_keeps_answers_and_vendor_diagnostics_opaque(self):
        raw = "额度未知\n剩余 92% 👋\n[响应超长，已截断]"
        packet = {"type": "result", "subtype": "success", "result": raw}

        def dispatch(envelope, status):
            body = json.dumps(envelope, ensure_ascii=True).encode("ascii")
            child = [sys.executable, "-c", f"import sys;sys.stdout.buffer.write({body!r});sys.exit({status})"]
            e = Endpoint("grok-cli")
            targets = {e.id: providers._Target(e.id, "CLI", sys.executable)}
            with patch.dict(providers._TARGETS, targets, clear=True), patch.object(providers, "_invocation", return_value=(child, None)):
                return providers.run(e, "private input", threading.Event())

        self.assertEqual(dispatch(packet, 0), raw)
        packet["subtype"] = "error"
        for status, header in ((0, "The provider returned an error."), (7, "CLI exit code 7")):
            with self.assertRaises(RuntimeError) as raised:
                dispatch(packet, status)
            self.assertEqual(i18n.tr(str(raised.exception), "en"), header + "\n" + raw)
        with tempfile.TemporaryDirectory() as folder:
            body = raw.encode("utf-8")
            child = [sys.executable, "-c", f"import sys;sys.stdout.buffer.write({body!r} + b'x')"]
            clipped = providers._execute(child, None, None, 5, workdir=folder, output_limit=len(body))
        self.assertIsInstance(clipped, providers.TruncatedResponse)
        self.assertEqual(clipped.display(lambda s: i18n.tr(s, "en")), raw + "\n[Response truncated]")
        self.assertEqual(clipped.display(lambda s: i18n.tr(s, "zh")), raw + "\n[响应超长，已截断]")

    def test_unknown_text_is_never_partially_translated(self):
        for raw in ("", "请帮我编程", "依据 · 额度未知", "未知任务：研究", "剩余大约 10%", "剩余 100.7%", "剩余 >30%",
                    "CLI 退出码 x", "Antigravity 官方目录中的模型 手写任务。", "自定义回应 👋", "Agent name"):
            self.assertIsNone(provider_text.translate(raw), raw)


if __name__ == "__main__":
    unittest.main()
