"""The serial read right after a PC boot can fail on a busy dongle (v1.7.19).

The pid-based fallback serial must be returned meanwhile but never cached:
the real serial is read again on a later poll, and the daemon then reloads
everything keyed by it (saved lighting, profiles) without a replug.
"""
from types import SimpleNamespace

from openrazer_win.core.device import DeviceError

from tests.test_live_profiles import MOUSE, make_service


def _serial_env(serial: str):
    raw = serial.encode('ascii')[:22]
    return SimpleNamespace(response=SimpleNamespace(arguments=raw + b'\x00' * (22 - len(raw))))


def _mouse(service):
    return next(d for d in service.manager.devices if d.pid == MOUSE)


def _busy(*args, **kwargs):
    raise DeviceError('dongle busy at boot')


def test_serial_falls_back_until_the_device_answers(tmp_path):
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        device._serial = None
        device._serial_retry_at = 0.0
        device.run = _busy
        fallback = device._fallback_serial()
        assert device.serial == fallback
        assert device._serial is None            # the fallback is not cached
        assert device.serial == fallback          # no retry within the backoff
        device.run = lambda *a, **k: _serial_env('PM2517H26600324')
        device._serial_retry_at = 0.0             # backoff over
        assert device.serial == 'PM2517H26600324'
        assert device.serial == 'PM2517H26600324'  # cached once read
    finally:
        service.stop()


def test_poll_hotplug_reloads_when_the_serial_appears(tmp_path):
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        calls = {'restore': 0}
        original_restore = device.restore

        def counting_restore():
            calls['restore'] += 1
            return original_restore()

        device.restore = counting_restore
        # Boot-time state: the dongle does not answer yet.
        device._serial = None
        device._serial_retry_at = 0.0
        device.run = _busy
        service.poll_hotplug()
        fallback = device._fallback_serial()
        assert device.serial == fallback
        assert service._device_serials.get(device) == fallback
        first = calls['restore']
        # The dongle answers now: the saved state is reloaded under the real
        # serial, without any replug.
        device.run = lambda *a, **k: _serial_env('PM2517H26600324')
        device._serial_retry_at = 0.0
        service.poll_hotplug()
        assert device.serial == 'PM2517H26600324'
        assert service._device_serials[device] == 'PM2517H26600324'
        assert calls['restore'] > first
    finally:
        service.stop()


def test_onboard_profile_change_cycles_the_pc_profile(tmp_path):
    """A DPI button bound to "next profile" makes the firmware cycle the
    onboard profile; the daemon then steps the PC-side profile (v1.7.20)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        assert service.profiles.active(serial) == 'One'
        # First poll just records the onboard profile.
        device.get_active_onboard_profile = lambda: 1
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
        # The button is pressed: the firmware moves to onboard profile 2.
        device.get_active_onboard_profile = lambda: 2
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
        # Pressed again (debounce window over): wraps back to the first profile.
        service._dpi_quiet_until[device] = 0.0
        device.get_active_onboard_profile = lambda: 3
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
    finally:
        service.stop()


def test_follow_logs_the_dpi_button_binding_once(tmp_path):
    """The first poll says what the DPI button is bound to, so a press that
    does nothing is diagnosable from daemon.log (v1.7.22)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        device.get_active_onboard_profile = lambda: 1
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda profile, button, layer='normal': {'action': 'profile:next'}
        with __import__('unittest').TestCase().assertLogs('openrazer_win.daemon.server', level='INFO') as caught:
            service._follow_onboard_profiles(service.manager.devices)
        text = '\n'.join(caught.output)
        assert 'onboard profile 1 active' in text
        assert "DPI button is bound to 'profile:next'" in text
    finally:
        service.stop()


