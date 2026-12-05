"""A low-level keyboard hook for one watched key (v1.7.30).

A mouse button bound to a plain key in its onboard memory (e.g. F13) makes the
mouse send that key to the PC, where this hook sees it the moment it happens
-- the reliable way to turn the DPI button into a host-side action.  Watched
keys are swallowed; everything else is passed straight on.
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from typing import Callable, Optional

from .inject import MARKER

logger = logging.getLogger(__name__)

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_TIMER = 0x0113
WM_QUIT = 0x0012

#: How often the hook is put in afresh (see mouse.py: Windows drops a slow one).
REARM_MS = 10_000


def is_available() -> bool:
    return sys.platform == 'win32'


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [('vkCode', ctypes.c_ulong), ('scanCode', ctypes.c_ulong), ('flags', ctypes.c_ulong),
                ('time', ctypes.c_ulong), ('dwExtraInfo', ctypes.c_size_t)]


class KeyHook:
    """Calls ``on_key(vk, down) -> bool`` for each key; True swallows it.

    What is injected by the daemon itself is never shown to it.
    """

    def __init__(self, on_key: Callable[[int, bool], bool]):
        self._on_key = on_key
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._post = None
        self._ready = threading.Event()
        self.running = False
        self.errors = 0

    def start(self) -> bool:
        if not is_available():
            return False
        if self._thread is not None and self._thread.is_alive():
            return self.running
        self._ready.clear()
        self._thread_id = None
        self._thread = threading.Thread(target=self._run, name='watched-key', daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)
        return self.running

    def stop(self) -> None:
        if self._thread is None:
            return
        if self._thread_id and self._post is not None:
            self._post(self._thread_id, WM_QUIT, 0, 0)
        self._thread.join(timeout=2.0)
        self._thread = None
        self._thread_id = None
        self.running = False

    def _run(self) -> None:  # pragma: no cover - needs a Windows desktop
        from ctypes import wintypes

        procedure_type = ctypes.WINFUNCTYPE(
            wintypes.LPARAM, ctypes.c_int, wintypes.WPARAM, ctypes.POINTER(_KBDLLHOOKSTRUCT))
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        user32.SetWindowsHookExW.argtypes = (
            ctypes.c_int, procedure_type, wintypes.HINSTANCE, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.CallNextHookEx.argtypes = (
            wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, ctypes.POINTER(_KBDLLHOOKSTRUCT))
        user32.CallNextHookEx.restype = wintypes.LPARAM
        user32.GetMessageW.argtypes = (
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
        user32.GetMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = (
            wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostThreadMessageW.restype = wintypes.BOOL
        user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p)
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
        user32.KillTimer.restype = wintypes.BOOL
        self._post = user32.PostThreadMessageW
        call_next = user32.CallNextHookEx
        on_key = self._on_key
        hook = [None]

        def callback(code, message, data):
            if code >= 0 and message in (WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP):
                raw = data.contents
                if raw.dwExtraInfo != MARKER:
                    try:
                        if on_key(raw.vkCode, message in (WM_KEYDOWN, WM_SYSKEYDOWN)):
                            return 1
                    except Exception:  # noqa: BLE001 - a hook must never raise
                        self.errors += 1
            return call_next(None, code, message, data)

        def install() -> bool:
            fresh = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, self._procedure, kernel32.GetModuleHandleW(None), 0)
            if not fresh:
                logger.warning('cannot install the keyboard hook: WinError %d',
                               ctypes.get_last_error())
                return False
            stale, hook[0] = hook[0], fresh
            if stale:
                user32.UnhookWindowsHookEx(stale)
            return True

        # Held for as long as the hook is installed, or Windows calls into a
        # trampoline the garbage collector has freed.
        self._procedure = procedure_type(callback)
        if not install():
            self._ready.set()
            return
        # A thread timer (no window): Windows takes a low-level hook away when
        # it is slow, so it is put in afresh every REARM_MS (see mouse.py).
        timer = user32.SetTimer(None, 0, REARM_MS, None)
        self._thread_id = kernel32.GetCurrentThreadId()
        self.running = True
        self._ready.set()
        logger.info('watching a keyboard key for the DPI button')

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_TIMER:
                install()
        if timer:
            user32.KillTimer(None, timer)
        user32.UnhookWindowsHookEx(hook[0])
        self._procedure = None
        self.running = False
        logger.info('no longer watching a keyboard key')
