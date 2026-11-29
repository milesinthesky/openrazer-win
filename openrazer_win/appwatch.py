"""Switch profiles when an app comes to the front, from the daemon (v1.7.1).

The Studio window already does this while it is open (studio/app/src/appwatch.rs);
this runs in the daemon instead, so the single-file openrazer-win.exe and headless
setups get the same behaviour.  Rules live in appwatch.json beside profiles.json and
are re-read when the file changes, so `openrazer-win appwatch ...` can edit them
while the daemon is running.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from .core.persistence import default_config_dir

logger = logging.getLogger(__name__)

#: Defaults since v1.7.11: faster switching.  Files written by older builds
#: hold the old defaults (1.0 / 1.5); those two values are remapped on load.
DEFAULT_POLL_S = 0.5
DEFAULT_DEBOUNCE_S = 0.8
_OLD_DEFAULT_POLL_S = 1.0
_OLD_DEFAULT_DEBOUNCE_S = 1.5

#: Foreground exes that are never worth asking about (v1.7.6): Windows
#: shell and service processes, and the like.
NEVER_PROMPT = frozenset({
    'explorer.exe', 'dwm.exe', 'svchost.exe', 'dllhost.exe', 'conhost.exe',
    'taskhostw.exe', 'runtimebroker.exe', 'sihost.exe', 'ctfmon.exe',
    'searchindexer.exe', 'searchhost.exe', 'shellexperiencehost.exe',
    'startmenuexperiencehost.exe', 'applicationframehost.exe',
    'systemsettings.exe', 'taskmgr.exe', 'audiodg.exe', 'lockapp.exe',
    'textinputhost.exe', 'mousocoreworker.exe', 'widgets.exe',
    'widgetservice.exe',
})

#: How many recently seen, not yet linked apps are kept in the file (v1.7.7).
MAX_RECENT = 20

#: Our own executables, never worth listing or asking about (v1.7.9): the
#: daemon's, the control panel's and Studio's own.
OWN_EXES = frozenset({
    os.path.basename(sys.executable).lower(),
    'openrazer-win.exe', 'openrazer-win-gui.exe',
    'openrazer-studio.exe', 'openrazer-studio-setup.exe',
})

#: Path fragments that mark a game launcher's install, so a windowed game is
#: still recognised (v1.7.9).
GAME_PATH_MARKERS = ('steamapps', 'epic games', 'xboxgames', 'gog.com\\games')


def config_path() -> str:
    return os.path.join(default_config_dir(), 'appwatch.json')


def normalize_exe(value: Optional[str]) -> str:
    if not value:
        return ''
    name = str(value).replace('/', '\\').rsplit('\\', 1)[-1].strip().lower()
    if name and not name.endswith('.exe'):
        name += '.exe'
    return name


class AppWatchConfig:
    """The rules file: an enabled flag, a default profile per device, exe -> profile rules."""

    def __init__(self, data: Optional[dict] = None):
        data = data if isinstance(data, dict) else {}
        self.enabled = bool(data.get('enabled', False))
        poll = data.get('poll_interval_s', DEFAULT_POLL_S)
        self.poll_interval_s = (DEFAULT_POLL_S if poll == _OLD_DEFAULT_POLL_S
                                else max(0.1, float(poll)))
        debounce = data.get('debounce_s', DEFAULT_DEBOUNCE_S)
        self.debounce_s = (DEFAULT_DEBOUNCE_S if debounce == _OLD_DEFAULT_DEBOUNCE_S
                            else max(0.2, float(debounce)))
        self.default_profiles: dict = dict(data.get('default_profiles') or {})
        self.rules: list = [dict(r) for r in (data.get('rules') or []) if isinstance(r, dict)]
        #: Ask (once per app, via Studio) which profile an unknown app should use.
        self.prompt_unknown = bool(data.get('prompt_unknown', True))
        #: Exes the user said to never ask about.
        self.ignored: list = [normalize_exe(e) for e in (data.get('ignored') or []) if normalize_exe(e)]
        #: Apps seen in front lately that no rule links yet (v1.7.7):
        #: ``[{'exe': ..., 'seen': <iso time>}, ...]``, most recent last.
        #: Our own and system exes are dropped here too, so entries recorded
        #: by an older build disappear (v1.7.10).
        self.recent: list = [dict(r) for r in (data.get('recent') or [])
                            if isinstance(r, dict) and normalize_exe(r.get('exe'))
                            and normalize_exe(r.get('exe')) not in NEVER_PROMPT
                            and normalize_exe(r.get('exe')) not in OWN_EXES]

    @classmethod
    def load(cls, path: str) -> 'AppWatchConfig':
        try:
            with open(path, encoding='utf-8') as handle:
                return cls(json.load(handle))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            logger.warning('ignoring unreadable appwatch file %s', path, exc_info=True)
            return cls()

    def to_dict(self) -> dict:
        return {
            'enabled': self.enabled,
            'poll_interval_s': self.poll_interval_s,
            'debounce_s': self.debounce_s,
            'default_profiles': self.default_profiles,
            'rules': self.rules,
            'prompt_unknown': self.prompt_unknown,
            'ignored': self.ignored,
            'recent': self.recent,
        }

    def save(self, path: str) -> None:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory or None,
                                             delete=False, prefix='appwatch-', suffix='.json')
        try:
            with handle:
                json.dump(self.to_dict(), handle, indent=1, sort_keys=True, ensure_ascii=False)
            os.replace(handle.name, path)
        except OSError:
            logger.warning('could not write %s', path, exc_info=True)
            try:
                os.unlink(handle.name)
            except OSError:
                pass

    def device_matches(self, selector: str, serial: str, name: str = '', pid: str = '') -> bool:
        key = str(selector or '').strip().lower()
        return (not key or key in serial.lower() or key in (name or '').lower()
                or (bool(pid) and key == pid.lower()))

    def rule_for(self, exe: Optional[str], serial: str, name: str = '',
                 pid: str = '') -> Optional[dict]:
        key = normalize_exe(exe)
        if not key:
            return None
        for rule in self.rules:
            if normalize_exe(rule.get('exe')) != key:
                continue
            if not self.device_matches(rule.get('device'), serial, name, pid):
                continue
            return rule
        return None

    def default_for(self, serial: str, name: str = '', pid: str = '') -> Optional[str]:
        for selector, profile in self.default_profiles.items():
            if self.device_matches(selector, serial, name, pid):
                return profile
        return None

    def is_ignored(self, exe: Optional[str]) -> bool:
        return normalize_exe(exe) in self.ignored

    def ignore(self, exe: str) -> str:
        key = normalize_exe(exe)
        if key and key not in self.ignored:
            self.ignored.append(key)
        return key

    def unignore(self, exe: str) -> None:
        key = normalize_exe(exe)
        self.ignored = [e for e in self.ignored if e != key]

    def note_recent(self, exe: str) -> bool:
        """Record an unknown app in the recent list; True if it changed."""
        key = normalize_exe(exe)
        if not key:
            return False
        seen = datetime.now(timezone.utc).isoformat(timespec='seconds')
        for entry in self.recent:
            if entry.get('exe') == key:
                entry['seen'] = seen
                self.recent.remove(entry)
                self.recent.append(entry)
                return True
        self.recent.append({'exe': key, 'seen': seen})
        del self.recent[:-MAX_RECENT]
        return True

    def drop_recent(self, exe: str) -> None:
        key = normalize_exe(exe)
        self.recent = [e for e in self.recent if e.get('exe') != key]


class AppWatcher:
    """Watches the foreground window and loads profiles through the service."""

    def __init__(self, service, path: Optional[str] = None,
                 foreground: Optional[Callable[[], Optional[str]]] = None,
                 now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 fullscreen: Optional[Callable[[], Optional[bool]]] = None,
                 process_path: Optional[Callable[[], Optional[str]]] = None):
        self._service = service
        self._path = path or config_path()
        self._foreground = foreground
        self._fullscreen = fullscreen
        self._process_path = process_path
        self._now = now
        self._sleep = sleep
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mtime: Optional[float] = None
        self._cfg = AppWatchConfig.load(self._path)
        self._last_exe: Optional[str] = None
        self._last_change = 0.0
        self._applied: dict = {}
        #: The unknown-app prompt waiting for an answer (v1.7.6), if any.
        self._pending_lock = threading.Lock()
        self._pending: Optional[dict] = None
        self._seq = 0
        #: Exes skipped for this session only: already asked about, or
        #: answered "ignore this time" (v1.7.9).
        self._session_skip: set = set()
        #: Selectors already warned about (v1.7.10).
        self._warned: set = set()

    @property
    def config(self) -> AppWatchConfig:
        return self._cfg

    def _foreground_exe(self) -> Optional[str]:
        if self._foreground is not None:
            return self._foreground()
        try:
            from .keys.snaptap_host import foreground_exe
            return foreground_exe()
        except Exception:
            return None

    def _fullscreen_window(self) -> Optional[bool]:
        """True when the foreground window is fullscreen or borderless (v1.7.9)."""
        if self._fullscreen is not None:
            try:
                return self._fullscreen()
            except Exception:
                return None
        try:
            from .keys.snaptap_host import foreground_fullscreen
            return foreground_fullscreen()
        except Exception:
            return None

    def _foreground_path(self) -> str:
        if self._process_path is not None:
            try:
                return (self._process_path() or '').lower()
            except Exception:
                return ''
        try:
            from .keys.snaptap_host import foreground_process_path
            return (foreground_process_path() or '').lower()
        except Exception:
            return ''

    def _reload_if_changed(self) -> None:
        try:
            mtime = os.path.getmtime(self._path)
        except OSError:
            return
        if mtime != self._mtime:
            self._mtime = mtime
            self._cfg = AppWatchConfig.load(self._path)

    def _devices(self) -> list:
        try:
            return [(d.serial, getattr(d, 'name', '') or '',
                     '{0:04x}'.format(getattr(d, 'product_id', 0) or 0))
                    for d in self._service.manager.devices]
        except Exception:
            logger.debug('device list unavailable', exc_info=True)
            return []

    def _apply(self, serial: str, profile: str) -> bool:
        try:
            self._service.rpc_profile_load(serial, profile)
            return True
        except Exception as error:
            logger.warning('appwatch: could not load profile %r on %s: %s', profile, serial, error)
            return False

    # -- the unknown-app prompt and recent list (v1.7.6, v1.7.7, v1.7.9) -----
    def _is_game(self, exe: Optional[str]) -> bool:
        """Whether the foreground window looks like a game (v1.7.9): fullscreen
        or borderless-windowed, or installed by a known game launcher."""
        if self._fullscreen_window() is True:
            return True
        path = self._foreground_path()
        return any(marker in path for marker in GAME_PATH_MARKERS)

    def _unknown_exe(self, exe: Optional[str]) -> Optional[str]:
        """The foreground exe if it is an app worth listing: not our own, not
        a system process, not ignored or skipped this session, and not already
        linked to a profile."""
        key = normalize_exe(exe)
        cfg = self._cfg
        if not key or key in NEVER_PROMPT or key in OWN_EXES or key in self._session_skip:
            return None
        if cfg.is_ignored(key):
            return None
        if any(cfg.rule_for(key, serial, name, pid) is not None
               for serial, name, pid in self._devices()):
            return None
        return key

    def _note_recent(self, exe: Optional[str]) -> None:
        """Keep the list of games seen in front that no rule links yet."""
        if not self._is_game(exe):
            return
        key = self._unknown_exe(exe)
        if key is None:
            return
        if self._cfg.note_recent(key):
            self._cfg.save(self._path)

    def _maybe_prompt(self, exe: Optional[str]) -> None:
        """Record an unknown game in front as waiting for a profile choice."""
        cfg = self._cfg
        if not cfg.enabled or not cfg.prompt_unknown or not self._is_game(exe):
            return
        key = self._unknown_exe(exe)
        if key is None or not self._devices():
            return
        with self._pending_lock:
            self._seq += 1
            self._pending = {'exe': key, 'seq': self._seq}
        self._session_skip.add(key)
        logger.info('appwatch: %s has no linked profile, asking which one', key)

    def pending(self) -> Optional[dict]:
        """The unknown app waiting for an answer, if any."""
        with self._pending_lock:
            return dict(self._pending) if self._pending is not None else None

    def resolve(self, exe: str, action: str, profile: Optional[str] = None,
                device: Optional[str] = None, seq: Optional[int] = None) -> dict:
        """Answer the prompt: link the app to a profile, or dismiss it."""
        key = normalize_exe(exe)
        with self._pending_lock:
            if self._pending is not None and (self._pending.get('exe') == key
                                              or seq is not None and self._pending.get('seq') == seq):
                self._pending = None
        if action == 'assign':
            if not key or not profile:
                raise ValueError('assign needs an exe and a profile')
            cfg = self._cfg
            rule = {'exe': key, 'profile': str(profile)}
            if device:
                rule['device'] = str(device)
            cfg.rules = [r for r in cfg.rules
                         if not (normalize_exe(r.get('exe')) == key
                                 and str(r.get('device') or '') == str(device or ''))]
            cfg.rules.append(rule)
            cfg.drop_recent(key)
            cfg.save(self._path)
            if device:
                if self._apply(str(device), str(profile)):
                    self._applied[str(device)] = (str(profile), True)
            logger.info('appwatch: rule %s -> %s (device %s)', key, profile, device)
            return {'rule': rule}
        if action == 'never':
            self._cfg.ignore(key)
            self._cfg.drop_recent(key)
            self._cfg.save(self._path)
            return {'ignored': key}
        if action == 'unlink':
            cfg = self._cfg
            before = len(cfg.rules)
            cfg.rules = [r for r in cfg.rules
                         if not (normalize_exe(r.get('exe')) == key
                                 and str(r.get('device') or '') == str(device or ''))]
            if len(cfg.rules) != before:
                cfg.save(self._path)
                logger.info('appwatch: rule for %s removed (device %s)', key, device)
            return {'unlinked': key, 'removed': before - len(cfg.rules)}
        if action == 'forget':
            self._cfg.drop_recent(key)
            self._cfg.save(self._path)
            return {'forgotten': key}
        if action == 'ignore':
            # This session only: out of the recent list, not persisted.
            self._session_skip.add(key)
            self._cfg.drop_recent(key)
            self._cfg.save(self._path)
            return {'ignored_once': key}
        if action == 'dismiss':
            # Closing the prompt window: no re-ask this session, but the app
            # stays in the recent list so it can still be linked later.
            self._session_skip.add(key)
            return {'dismissed': key}
        if action == 'unignore':
            self._cfg.unignore(key)
            self._session_skip.discard(key)
            self._cfg.save(self._path)
            return {'unignored': key}
        raise ValueError('unknown action {0!r}'.format(action))

    def set_prompt(self, enabled: bool) -> dict:
        self._cfg.prompt_unknown = bool(enabled)
        self._cfg.save(self._path)
        return {'prompt_unknown': self._cfg.prompt_unknown}

    def set_enabled(self, enabled: bool) -> dict:
        self._cfg.enabled = bool(enabled)
        self._cfg.save(self._path)
        return {'enabled': self._cfg.enabled}

    def set_default(self, profile: Optional[str], device: Optional[str] = None) -> dict:
        """Set (or with None, clear) the fallback profile for a device selector."""
        selector = str(device or '')
        if profile:
            self._cfg.default_profiles[selector] = str(profile)
        else:
            self._cfg.default_profiles.pop(selector, None)
        self._cfg.save(self._path)
        return {'default_profiles': dict(self._cfg.default_profiles)}

    def _warn_unmatched_selectors(self) -> None:
        """Log once per session when a rule/default selector matches no device."""
        devices = self._devices()
        selectors = {str(r.get('device') or '') for r in self._cfg.rules}
        selectors.update(self._cfg.default_profiles.keys())
        for selector in selectors:
            if not selector or selector in self._warned:
                continue
            if not any(self._cfg.device_matches(selector, serial, name, pid)
                       for serial, name, pid in devices):
                self._warned.add(selector)
                logger.warning('appwatch: selector %r matches no connected device '
                               '(use the serial, the name, the pid hex, or leave it empty)',
                               selector)

    def tick(self) -> None:
        self._reload_if_changed()
        cfg = self._cfg
        if not cfg.enabled:
            return
        exe = self._foreground_exe()
        now = self._now()
        if exe != self._last_exe:
            self._last_exe = exe
            self._last_change = now
            # The app the prompt was about left the front: close the prompt,
            # but keep it in the recent list so it can still be linked.
            with self._pending_lock:
                if self._pending is not None and self._pending.get('exe') != normalize_exe(exe):
                    self._pending = None
            return
        if now - self._last_change < cfg.debounce_s:
            return
        self._note_recent(exe)
        self._maybe_prompt(exe)
        self._warn_unmatched_selectors()
        for serial, name, pid in self._devices():
            rule = cfg.rule_for(exe, serial, name, pid)
            if rule is not None:
                want = (str(rule.get('profile') or ''), True)
            else:
                previous = self._applied.get(serial)
                if previous is not None and previous[1]:
                    default = cfg.default_for(serial, name, pid)
                    want = (default, False) if default else None
                else:
                    want = None
            if want is None:
                continue
            profile, by_rule = want
            current = self._applied.get(serial)
            if current is not None and current[0] == profile:
                self._applied[serial] = (profile, by_rule)
                continue
            if profile:
                logger.info('appwatch: %s%s -> profile %r on %s', exe,
                            ' (rule)' if by_rule else ' (default)', profile, serial)
                if self._apply(serial, profile):
                    self._applied[serial] = (profile, by_rule)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name='appwatch', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.debug('appwatch tick failed', exc_info=True)
            self._sleep(max(0.05, self._cfg.poll_interval_s))
