"""Opt-in tests of real Tk controls using isolated settings and synthetic agents."""

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from models import Endpoint, Quota
from router import Router


class FakeProviders:
    def __init__(self):
        self.calls = []
        self.started = threading.Event()

    def run(self, endpoint, prompt, cancel):
        self.calls.append(("run", endpoint.id))
        self.started.set()
        if prompt.startswith("cancel"):
            if not cancel.wait(4):
                raise TimeoutError("Fixture did not receive cancellation")
            raise RuntimeError("Fixture cancelled")
        if prompt.startswith("failure"):
            raise RuntimeError("Fixture error")
        return "Fixture answer"

    def open_endpoint(self, endpoint):
        self.calls.append(("open", endpoint.id))


@unittest.skipUnless(
    sys.platform == "win32" and os.environ.get("MODELRELAY_GUI_TEST") == "1",
    "Set MODELRELAY_GUI_TEST=1 to run real Windows UI tests",
)
class DesktopTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from ui import Window

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.entries = [
            Endpoint("cli", "Test CLI", "Fixture", "CLI", strengths=("编程",), available=True, can_execute=True),
            Endpoint("desktop", "Test Desktop", "Fixture", "桌面", strengths=("写作",), available=True),
        ]
        now = datetime.now(UTC)
        self.readings = {"cli": Quota(72, "测试来源", "合成数据", now, None, now + timedelta(hours=1))}
        self.read_count = 0

        def read(_entries):
            self.read_count += 1
            return self.readings.copy()

        router = Router(Path(self.temp.name) / "preferences.json",
                        discover=lambda: self.entries.copy(), read_quotas=read)
        self.root = tk.Tk()
        self.api = FakeProviders()
        self.window = Window(self.root, router, self.api)
        self.callback_errors = []
        self.root.report_callback_exception = lambda typ, ex, tb: self.callback_errors.append(ex)
        self.addCleanup(self.destroy_window)
        self.until(lambda: self.window.ready)

    def destroy_window(self):
        if self.window.cancel_event:
            self.window.cancel_event.set()
            self.until(lambda: self.window.running is None)
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def until(self, condition):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.root.update()
            if self.callback_errors:
                raise self.callback_errors[0]
            if condition():
                return
            time.sleep(.01)
        self.fail("Timed out waiting for the native GUI")

    def task(self, text):
        self.window.prompt.delete("1.0", "end")
        self.window.prompt.insert("1.0", text)
        self.until(lambda: self.window.debounce is None)
        self.window.update_route()

    def select_target(self, id):
        box = self.window.target_combo
        box.current(self.window.target_ids.index(id))
        box.event_generate("<<ComboboxSelected>>")
        self.until(lambda: self.window.chosen_id == id)

    def test_quota_edit_filter_and_small_layout(self):
        w = self.window
        self.assertEqual(w.history, [])
        self.assertEqual(self.api.calls, [])
        self.assertTrue(w.run_button.instate(["disabled"]))
        w.nav["quotas"].invoke()
        self.root.geometry(f"{w.px(565)}x{w.px(470)}")
        self.until(lambda: w.small)
        self.assertEqual(w.detail_shell.grid_info()["row"], 1)
        w.search_var.set("desktop")
        self.until(lambda: w.entries.selection() == ("desktop",))
        w.manual_var.set("NaN")
        w.save_quota.invoke()
        self.assertFalse(w.router.has_manual("desktop"))
        w.manual_var.set("0")
        w.save_quota.invoke()
        self.assertEqual(w.amount.cget("text"), "0%")
        self.assertTrue(w.use_button.instate(["disabled"]))
        w.clear_quota.invoke()
        self.assertEqual(w.amount.cget("text"), "Unknown")
        w.search_var.set("cli")
        self.until(lambda: w.entries.selection() == ("cli",))
        w.manual_var.set("1")
        w.save_quota.invoke()
        self.assertEqual(w.amount.cget("text"), "72%")

    def test_dispatch_cancel_failure_and_handoff(self):
        w = self.window
        self.task("cancel python code")
        w.run_button.invoke()
        self.until(self.api.started.is_set)
        w.run_button.invoke()
        w.cancel_button.invoke()
        self.until(lambda: w.running is None)
        self.assertEqual(w.last_record.state, "已取消")
        self.assertEqual(self.api.calls, [("run", "cli")])
        self.task("failure python code")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        self.assertEqual(w.last_record.state, "失败")
        self.select_target("desktop")
        self.task("写一封邮件")
        with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append") as copy:
            w.run_button.invoke()
            self.until(lambda: w.running is None)
            copy.assert_called_once_with("写一封邮件")
        self.assertEqual(w.last_record.state, "等待手动发送")
        self.assertEqual(self.api.calls, [("run", "cli"), ("run", "cli"), ("open", "desktop")])
        w.nav["history"].invoke()
        self.assertEqual(len(w.hist_tree.get_children()), 3)

    def test_disappearing_explicit_target_never_substitutes_another(self):
        w = self.window
        self.task("python code")
        self.select_target("cli")
        self.entries = [e for e in self.entries if e.id != "cli"]
        w.refresh_button.invoke()
        self.until(lambda: not w.refreshing)
        self.assertEqual(w.chosen_id, "cli")
        self.assertTrue(w.run_button.instate(["disabled"]))
        w.run_button.invoke()
        self.assertEqual(self.api.calls, [])

    def test_antigravity_failure_can_resume_only_its_original_session(self):
        from providers import AntigravityTurnError

        w = self.window
        endpoint_id = "antigravity-cli:fixture"
        session_id = "01234567-89ab-4def-8123-0123456789ab"
        self.entries.append(Endpoint(endpoint_id, "Fixture AG", "Google", "CLI", available=True, can_execute=True))
        w.refresh()
        self.until(lambda: not w.refreshing)
        self.select_target(endpoint_id)
        draft = "Read the test document"
        self.task(draft)
        failures = [AntigravityTurnError("供应商返回错误。\n未知", session_id),
                    AntigravityTurnError("No session", "--invalid-id")]
        with patch.object(self.api, "run", side_effect=failures) as run, \
                patch.object(self.api, "resume_antigravity", create=True) as resume:
            w.run_button.invoke()
            self.until(lambda: w.running is None)
            self.assertEqual(w.last_record.state, "失败")
            self.assertEqual(w.resume_output.cget("text"), "Resume Antigravity session")
            self.assertEqual(w.resume_output.winfo_manager(), "pack")
            self.assertEqual(w.output.get("1.0", "end-1c"), "The provider returned an error.\n未知")
            resume.assert_not_called()
            w.resume_output.invoke()
            resume.assert_called_once_with(endpoint_id, session_id)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
            self.assertEqual(len(w.history), 1)

            w.run_button.invoke()
            self.until(lambda: w.running is None)
            self.assertFalse(w.resume_output.winfo_manager())
            w.nav["history"].invoke()
            self.assertFalse(w.resume_history.winfo_manager())
            w.hist_tree.selection_set("0")
            self.until(lambda: bool(w.resume_history.winfo_manager()))
            w.language_button.invoke()
            self.assertEqual(w.resume_history.cget("text"), "继续原 Antigravity 会话")
            resume.side_effect = OSError("Fixture unavailable")
            w.resume_history.invoke()
            self.assertEqual(resume.call_args.args, (endpoint_id, session_id))
            self.assertEqual(w.notice.cget("text"), "无法打开原 Antigravity 会话。Fixture unavailable")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
            self.assertEqual(len(w.history), 2)

    def test_reset_changes_display_without_polling_provider(self):
        w = self.window
        w.nav["quotas"].invoke()
        w.search_var.set("cli")
        self.until(lambda: w.entries.selection() == ("cli",))
        w.manual_var.set("55")
        w.save_quota.invoke()
        now = datetime.now(UTC)
        self.readings["cli"] = Quota(.01, "测试来源", "", now, now + timedelta(seconds=3), now + timedelta(hours=1))
        w.refresh_button.invoke()
        self.until(lambda: not w.refreshing)
        self.assertEqual(w.amount.cget("text"), "<0.1%")
        reads = self.read_count
        self.until(lambda: w.amount.cget("text") == "55%")
        self.assertEqual(self.read_count, reads)

    def test_refresh_recovery_only_clears_its_own_error(self):
        w = self.window
        self.task("python code")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        for copy_during_retry in (False, True):
            with self.subTest(copy_during_retry=copy_during_retry):
                with patch.object(w.router, "_read_quotas", side_effect=OSError("模拟暂时离线")):
                    w.refresh_button.invoke()
                    self.until(lambda: not w.refreshing)
                self.assertEqual(w.notice.cget("text"), "Refresh failed. 模拟暂时离线")

                entered = threading.Event()
                release = threading.Event()

                def slow_read(_entries):
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("Fixture did not release the refresh worker")
                    return self.readings.copy()

                with patch.object(w.router, "_read_quotas", side_effect=slow_read):
                    w.refresh_button.invoke()
                    try:
                        self.until(entered.is_set)
                        if copy_during_retry:
                            with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append"):
                                w.copy_output.invoke()
                    finally:
                        release.set()
                    self.until(lambda: not w.refreshing)
                expected = "Result copied." if copy_during_retry else ""
                self.assertEqual(w.notice.cget("text"), expected)

    def test_language_switch_preserves_task_filters_and_history(self):
        from ui import CHANNELS, DOMAINS

        w = self.window
        self.assertEqual(self.root.title(), "ModelRelay · AI Model Router")
        self.assertEqual(w.heading.cget("text"), "Routing workspace")
        self.task("未知")
        self.select_target("cli")
        w.domain_combo.current(DOMAINS.index("写作"))
        with patch.object(self.api, "run", return_value="未知"):
            w.run_button.invoke()
            self.until(lambda: w.running is None)
        self.assertEqual(w.last_record.domain, "写作")
        self.assertEqual(w.output.get("1.0", "end-1c"), "未知")
        w.nav["quotas"].invoke()
        w.channel_combo.current(CHANNELS.index("桌面"))
        w.channel_combo.event_generate("<<ComboboxSelected>>")
        w.search_var.set("desktop")
        self.until(lambda: w.entries.selection() == ("desktop",))
        w.manual_var.set("16.7")
        w.validity_combo.current(2)
        w.language_button.invoke()
        self.assertEqual(Router(Path(self.temp.name) / "preferences.json").language, "zh")
        self.assertEqual(self.root.title(), "ModelRelay · AI 模型路由")
        self.assertEqual(w.heading.cget("text"), "额度与入口")
        self.assertEqual(w.language_button.cget("text"), "English")
        self.assertEqual(w.channel_combo.get(), "桌面")
        self.assertEqual(w.domain_combo.get(), "写作")
        self.assertEqual(w.validity_combo.get(), "有效 24 小时")
        self.assertEqual(w.manual_var.get(), "16.7")
        self.assertEqual(w.search_var.get(), "desktop")
        self.assertEqual(w.entries.selection(), ("desktop",))
        self.assertEqual(w.chosen_id, "cli")
        w.nav["history"].invoke()
        self.assertEqual(w.hist_text.get("1.0", "end-1c"), "任务内容\n未知\n\n执行结果\n未知")
        w.language_button.invoke()
        self.assertEqual(w.hist_text.get("1.0", "end-1c"), "Task\n未知\n\nResult\n未知")
        self.assertEqual(w.hist_tree.item("0", "values")[-1], "Completed")
        self.assertEqual(w.channel_combo.get(), "Desktop")
        self.assertEqual(w.domain_combo.get(), "Writing")
        self.assertEqual(w.prompt.get("1.0", "end-1c"), "未知")
        with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append") as copy:
            w.copy_history.invoke()
            copy.assert_called_once_with("未知")

    def test_switch_during_execution_and_localize_only_software_truncation(self):
        from providers import TruncatedResponse

        w = self.window
        self.task("cancel python code")
        w.run_button.invoke()
        self.until(self.api.started.is_set)
        active_record = w.running
        w.language_button.invoke()
        self.assertIs(w.running, active_record)
        self.assertIn("执行中", w.out_status.cget("text"))
        w.cancel_button.invoke()
        w.language_button.invoke()
        self.until(lambda: w.running is None)
        self.assertIn("Cancelled", w.out_status.cget("text"))
        self.assertEqual(self.api.calls, [("run", "cli")])
        for response, software_notice in ((TruncatedResponse("未知"), True), (str(TruncatedResponse("未知")), False)):
            self.select_target("cli")
            self.task("中文任务")
            with patch.object(self.api, "run", return_value=response):
                w.run_button.invoke()
                self.until(lambda: w.running is None)
            displayed = w.output.get("1.0", "end-1c")
            self.assertEqual(displayed, response.display(w.t) if software_notice else response)
            if software_notice:
                self.assertNotIn("已截断", displayed)

    def test_official_usage_button_only_opens_the_channel_owner(self):
        w = self.window
        claude = "https://claude.ai/settings/usage"
        github = "https://github.com/settings/billing"
        openai = "https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits"
        targets = {
            "claude-cli": claude, "claude-desktop": claude, "claude-web": claude,
            "copilot-cli": github, "copilot-desktop": github, "copilot-web": github,
            "codex-cli": openai, "codex-desktop": openai, "chatgpt-desktop": openai, "chatgpt-web": openai,
            "antigravity-cli:claude": None, "mscopilot-web": None, "ollama-cli:claude": None,
        }
        # Overlapping names force the GUI to use the entry ID for service ownership.
        self.entries = [Endpoint(id, "Claude", channel="CLI", model="Claude", available=True) for id in targets]
        w.refresh_button.invoke()
        self.until(lambda: not w.refreshing)
        w.nav["quotas"].invoke()
        with patch("ui.os.startfile") as launch, patch.object(self.root, "clipboard_clear") as clear, \
                patch.object(self.root, "clipboard_append") as copy:
            for id, url in targets.items():
                with self.subTest(id=id):
                    w.entries.selection_set(id)
                    self.until(lambda: w.manual_owner == id)
                    self.assertEqual(bool(w.usage_button.winfo_manager()), bool(url))
                    if url:
                        w.usage_button.invoke()
                        launch.assert_called_once_with(url)
                        launch.reset_mock()
                    else:
                        w.usage_button.invoke()
                        launch.assert_not_called()
            clear.assert_not_called()
            copy.assert_not_called()
        self.assertEqual(self.api.calls, [])
        self.assertEqual(w.history, [])
