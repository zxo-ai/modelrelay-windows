"""Recent tasks saved on this computer."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dispatcher import Attempt
from history import LIMIT, HistoryStore, Record
from providers import TruncatedResponse


def record(i, **extra):
    fields = {"state": "已完成", "result": f"答复 {i}", "date": "2026-12-08", **extra}
    return Record("Agent", "a-cli", "CLI", f"任务 {i}\n第二行", "自动识别", "10:00:00", **fields)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = HistoryStore(Path(self.temp.name) / "deep" / "history.json")

    def test_round_trip_keeps_answers_attempts_and_truncation(self):
        first = record(1, mode="执行", workdir="D:/proj",
                       attempts=[Attempt("x", "X", "", "失败", "quota", 2.0), Attempt("a-cli", "Agent", "", "已完成")])
        second = record(2, result=TruncatedResponse("很长的回答"), conversation_id="conv")
        self.store.save([first, second])
        loaded = self.store.load()
        self.assertEqual([r.task for r in loaded], [first.task, second.task])
        self.assertEqual(loaded[0].mode, "执行")
        self.assertEqual(loaded[0].workdir, "D:/proj")
        self.assertEqual([a.state for a in loaded[0].attempts], ["失败", "已完成"])
        self.assertIsInstance(loaded[1].result, TruncatedResponse)
        self.assertEqual(loaded[1].result, second.result)
        self.assertEqual(loaded[1].conversation_id, "conv")

    def test_running_tasks_reload_as_interrupted_and_bad_entries_are_skipped(self):
        self.store.save([record(1, state="执行中"), record(2)])
        data = json.loads(self.store.path.read_text("utf-8"))
        data["tasks"].insert(0, {"task": ""})
        data["tasks"].append("not a record")
        self.store.path.write_text(json.dumps(data), encoding="utf-8")
        loaded = self.store.load()
        self.assertEqual([r.state for r in loaded], ["已中断", "已完成"])

    def test_limit_corrupt_file_and_clear(self):
        self.store.save([record(i) for i in range(LIMIT + 25)])
        loaded = self.store.load()
        self.assertEqual(len(loaded), LIMIT)
        self.assertEqual(loaded[-1].task, record(LIMIT + 24).task)
        self.store.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.store.load(), [])
        self.store.clear()
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.store.load(), [])
        self.assertEqual(list(self.store.path.parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
