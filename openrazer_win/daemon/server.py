"""The openrazer-win daemon.

Owns the HID handles, serialises access to them, watches for hot-plug, and
serves an explicitly whitelisted RPC surface to local clients.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Optional

from .._version import __version__
from ..core.device import DeviceError, RazerDevice
from ..keys.dpibutton import DpiButtonWatcher
from ..protocol.report import Status
from ..core.manager import DeviceManager
from ..core.persistence import Persistence
from ..chroma import PORT as CHROMA_PORT
from ..chroma import ChromaBridge, ChromaServer
from ..core.profiles import (
    ProfileError, ProfileStore, apply_profile, capture_current, default_state, snapshot,
)
from ..devices.recipes import NotSupported, RecipeError
from ..effects.engine import EffectEngine, zone_order
from ..integrations import AccentWatch, IntegrationSettings, read_accent
from ..openrgb import PORT as OPENRGB_PORT
from ..openrgb import OpenRGBBridge, OpenRGBServer
from . import protocol
from .protocol import (
    DEVICE_ERROR, DEVICE_NOT_FOUND, INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST,
    METHOD_NOT_FOUND, NOT_SUPPORTED, UNAUTHORIZED, Endpoint, RpcError,
)

logger = logging.getLogger(__name__)

#: How often to rescan the HID bus for plug/unplug events.
HOTPLUG_INTERVAL = 3.0

#: How long to wait before trying again to set up a device that was found but
#: would not take its settings.  At logon that is the normal case for a
#: Bluetooth headset -- heard advertising before Windows will hold a link to
#: it -- and giving up after one try left it showing its own colour until the
#: daemon was restarted by hand.
RETRY_DELAYS = (5.0, 15.0, 30.0, 60.0)

#: Device methods clients may invoke.  Anything not listed here is refused --
#: the RPC surface is a deliberate allowlist, not ``getattr`` on the device.
DEVICE_METHODS = {
    # lighting
    'set_none', 'set_on', 'set_static', 'set_spectrum', 'set_wave', 'set_wave_with_speed',
    'set_wheel', 'set_reactive', 'trigger_reactive', 'set_blinking', 'set_custom',
    'set_breath_random', 'set_breath_single', 'set_breath_dual', 'set_breath_triple',
    'set_starlight_random', 'set_starlight_single', 'set_starlight_dual',
    'set_brightness', 'get_brightness', 'set_key_row', 'set_custom_frame',
    'set_zone_colours',
    # mouse
    'get_dpi', 'set_dpi', 'get_dpi_stages', 'set_dpi_stages',
    'get_poll_rate', 'set_poll_rate', 'supported_poll_rates',
    'get_scroll_mode', 'set_scroll_mode', 'get_scroll_acceleration',
    'set_scroll_acceleration', 'get_scroll_smart_reel', 'set_scroll_smart_reel',
    'get_onboard_profiles', 'get_active_onboard_profile', 'set_active_onboard_profile',
    'get_buttons', 'get_button_binding', 'set_button_binding',
    'backup_button_bindings', 'restore_button_bindings', 'get_onboard_macros',
    'probe_onboard_buttons',
    # power
    'get_battery_level', 'is_charging', 'get_idle_time', 'set_idle_time',
    'get_low_battery_threshold', 'set_low_battery_threshold',
    # sound
    'get_audio', 'get_microphone_muted', 'set_sidetone', 'set_sidetone_level',
    'set_equalizer', 'set_equalizer_preset', 'set_equalizer_bands',
    'set_do_not_disturb', 'set_dongle_led',
    'set_microphone_noise_cancelling', 'set_power_saving', 'get_trace',
    # keyboard
    'get_game_mode', 'set_game_mode', 'get_macro_mode', 'set_macro_mode',
    'set_macro_effect', 'set_fn_toggle', 'get_keyboard_layout',
    'get_keyswitch_optimization', 'set_keyswitch_optimization',
    # misc
    'get_device_mode', 'set_device_mode', 'restore', 'available_effects',
}

#: Calls that give a zone an effect of the device's own.  On the backlight, a
#: host-drawn effect would go on painting over it -- and come back with the
#: daemon -- so it is stopped and forgotten first.
HARDWARE_EFFECTS = {
    'set_none', 'set_on', 'set_static', 'set_spectrum', 'set_wave', 'set_wave_with_speed',
    'set_wheel', 'set_reactive', 'set_blinking', 'set_breath_random', 'set_breath_single',
    'set_breath_dual', 'set_breath_triple', 'set_starlight_random',
    'set_starlight_single', 'set_starlight_dual', 'set_zone_colours',
}

#: What a zone with an effect of its own can be given by the device's own calls.
ZONE_CALLS = {'set_static': 'static', 'set_none': 'none'}


def _device_summary(device: RazerDevice) -> dict:
    return {
        'serial': device.serial,
        'name': device.name,
        'type': device.type,
        'vid': device.vid,
        'pid': device.pid,
        'image': device.info.image,
        'images': dict(device.info.images),
        'firmware': _safe(device, 'firmware_version'),
    }


def _snaptap_applies(device) -> bool:
    """Whether `device`'s profiles carry Snap Tap.  It acts on the keyboard as a
    whole, so keyboards' only: the test Studio uses to show its Snap Tap panel."""
    return device.capabilities().get('type') in ('keyboard', 'keypad')


def _safe(device: RazerDevice, attribute: str) -> Any:
    try:
        return getattr(device, attribute)
    except Exception:  # noqa: BLE001 - a missing optional field must not 500
        return None


