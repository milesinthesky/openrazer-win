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
