"""Update news: no real settings, Telegram or GitHub."""
import re
import unittest
from unittest.mock import Mock, patch

import whats_new as w
from buffy import __version__

NEWS = [("3.0.0", ["three"]), ("2.0.0", ["two"]), ("1.0.0", ["one"])]


class WhatsNewTests(unittest.TestCase):
    def setUp(self):
        self.settings = {}
        self.telegram = Mock()
        self.telegram.can_send.return_value = True
        self.telegram.send_message.return_value = (True, "OK")
        self.log = Mock()
        for p in (patch("whats_new.DataManager.get_setting", side_effect=lambda k, d=None: self.settings.get(k, d)),
                  patch("whats_new.DataManager.set_setting", side_effect=self.settings.__setitem__),
                  patch.object(w, "NEWS", NEWS), patch.object(w, "__version__", "2.0.0")):
            p.start()
            self.addCleanup(p.stop)

    def versions(self):
        return [n["version"] for n in w.unseen()]

    def test_every_skipped_version_is_listed(self):
        self.assertEqual(self.versions(), ["2.0.0"])       # updated from a version without this feature
        self.settings[w.SEEN] = "0.9.0"
        self.assertEqual(self.versions(), ["2.0.0", "1.0.0"])  # never a version that is not installed
        self.settings[w.SEEN] = "2.0.0"
        self.assertEqual(self.versions(), [])

    def test_told_once(self):
        w.tell_update(self.telegram, self.log)
        w.tell_update(self.telegram, self.log)
        self.telegram.send_message.assert_called_once()
        self.assertIn("two", self.log.call_args.args[0])

    def test_failed_telegram_is_tried_again(self):
        self.telegram.send_message.return_value = (False, "HTTP 500")
        w.tell_update(self.telegram, self.log)
        self.assertNotIn(w.SEEN, self.settings)

    def test_without_telegram_the_log_is_enough(self):
        self.telegram.can_send.return_value = False
        w.tell_update(self.telegram, self.log)
        self.telegram.send_message.assert_not_called()
        self.assertEqual(self.settings[w.SEEN], "2.0.0")

    def test_new_release_is_told_once(self):
        with patch.object(w, "fetch_latest", return_value={"version": "99.0.0", "page": "https://x/99"}):
            w.tell_new_version(self.telegram, self.log)
            w.tell_new_version(self.telegram, self.log)
        self.telegram.send_message.assert_called_once()
        self.assertIn("99.0.0", self.telegram.send_message.call_args.args[0])

    def test_nothing_newer_is_silent(self):
        for latest in (None, {"version": "1.0.0", "page": ""}):
            with patch.object(w, "fetch_latest", return_value=latest):
                w.tell_new_version(self.telegram, self.log)
        self.telegram.send_message.assert_not_called()

    def test_first_run_has_no_news(self):
        with patch("whats_new.threading.Thread"):
            w.start(self.telegram, True, self.log)
        self.assertEqual(self.versions(), [])


class NewsTextTests(unittest.TestCase):
    def test_current_version_has_a_short_plain_text(self):
        self.assertIn(__version__, [v for v, _ in w.NEWS])  # a release without its text must not go out
        for version, lines in w.NEWS:
            self.assertLessEqual(len(lines), 5, version)
            for line in lines:
                self.assertLessEqual(len(line), 120, line)
                self.assertIsNone(re.search("[\U0001F000-\U0001FFFF\u2600-\u27BF]", line), line)


if __name__ == "__main__":
    unittest.main()