class DaemonService:
    """Everything the RPC layer is allowed to touch."""

    def __init__(self, backend=None, persistence: Optional[Persistence] = None,
                 enable_effects: bool = True,
                 profiles: Optional[ProfileStore] = None,
                 enable_keys: bool = False, keys=None, macros=None,
                 integrations: Optional[IntegrationSettings] = None,
                 chroma_port: int = CHROMA_PORT, snaptap=None,
                 openrgb_port: Optional[int] = None):
        self.persistence = persistence or Persistence()
        self.profiles = profiles if profiles is not None else ProfileStore()
        self.settings_path = os.path.join(os.path.dirname(self.persistence.path), 'settings.json')
        #: Whether every change is written into the profile a device follows.
        #: The Profiles tab in Studio switches it; off, only the save button
        #: on a profile records what the device has now.
        self.auto_keep_active_profile = self._load_settings().get('auto_keep_active_profile', True)
        #: When on, a DPI change not made by us (the mouse's DPI button pressed)
        #: loads the next profile instead (v1.7.26).
        self.dpi_button_switches_profile = self._load_settings().get('dpi_button_switches_profile', False)
        #: The key the DPI button is bound to in the mouse's onboard memory for a
        #: host-side press: a function key, F13 by default (v1.7.31).
        self.dpi_button_trigger_key = self._load_settings().get('dpi_button_trigger_key', 'f13')
        self.manager = DeviceManager(backend=backend, persistence=self.persistence)
        self.effects = (EffectEngine(self.manager, persistence=self.persistence)
                        if enable_effects else None)
        from ..keys import KeyService, MacroStore
        from ..keys.snaptap import SnapTapSettings
        from ..keys.snaptap_host import SnapTapHost
        #: Bindings can be edited whether or not keys are being handled.
        self.macros = macros if macros is not None else MacroStore()
        #: Off unless asked for: it installs a system-wide keyboard hook.
        self.keys = keys
        if self.keys is None and enable_keys:
            self.keys = KeyService(self.manager.backend, macros=self.macros)
        if self.keys is not None and self.effects is not None:
            # Macro keys and the dial light up under reactive effects too.
            self.keys.on_press = self.effects.keys.press
        #: Off until asked for, and it rides on the hook above when there is one.
        self.snaptap = snaptap if snaptap is not None else SnapTapHost(
            SnapTapSettings(os.path.join(os.path.dirname(self.persistence.path), 'snaptap.json')),
            keys=self.keys)
        self.started_at = time.time()
        self._lock = threading.RLock()
        #: ``starting`` until the first scan and set-up have finished; the
        #: daemon answers requests long before that.
        self.state = 'starting'
        #: True until the first poll has swept the radio, which comes after ``ready``.
        self.first_sweep_pending = True
        #: Devices still waiting to be set up: device -> (attempts, retry at).
        self._pending: dict = {}
        #: The serial each device last answered with, so a serial that only
        #: becomes readable after boot (dongle busy) is noticed (v1.7.19).
        self._device_serials: dict = {}
        #: The onboard active profile last seen per device, so a change -- the
        #: DPI or profile button pressed on the mouse -- is followed PC-side
        #: (v1.7.20).
        self._onboard_active: dict = {}
        #: Devices whose onboard profile read failed, so the warning is logged once.
        self._onboard_read_failed: set = set()
        #: Devices already diagnosed once (first poll), per device.
        self._onboard_seen: set = set()
        #: The (active DPI stage, current DPI) last seen per device -- the
        #: second signal for the DPI button, for mice whose onboard profile
        #: register is unreadable (v1.7.23; v1.7.24 adds the DPI value: an
        #: onboard profile switch moves it even when the stage index stays).
        self._dpi_sig: dict = {}
        #: Whether the DPI button is bound to "next profile" (read once per
        #: device); only then does a DPI-stage move count as a button press.
        self._dpi_next_bound: dict = {}
        #: Per device, monotonic time until which DPI moves are ignored: one
        #: press makes the DPI read swing (to (0, (0, 0)) mid-switch and back),
        #: which must count as a single press (v1.7.27).
        self._dpi_quiet_until: dict = {}
        #: Per device, the DpiButtonWatcher reading the mouse's own reports when
        #: dpi_button_switches_profile is on (v1.7.29).
        self._dpi_watchers: dict = {}
        #: Mice eligible for the DPI-button switch (setting on), for the F13
        #: trigger key (v1.7.30).
        self._dpi_key_devices: list = []
        #: Whether the F13 trigger key is already watched.
        self._dpi_key_watched = False
        #: Switched on and off by the user, and remembered beside the lighting.
        self.integrations = integrations if integrations is not None else IntegrationSettings(
            os.path.join(os.path.dirname(self.persistence.path), 'integrations.json'))
        self.accent = AccentWatch(self._follow_accent)
        self.chroma = ChromaBridge(lambda: self.manager.devices, effects=self.effects,
                                   persistence=self.persistence, on_release=self._after_game)
        self.chroma_port = chroma_port
        self.chroma_server: Optional[ChromaServer] = None
        #: Why games cannot reach the daemon, when they cannot.
        self.chroma_error: Optional[str] = None
        self.openrgb = OpenRGBBridge(lambda: self.manager.devices, self._openrgb_call,
                                     self.persistence, effects=self.effects,
                                     busy=self.chroma.drawing, on_release=self._after_game)
        #: Given, for a test; otherwise the one chosen, or OpenRGB's own.
        self.openrgb_port = (openrgb_port if openrgb_port is not None
                             else self.integrations.port('openrgb', OPENRGB_PORT))
        self.openrgb_server: Optional[OpenRGBServer] = None
        self.openrgb_error: Optional[str] = None
        #: Per-app profile switching, started in start() (v1.7.1).
        self.appwatch = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self.keys is not None:
            self.keys.start()
        self.snaptap.start()
        # USB first: a sweep of the radio listens for seconds.  The first poll does it.
        self.manager.scan(sweep_bluetooth=False)
        for device in self.manager.devices:
            self._initialise(device)
        if self.effects is not None:
            self.effects.start()
        if self.integrations.enabled('accent'):
            self.accent.start()
        if self.integrations.enabled('chroma'):
            self._start_chroma()
        if self.integrations.enabled('openrgb'):
            self._start_openrgb()
        from ..appwatch import AppWatcher, config_path
        self.appwatch = AppWatcher(self, path=config_path())
        self.appwatch.start()
        self.state = 'ready'

    def _initialise(self, device) -> bool:
        """Take a device over and give it back its saved lighting.

        Anything may go wrong here, not just the errors a device call is
        documented to raise: a Bluetooth call that times out raises the
        standard TimeoutError, and letting that through ended the daemon's
        start-up before it was even listening.  A failure is not final -- the
        device is tried again on a back-off until it takes.
        """
        try:
            handled = self.keys is not None and self.keys.attach(device)
            device.enter_driver_mode(keys_handled=handled)
            device.restore()
            # After the mode switch, which on some keyboards resets it (issue #33).
            restore_poll_rate = getattr(device, 'restore_poll_rate', None)
            if restore_poll_rate is not None:
                restore_poll_rate()
            if self.effects is not None:
                # A per-key or live effect is part of what the device was showing.
                self.effects.restore(device)
        except Exception as error:  # noqa: BLE001 - reported, then retried
            attempts = self._pending.get(device, (0, 0.0))[0] + 1
            delay = RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]
            self._pending[device] = (attempts, time.monotonic() + delay)
            logger.warning('could not set up %s yet (%s); trying again in %.0fs',
                           device.name, error or type(error).__name__, delay)
            return False
        if self._pending.pop(device, None) is not None:
            logger.info('%s is set up', device.name)
        return True

    def stop(self) -> None:
        if self.appwatch is not None:
            self.appwatch.stop()
        self.accent.stop()
        self._stop_chroma()
        self._stop_openrgb()
        if self.effects is not None:
            self.effects.stop()
        for device in self.manager.devices:
            leave = getattr(device, 'leave_driver_mode', None)
            if leave is None:
                continue
            try:
                leave()
            except Exception:  # noqa: BLE001 - shutting down regardless
                logger.debug('could not hand %s back to its firmware', device.name,
                             exc_info=True)
        # First: what it undoes lives on the thread of the hook stopped next.
        self.snaptap.stop()
        if self.keys is not None:
            self.keys.stop()
        for watcher in list(self._dpi_watchers.values()):
            watcher.stop()
        self._dpi_watchers.clear()
        self.manager.close()

    def poll_hotplug(self, force_bluetooth: bool = False) -> None:
        before = self.manager.devices
        known = {device.serial for device in before}
        self.manager.scan(force_bluetooth=force_bluetooth)
        current = self.manager.devices
        present = {device.serial for device in current}
        for device in current:
            serial = device.serial
            previous = self._device_serials.get(device)
            self._device_serials[device] = serial
            if previous is not None and previous != serial:
                # Busy at boot, the dongle only now gave its real serial:
                # reload everything keyed by it (saved lighting, profiles).
                logger.info('%s now answers with serial %s (was %s); reloading its saved state',
                            device.name, serial, previous)
                if self._initialise(device) and self.accent.colour:
                    self._paint_accent(device, self.accent.colour)
            elif device not in before and self._initialise(device) and self.accent.colour:
                # Away when the colour last changed, perhaps: it is told now.
                self._paint_accent(device, self.accent.colour)
        now = time.monotonic()
        for device, (_attempts, retry_at) in list(self._pending.items()):
            if device not in current:
                del self._pending[device]
            elif now >= retry_at:
                self._initialise(device)
        if self.keys is not None:
            for device in before:
                if device not in current:
                    self.keys.detach(device)
        for device in before:
            if device not in current:
                self._device_serials.pop(device, None)
                self._onboard_active.pop(device, None)
                self._onboard_seen.discard(device)
                self._onboard_read_failed.discard(device)
                self._dpi_sig.pop(device, None)
                self._dpi_next_bound.pop(device, None)
                self._dpi_quiet_until.pop(device, None)
                watcher = self._dpi_watchers.pop(device, None)
                if watcher is not None:
                    watcher.stop()
        self._follow_onboard_profiles(current)
        self._watch_dpi_buttons(current)
        if self.effects is not None:
            # A host-rendered effect outlives its device otherwise: the thread
            # keeps writing to hardware that is no longer listed, which cannot
            # then be reached to stop it.
            for serial in known - present:
                self.effects.clear_serial(serial)
        server = self.openrgb_server
        if server is not None:
            # OpenRGB's clients are told, and ask for the devices again.
            server.devices_changed()

    def _watch_dpi_buttons(self, devices) -> None:
        """With the DPI-button setting on, make the press switch the profile at
        once: watch the mouse's own HID reports (v1.7.29) and the F13 trigger
        key the button can be bound to in its onboard memory (v1.7.30).  The DPI
        value is not involved."""
        self._dpi_key_devices = []
        if not self.dpi_button_switches_profile:
            for device, watcher in list(self._dpi_watchers.items()):
                watcher.stop()
                del self._dpi_watchers[device]
            if self._dpi_key_watched and self.keys is not None:
                vk = self._trigger_vk(self.dpi_button_trigger_key)
                if vk is not None:
                    self.keys.unwatch_key(vk)
                self._dpi_key_watched = False
            return
        for device in devices:
            if getattr(device.info, 'driver', '') == 'mouse' or getattr(device, 'hid_collections', None):
                self._dpi_key_devices.append(device)
            if device in self._dpi_watchers:
                continue
            if not getattr(device, 'hid_collections', None):
                continue
            watcher = DpiButtonWatcher(lambda d=device: self._dpi_button_pressed(d))
            if watcher.start(device):
                self._dpi_watchers[device] = watcher
        if self._dpi_key_devices and self.keys is not None and not self._dpi_key_watched:
            vk = self._trigger_vk(self.dpi_button_trigger_key)
            if vk is not None:
                self.keys.watch_key(vk, self._dpi_key_pressed)
                self._dpi_key_watched = True

    def _dpi_key_pressed(self) -> None:
        """The F13 trigger key (sent by the DPI button's onboard binding)."""
        if self._dpi_key_devices:
            self._dpi_button_pressed(self._dpi_key_devices[0])

    def _dpi_button_pressed(self, device) -> None:
        """The DPI button was pressed: load the next profile right now."""
        if time.monotonic() < self._dpi_quiet_until.get(device, 0.0):
            return
        names = self.profiles.names(device.serial)
        if not names:
            return
        active = self.profiles.active(device.serial)
        index = names.index(active) if active in names else -1
        nxt = names[(index + 1) % len(names)]
        try:
            entry = self.profiles.get(device.serial, nxt)
            logger.info('%s: DPI button pressed; loading profile %r', device.name, nxt)
            self._switch(device, entry)
            self._dpi_quiet_until[device] = time.monotonic() + 5.0
        except Exception:  # noqa: BLE001 - the press is logged, just not followed
            logger.warning('could not switch profile on the DPI button of %s',
                           device.name, exc_info=True)

    @staticmethod
    def _read_onboard_profile(device) -> Optional[int]:
        """The onboard active profile, retrying BUSY replies (a waking dongle
        answers BUSY to this read; v1.7.25)."""
        for attempt in range(3):
            try:
                return device.get_active_onboard_profile()
            except DeviceError as error:
                if getattr(error, 'status', None) != Status.BUSY or attempt == 2:
                    raise
                time.sleep(0.05)
        return None

    def _follow_onboard_profiles(self, devices) -> None:
        """Follow the mouse's own profile switching PC-side (v1.7.20, v1.7.23).

        A DPI (or profile) button bound to "next profile" in the mouse's
        onboard memory makes the firmware cycle its onboard profile.  Two
        signals are watched, one short read each per poll:

        * the onboard active profile register -- when the mouse answers it;
        * the active DPI stage, but only when the DPI button is bound to
          "next profile" -- some mice (the DeathAdder V3 Pro) do not answer
          the register, yet each onboard profile carries its own DPI stage.

        When either moves, the PC-side profile is stepped to the next one.
        """
        for device in devices:
            # Signal A: the onboard active profile register.  A wireless
            # dongle answers BUSY while waking up, so retry a BUSY reply a
            # few times within the same poll (v1.7.25).
            try:
                now = self._read_onboard_profile(device)
            except Exception as error:  # noqa: BLE001 - a busy device is left for next time
                now = None
                if device not in self._onboard_read_failed:
                    self._onboard_read_failed.add(device)
                    logger.warning('cannot read the onboard profile of %s (%s); '
                                   'following its DPI button via the DPI stage instead',
                                   device.name, error or type(error).__name__)
            else:
                if device in self._onboard_read_failed:
                    self._onboard_read_failed.discard(device)
                    logger.info('the onboard profile of %s reads again', device.name)
            if now is not None:
                logger.debug('%s: onboard profile %s', device.name, now)
            previous = self._onboard_active.get(device)
            if now is not None:
                self._onboard_active[device] = now
            changed = now is not None and previous is not None and previous != now

            # Signal B: the active DPI stage and the current DPI value (only
            # meaningful with "next profile" or the DPI-button setting).  A read
            # of stage 0 / DPI (0, 0) is the mouse asleep or mid-switch, not a
            # press: ignored entirely, so sleep/wake never switches profiles
            # (v1.7.28).
            sig = None
            try:
                sig = (device.get_dpi_stages()[0], device.get_dpi())
            except Exception:  # noqa: BLE001 - left for next time
                pass
            if sig is not None and sig[0] >= 1 and sig[1] != (0, 0):
                prev_sig = self._dpi_sig.get(device)
                self._dpi_sig[device] = sig
                if (not changed and prev_sig is not None and prev_sig != sig
                        and self._dpi_next_bound.get(device)
                        and time.monotonic() >= self._dpi_quiet_until.get(device, 0.0)):
                    changed = True
                    logger.info('%s: DPI moved %s -> %s with the DPI button on '
                                '"next profile"', device.name, prev_sig, sig)
            elif sig is not None:
                logger.debug('%s: DPI read %s looks asleep/mid-switch, ignored',
                             device.name, sig)

            if device not in self._onboard_seen:
                # First poll: diagnose once -- what the mouse is on, and what
                # its DPI button is bound to, so a press that does nothing is
                # readable from daemon.log.
                self._onboard_seen.add(device)
                if now is None:
                    logger.info('%s: onboard profile unreadable; following the DPI '
                                'button via the DPI stage', device.name)
                else:
                    logger.info('%s: onboard profile %s active', device.name, now)
                try:
                    dpi_id = next((b.get('id') for b in device.get_buttons()
                                   if b.get('name') == 'dpi' or b.get('id') == 0x60), None)
                    if dpi_id is not None:
                        binding = device.get_button_binding(now or 1, dpi_id)
                        action = binding.get('action')
                        self._dpi_next_bound[device] = action == 'profile:next'
                        logger.info('%s: DPI button is bound to %r on onboard profile %s',
                                    device.name, action, now or 1)
                    else:
                        self._dpi_next_bound[device] = False
                except Exception:  # noqa: BLE001 - diagnosis only
                    self._dpi_next_bound[device] = False
                    logger.debug('could not read the DPI button binding of %s',
                                 device.name, exc_info=True)
                continue
            if not changed:
                continue
            names = self.profiles.names(device.serial)
            if not names:
                continue
            active = self.profiles.active(device.serial)
            index = names.index(active) if active in names else -1
            nxt = names[(index + 1) % len(names)]
            try:
                entry = self.profiles.get(device.serial, nxt)
                logger.info('%s switched profile on the mouse (onboard %s, DPI %s); '
                            'loading profile %r', device.name, now, sig, nxt)
                self._switch(device, entry)
                # One press counts once: the DPI read swings while the mouse
                # switches (to (0, (0, 0)) and back), so stay quiet for a few
                # seconds (v1.7.27).
                self._dpi_quiet_until[device] = time.monotonic() + 5.0
                # Absorb whatever our own switch changed, so it is not read
                # back as another button press.
                try:
                    self._onboard_active[device] = device.get_active_onboard_profile()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self._dpi_sig[device] = (device.get_dpi_stages()[0], device.get_dpi())
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001 - the press is not lost, just not followed
                logger.warning('could not follow the profile switch of %s', device.name,
                               exc_info=True)

    # -- integrations --------------------------------------------------------
    def _paint_accent(self, device, colour) -> None:
        """Light every part of `device` that takes a colour in `colour`."""
        if self.chroma.drawing(device) or self.openrgb.drawing(device):
            return      # a game or OpenRGB has it; it is told when they are done
        zones = [zone for zone, caps in (device.capabilities().get('zones') or {}).items()
                 if 'static' in (caps.get('effects') or [])]
        if not zones:
            return
        try:
            if self.effects is not None:
                self.effects.stop_for(device)
            if hasattr(device, 'set_zone_colours'):
                device.set_zone_colours([list(colour)])
            else:
                for zone in zones:
                    device.set_static(*colour, zone=zone)
        except Exception as error:  # noqa: BLE001 - the others still follow
            logger.debug('could not colour %s: %s', device.name, error)

    def _follow_accent(self, colour) -> None:
        logger.info('following the accent colour #%02X%02X%02X', *colour)
        for device in self.manager.devices:
            self._paint_accent(device, colour)
        self.persistence.save()

    def _after_game(self, device) -> None:
        if self.accent.running and self.accent.colour:
            self._paint_accent(device, self.accent.colour)

    def _start_chroma(self) -> None:
        if self.chroma_server is not None:
            return
        try:
            server = ChromaServer(self.chroma, port=self.chroma_port)
        except OSError as error:
            self.chroma_error = 'port {0} is taken, most likely by Razer Synapse: {1}'.format(
                self.chroma_port, error)
            logger.warning('games cannot reach the daemon: %s', self.chroma_error)
            return
        self.chroma_error = None
        self.chroma.start()
        server.start()
        self.chroma_server = server
        logger.info('answering Razer Chroma on port %d', server.server_address[1])

    def _stop_chroma(self) -> None:
        server, self.chroma_server = self.chroma_server, None
        if server is not None:
            server.stop()
        self.chroma.stop()

    def _openrgb_call(self, serial: str, method: str, args, kwargs) -> None:
        """A mode chosen in OpenRGB, put on the device the way Studio would put it."""
        self.rpc_call(serial, method, args, kwargs)

    def _start_openrgb(self) -> None:
        if self.openrgb_server is not None:
            return
        try:
            server = OpenRGBServer(self.openrgb, port=self.openrgb_port, rescan=self.rpc_rescan)
        except OSError as error:
            self.openrgb_error = ("port {0} is taken, most likely by OpenRGB's own SDK server: "
                                  "{1}".format(self.openrgb_port, error))
            logger.warning('OpenRGB cannot reach the daemon: %s', self.openrgb_error)
            return
        self.openrgb_error = None
        server.start()
        self.openrgb_server = server
        logger.info('answering OpenRGB on port %d', server.port)

    def _stop_openrgb(self) -> None:
        server, self.openrgb_server = self.openrgb_server, None
        if server is not None:
            server.stop()
        self.openrgb.stop()
        self.openrgb_error = None

    def rpc_integration_status(self) -> dict:
        switches = self.integrations.as_dict()
        colour = read_accent()
        server = self.chroma_server
        openrgb = self.openrgb_server
        return {
            'accent': {'enabled': switches['accent'], 'available': colour is not None,
                       'colour': list(colour) if colour else None},
            'chroma': dict(self.chroma.status(), enabled=switches['chroma'],
                           listening=server is not None,
                           port=server.server_address[1] if server is not None else self.chroma_port,
                           error=self.chroma_error),
            'openrgb': dict(self.openrgb.status(), enabled=switches['openrgb'],
                            listening=openrgb is not None,
                            port=openrgb.port if openrgb is not None else self.openrgb_port,
                            clients=openrgb.clients() if openrgb is not None else [],
                            error=self.openrgb_error),
        }

    def rpc_integration_set(self, name: str, enabled: bool, port: Optional[int] = None) -> dict:
        """Switch `name` on or off; for OpenRGB, `port` moves it to another port too."""
        try:
            if port is not None:
                self.integrations.set_port(name, port)
            self.integrations.set(name, bool(enabled))
        except ValueError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        if port is not None and port != self.openrgb_port:
            self.openrgb_port = port
            self._stop_openrgb()        # started again below, on the new port
        if name == 'accent':
            if enabled:
                self.accent.start()
            else:
                self.accent.stop()
        elif name == 'chroma':
            if enabled:
                self._start_chroma()
            else:
                self._stop_chroma()
        elif name == 'openrgb':
            if enabled:
                self._start_openrgb()
            else:
                self._stop_openrgb()
        return self.rpc_integration_status()

    # -- Snap Tap ------------------------------------------------------------
    def rpc_snaptap_status(self) -> dict:
        return self.snaptap.status()

    def rpc_snaptap_set(self, enabled: Optional[bool] = None, pairs=None, deny=None, allow=None,
                        acknowledged: Optional[bool] = None) -> dict:
        try:
            self.snaptap.configure(enabled=enabled, pairs=pairs, deny=deny, allow=allow,
                                   acknowledged=acknowledged)
        except ValueError as error:     # SnapTapError
            raise RpcError(INVALID_PARAMS, str(error)) from error
        # Snap Tap belongs to no one device, so every keyboard following a
        # profile takes the change into it.
        for device in self.manager.devices:
            if _snaptap_applies(device):
                self._keep_in_profile(device)
        return self.snaptap.status()

    # -- lookups -----------------------------------------------------------
    def _device(self, serial: str) -> RazerDevice:
        device = self.manager.by_serial(serial)
        if device is None:
            matches = self.manager.find(serial)
            if len(matches) == 1:
                return matches[0]
            raise RpcError(DEVICE_NOT_FOUND, 'no such device: {0}'.format(serial))
        return device

    # -- RPC methods -------------------------------------------------------
    def rpc_version(self) -> dict:
        from .._version import UPSTREAM_VERSION
        return {
            'version': __version__,
            'upstream': UPSTREAM_VERSION,
            'pid': os.getpid(),
            'uptime': round(time.time() - self.started_at, 1),
            'backend': self.manager.backend.name,
            'devices': len(self.manager.devices),
            'state': self.state,
            #: Absent from older daemons, which Studio takes as False.
            'first_sweep_pending': self.first_sweep_pending,
            #: Found, but not yet willing to take their settings.
            'pending': sorted(device.name for device in self._pending),
        }

    def rpc_list_devices(self) -> list:
        return [_device_summary(device) for device in self.manager.devices]

    def rpc_unsupported(self) -> list:
        """Razer hardware attached but not served.  A row with ``reason: 'windows'``
        is a known device Windows gives no way to set up; the rest are unknown."""
        rows = [{'pid': pid, 'product': name} for pid, name in self.manager.unsupported]
        rows.extend({'pid': pid, 'product': name, 'reason': 'windows'}
                    for pid, name in getattr(self.manager, 'unreachable', ()))
        return rows

    def rpc_rescan(self) -> list:
        # Someone asked: sweep the radio now rather than when it is next due.
        self.poll_hotplug(force_bluetooth=True)
        return self.rpc_list_devices()

    def rpc_capabilities(self, serial: str) -> dict:
        return self._device(serial).capabilities()

    def rpc_call(self, serial: str, method: str, args=None, kwargs=None) -> Any:
        if method not in DEVICE_METHODS:
            raise RpcError(METHOD_NOT_FOUND,
                           'method not exposed over RPC: {0}'.format(method))
        device = self._device(serial)
        target = getattr(device, method, None)
        if target is None:
            raise RpcError(METHOD_NOT_FOUND, 'unknown method: {0}'.format(method))
        args = list(args or [])
        kwargs = dict(kwargs or {})
        zone = kwargs.get('zone', 'backlight')
        if (self.effects is not None and method in ZONE_CALLS and self.effects.drawing(device)
                and zone in zone_order(device)):
            # The host is drawing the other ear: this one joins in, rather than
            # being painted over by the next frame.
            colour = (args + [kwargs.get(k) for k in ('red', 'green', 'blue')])[:3]
            try:
                self.effects.set_zone_effect(device, zone, ZONE_CALLS[method],
                                             {'colour': colour if method == 'set_static' else None})
            except (NotSupported, ValueError) as error:
                raise RpcError(INVALID_PARAMS, str(error)) from error
            self.persistence.save()
            self._keep_in_profile(device)
            return None
        if (self.effects is not None and method in HARDWARE_EFFECTS
                and kwargs.get('zone', 'backlight') == 'backlight'):
            self.effects.stop_for(device)
        try:
            result = target(*args, **kwargs) if callable(target) else target
        except NotSupported as error:
            raise RpcError(NOT_SUPPORTED, str(error)) from error
        except (DeviceError, RecipeError) as error:
            raise RpcError(DEVICE_ERROR, str(error)) from error
        except (TypeError, ValueError) as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        if method in ('set_dpi', 'set_dpi_stages'):
            # Our own DPI write must not be read back as a DPI-button press.
            try:
                self._dpi_sig[device] = (device.get_dpi_stages()[0], device.get_dpi())
            except Exception:  # noqa: BLE001
                pass
        self.persistence.save()
        self._keep_in_profile(device)
        return result

    def rpc_effect(self, serial: str, effect: str, options=None) -> dict:
        if self.effects is None:
            raise RpcError(NOT_SUPPORTED, 'software effects are disabled')
        device = self._device(serial)
        try:
            result = self.effects.set_effect(device, effect, dict(options or {}))
        except NotSupported as error:
            raise RpcError(NOT_SUPPORTED, str(error)) from error
        except ValueError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        self.persistence.save()
        self._keep_in_profile(device)
        return result

    def rpc_effect_status(self) -> dict:
        if self.effects is None:
            return {'enabled': False, 'active': {}}
        return self.effects.status()

    def rpc_persistence(self) -> dict:
        return self.persistence.as_dict()

    # -- macro keys ----------------------------------------------------------
    def rpc_keys_status(self) -> dict:
        if self.keys is None:
            return {'running': False, 'devices': [], 'recording': None}
        return self.keys.status(self.manager.devices)

    def rpc_keys_presses(self, since=None) -> dict:
        if self.keys is None:
            return {'cursor': 0, 'presses': []}
        if since is not None and (type(since) is not int or since < 0):
            raise RpcError(INVALID_PARAMS, 'since must be a cursor from an earlier call')
        return self.keys.presses(since)

    def rpc_macro_list(self, serial: str) -> dict:
        from ..keys import mouse
        from ..keys.service import is_mouse
        device = self._device(serial)
        keys = self.keys.macro_keys(device) if self.keys is not None else []
        if not keys and getattr(getattr(device, 'info', None), 'dedicated_macro_keys', False):
            keys = ['M1', 'M2', 'M3', 'M4', 'M5']
        if is_mouse(device):
            # Its side buttons, reassigned by a hook on the PC: there is nothing
            # to read from the mouse, and nothing to record on it.
            return {'keys': keys, 'bindings': self.macros.bindings(device.serial),
                    'handled': bool(self.keys is not None and self.keys.running
                                    and mouse.is_available()),
                    'buttons': True, 'recordable': False}
        return {'keys': keys, 'bindings': self.macros.bindings(device.serial),
                'handled': bool(self.keys is not None and self.keys.handles(device))}

    def rpc_macro_set(self, serial: str, key: str, action: dict) -> dict:
        from ..keys import MacroError
        from ..keys.codes import parse_sequence
        device = self._device(serial)
        try:
            # A written sequence ("ctrl+c, ctrl+v") is turned into events here,
            # so every client shares the one table of key names.
            if isinstance(action, dict) and action.get('type') == 'keys' \
                    and 'events' not in action and 'sequence' in action:
                action = {'type': 'keys', 'events': parse_sequence(str(action['sequence']))}
            saved = self.macros.set(device.serial, str(key), action)
        except (MacroError, ValueError) as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        if self.keys is not None:
            self.keys.refresh_buttons()
        self._keep_in_profile(device)
        return saved

    def rpc_macro_delete(self, serial: str, key: str) -> dict:
        device = self._device(serial)
        deleted = self.macros.delete(device.serial, str(key))
        if self.keys is not None:
            self.keys.refresh_buttons()
        self._keep_in_profile(device)
        return {'deleted': deleted}

    def rpc_macro_record_start(self, serial: str, key: str) -> dict:
        device = self._device(serial)
        if self.keys is None or not self.keys.handles(device):
            raise RpcError(NOT_SUPPORTED,
                           'keys of {0} are not being handled'.format(device.name))
        self.keys.start_recording(device.serial, str(key))
        return {'recording': str(key)}

    def rpc_macro_record_stop(self) -> Optional[dict]:
        if self.keys is None:
            return None
        return self.keys.stop_recording()

    def rpc_macro_play(self, serial: str, key: str) -> dict:
        device = self._device(serial)
        action = self.macros.get(device.serial, str(key))
        if action is None:
            raise RpcError(INVALID_PARAMS, 'nothing is bound to {0}'.format(key))
        if self.keys is None:
            raise RpcError(NOT_SUPPORTED, 'macro keys are not being handled')
        self.keys._play_async(device.serial, str(key), action)
        return {'playing': str(key)}

    # -- profiles ----------------------------------------------------------
    def _snapshot(self, device, new: bool = False) -> dict:
        """What `device` has now, for a profile -- or, `new`, what a new one starts from."""
        state = default_state(device, self.persistence) if new else snapshot(device, self.persistence)
        if _snaptap_applies(device):
            from ..keys.snaptap import DEFAULT_PAIRS
            # A new profile never turns Snap Tap on, and has the pairs a first start has.
            settings = {'enabled': False, 'pairs': DEFAULT_PAIRS} if new else self.snaptap.status()
            state['snaptap'] = {'enabled': settings['enabled'], 'pairs': settings['pairs']}
        from ..keys.service import is_mouse
        info = getattr(device, 'info', None)
        bindable = is_mouse(device) or bool(getattr(info, 'dedicated_macro_keys', False))
        bindings = {} if new else self.macros.bindings(device.serial)
        if bindable or bindings:
            state['buttons'] = bindings
        return state

    def _keep_in_profile(self, device) -> None:
        """Write what `device` has now into the profile it follows, if any: what
        spares the user a save button.  Under the lock _switch holds, so that a
        change made meanwhile cannot land, half of each, in the profile left."""
        with self._lock:
            if not self.auto_keep_active_profile:
                return
            if self.profiles.active(device.serial) is None:
                return
            try:
                self.profiles.update_active(device.serial, self._snapshot(device))
            except Exception:  # noqa: BLE001 - the change itself has been made
                logger.warning('could not keep the profile of %s up to date', device.name,
                               exc_info=True)

    def _apply_snaptap(self, device, profile: dict) -> None:
        stored = profile.get('snaptap')
        if not stored or not _snaptap_applies(device):
            return
        # Never on through a profile until the warning has been accepted here:
        # a file that says so is not someone reading it.  Without that, Snap
        # Tap is off already, so turning it off changes nothing.
        enabled = bool(stored.get('enabled')) and self.snaptap.status()['acknowledged']
        try:
            self.snaptap.configure(pairs=stored.get('pairs'), enabled=enabled)
        except ValueError as error:     # SnapTapError
            logger.warning('the Snap Tap in profile %r was not applied: %s',
                           profile.get('name'), error)

    def _apply_buttons(self, device, profile: dict) -> None:
        """A profile carries its own button bindings; loading one sets them."""
        if 'buttons' not in profile:
            return
        from ..keys import MacroError
        serial = device.serial
        wanted = profile.get('buttons') or {}
        current = self.macros.bindings(serial)
        for key in list(current):
            if key not in wanted:
                self.macros.delete(serial, key)
        for key, action in wanted.items():
            if current.get(key) != action:
                try:
                    self.macros.set(serial, key, action)
                except (MacroError, ValueError) as error:
                    logger.warning('the %s binding in profile %r was not applied: %s',
                                   key, profile.get('name'), error)
        if self.keys is not None:
            self.keys.refresh_buttons()

    def rpc_profile_list(self, serial: str) -> list:
        return self.profiles.summaries(self._device(serial).serial)

    def rpc_profile_save(self, serial: str, name: str) -> dict:
        device = self._device(serial)
        capture_current(device, self.persistence)
        try:
            entry = self.profiles.put(
                device.serial, name, self._snapshot(device), activate=True)
        except ProfileError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        return {'name': entry['name'], 'saved': entry['saved']}

    def rpc_profile_update(self, serial: str, name: str) -> dict:
        """Overwrite an existing profile with what the device has now, without switching to it."""
        device = self._device(serial)
        capture_current(device, self.persistence)
        try:
            self.profiles.get(device.serial, name)     # update never creates
            entry = self.profiles.put(
                device.serial, name, self._snapshot(device), activate=False)
        except ProfileError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        return {'name': entry['name'], 'saved': entry['saved']}

    def _switch(self, device, profile: dict) -> None:
        """Put `profile` on `device` and make it the one the device follows."""
        with self._lock:
            try:
                apply_profile(device, self.persistence, profile)
                if self.effects is not None:
                    # A profile saved with a host-drawn effect brings it back; one
                    # saved without stops whatever is running, or it would paint
                    # over the profile's own lighting.
                    if (profile.get('device') or {}).get('software'):
                        self.effects.restore(device)
                    else:
                        self.effects.stop_for(device)
                self._apply_snaptap(device, profile)
                self._apply_buttons(device, profile)
            except NotSupported as error:
                raise RpcError(NOT_SUPPORTED, str(error)) from error
            except (DeviceError, RecipeError) as error:
                raise RpcError(DEVICE_ERROR, str(error)) from error
            finally:
                # Even when a step above failed: apply_profile writes persistence
                # before it touches the device, so what the daemon keeps is this
                # profile's by now.  Left following the previous one, the next
                # change would save that mixture into it.
                self.persistence.save()
                self.profiles.activate(device.serial, profile['name'])
                try:
                    # Our own profile switch may move the DPI; do not let the
                    # button-follower read it back as a press (v1.7.23).
                    self._dpi_sig[device] = (device.get_dpi_stages()[0], device.get_dpi())
                except Exception:  # noqa: BLE001
                    pass

    def rpc_profile_load(self, serial: str, name: str) -> dict:
        device = self._device(serial)
        try:
            profile = self.profiles.get(device.serial, name)
        except ProfileError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        self._switch(device, profile)
        return {'name': profile['name']}

    def rpc_profile_create(self, serial: str, name: str, source: Optional[str] = None) -> dict:
        """A new profile, switched to at once: a copy of `source`, or one that
        starts from the defaults -- unless the device follows no profile yet.

        What such a device has is kept nowhere else, and starting it over
        would lose it, so its first profile is of what it has now.  From then
        on its settings are in the profile being left, and a new one is new.
        """
        device = self._device(serial)
        capture_current(device, self.persistence)
        try:
            if source is not None:
                state = self.profiles.get(device.serial, source)
            else:
                state = self._snapshot(
                    device, new=self.profiles.active(device.serial) is not None)
            entry = self.profiles.put(device.serial, name, state, replace=False)
        except ProfileError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        self._switch(device, entry)
        return {'name': entry['name'], 'saved': entry['saved']}

    def rpc_profile_delete(self, serial: str, name: str) -> dict:
        device = self._device(serial)
        try:
            self.profiles.delete(device.serial, name)
        except ProfileError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        return {'name': name}

    # -- daemon settings -------------------------------------------------------
    def rpc_settings_get(self) -> dict:
        return {'auto_keep_active_profile': self.auto_keep_active_profile,
                'dpi_button_switches_profile': self.dpi_button_switches_profile,
                'dpi_button_trigger_key': self.dpi_button_trigger_key}

    def rpc_settings_set(self, auto_keep_active_profile=None, dpi_button_switches_profile=None,
                         dpi_button_trigger_key=None) -> dict:
        if auto_keep_active_profile is not None:
            if not isinstance(auto_keep_active_profile, bool):
                raise RpcError(INVALID_PARAMS, 'auto_keep_active_profile must be a boolean')
            self.auto_keep_active_profile = auto_keep_active_profile
            self._save_settings()
        if dpi_button_switches_profile is not None:
            if not isinstance(dpi_button_switches_profile, bool):
                raise RpcError(INVALID_PARAMS, 'dpi_button_switches_profile must be a boolean')
            self.dpi_button_switches_profile = dpi_button_switches_profile
            self._save_settings()
        if dpi_button_trigger_key is not None:
            vk = self._trigger_vk(dpi_button_trigger_key)
            if vk is None:
                raise RpcError(INVALID_PARAMS,
                               'dpi_button_trigger_key must be f1..f24, got {0!r}'.format(
                                   dpi_button_trigger_key))
            if self._dpi_key_watched and self.keys is not None:
                old_vk = self._trigger_vk(self.dpi_button_trigger_key)
                if old_vk is not None:
                    self.keys.unwatch_key(old_vk)
                self._dpi_key_watched = False
            self.dpi_button_trigger_key = dpi_button_trigger_key
            self._save_settings()
        return self.rpc_settings_get()

    @staticmethod
    def _trigger_vk(key_name) -> Optional[int]:
        """The Windows virtual-key code for an 'f1'..'f24' name, else None."""
        if not isinstance(key_name, str):
            return None
        name = key_name.strip().lower()
        if not name.startswith('f') or not name[1:].isdigit():
            return None
        n = int(name[1:])
        if not 1 <= n <= 24:
            return None
        return 0x70 + n - 1

    def _load_settings(self) -> dict:
        try:
            with open(self.settings_path, encoding='utf-8') as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.warning('ignoring unreadable settings file %s', self.settings_path,
                           exc_info=True)
            return {}

    def _save_settings(self) -> None:
        directory = os.path.dirname(self.settings_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory or None,
                                             delete=False, prefix='settings-', suffix='.json')
        try:
            with handle:
                json.dump({'auto_keep_active_profile': self.auto_keep_active_profile},
                          handle, indent=1)
            os.replace(handle.name, self.settings_path)
        except OSError:
            logger.warning('could not write %s', self.settings_path, exc_info=True)
            try:
                os.unlink(handle.name)
            except OSError:
                pass

    # -- one-file backup (v1.7.6) -------------------------------------------
    def _config_dir(self) -> str:
        return os.path.dirname(self.persistence.path)

    def rpc_backup_export(self, path: str) -> dict:
        from ..backup import BackupError, export_backup
        if not isinstance(path, str) or not path.strip():
            raise RpcError(INVALID_PARAMS, 'path must be a file name')
        try:
            return export_backup(path.strip(), self._config_dir())
        except BackupError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error

    def rpc_backup_import(self, path: str) -> dict:
        from ..backup import BackupError, import_backup
        if not isinstance(path, str) or not path.strip():
            raise RpcError(INVALID_PARAMS, 'path must be a file name')
        try:
            result = import_backup(path.strip(), self._config_dir())
        except BackupError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error
        self._reload_state_files()
        return result

    def _reload_state_files(self) -> None:
        """Re-read everything a backup import may have replaced (v1.7.6)."""
        self.profiles.load()
        self.macros.reload()
        self.persistence.load()
        self.auto_keep_active_profile = self._load_settings().get('auto_keep_active_profile', True)
        self.dpi_button_switches_profile = self._load_settings().get('dpi_button_switches_profile', False)
        self.dpi_button_trigger_key = self._load_settings().get('dpi_button_trigger_key', 'f13')
        snaptap_settings = getattr(self.snaptap, 'settings', None)
        if snaptap_settings is not None and hasattr(snaptap_settings, 'reload'):
            snaptap_settings.reload()
        if hasattr(self.integrations, 'reload'):
            self.integrations.reload()
        # appwatch re-reads its file itself when the mtime changes.

    # -- the unknown-app prompt (v1.7.6) -------------------------------------
    def rpc_appwatch_pending(self) -> dict:
        watcher = self.appwatch
        if watcher is None:
            return {'pending': None, 'prompt_unknown': True, 'enabled': False,
                    'recent': [], 'rules': [], 'ignored': []}
        return {'pending': watcher.pending(),
                'prompt_unknown': watcher.config.prompt_unknown,
                'enabled': watcher.config.enabled,
                'recent': list(watcher.config.recent),
                'rules': [dict(r) for r in watcher.config.rules],
                'ignored': list(watcher.config.ignored)}

    def rpc_appwatch_resolve(self, exe: str, action: str, profile: Optional[str] = None,
                             device: Optional[str] = None, seq: Optional[int] = None) -> dict:
        if self.appwatch is None:
            raise RpcError(INVALID_PARAMS, 'appwatch is not running')
        try:
            return self.appwatch.resolve(exe, action, profile=profile, device=device, seq=seq)
        except ValueError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error

    def rpc_appwatch_set_prompt(self, enabled: bool) -> dict:
        if self.appwatch is None:
            raise RpcError(INVALID_PARAMS, 'appwatch is not running')
        if not isinstance(enabled, bool):
            raise RpcError(INVALID_PARAMS, 'enabled must be a boolean')
        return self.appwatch.set_prompt(enabled)

    def rpc_appwatch_set_enabled(self, enabled: bool) -> dict:
        if self.appwatch is None:
            raise RpcError(INVALID_PARAMS, 'appwatch is not running')
        if not isinstance(enabled, bool):
            raise RpcError(INVALID_PARAMS, 'enabled must be a boolean')
        return self.appwatch.set_enabled(enabled)

    def rpc_appwatch_set_default(self, profile: Optional[str] = None,
                                 device: Optional[str] = None) -> dict:
        if self.appwatch is None:
            raise RpcError(INVALID_PARAMS, 'appwatch is not running')
        return self.appwatch.set_default(profile, device)


