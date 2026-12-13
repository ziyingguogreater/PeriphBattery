import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import app


class FeatureTests(unittest.TestCase):
    def test_settings_round_trip_and_cancel_reset(self):
        with tempfile.TemporaryDirectory(dir=Path(app.__file__).parent) as folder:
            cfg = Path(folder) / 'config.json'
            with patch.object(app, 'CFG_PATH', str(cfg)):
                self.assertTrue(app.save_config(dict(app.DEFAULTS, low_threshold=37)))
                self.assertEqual(app.load_config()['low_threshold'], 37)
                cfg.write_text('{', encoding='utf-8')
                with patch.object(app, 'ask_yes_no', return_value=False), self.assertRaises(SystemExit):
                    app.load_config()
                self.assertEqual(cfg.read_text(encoding='utf-8'), '{')

    def test_autostart_enable_disable(self):
        import winreg
        with patch.object(winreg, 'OpenKey'), patch.object(winreg, 'CloseKey'), \
                patch.object(winreg, 'SetValueEx') as write, patch.object(winreg, 'DeleteValue') as remove:
            self.assertTrue(app.apply_autostart(True))
            self.assertIn(app.AUTOSTART_FLAG, write.call_args.args[-1])
            self.assertTrue(app.apply_autostart(False))
            self.assertEqual(remove.call_args.args[1], app.APP_ID)

    @patch.object(app, 'bt_snapshot')
    @patch.object(app.hid, 'enumerate')
    def test_identical_devices_and_bluetooth_disconnect(self, enum, bt):
        p = app.load_profile(str(Path(app.__file__).parent / 'device' / 'mchose-g3.json'))
        enum.return_value = [dict(vendor_id=p.vid, product_id=123, usage_page=p.usage_page,
                                  usage=p.usage, path=path, product_string='G3') for path in (b'a', b'b')]
        bt.return_value = [dict(key='bt1', name='other', container='a'),
                           dict(key='bt2', name='G3', container='c'),
                           dict(key='bt3', name='alias', container='c')]
        with patch.object(app, 'PROFILES', [p]), patch.object(app, '_hid_container', side_effect=bytes.decode):
            items = app.scan_devices()
            self.assertEqual(len({i.key for i in items}), 3)
            self.assertEqual([i.key for i in items if i.kind == 'bt'], ['bt2'])
            bt.return_value = []
            self.assertEqual([i.path for i in app.scan_devices()], [b'a', b'b'])

    def test_activation_routes(self):
        a = Mock(notify_ok=False)
        with patch.object(app, 'PROFILES', []), patch.dict(app._BT_CACHE, items=[]):
            app.App.on_activate(a)
            a.open_profiles_window.assert_called_once()
        with patch.object(app, 'PROFILES', [Mock()]):
            app.App.on_activate(a)
            a.open_notify_settings.assert_called_once()
            a.notify_ok = True
            app.App.on_activate(a)
            a.open_settings.assert_called_once()


