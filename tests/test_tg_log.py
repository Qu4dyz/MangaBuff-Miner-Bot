import io
import logging
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import tg_log


def reply(status=200, updates=()):
    return Mock(status_code=status, json=lambda: {'result': list(updates)})


def message(uid, chat, text):
    return {'update_id': uid, 'message': {'chat': {'id': chat}, 'text': text}}


class LogCommandTests(unittest.TestCase):
    def test_only_the_owner_gets_the_log_once(self):
        with patch('tg_log._send_log') as send, patch('tg_log.requests.get') as get:
            get.return_value = reply(updates=[message(5, 999, '/log'), message(6, 42, 'привет'), message(7, 42, '/login')])
            self.assertEqual(tg_log.poll_once(Mock(), 't', '42', 0), 8)
            send.assert_not_called()
            get.return_value = reply(updates=[message(8, 42, '/log@my_bot'), message(9, 42, '/log')])
            self.assertEqual(tg_log.poll_once(Mock(), 't', '42', 8), 10)
            send.assert_called_once()

    def test_the_owner_switches_the_fair(self):
        saved, notifier = {}, Mock()
        with patch('tg_log.DataManager.set_setting', side_effect=saved.__setitem__), \
                patch('tg_log.DataManager.get_setting', side_effect=saved.get), \
                patch('tg_log._send_log') as send, patch('tg_log.requests.get') as get:
            get.return_value = reply(updates=[message(1, 999, '/fair_on'), message(2, 42, '/fair'), {'update_id': 3}])
            self.assertEqual(tg_log.poll_once(notifier, 't', '42', 0), 4)
            self.assertEqual(saved, {})  # a stranger and an unknown command change nothing
            notifier.send_message.assert_not_called()
            get.return_value = reply(updates=[message(4, 42, '/fair_on@my_bot')])
            tg_log.poll_once(notifier, 't', '42', 4)
            self.assertEqual(saved, {'newyear_event_enabled': True})
            self.assertIn('включены', notifier.send_message.call_args.args[0])
            get.return_value = reply(updates=[message(5, 42, '/fair_on'), message(6, 42, '/fair_off')])
            tg_log.poll_once(notifier, 't', '42', 5)
            self.assertEqual(saved, {'newyear_event_enabled': False})
            send.assert_not_called()

    def test_an_unsaved_switch_is_not_confirmed(self):
        notifier = Mock()
        with patch('tg_log.DataManager.set_setting'), patch('tg_log.DataManager.get_setting', return_value=True):
            tg_log._switch_fair(notifier, False)
        self.assertIn('Не получилось', notifier.send_message.call_args.args[0])

    def test_it_gives_way_to_another_program(self):
        with patch('tg_log.requests.get', return_value=reply(409)):
            self.assertIsNone(tg_log.poll_once(Mock(), 't', '42', 3))

    def test_the_file_holds_console_lines_without_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = logging.getLogger('test.tg_log')
            logger.setLevel(logging.INFO)
            logger.propagate = False
            handler = logging.FileHandler(pathlib.Path(folder) / 'buffy.log', encoding='utf-8')
            logger.addHandler(handler)
            console = io.StringIO()
            notifier = Mock()
            notifier._post.return_value = Mock(status_code=200)
            try:
                print('Matchmaking transient, вход me@mail.ru hunter22', file=tg_log._Tee(console, logger))
                with patch('tg_log.BASE_DIR', folder), patch('tg_log._file_log', return_value=logger), \
                        patch.dict('os.environ', {'MANGA_PASSWORD': 'hunter22'}):
                    tg_log._send_log(notifier, 't', '42')
            finally:
                logger.removeHandler(handler)
                handler.close()
            sent = notifier._post.call_args.kwargs['files']['document'][1].decode('utf-8')
            self.assertIn('hunter22', console.getvalue())
            self.assertIn('Matchmaking transient', sent)
            self.assertNotIn('hunter22', sent)
            self.assertNotIn('me@mail.ru', sent)

    def test_a_full_disk_does_not_break_the_console(self):
        logger = logging.getLogger('test.tg_log.full')
        logger.propagate = False
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(Mock(write=Mock(side_effect=OSError('disk full'))))
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        out, err = io.StringIO(), io.StringIO()
        notifier = Mock(get_credentials=Mock(return_value=('t', '42', True)))
        with patch('tg_log._file_log', return_value=logger), patch('tg_log.get_notifier', return_value=notifier), \
                patch('tg_log.threading.Thread'), patch.dict('os.environ', {'TG_LOG_COMMAND': '1'}), \
                patch('sys.stdout', out), patch('sys.stderr', err):
            self.assertTrue(tg_log.start())
            print('жив')
        self.assertIn('жив', out.getvalue())

    def test_off_by_default(self):
        with patch.dict('os.environ', {'TG_LOG_COMMAND': ''}), patch('tg_log.threading.Thread') as thread:
            self.assertFalse(tg_log.start())
        thread.assert_not_called()


if __name__ == '__main__':
    unittest.main()
