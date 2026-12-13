import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import app


class HidTests(unittest.TestCase):
    def setUp(self):
        path = Path(app.__file__).parent / 'device' / 'mchose-g3.json'
        p = self.profile = app.load_profile(str(path))
        info = app.DeviceInfo('test', p.kind, p.vid, 123, b'test', p.name,
                              p.usage_page, p.usage, p)
        self.device = app.ProfileDevice(info)
        self.device.dev = Mock()

    def test_pid_priority_and_fallback(self):
        p = self.profile
        exact = replace(p, pids=(456, 123))
        with patch.object(app, 'PROFILES', [p, exact]):
            self.assertIs(app.match_profile(p.vid, 123, p.usage_page, p.usage), exact)
            self.assertIs(app.match_profile(p.vid, 789, p.usage_page, p.usage), p)
            self.assertIsNone(app.match_profile(p.vid, 123, p.usage_page, 0))

    def test_short_packet_skipped_before_valid_response(self):
        for alive, offline in [((12, 11), ()), ((), (12, 93))]:
            with self.subTest(alive=alive, offline=offline):
                self.device.p = replace(self.profile, alive_if=alive, offline_if=offline)
                self.device.dev.read.side_effect = [
                    [0xAA, 0x30, 0, 0, 0, 0, 0, 0, 88, 0],
                    [0xAA, 0x30, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 11],
                ]
                rd = self.device.poll_forced()
                self.assertTrue(rd.connected)
                self.assertEqual(rd.level, 0)

    def test_mchose_link_states(self):
        for state, online in [(0x0B, True), (0x72, True), (0x5D, False)]:
            with self.subTest(state=state):
                self.device.dev.read.return_value = [0xAA, 0x30, 0, state, 0, 0, 0, 0, 50, 0]
                self.assertEqual(self.device.poll_forced().connected, online)

    @patch.object(app.hid, 'device')
    def test_reopen_after_two_timeouts(self, hid_device):
        stale = self.device.dev
        with patch.object(self.device, '_read_match', return_value=None):
            self.assertFalse(self.device.poll_forced().connected)
        self.assertEqual(stale.write.call_count, 2)
        stale.close.assert_called_once()
        hid_device.return_value.read.return_value = [0xAA, 0x30, 0, 11, 0, 0, 0, 0, 65, 0]
        self.assertEqual(self.device.poll_forced().level, 65)
        hid_device.return_value.open_path.assert_called_once_with(b'test')


class TrayTests(unittest.TestCase):
    @patch.object(app.tray_win32, 'Shell_NotifyIcon', side_effect=[False, True])
    def test_rejected_icon_can_be_retried(self, notify):
        icon = Mock(_hwnd=1, _icon_handle=1, title='test', visible=False)
        with self.assertRaises(OSError):
            app.TrayIcon._show(icon)
        app.TrayIcon._show(icon)
        self.assertEqual(notify.call_count, 2)

    @patch.object(app.tray_win32, 'CreateWindowEx', return_value=42)
    @patch.object(app.tray_win32, 'ChangeWindowMessageFilterEx', side_effect=PermissionError)
    def test_optional_filter_denied_keeps_window(self, change_filter, create):
        self.assertEqual(app.TrayIcon._create_window(Mock(), 1), 42)
        create.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            app.TrayIcon._create_window(Mock(), 1)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        # Skip Windows registration, device discovery and UI initialization.
        a = self.app = app.App.__new__(app.App)
        a.cfg = dict(app.DEFAULTS)
        a.lock = threading.Lock()
        a.rebuild_devices = Mock()
        a.icon = a.settings_dialog = None
        a.startup_reported = True
        a.mute_alerts = False
        a.alert_png = ''
        self.event = threading.Event()
        a._devices = [Mock(key='test', _evt=self.event)]
        a.readings = {'test': app.Reading(connected=True, level=10)}
        a.alert_sent = {'test': time.time()}
        a._alert_attempts = {'test': object()}

    @patch.object(app, 'show_toast')
    def test_interval_change_wakes_worker_without_resetting_cooldown(self, toast):
        a = self.app
        attempt = a._alert_attempts['test']
        a.cfg['interval_sec'] = 30
        a.on_config_changed(old_threshold=20, old_interval=60)
        self.assertTrue(self.event.is_set())
        a._maybe_alert(a._devices[0], a.readings['test'])
        toast.assert_not_called()
        self.assertIs(a._alert_attempts['test'], attempt)

    @patch.object(app, 'save_config', return_value=True)
    @patch.object(app, 'show_toast')
    def test_tray_rechecks_only_on_changed_threshold(self, toast, save):
        self.app.set_threshold(20)
        toast.assert_not_called()
        self.app.readings['test'].level = 25
        self.app.set_threshold(30)
        toast.assert_called_once()