def test_dpi_stage_change_cycles_when_button_is_next_profile(tmp_path):
    """Mice whose onboard profile register is unreadable (DeathAdder V3 Pro)
    are followed through the active DPI stage, but only when the DPI button
    is bound to "next profile" (v1.7.23)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        state = {'stage': 1, 'bound': 'profile:next'}
        device.get_active_onboard_profile = lambda: None     # register unreadable
        device.get_dpi_stages = lambda: (state['stage'], [])
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda p, b, layer='normal': {'action': state['bound']}
        service._follow_onboard_profiles(service.manager.devices)   # first poll: diagnose
        assert service.profiles.active(serial) == 'One'
        state['stage'] = 2                                       # button pressed
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
        service._dpi_quiet_until[device] = 0.0                   # debounce window over
        state['stage'] = 3
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
        # Bound to something else: a stage change is just a DPI change.
        state['bound'] = 'dpi:cycle'
        service._dpi_next_bound[device] = False
        state['stage'] = 4
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
    finally:
        service.stop()


def test_dpi_value_change_also_counts(tmp_path):
    """An onboard profile switch can move the current DPI while the stage
    index stays: that must count as a button press too (v1.7.24)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        state = {'dpi': (800, 800)}
        device.get_active_onboard_profile = lambda: None
        device.get_dpi_stages = lambda: (1, [])
        device.get_dpi = lambda: state['dpi']
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda p, b, layer='normal': {'action': 'profile:next'}
        service._follow_onboard_profiles(service.manager.devices)   # diagnose
        assert service.profiles.active(serial) == 'One'
        state['dpi'] = (1600, 1600)                                 # profile switch moved the DPI
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
    finally:
        service.stop()


def test_onboard_profile_read_retries_busy(tmp_path):
    """A waking dongle answers BUSY to the profile read; it must be retried
    within the same poll, not skipped for 3 s (v1.7.25)."""
    from openrazer_win.core.device import DeviceError
    from openrazer_win.protocol.report import Status
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        calls = {'n': 0}

        def flaky():
            calls['n'] += 1
            if calls['n'] < 3:
                raise DeviceError('busy', status=Status.BUSY)
            return 2

        device.get_active_onboard_profile = flaky
        assert service._read_onboard_profile(device) == 2
        assert calls['n'] == 3
    finally:
        service.stop()


def test_dpi_setting_does_not_use_dpi_changes(tmp_path):
    """With the setting on, presses come from the mouse's own HID reports, not
    from DPI changes: a DPI move must not switch the profile (v1.7.29)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.dpi_button_switches_profile = True
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        state = {'dpi': (800, 800)}
        device.get_active_onboard_profile = lambda: None
        device.get_dpi_stages = lambda: (1, [])
        device.get_dpi = lambda: state['dpi']
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda p, b, layer='normal': {'action': 'dpi:cycle'}
        service._follow_onboard_profiles(service.manager.devices)   # diagnose
        state['dpi'] = (1600, 1600)                                  # DPI changed
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'              # no switch
    finally:
        service.stop()


def test_settings_roundtrip_includes_dpi_button(tmp_path):
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        assert service.rpc_settings_get()['dpi_button_switches_profile'] is False
        out = service.rpc_settings_set(dpi_button_switches_profile=True)
        assert out['dpi_button_switches_profile'] is True
        assert service.rpc_settings_get()['dpi_button_switches_profile'] is True
    finally:
        service.stop()


def test_one_press_counts_once_despite_the_dpi_swing(tmp_path):
    """A press makes the DPI read swing (e.g. to (0, (0, 0)) mid-switch and
    back); that must be one profile switch, not two (v1.7.27)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.dpi_button_switches_profile = True
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        state = {'dpi': (2400, 2400)}
        device.get_active_onboard_profile = lambda: None
        state['stage'] = 4
        device.get_dpi_stages = lambda: (state['stage'], [])
        device.get_dpi = lambda: state['dpi']
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda p, b, layer='normal': {'action': 'profile:next'}
        service._follow_onboard_profiles(service.manager.devices)   # diagnose
        assert service.profiles.active(serial) == 'One'
        state['stage'] = 5                                           # press: stage moves
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
        service._dpi_quiet_until[device] = 0.0                       # debounce over
        state['stage'] = 4                                           # and back
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'              # one press = one switch
    finally:
        service.stop()


