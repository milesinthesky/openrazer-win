"""Watch a mouse's own HID reports for the DPI (power) button press (v1.7.29).

While the button is bound in the mouse's onboard memory, the firmware runs the
binding and the host sees nothing; polling the DPI or the onboard profile can
only guess (and a sleeping mouse reads as a DPI change).  Reading the mouse's
non-control HID interface directly sees the press the moment it happens: the
button shows up as a button bit beyond the five Windows turns into messages.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)

#: Button bits Windows itself acts on: buttons 1-3 plus XBUTTON1/2 (bits 3-4).
#: A press setting any higher bit is the DPI/power button on Razer mice.
KNOWN_BUTTON_BITS = 0x1F


def mouse_interface(device):
    """The device's HID collection that is not the control one, if any."""
    infos = getattr(device, 'hid_collections', None) or []
    control_path = device.transport.info.path
    others = [i for i in infos if i.path != control_path and i.input_length > 0]
    for info in others:                    # the generic-desktop mouse collection
        if info.usage_page == 0x01:
            return info
    return others[0] if others else None


class DpiButtonWatcher:
    """One thread reading one mouse interface; ``on_press`` fires per press."""

    def __init__(self, on_press: Callable[[], None]):
        self._on_press = on_press
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._reader = None
        self._name = ''
        self._seen: set = set()
        self._prev_buttons = 0
        self.running = False

    def start(self, device) -> bool:
        info = mouse_interface(device)
        if info is None:
            logger.info('%s: no second HID interface to watch for the DPI button',
                        device.name)
            return False
        transport_backend = (getattr(device.transport, 'backend', None)
                             or getattr(device.transport, '_backend', None))
        open_input = getattr(transport_backend, 'open_input', None)
        if open_input is None:
            return False
        try:
            reader = open_input(info)
        except Exception as error:  # noqa: BLE001 - reported, not fatal
            logger.warning('cannot read %s input reports: %s', device.name, error)
            return False
        self._reader = reader
        self._name = device.name
        self._thread = threading.Thread(target=self._run, name='dpi-button', daemon=True)
        self._thread.start()
        self.running = True
        logger.info('%s: watching its own HID reports for the DPI button', device.name)
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._reader is not None:
            try:
                self._reader.close()
            except Exception:  # noqa: BLE001
                pass
            self._reader = None
        self.running = False

    def _run(self) -> None:  # pragma: no cover - needs a Windows desktop
        while not self._stop.is_set():
            try:
                report = self._reader.read(timeout=0.5)
            except Exception as error:  # noqa: BLE001 - the watch ends, the daemon lives on
                if not self._stop.is_set():
                    logger.warning('DPI button watch on %s ended: %s', self._name, error)
                break
            if report is None:
                continue
            key = bytes(report)
            if key not in self._seen and len(self._seen) < 32:
                # Discovery: so a press that is not recognised shows up here.
                self._seen.add(key)
                logger.info('input report from %s: %s', self._name, key.hex())
            buttons = report[1] if len(report) > 1 else (report[0] if report else 0)
            new_bits = buttons & ~self._prev_buttons & 0xFF
            self._prev_buttons = buttons & 0xFF
            if new_bits & ~KNOWN_BUTTON_BITS:
                logger.info('%s: DPI button pressed (button bits %02x)', self._name, new_bits)
                try:
                    self._on_press()
                except Exception:  # noqa: BLE001 - a watcher must never raise into the read loop
                    logger.exception('DPI button press handler failed')
