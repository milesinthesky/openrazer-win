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
        # Pressed again: wraps back to the first profile.
        device.get_active_onboard_profile = lambda: 3
        service._follow_onboard_profiles(service.manager.devices)
        assert service.profiles.active(serial) == 'One'
    finally:
        service.stop()


def test_follow_logs_the_dpi_button_binding_once(tmp_path):
    """The first poll says what the DPI button is bound to, so a press that
    does nothing is diagnosable from daemon.log (v1.7.22)."""
    import logging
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