def test_sleep_wake_readings_never_switch_profile(tmp_path):
    """A sleeping mouse reads stage 0 / DPI (0, 0); that must never count as a
    DPI-button press (v1.7.28)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.dpi_button_switches_profile = True
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        state = {'stage': 4, 'dpi': (2400, 2400)}
        device.get_active_onboard_profile = lambda: None
        device.get_dpi_stages = lambda: (state['stage'], [])
        device.get_dpi = lambda: state['dpi']
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda p, b, layer='normal': {'action': 'dpi:cycle'}
        service._follow_onboard_profiles(service.manager.devices)   # diagnose
        assert service.profiles.active(serial) == 'One'
        state['stage'], state['dpi'] = 0, (0, 0)                     # mouse sleeps
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
        state['stage'], state['dpi'] = 4, (2400, 2400)               # wakes up
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'              # still no switch
        # A real stage change with the button NOT bound to next-profile is a
        # plain DPI change: the setting's presses come from the HID watcher.
        state['stage'] = 5
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
    finally:
        service.stop()


def test_dpi_button_press_switches_profile_immediately(tmp_path):
    """With the setting on, the mouse's own HID report of the DPI button press
    switches the profile at once -- no DPI involved (v1.7.29)."""
    import time
    from openrazer_win.hid.base import HidDeviceInfo
    from openrazer_win.hid.fake import FakeInputReader
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        device = _mouse(service)
        serial = device.serial
        service.dpi_button_switches_profile = True
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        backend = service.manager.backend
        fake = next(d for d in backend.devices if d.info.product_id == MOUSE)
        keys_info = HidDeviceInfo(path=device.transport.info.path + '&keys',
                                  vendor_id=0x1532, product_id=MOUSE, interface=1,
                                  usage_page=0x01, usage=0x02, input_length=8,
                                  product='fake keys')
        device.hid_collections = [device.transport.info, keys_info]
        backend.open_input = lambda info: FakeInputReader(fake, info)
        service._watch_dpi_buttons(service.manager.devices)
        assert device in service._dpi_watchers
        fake.input_reports.put(bytes([0x00, 0x20]) + bytes(6))       # button 6 down
        for _ in range(40):
            if service.profiles.active(serial) == 'Two':
                break
            time.sleep(0.05)
        assert service.profiles.active(serial) == 'Two'
        fake.input_reports.put(bytes([0x00, 0x00]) + bytes(6))       # release
        service._dpi_quiet_until[device] = 0.0
        fake.input_reports.put(bytes([0x00, 0x20]) + bytes(6))       # press again
        for _ in range(40):
            if service.profiles.active(serial) == 'One':
                break
            time.sleep(0.05)
        assert service.profiles.active(serial) == 'One'
    finally:
        service.stop()


def test_trigger_key_is_configurable_and_press_cycles(tmp_path):
    """The DPI-button trigger key is a setting (f13..f24); a press of that key
    loads the next profile immediately (v1.7.31)."""
    service = make_service(tmp_path, product_ids=(MOUSE,))
    service.start()
    try:
        # settings round-trip + validation
        assert service.rpc_settings_get()['dpi_button_trigger_key'] == 'f13'
        out = service.rpc_settings_set(dpi_button_trigger_key='f24')
        assert out['dpi_button_trigger_key'] == 'f24'
        assert service._trigger_vk('f24') == 0x87
        assert service._trigger_vk('f13') == 0x7C
        assert service._trigger_vk('x') is None
        try:
            service.rpc_settings_set(dpi_button_trigger_key='x')
            assert False, 'should reject'
        except Exception:
            pass
        # the key hook registers the configured vk and a press cycles
        device = _mouse(service)
        serial = device.serial
        service.dpi_button_switches_profile = True
        service.profiles.put(serial, 'One', {'zones': {}}, activate=True)
        service.profiles.put(serial, 'Two', {'zones': {}}, activate=False)
        watched = {}
        class FakeKeys:
            def watch_key(self, vk, cb):
                watched[vk] = cb
            def unwatch_key(self, vk):
                watched.pop(vk, None)
            def start(self):
                pass
            def stop(self):
                pass
        service.keys = FakeKeys()
        service._watch_dpi_buttons(service.manager.devices)
        assert 0x87 in watched                      # f24, the configured key
        watched[0x87]()
        assert service.profiles.active(serial) == 'Two'
        service._dpi_quiet_until[device] = 0.0
        watched[0x87]()
        assert service.profiles.active(serial) == 'One'
    finally:
        service.stop()