class RpcHandler(socketserver.StreamRequestHandler):
    """One client connection: authenticate once, then serve requests."""

    server: 'DaemonServer'

    def handle(self) -> None:
        authenticated = False
        while True:
            try:
                message = protocol.read_message(self.rfile)
            except RpcError as error:
                self._send_error(None, error)
                return
            except (OSError, ValueError):
                return
            if message is None:
                return

            request_id = message.get('id')
            try:
                if message.get('token') != self.server.endpoint.token:
                    raise RpcError(UNAUTHORIZED, 'invalid or missing token')
                authenticated = True
                result = self._dispatch(message)
            except RpcError as error:
                self._send_error(request_id, error)
                if not authenticated:
                    return
                continue
            except Exception as error:  # noqa: BLE001 - never kill the daemon
                logger.exception('unhandled error serving %s', message.get('method'))
                self._send_error(request_id, RpcError(INTERNAL_ERROR, str(error)))
                continue

            if request_id is not None:
                self.wfile.write(protocol.encode(
                    {'jsonrpc': '2.0', 'id': request_id, 'result': result}))

    def _dispatch(self, message: dict) -> Any:
        method = message.get('method')
        if not isinstance(method, str):
            raise RpcError(INVALID_REQUEST, 'missing method')
        params = message.get('params') or {}
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, 'params must be an object')

        if method == 'daemon.shutdown':
            self.server.request_shutdown()
            return {'stopping': True}

        handler: Optional[Callable] = self.server.methods.get(method)
        if handler is None:
            raise RpcError(METHOD_NOT_FOUND, 'unknown method: {0}'.format(method))
        try:
            return handler(**params)
        except TypeError as error:
            raise RpcError(INVALID_PARAMS, str(error)) from error

    def _send_error(self, request_id, error: RpcError) -> None:
        try:
            self.wfile.write(protocol.encode(
                {'jsonrpc': '2.0', 'id': request_id, 'error': error.to_dict()}))
        except OSError:
            pass


