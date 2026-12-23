import gzip
import io
import json
import math
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from notifier import phone
from notifier.cloud import LocalState, fresh_state, run_loop
from notifier.core import JsonHttp, ServiceError
from test_cloud import FakeClock, MemoryState
from test_core import AT, TEMP_ROOT, cinemas, sample

TOKEN = "123456:" + "x" * 30


class PhoneCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "home"
        for redirect in (redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)


class RefusedAccessTests(unittest.TestCase):
    def post(self, code, form):
        http = JsonHttp()
        error = urllib.error.HTTPError("https://example.test", code, "", {}, io.BytesIO(b"{}"))
        self.addCleanup(error.close)
        http.opener = Mock(open=Mock(side_effect=error))
        with self.assertRaises(ServiceError) as caught:
            http.post("https://example.test", {}, form=form)
        return caught.exception

    def test_site_refusal_is_named_and_waits_long(self):
        error = self.post(403, True)
        self.assertIn("접속을 거부", str(error))
        self.assertEqual(error.retry_after, 1800)

    def test_other_errors_and_telegram_keep_short_retry(self):
        self.assertEqual(self.post(500, True).retry_after, 60)
        self.assertEqual(self.post(403, False).retry_after, 60)


class CompressedResponseTests(unittest.TestCase):
    def post(self, body, encoding, form=True):
        http = JsonHttp()
        response = MagicMock()
        response.__enter__.return_value = opened = io.BytesIO(body)
        opened.headers = {"Content-Encoding": encoding} if encoding else {}
        http.opener = Mock(open=Mock(return_value=response))
        try:
            return http.post("https://example.test", {}, form=form)
        finally:
            self.request = http.opener.open.call_args.args[0]

    def test_site_answers_are_requested_and_read_compressed(self):
        body = json.dumps({"영화": "값"}).encode()
        self.assertEqual(self.post(gzip.compress(body), "gzip"), {"영화": "값"})
        self.assertEqual(self.request.get_header("Accept-encoding"), "gzip")
        self.assertEqual(self.post(body, None), {"영화": "값"})

    def test_telegram_requests_stay_plain(self):
        self.assertEqual(self.post(b'{"ok": true}', None, form=False), {"ok": True})
        self.assertIsNone(self.request.get_header("Accept-encoding"))

    def test_answer_cut_off_midway_is_a_connection_error(self):
        body = gzip.compress(json.dumps({"rows": list(range(2000))}).encode())
        with self.assertRaisesRegex(ServiceError, "인터넷 연결"):
            self.post(body[:len(body) // 2], "gzip")


class PhoneLoopTests(PhoneCase):
    def setUp(self):
        super().setUp()
        for p in (patch("notifier.cloud.now_kst", return_value=AT),
                  patch("notifier.core.now_kst", return_value=AT)):
            p.start()
            self.addCleanup(p.stop)
        self.client = Mock()
        self.client.cinemas.return_value = cinemas()
        self.client.events.return_value = [{"EventID": 1}]
        self.client.event_rows.return_value = [{**sample(), "PlayDate": sample()["PlayDt"]}]
        self.client.schedule.return_value = [sample()]
        self.telegram, self.clock, self.backend = Mock(), FakeClock(), MemoryState()

    def loop(self, seconds):
        health = phone.PhoneHealth(self.telegram, clock=self.clock)
        options = {**phone.LOOP, "sweep_count": 0}
        return run_loop(self.client, self.backend, self.telegram, deadline=seconds, report=health,
                        send_delay=0, clock=self.clock, sleep=self.clock.sleep, **options)

    def texts(self):
        return [call.args[0] for call in self.telegram.send.call_args_list]

    def test_refusal_backs_off_alerts_once_and_reports_recovery(self):
        refused = ServiceError("롯데시네마가 접속을 거부했습니다 (HTTP 403).", 1800)
        self.client.events.side_effect = [refused] * 4 + [[{"EventID": 1}]] * 2
        result = self.loop(1800 * 4 + 600)
        self.assertEqual(self.clock.sleeps, [1800] * 4 + [300] * 2)
        self.assertEqual((result["cycles"], result["aborted"]), (6, False))
        self.assertEqual(len(self.texts()), 2)
        self.assertIn("접속을 거부", self.texts()[0])
        self.assertIn("정상으로 돌아왔습니다", self.texts()[1])

    def test_short_trouble_is_not_reported(self):
        self.client.events.side_effect = [ServiceError("down"), ServiceError("down"), [{"EventID": 1}]]
        self.loop(900)
        self.assertEqual(self.texts(), [])

    def test_every_schedule_failing_is_reported(self):
        self.client.schedule.side_effect = ServiceError("상영시간표 구조가 바뀌었습니다.")
        self.loop(1500)
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("구조가 바뀌었습니다", self.texts()[0])

    def test_alert_is_retried_while_offline(self):
        self.client.events.side_effect = ServiceError("down")
        self.telegram.send.side_effect = [ServiceError("offline"), None]
        self.loop(1800)
        self.assertEqual(self.telegram.send.call_count, 2)

    def test_opening_alert_reaches_phone(self):
        self.backend.data["initialized"] = True
        self.loop(600)
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("예매 가능", self.texts()[0])


class SetupTests(PhoneCase):
    def setUp(self):
        super().setUp()
        self.bot = Mock()
        self.bot.chats.side_effect = [{}, {"77": "나"}]
        for p in (patch("notifier.phone.Telegram", return_value=self.bot),
                  patch("notifier.phone.LotteClient", return_value=Mock(cinemas=Mock(return_value=cinemas()))),
                  patch.dict(os.environ, {"PREFIX": ""})):
            p.start()
            self.addCleanup(p.stop)

    def answers(self, *values):
        return Mock(side_effect=values)

    def test_setup_waits_for_start_message_and_saves(self):
        result = phone.setup(self.home, self.answers(TOKEN, "", "", "n"))
        self.assertEqual(result, (TOKEN, "77"))
        self.assertEqual(phone.load_config(self.home), (TOKEN, "77"))
        self.assertFalse(LocalState(self.home / "state.json").load()["initialized"])
        self.bot.send.assert_called_once()

    def test_bad_token_is_asked_again(self):
        self.bot.call.side_effect = [ServiceError("HTTP 401"), {}]
        self.assertEqual(phone.connect(self.answers("wrong", TOKEN, "", "")), (TOKEN, "77"))

    def test_choose_between_several_chats(self):
        self.bot.chats.side_effect = None
        self.bot.chats.return_value = {"77": "나", "-5": "모임"}
        self.assertEqual(phone.connect(self.answers(TOKEN, "", "9", "", "2")), (TOKEN, "-5"))

    def test_missed_openings_use_github_record(self):
        saved = {**fresh_state(), "initialized": True, "alerted": True}
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(saved).encode()
        with patch("notifier.phone.urllib.request.urlopen", return_value=response):
            phone.setup(self.home, self.answers(TOKEN, "", "", "네"))
        state = LocalState(self.home / "state.json").load()
        self.assertEqual((state["initialized"], state["alerted"]), (True, False))

    def test_second_setup_keeps_history(self):
        LocalState(self.home / "state.json").save({**fresh_state(), "initialized": True})
        phone.setup(self.home, self.answers(TOKEN, "", ""))
        self.assertTrue(LocalState(self.home / "state.json").load()["initialized"])

    def test_refused_site_stops_setup_without_saving(self):
        with patch("notifier.phone.LotteClient") as client:
            client.return_value.cinemas.side_effect = ServiceError("롯데시네마가 접속을 거부했습니다 (HTTP 403).")
            with self.assertRaises(ServiceError):
                phone.setup(self.home, self.answers(TOKEN, "", ""))
        self.assertIsNone(phone.load_config(self.home))

    def test_autostart_is_added_once_and_keeps_existing_lines(self):
        self.home.mkdir()
        bashrc = self.home / ".bashrc"
        bashrc.write_text("alias ll='ls -l'\n", encoding="utf-8")
        with patch.dict(os.environ, {"PREFIX": "/data/data/com.termux/files/usr"}):
            phone.autostart(self.home)
            phone.autostart(self.home)
        text = bashrc.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("alias ll"))
        self.assertEqual(text.count("notifier.phone"), 1)
        script = (self.home / ".termux" / "boot" / "lotte-notifier").read_bytes()
        self.assertTrue(script.startswith(b"#!/data/data/com.termux/files/usr/bin/sh\n"))
        self.assertEqual(script.count(b"python -m notifier.phone"), 1)
        self.assertNotIn(b"\r", script)

    def test_autostart_is_only_asked_in_termux(self):
        with (patch.dict(os.environ, {"PREFIX": "/data/data/com.termux/files/usr"}),
              patch("notifier.phone.autostart") as autostart):
            phone.setup(self.home, self.answers(TOKEN, "", "", "n", "y"))
        autostart.assert_called_once()

    def test_autostart_option_outside_termux_changes_nothing(self):
        with patch("notifier.phone.autostart") as autostart:
            self.assertEqual(phone.main(["--autostart"]), 1)
        autostart.assert_not_called()

    def test_damaged_config_is_reported(self):
        self.home.mkdir()
        (self.home / "config.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ServiceError):
            phone.load_config(self.home)


class WatchTests(PhoneCase):
    def setUp(self):
        super().setUp()
        self.bot = Mock()
        p = patch("notifier.phone.Telegram", return_value=self.bot)
        p.start()
        self.addCleanup(p.stop)

    def test_restarts_after_unexpected_error_and_stops_on_ctrl_c(self):
        loop, sleep = Mock(side_effect=[OSError("disk"), KeyboardInterrupt()]), Mock()
        self.assertEqual(phone.watch(self.home, TOKEN, "77", loop, sleep), 0)
        sleep.assert_called_once_with(60)
        self.assertEqual(loop.call_args.kwargs["deadline"], math.inf)
        self.assertEqual(loop.call_args.kwargs["interval"], 300)

    def test_damaged_record_stops_and_tells(self):
        loop = Mock(side_effect=ServiceError("감시 기록이 손상되었습니다."))
        self.assertEqual(phone.watch(self.home, TOKEN, "77", loop, Mock()), 1)
        self.assertIn("감시가 멈췄습니다", self.bot.send.call_args.args[0])

    def test_second_copy_steps_aside_and_shows_last_status(self):
        self.home.mkdir()
        health = phone.PhoneHealth(self.bot, status=self.home / "status.txt")
        health("", Mock(counts={"events": 3, "sent": 1, "prep": 0}, state=Mock(data=fresh_state())))
        shown = io.StringIO()
        with (patch("notifier.phone.lock", return_value=None), patch("notifier.phone.HOME", self.home),
              patch("notifier.phone.watch") as watch, redirect_stdout(shown)):
            self.assertEqual(phone.main([]), 0)
        watch.assert_not_called()
        self.assertIn("확인 완료 · 공지 3건 · 보낸 알림 1건", shown.getvalue())


if __name__ == "__main__":
    unittest.main()
