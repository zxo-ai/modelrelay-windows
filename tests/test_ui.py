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
        self.workdirs = []
        self.started = threading.Event()

    def run(self, endpoint, prompt, cancel, workdir=None):
        self.calls.append(("run", endpoint.id))
        self.workdirs.append(workdir)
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
            Endpoint("cli", "Test CLI", "Fixture", "CLI", strengths=("编程",), available=True,
                     can_execute=True, model="Fixture Code 1"),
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
        if self.window.view_record is not None:
            self.window.nav["route"].invoke()
        self.window.prompt.delete("1.0", "end")
        self.window.prompt.insert("1.0", text)
        self.until(lambda: self.window.debounce is None)
        self.window.update_route()

    def select_target(self, id):
        if self.window.view_record is not None:
            self.window.nav["route"].invoke()
        if not self.window.fields.winfo_manager():
            self.window.advanced_button.invoke()
        box = self.window.target_combo
        box.current(self.window.target_ids.index(id))
        box.event_generate("<<ComboboxSelected>>")
        self.until(lambda: self.window.chosen_id == id)

    def assert_in_view(self, widget):
        self.root.update_idletasks()
        self.assertTrue(widget.winfo_viewable(), str(widget))
        x, y = widget.winfo_rootx(), widget.winfo_rooty()
        width, height = widget.winfo_width(), widget.winfo_height()
        self.assertGreater(min(width, height), 1, str(widget))
        parent = widget.master
        while parent is not None:
            left, top = parent.winfo_rootx(), parent.winfo_rooty()
            self.assertGreaterEqual(x, left - 1, str(widget))
            self.assertGreaterEqual(y, top - 1, str(widget))
            self.assertLessEqual(x + width, left + parent.winfo_width() + 1, str(widget))
            self.assertLessEqual(y + height, top + parent.winfo_height() + 1, str(widget))
            parent = parent.master

    def test_new_task_has_a_visible_composer_at_wide_and_narrow_widths(self):
        from ui import _work_area

        w = self.window
        self.assertEqual(w.language, "en")
        self.assertEqual(w.nav["route"].cget("text").strip(), "New task")
        self.assertFalse(w.recent_buttons)
        self.assertTrue(w.run_button.instate(["disabled"]))
        _, _, screen_w, screen_h, chrome_w, chrome_h = _work_area(self.root)
        wide = min(w.px(1100), screen_w - chrome_w), min(w.px(730), screen_h - chrome_h)
        narrow = min(w.px(565), wide[0]), min(w.px(470), wide[1])
        for width, height in (wide, narrow):
            with self.subTest(width=width):
                compact = width / w.scale < 780
                self.root.geometry(f"{width}x{height}")
                self.until(lambda: (self.root.winfo_width(), self.root.winfo_height(), w.rail) ==
                           (width, height, compact))
                for widget in (w.hero, w.prompt, w.run_button, w.advanced_button,
                               w.nav["route"], w.nav["quotas"], w.nav["history"], w.language_button):
                    self.assert_in_view(widget)
        prompt = "Create unit tests for this Python function."
        w.prompt.insert("1.0", prompt)
        self.until(lambda: w.run_button.instate(["!disabled"]))
        self.assertIn("Test CLI", w.choice_name.cget("text"))
        self.assertIn("Fixture Code 1", w.choice_name.cget("text"))
        self.assertIn(w.t("适合编程"), w.choice_reason.cget("text"))
        self.assertIn("72%", w.choice_reason.cget("text"))
        self.assert_in_view(w.run_button)
        self.assertEqual(self.api.calls, [])

    def test_recent_task_shows_original_answer_and_route_after_refresh(self):
        w = self.window
        question = "Write Python unit tests."
        answer = "def test_example():\n    assert True"
        self.task(question)
        with patch.object(self.api, "run", side_effect=[answer, "Second answer"]) as run:
            w.run_button.invoke()
            self.until(lambda: w.running is None)
            original = w.last_record
            self.assertEqual(w.sent_prompt.get("1.0", "end-1c"), question)
            self.assertEqual(w.output.get("1.0", "end-1c"), answer)
            model = w.sent_model.cget("text")
            reason = w.sent_reason.cget("text")
            self.assertIn("Test CLI", model)
            self.assertIn("Fixture Code 1", model)
            self.assertIn(w.t("适合编程"), reason)
            self.assertIn("72%", reason)
            w.nav["route"].invoke()
            self.assertEqual(w.prompt.get("1.0", "end-1c"), "")
            self.task("Second Python task")
            w.run_button.invoke()
            self.until(lambda: w.running is None)
            self.assertEqual(len(w.recent_buttons), 2)
            w.nav["route"].invoke()
            draft = "Unsent draft for later"
            self.task(draft)
            self.entries = [entry for entry in self.entries if entry.id != "cli"]
            w.refresh_button.invoke()
            self.until(lambda: not w.refreshing)
            w.recent_buttons[1].invoke()
            self.until(lambda: w.view_record is original)
            self.assertEqual(w.sent_prompt.get("1.0", "end-1c"), question)
            self.assertEqual(w.output.get("1.0", "end-1c"), answer)
            self.assertEqual(w.sent_model.cget("text"), model)
            self.assertEqual(w.sent_reason.cget("text"), reason)
            self.assertEqual(str(w.sent_prompt.cget("state")), "disabled")
            self.assertEqual(str(w.output.cget("state")), "disabled")
            w.nav["route"].invoke()
            self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(len(w.history), 2)

    def test_routing_options_and_unsent_draft_survive_page_and_language_changes(self):
        from ui import DOMAINS

        w = self.window
        draft = "Keep this unsent draft.\n保留这一行。"
        self.task(draft)
        self.assertFalse(w.fields.winfo_ismapped())
        w.advanced_button.invoke()
        self.assert_in_view(w.domain_combo)
        self.assert_in_view(w.target_combo)
        w.domain_combo.current(DOMAINS.index("写作"))
        w.domain_combo.event_generate("<<ComboboxSelected>>")
        self.select_target("cli")
        w.nav["quotas"].invoke()
        w.language_button.invoke()
        self.assertEqual(w.language, "zh")
        w.nav["route"].invoke()
        self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
        self.assertEqual(w.domain_combo.get(), "写作")
        self.assertEqual(w.chosen_id, "cli")
        self.assertIn("Test CLI", w.choice_name.cget("text"))
        w.language_button.invoke()
        self.assertEqual(w.domain_combo.get(), "Writing")
        self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
        self.assertEqual(self.api.calls, [])
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        w.edit_record.invoke()
        self.select_target("desktop")
        w.nav["quotas"].invoke()
        w.nav["route"].invoke()
        self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
        self.assertEqual(w.domain_combo.get(), "Writing")
        self.assertEqual(w.chosen_id, "desktop")
        self.assertEqual(self.api.calls, [("run", "cli")])

    def test_background_completion_keeps_the_selected_recent_task_on_screen(self):
        w = self.window
        self.task("First Python task")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        original = w.last_record
        entered, release = threading.Event(), threading.Event()

        def wait_for_result(_endpoint, _prompt, _cancel):
            entered.set()
            if not release.wait(8):
                raise TimeoutError("Fixture signal missing")
            return "Second result"

        with patch.object(self.api, "run", side_effect=wait_for_result) as run:
            self.task("Second Python task")
            w.run_button.invoke()
            try:
                self.until(entered.is_set)
                active = w.running
                w.recent_buttons[1].invoke()
                self.until(lambda: w.view_record is original)
                self.assertEqual(w.output.get("1.0", "end-1c"), "Fixture answer")
            finally:
                release.set()
            self.until(lambda: w.running is None)
            self.assertIs(w.view_record, original)
            self.assertEqual(w.output.get("1.0", "end-1c"), "Fixture answer")
            w.recent_buttons[0].invoke()
            self.until(lambda: w.view_record is active)
            self.assertEqual(w.output.get("1.0", "end-1c"), "Second result")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(len(w.history), 2)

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
        self.assertIn("Endpoint default model", w.sent_model.cget("text"))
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
        name = "Claude Opus 5.5 (Medium) · Antigravity"
        self.entries.append(Endpoint(endpoint_id, name, "Google", "CLI", available=True,
                                     can_execute=True, model="fixture-opaque-id"))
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
            self.assertEqual(w.sent_model.cget("text"), name)
            self.assertEqual(w.resume_output.cget("text"), "Resume Antigravity session")
            self.assertTrue(w.resume_output.winfo_manager())
            self.assertEqual(w.output.get("1.0", "end-1c"), "The provider returned an error.\n未知")
            resume.assert_not_called()
            w.resume_output.invoke()
            resume.assert_called_once_with(endpoint_id, session_id)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
            self.assertEqual(len(w.history), 1)

            w.edit_record.invoke()
            self.until(lambda: w.prompt.winfo_ismapped())
            self.assertEqual(w.prompt.get("1.0", "end-1c"), draft)
            w.run_button.invoke()
            self.until(lambda: w.running is None)
            self.assertFalse(w.resume_output.winfo_manager())
            w.recent_buttons[1].invoke()
            self.until(lambda: w.view_record is w.history[0])
            self.assertTrue(w.resume_output.winfo_ismapped())
            resume.assert_called_once_with(endpoint_id, session_id)
            w.resume_output.invoke()
            self.assertEqual(resume.call_args.args, (endpoint_id, session_id))
            self.assertEqual(resume.call_count, 2)
            w.recent_buttons[0].invoke()
            self.until(lambda: w.view_record is w.history[1])
            self.assertFalse(w.resume_output.winfo_ismapped())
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
        self.assertEqual(w.heading.cget("text"), "New task")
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

    def test_failed_agent_hands_the_task_to_the_next_and_history_survives_restart(self):
        import tkinter as tk
        from history import HistoryStore
        from ui import Window

        w = self.window
        self.entries.append(Endpoint("cli2", "Backup CLI", "Fixture", "CLI", strengths=("编程",), available=True,
                                     can_execute=True, model="Fixture Code 2"))
        w.refresh_button.invoke()
        self.until(lambda: not w.refreshing)
        self.task("Fix this Python function")
        self.assertIn("Test CLI", w.choice_name.cget("text"))
        self.assertIn("Backup CLI", w.choice_alts.cget("text"))
        self.assertTrue(w.choice_breakdown.cget("text").startswith("Score "))
        self.assert_in_view(w.choice_alts)
        with patch.object(self.api, "run", side_effect=[RuntimeError("Fixture quota exhausted"), "Fixed"]) as run:
            w.run_button.invoke()
            self.until(lambda: w.running is None)
        record = w.last_record
        self.assertEqual(run.call_count, 2)
        self.assertEqual((record.state, record.target_id), ("已完成", "cli2"))
        self.assertEqual([(a.endpoint_id, a.state) for a in record.attempts], [("cli", "失败"), ("cli2", "已完成")])
        self.assertEqual(w.output.get("1.0", "end-1c"), "Fixed")
        self.assertIn("Backup CLI", w.sent_model.cget("text"))
        self.assertTrue(w.attempts_label.cget("text").startswith("Hand-offs"))
        self.assertEqual(w.router.stats("cli")["fail"], 1)
        self.assertEqual(w.router.stats("cli2")["ok"], 1)
        self.assertNotIn("Fixture quota", (Path(self.temp.name) / "preferences.json").read_text("utf-8"))
        saved = HistoryStore(Path(self.temp.name) / "history.json").load()
        self.assertEqual([(r.task, r.result, r.target_id) for r in saved], [("Fix this Python function", "Fixed", "cli2")])

        second_root = tk.Tk()
        try:
            again = Window(second_root, Router(Path(self.temp.name) / "preferences.json",
                                               discover=lambda: self.entries.copy(), read_quotas=lambda _e: {}),
                           self.api)
            second_root.update()
            self.assertEqual(len(again.history), 1)
            self.assertEqual(len(again.recent_buttons), 1)
            again.recent_buttons[0].invoke()
            second_root.update()
            self.assertEqual(again.output.get("1.0", "end-1c"), "Fixed")
            self.assertTrue(again.attempts_label.cget("text").startswith("Hand-offs"))
        finally:
            for timer in second_root.tk.splitlist(second_root.tk.call("after", "info")):
                second_root.after_cancel(timer)
            second_root.destroy()

    def test_execute_mode_runs_in_the_chosen_folder_and_only_offers_capable_agents(self):
        w = self.window
        self.entries[0] = Endpoint("cli", "Test CLI", "Fixture", "CLI", strengths=("编程",), available=True,
                                   can_execute=True, can_act=True, model="Fixture Code 1")
        w.refresh_button.invoke()
        self.until(lambda: not w.refreshing)
        folder = Path(self.temp.name) / "project"
        folder.mkdir()
        self.task("Fix the failing unit test")
        self.assertEqual(w.mode_button.cget("text"), "Ask mode")
        with patch("ui.filedialog.askdirectory", return_value=str(Path.home())):
            w.mode_button.invoke()
        self.assertFalse(w.execute_mode)
        self.assertIn("home folder", w.notice.cget("text"))
        with patch("ui.filedialog.askdirectory", return_value=str(folder)) as ask:
            w.mode_button.invoke()
        ask.assert_called_once()
        self.assertEqual(w.notice.cget("text"), "")
        self.assertTrue(w.execute_mode)
        self.assertEqual(w.router.setting("workdir"), str(folder.resolve()))
        self.assertEqual(w.mode_button.cget("text"), "Execute mode")
        self.assert_in_view(w.mode_note)
        self.assertIn(str(folder.resolve()), w.mode_note.cget("text"))
        self.select_target("desktop")
        self.assertTrue(w.run_button.instate(["disabled"]))
        self.assertIn("No execute mode", w.choice_reason.cget("text"))
        self.select_target("")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        self.assertEqual(self.api.workdirs, [folder.resolve()])
        self.assertEqual((w.last_record.mode, w.last_record.workdir), ("执行", str(folder.resolve())))
        self.assertIn("Execute mode", w.out_status.cget("text"))
        self.assertFalse(w.mode_note.winfo_ismapped())
        w.nav["route"].invoke()
        self.until(lambda: w.mode_note.winfo_ismapped())
        w.mode_button.invoke()
        self.assertFalse(w.execute_mode)
        self.assertFalse(w.mode_note.winfo_ismapped())
        folder.rmdir()
        with patch("ui.filedialog.askdirectory", return_value="") as ask:
            w.mode_button.invoke()
        ask.assert_called_once()
        self.assertFalse(w.execute_mode)
        self.task("Explain this Python error")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        self.assertEqual(self.api.workdirs, [folder.resolve(), None])

    def test_options_persist_and_history_can_be_cleared(self):
        w = self.window
        path = Path(self.temp.name) / "history.json"
        self.task("python code")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        self.assertTrue(path.exists())
        w.advanced_button.invoke()
        w.option_vars["auto_fallback"].set(False)
        w._option_changed("auto_fallback")
        self.assertFalse(Router(Path(self.temp.name) / "preferences.json").setting("auto_fallback"))
        w.nav["history"].invoke()
        with patch("ui.messagebox.askyesno", return_value=False):
            w.clear_history.invoke()
        self.assertEqual(len(w.history), 1)
        with patch("ui.messagebox.askyesno", return_value=True):
            w.clear_history.invoke()
        self.assertEqual(w.history, [])
        self.assertFalse(path.exists())
        self.assertEqual(w.recent_buttons, [])
        self.until(lambda: w.empty_history.winfo_ismapped())
        w.option_vars["save_history"].set(False)
        w._option_changed("save_history")
        self.task("python code again")
        w.run_button.invoke()
        self.until(lambda: w.running is None)
        self.assertEqual(len(w.history), 1)
        self.assertFalse(path.exists())
        w.language_button.invoke()
        self.assertEqual(w.mode_button.cget("text"), "问答模式")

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