class DeviceIdentityTests(unittest.TestCase):
    def setUp(self):
        p = app.load_profile(str(Path(app.__file__).parent / 'device' / 'mchose-g3.json'))
        self.rows = [dict(vendor_id=p.vid, product_id=123, usage_page=p.usage_page,
                          usage=p.usage, path=s.encode(), serial_number=s) for s in ('A', 'B')]
        for target in (patch.object(app, 'PROFILES', [p]), patch.object(app, 'bt_snapshot', return_value=[]),
                       patch.object(app.hid, 'enumerate', return_value=self.rows),
                       patch.object(app, 'save_config', return_value=True)):
            target.start()
            self.addCleanup(target.stop)
        a = self.a = app.App.__new__(app.App)
        a._devices, a._all_infos, a.readings = [], [], {}
        a.lock, a._rebuild_lock = threading.Lock(), threading.RLock()
        a._start_worker, a._refresh_menu = Mock(), Mock()
        a.cfg = {'device_settings': {}}

    def test_migration_and_reverse_order(self):
        a = self.a
        legacy = app.scan_devices()
        settings = a.cfg['device_settings']
        settings[legacy[0].legacy_key] = {'enabled': False}
        settings[legacy[1].legacy_key] = {'mode': 'wired'}
        a.rebuild_devices()
        original, = a._devices
        self.assertEqual((original.info.path, original.force_mode), (b'B', 'wired'))
        self.rows.reverse()
        a.rebuild_devices()
        self.assertEqual(a._devices, [original])
        self.assertEqual(set(settings), {i.key for i in legacy})
        a._all_infos = []  # 新进程没有上一轮枚举记录
        a.rebuild_devices()
        self.assertEqual(a._devices, [original])

    def test_late_second_device_after_migration(self):
        first, second = app.scan_devices()
        settings = self.a.cfg['device_settings']
        settings[first.legacy_key] = {'enabled': False}
        settings[second.legacy_key] = {'mode': 'wired'}
        later = self.rows.pop()
        self.a.rescan_devices()
        self.rows.insert(0, later)
        self.a.rescan_devices()
        self.assertEqual(settings[second.key]['mode'], 'wired')
        self.assertFalse(settings[first.key]['enabled'])

    def test_move_port_retires_old_worker_and_drops_late_read(self):
        a = self.a
        a.rebuild_devices()
        old, other = a._devices
        old._evt = threading.Event()
        a.readings[old.key] = app.Reading(True, 12)
        self.rows[0]['path'] = b'new-port'
        a.rebuild_devices()
        current, sibling = a._devices
        self.assertIs(sibling, other)
        self.assertEqual(current.key, old.key)
        self.assertTrue(old.retired and old._evt.is_set())
        self.assertNotIn(old.key, a.readings)
        a.readings[current.key] = app.Reading(True, 88)
        old.poll_forced = Mock(return_value=app.Reading(True, 4))
        a._poll_once(old, old._evt)
        self.assertEqual(a.readings[current.key].level, 88)

    def test_duplicate_serial_survives_disconnect_and_restart(self):
        self.rows[1]['serial_number'] = 'A'
        self.a.rebuild_devices()
        first, second = self.a._devices
        self.assertNotEqual(first.key, second.key)
        self.rows.pop(0)
        self.a._all_infos = []
        self.a.rebuild_devices()
        self.assertEqual(self.a._devices, [second])

    @patch.object(app, '_hid_container', return_value='stable')
    def test_container_fallback_and_duplicate_path(self, container):
        self.rows.pop()
        self.rows[0]['serial_number'] = '0000'
        self.rows.append(self.rows[0])
        before, = app.scan_devices()
        self.rows[0]['path'] = b'new'
        after, = app.scan_devices()
        self.assertEqual(before.key, after.key)


class SingleInstanceTests(unittest.TestCase):
    @patch.object(app, 'enable_dpi_awareness')
    @patch.object(app, 'show_startup_error')
    @patch.object(app, 'load_config', side_effect=AssertionError('unexpected config read'))
    @patch.object(app.ctypes, 'WinDLL')
    def test_check_failure_stops_before_config(self, dll, load, warn, dpi):
        dll.return_value.CreateMutexW.return_value = None
        with patch.object(app.ctypes, 'get_last_error', return_value=5):
            app.main()
        warn.assert_called_once()
        warn.reset_mock()
        dll.side_effect = OSError('unavailable')
        app.main()
        warn.assert_called_once()
        load.assert_not_called()

    @patch.object(app, 'enable_dpi_awareness')
    @patch.object(app, 'show_startup_error')
    @patch.object(app, 'load_config')
    @patch.object(app, 'single_instance', return_value=False)
    def test_duplicate_exits_before_config(self, check, load, warn, dpi):
        app.main()
        warn.assert_called_once_with()
        load.assert_not_called()


