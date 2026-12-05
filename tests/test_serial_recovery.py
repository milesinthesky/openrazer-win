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


def test_dpi_button_setting_switches_profile_on_external_dpi_change(tmp_path):
    """With dpi_button_switches_profile on, a DPI change not made by us (the
    DPI button pressed, bound to a DPI action) loads the next profile -- even
    when the onboard binding is not profile:next (v1.7.26)."""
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
        assert service.profiles.active(serial) == 'One'
        state['dpi'] = (1600, 1600)                                 # button pressed
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
        # Our own DPI write is absorbed: no further switch.
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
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
        device.get_dpi_stages = lambda: (4, [])
        device.get_dpi = lambda: state['dpi']
        device.get_buttons = lambda: [{'id': 0x60, 'name': 'dpi'}]
        device.get_button_binding = lambda p, b, layer='normal': {'action': 'profile:next'}
        service._follow_onboard_profiles(service.manager.devices)   # diagnose
        assert service.profiles.active(serial) == 'One'
        state['dpi'] = (0, 0)                                        # press: mid-switch read
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'
        state['dpi'] = (2400, 2400)                                  # read back to normal
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'Two'              # not switched back
    finally:
        service.stop()
