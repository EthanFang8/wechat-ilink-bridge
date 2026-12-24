import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import bridge


class OutboxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.pending = root / "outbox" / "pending"
        self.sent = root / "outbox" / "sent"
        self.pending.mkdir(parents=True)
        self.session = {"ilink_user_id": "owner"}
        self.send = Mock(return_value={"ret": 0})
        patches = patch.multiple(
            bridge,
            STATE_DIR=root / "state",
            INBOX_DIR=root / "inbox",
            OUTBOX_PENDING=self.pending,
            OUTBOX_SENT=self.sent,
            PID_FILE=root / "state" / "serve.pid",
            CONTEXT_FILE=root / "state" / "context.json",
            load_session=Mock(return_value=self.session),
            send_message=self.send,
            notify=Mock(),
            signal=Mock(),
            log=Mock(),
        )
        patches.start()
        self.addCleanup(patches.stop)

    def run_outbox(self, after_first_scan=None):
        # 发件循环定义在 serve_loop 内。同步执行它，跳过收件线程和真实等待。
        def make_thread(*, target, name, daemon):
            thread = Mock()
            if name == "outbox":
                thread.start.side_effect = target
            return thread

        stop = threading.Event()

        def end_scan(timeout):
            nonlocal after_first_scan
            if after_first_scan is not None:
                after_first_scan()
                after_first_scan = None
            else:
                stop.set()

        with patch.object(bridge, "threading") as threads, patch.object(bridge, "time") as clock:
            threads.Thread.side_effect = make_thread
            threads.Event.return_value = stop
            stop.wait = end_scan
            clock.sleep.side_effect = AssertionError("发件循环未正常结束")
            self.assertEqual(bridge.serve_loop(None), 0)

    def test_send_and_archive(self):
        payload = {"to_user_id": "recipient", "text": "你好", "context_token": "ctx"}
        reply = self.pending / "reply.json"
        reply.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        original = reply.read_bytes()

        self.run_outbox()

        self.send.assert_called_once_with(self.session, "recipient", "你好", "ctx")
        self.assertFalse(reply.exists())
        self.assertEqual((self.sent / reply.name).read_bytes(), original)

    def test_failed_send_stays_pending(self):
        reply = self.pending / "retry.json"
        reply.write_text('{"text":"retry"}', encoding="utf-8")
        self.send.side_effect = TimeoutError()

        self.run_outbox()

        self.send.assert_called_once_with(self.session, "owner", "retry", None)
        self.assertTrue(reply.is_file())
        self.assertEqual(list(self.sent.iterdir()), [])

    def test_bad_files_do_not_block_next_reply(self):
        invalid = {
            "array": "[1]",
            "string": '"hello"',
            "number": "42",
            "boolean": "true",
            "null": "null",
            "syntax": '{"text":',
            "empty": "",
            "object": "{}",
        }
        for name, content in invalid.items():
            path = self.pending / f"{name}.json"
            path.write_text(content, encoding="utf-8")
            os.utime(path, (100, 100))
        reply = self.pending / "valid.json"
        reply.write_text('{"text":"next"}', encoding="utf-8")
        os.utime(reply, (200, 200))

        self.run_outbox()

        self.send.assert_called_once_with(self.session, "owner", "next", None)
        self.assertEqual(list(self.pending.iterdir()), [])
        self.assertTrue((self.sent / reply.name).is_file())
        for name, content in invalid.items():
            with self.subTest(name=name):
                bad = self.sent / f"{name}.json.bad"
                self.assertEqual(bad.read_text(encoding="utf-8"), content)

    def test_next_scan_sends_only_new_reply(self):
        (self.pending / "first.json").write_text('{"text":"first"}', encoding="utf-8")

        def enqueue_second():
            self.assertTrue((self.sent / "first.json").is_file())
            (self.pending / "second.json").write_text('{"text":"second"}', encoding="utf-8")

        self.run_outbox(after_first_scan=enqueue_second)

        self.assertEqual(self.send.call_args_list, [
            call(self.session, "owner", "first", None),
            call(self.session, "owner", "second", None),
        ])
        self.assertTrue((self.sent / "second.json").is_file())