class DaemonServer(socketserver.ThreadingTCPServer):
    """Loopback-only threading server with a bearer token."""

    daemon_threads = True

    # Not SO_REUSEADDR: on Windows it lets another process bind a port that is
    # already being listened on, which would let anything on the machine
    # hijack the daemon's socket.  SO_EXCLUSIVEADDRUSE is the Windows way to
    # say "this port is mine".
    allow_reuse_address = False

    def server_bind(self) -> None:
        if sys.platform == 'win32':
            try:
                self.socket.setsockopt(socket.SOL_SOCKET,
                                       getattr(socket, 'SO_EXCLUSIVEADDRUSE', -5), 1)
            except OSError:
                logger.debug('SO_EXCLUSIVEADDRUSE unavailable', exc_info=True)
        super().server_bind()

    def __init__(self, service: DaemonService, host: str = '127.0.0.1', port: int = 0):
        super().__init__((host, port), RpcHandler)
        self.service = service
        actual_host, actual_port = self.server_address[:2]
        self.endpoint = Endpoint(host=actual_host, port=actual_port,
                                 token=protocol.new_token(), pid=os.getpid(),
                                 version=__version__)
        self.methods = {
            'daemon.version': service.rpc_version,
            'daemon.rescan': service.rpc_rescan,
            'daemon.persistence': service.rpc_persistence,
            'settings.get': service.rpc_settings_get,
            'settings.set': service.rpc_settings_set,
            'backup.export': service.rpc_backup_export,
            'backup.import': service.rpc_backup_import,
            'appwatch.pending': service.rpc_appwatch_pending,
            'appwatch.resolve': service.rpc_appwatch_resolve,
            'appwatch.set_prompt': service.rpc_appwatch_set_prompt,
            'appwatch.set_enabled': service.rpc_appwatch_set_enabled,
            'appwatch.set_default': service.rpc_appwatch_set_default,
            'devices.list': service.rpc_list_devices,
            'devices.unsupported': service.rpc_unsupported,
            'device.capabilities': service.rpc_capabilities,
            'device.call': service.rpc_call,
            'effect.set': service.rpc_effect,
            'effect.status': service.rpc_effect_status,
            'integration.status': service.rpc_integration_status,
            'integration.set': service.rpc_integration_set,
            'snaptap.status': service.rpc_snaptap_status,
            'snaptap.set': service.rpc_snaptap_set,
            'profile.list': service.rpc_profile_list,
            'profile.save': service.rpc_profile_save,
            'profile.update': service.rpc_profile_update,
            'profile.load': service.rpc_profile_load,
            'profile.create': service.rpc_profile_create,
            'profile.delete': service.rpc_profile_delete,
            'keys.status': service.rpc_keys_status,
            'keys.presses': service.rpc_keys_presses,
            'macro.list': service.rpc_macro_list,
            'macro.set': service.rpc_macro_set,
            'macro.delete': service.rpc_macro_delete,
            'macro.record_start': service.rpc_macro_record_start,
            'macro.record_stop': service.rpc_macro_record_stop,
            'macro.play': service.rpc_macro_play,
        }
        self._shutdown_requested = threading.Event()

    def request_shutdown(self) -> None:
        self._shutdown_requested.set()
        threading.Thread(target=self.shutdown, daemon=True).start()

    @property
    def stopping(self) -> bool:
        return self._shutdown_requested.is_set()