class TrayRecoveryTests(unittest.TestCase):
    def setUp(self):
        with patch.object(app.TrayIcon, '_register_class', return_value=1):
            self.icon = app.TrayIcon('test', icon=Mock(), title='test')
        self.icon._assert_icon_handle = Mock()
        self.icon._icon_valid = True
        self.icon.on_lost = Mock()

    @patch.object(app.tray_win32, 'Shell_NotifyIcon')
    def test_rebuild_failure_allows_real_retry(self, shell):
        w = app.tray_win32
        for handler in (self.icon._on_taskbarcreated, self.icon._on_display_change):
            with self.subTest(event=handler.__name__):
                self.icon.on_lost.reset_mock()
                shell.return_value = True
                self.icon.visible = True
                shell.return_value = False
                handler(0, 0)
                self.assertFalse(self.icon.visible)
                self.icon.on_lost.assert_called_once_with()
                shell.reset_mock()
                shell.return_value = True
                self.icon.visible = True
                self.assertEqual(shell.call_args.args[0], w.NIM_ADD)
                self.assertTrue(self.icon.visible)

    @patch.object(app.tray_win32, 'Shell_NotifyIcon', side_effect=[True, False, True])
    def test_duplicate_taskbar_message_updates_existing_icon(self, shell):
        self.icon.visible = True
        self.icon._on_taskbarcreated(0, 0)
        self.assertEqual(shell.call_args.args[0], app.tray_win32.NIM_MODIFY)
        self.assertTrue(self.icon.visible)
        self.icon.on_lost.assert_not_called()

    @patch.object(app.tk, 'Button')
    @patch.object(app.tk, 'Label')
    @patch.object(app.tk, 'Toplevel')
    @patch.object(app.tray_win32, 'Shell_NotifyIcon', side_effect=[False, False, True])
    def test_one_fallback_until_retry_succeeds(self, shell, top, label, button):
        a = app.App.__new__(app.App)
        a.root, a.icon = Mock(), self.icon
        a.stop_evt = threading.Event()
        a._tray_fallback = None
        a._show_tray_fallback()
        a._show_tray_fallback()
        top.assert_called_once_with(a.root)
        win = top.return_value
        retry = win.after.call_args.args[1]
        retry()
        win.destroy.assert_not_called()
        self.assertEqual(win.after.call_count, 2)
        retry()
        win.destroy.assert_called_once_with()
        self.assertIsNone(a._tray_fallback)
        self.assertTrue(a.icon.visible)

    @patch.object(app.tray_win32, 'Shell_NotifyIcon', return_value=False)
    def test_initial_failure_still_reaches_setup(self, shell):
        with self.assertRaises(OSError):
            self.icon.visible = True
        self.assertFalse(self.icon.visible)
        self.icon.on_lost.assert_not_called()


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

    def test_write_failure_discards_handle(self):
        stale = self.device.dev
        stale.write.return_value = -1
        self.assertFalse(self.device.poll_forced().connected)
        stale.close.assert_called_once()
        stale.read.assert_not_called()
        self.assertIsNone(self.device.dev)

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
    def test_partial_open_and_retired_self_check(self, hid_device):
        self.device.close()
        hid_device.return_value.set_nonblocking.side_effect = OSError('removed')
        self.assertFalse(self.device.open())
        hid_device.return_value.close.assert_called_once()
        self.device.retired = True
        self.assertFalse(self.device.poll_forced().connected)
        hid_device.assert_called_once()

    @patch.object(app.hid, 'enumerate')
    @patch.object(app.hid, 'device')
    def test_unplug_never_claims_remaining_sibling(self, hid_device, enum):
        hid_device.return_value.open_path.side_effect = OSError('removed')
        self.assertFalse(self.device.open())
        enum.assert_not_called()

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
    @patch.object(app.tray_win32, 'Shell_NotifyIcon', side_effect=[False, False, True])
    def test_rejected_icon_can_be_retried(self, notify):
        icon = Mock(_hwnd=1, _icon_handle=1, title='test', visible=False)
        with self.assertRaises(OSError):
            app.TrayIcon._show(icon)
        app.TrayIcon._show(icon)
        self.assertEqual(notify.call_count, 3)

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

    @patch.object(app, 'PROFILES', [Mock()])
    def test_refresh_alarm_wired_and_offline(self):
        a = self.app
        a.notify_ok = True
        a.refresh_now()
        self.assertTrue(self.event.is_set())
        _, tip, alarm = a.compute()
        self.assertTrue(alarm)
        self.assertIn('10%', tip)
        self.assertIn('正在刷新', tip)
        a.readings['test'].wired = True
        self.assertFalse(a.compute()[2])
        self.assertIn('有线', a.compute()[1])
        a.readings['test'].connected = False
        self.assertIn('未连接', a.compute()[1])

    @patch.object(app, 'show_toast', return_value=True)
    def test_mute_resume_and_failed_delivery_retry(self, send):
        a = self.app
        a.alert_sent.clear()
        a.toggle_mute()
        a._maybe_alert(a._devices[0], a.readings['test'])
        send.assert_not_called()
        a.toggle_mute()
        send.assert_called_once()
        done = send.call_args.kwargs['on_done']
        done(False)
        a._maybe_alert(a._devices[0], a.readings['test'])
        self.assertEqual(send.call_count, 2)
        done(False)
        self.assertIn('test', a.alert_sent)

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