def device_loop(service: 'DaemonService', stop: threading.Event) -> None:
    """Set devices up, then poll until `stop`: the first time at once, radio included."""
    try:
        service.start()
    except Exception:  # noqa: BLE001 - the daemon keeps serving regardless
        logger.exception('setting up devices failed')
        service.state = 'ready'
    logger.info('%d device(s) ready', len(service.manager.devices))
    interval = 0
    while not stop.wait(interval):
        try:
            service.poll_hotplug()
        except Exception:  # noqa: BLE001 - a bad scan must not kill the daemon
            logger.debug('hot-plug scan failed', exc_info=True)
        service.first_sweep_pending = False
        interval = HOTPLUG_INTERVAL


def serve(backend=None, host: str = '127.0.0.1', port: int = 0,
          enable_effects: bool = True, enable_keys: bool = True) -> bool:
    """Run the daemon until it is asked to stop.

    Returns ``False`` without doing anything if this session already has a
    daemon.  Otherwise the socket is up and the endpoint file written before a
    single device is touched: finding and setting up devices takes seconds,
    and a daemon that does not answer for that long looks like one that is not
    running -- which is how a second one used to get started beside it.
    """
    from .instance import SingleInstance

    instance = SingleInstance()
    if not instance.acquire():
        logger.info('another openrazer-win daemon is already running in this session')
        return False

    service = DaemonService(backend=backend, enable_effects=enable_effects,
                            enable_keys=enable_keys)
    server = DaemonServer(service, host=host, port=port)
    endpoint_file = server.endpoint.write()
    logger.info('openrazer-win %s listening on %s:%d (endpoint file: %s)', __version__,
                server.endpoint.host, server.endpoint.port, endpoint_file)

    stop = threading.Event()

    watcher = threading.Thread(target=device_loop, args=(service, stop), name='devices',
                               daemon=True)
    watcher.start()

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        logger.info('interrupted, shutting down')
    finally:
        stop.set()
        server.server_close()
        watcher.join(timeout=15)
        service.stop()
        Endpoint.remove(endpoint_file)
        instance.release()
        logger.info('stopped')
    return True
