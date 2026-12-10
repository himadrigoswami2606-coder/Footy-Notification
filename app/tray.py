"""Zero-dependency native Win32 System Tray icon and logo-enriched popup menu via ctypes."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import logging
import threading
from typing import Any, Callable
import webbrowser

from app.config import APP_DISPLAY_NAME, ICON_ICO_PATH

log = logging.getLogger(__name__)

# Win32 Constants
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_APP_SET_TOOLTIP = WM_USER + 21
WM_APP_QUIT = WM_USER + 22

WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_POPUP = 0x00000010

MIIM_STATE = 0x00000001
MIIM_ID = 0x00000002
MIIM_SUBMENU = 0x00000004
MIIM_STRING = 0x00000040
MIIM_BITMAP = 0x00000080
MIIM_FTYPE = 0x00000100
MFT_STRING = 0x00000000
MFS_DISABLED = 0x00000003

WS_OVERLAPPED = 0x00000000
CS_HREDRAW = 0x0002
CS_VREDRAW = 0x0001

# Menu Command IDs
CMD_MANAGE = 1001
CMD_REFRESH = 1002
CMD_MUTE_OFF = 1020
CMD_MUTE_30M = 1021
CMD_MUTE_2H = 1022
CMD_MUTE_ALWAYS = 1023
CMD_AUTOSTART = 1030
CMD_PROV_AUTO = 1040
CMD_PROV_SS = 1041
CMD_PROV_FM = 1042
CMD_PROV_ES = 1043
CMD_EXIT = 1099
CMD_MATCH_BASE = 2000

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT
]
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadIconW.restype = wintypes.HICON
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.LPVOID
]
user32.TrackPopupMenu.restype = wintypes.BOOL
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class MENUITEMINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("fMask", wintypes.UINT),
        ("fType", wintypes.UINT),
        ("fState", wintypes.UINT),
        ("wID", wintypes.UINT),
        ("hSubMenu", wintypes.HMENU),
        ("hbmpChecked", wintypes.HBITMAP),
        ("hbmpUnchecked", wintypes.HBITMAP),
        ("dwItemData", ctypes.c_size_t),
        ("dwTypeData", wintypes.LPWSTR),
        ("cch", wintypes.UINT),
        ("hbmpItem", wintypes.HBITMAP),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.InsertMenuItemW.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.BOOL, ctypes.POINTER(MENUITEMINFOW)]
user32.InsertMenuItemW.restype = wintypes.BOOL
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


class TrayIcon:
    """Runs a lightweight Win32 message loop for the system tray icon."""

    def __init__(
        self,
        get_state: Callable[[], dict[str, Any]],
        on_manage: Callable[[], None],
        on_refresh: Callable[[], None],
        on_set_mute: Callable[[int], None],
        on_toggle_autostart: Callable[[], None],
        on_exit: Callable[[], None],
        build_match_bitmap: Callable[[str, str], int | None] | None = None,
        on_set_provider_mode: Callable[[str], None] | None = None,
    ) -> None:
        self.get_state = get_state
        self.on_manage = on_manage
        self.on_refresh = on_refresh
        self.on_set_mute = on_set_mute
        self.on_toggle_autostart = on_toggle_autostart
        self.on_exit = on_exit
        self.build_match_bitmap = build_match_bitmap
        self.on_set_provider_mode = on_set_provider_mode

        self._hwnd: wintypes.HWND | None = None
        self._hicon: wintypes.HANDLE | None = None
        self._tooltip = APP_DISPLAY_NAME
        self._ready = threading.Event()
        self._wndproc_ref = WNDPROC(self._wnd_proc)
        self._wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self._match_urls: dict[int, str] = {}

    def set_tooltip(self, text: str) -> None:
        self._tooltip = (text or APP_DISPLAY_NAME)[:127]
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_APP_SET_TOOLTIP, 0, 0)

    def stop(self) -> None:
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_APP_QUIT, 0, 0)

    def run_blocking(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        class_name = "FootyNotificationTrayWindow"

        wc = WNDCLASSW()
        wc.style = CS_HREDRAW | CS_VREDRAW
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            log.warning("RegisterClassW returned 0 (err=%s)", ctypes.get_last_error())

        self._hwnd = user32.CreateWindowExW(
            0, class_name, class_name, WS_OVERLAPPED,
            0, 0, 0, 0, None, None, hinst, None,
        )
        if not self._hwnd:
            log.error("CreateWindowExW failed (err=%s)", ctypes.get_last_error())

        if ICON_ICO_PATH.exists():
            self._hicon = user32.LoadImageW(
                None, str(ICON_ICO_PATH), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
            )
        if not self._hicon:
            self._hicon = user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR))

        added = self._add_tray_icon()
        log.info("Tray window initialized (hwnd=%s, hicon=%s, nim_add=%s)", self._hwnd, self._hicon, added)
        self._ready.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        self._remove_tray_icon()

    def _nid(self, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = self._tooltip[:127]
        return nid

    def _add_tray_icon(self) -> bool:
        if not self._hwnd:
            return False
        nid = self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        if not ok:
            log.warning("Shell_NotifyIconW(NIM_ADD) failed (err=%s)", ctypes.get_last_error())
        return ok

    def _update_tooltip(self) -> None:
        nid = self._nid(NIF_TIP)
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_tray_icon(self) -> None:
        if self._hwnd:
            nid = self._nid(0)
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    @staticmethod
    def _insert_bitmap_item(hmenu: int, pos: int, cmd_id: int, label: str, hbmp: int | None) -> None:
        mii = MENUITEMINFOW()
        mii.cbSize = ctypes.sizeof(MENUITEMINFOW)
        mii.fMask = MIIM_FTYPE | MIIM_ID | MIIM_STRING | (MIIM_BITMAP if hbmp else 0)
        mii.fType = MFT_STRING
        mii.wID = cmd_id
        mii.dwTypeData = label
        mii.cch = len(label)
        if hbmp:
            mii.hbmpItem = hbmp
        user32.InsertMenuItemW(hmenu, pos, True, ctypes.byref(mii))

    def _show_menu(self) -> None:
        state = self.get_state()
        status_line = state.get("status_text", APP_DISPLAY_NAME)[:60]
        muted = bool(state.get("is_muted", False))
        mute_until = int(state.get("mute_until", 0) or 0)
        autostart = bool(state.get("auto_start", False))
        prov_mode = str(state.get("provider_mode") or "auto")
        prov_prio = state.get("provider_priority") or ["fotmob", "espn", "sofascore"]
        live_matches: list[dict[str, Any]] = state.get("live_matches") or []
        ended_matches: list[dict[str, Any]] = state.get("ended_matches") or []
        upcoming_matches: list[dict[str, Any]] = state.get("upcoming_matches") or []

        hmenu = user32.CreatePopupMenu()
        temp_bitmaps: list[int] = []
        self._match_urls.clear()
        pos = 0
        cmd_counter = CMD_MATCH_BASE

        if live_matches:
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, f"LIVE NOW ({len(live_matches)})")
            pos += 1
            for m in live_matches[:6]:
                hs = m.get("home_score") or "0"
                aws = m.get("away_score") or "0"
                min_d = m.get("minute_display") or "LIVE"
                hname = (m.get("home_name") or "")[:18]
                aname = (m.get("away_name") or "")[:18]
                label = f"{min_d}  {hname} {hs} - {aws} {aname}" if aname else f"{min_d}  {hname}"
                hbmp = (
                    self.build_match_bitmap(str(m.get("home_id") or ""), str(m.get("away_id") or ""))
                    if self.build_match_bitmap
                    else None
                )
                if hbmp:
                    temp_bitmaps.append(hbmp)
                self._match_urls[cmd_counter] = str(m.get("url") or "")
                self._insert_bitmap_item(hmenu, pos, cmd_counter, label, hbmp)
                pos += 1
                cmd_counter += 1
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            pos += 1

        if ended_matches:
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, f"STUMPS / ENDED TODAY ({len(ended_matches)})")
            pos += 1
            for m in ended_matches[:6]:
                hs = m.get("home_score") or "0"
                aws = m.get("away_score") or "0"
                st_lbl = "Stumps" if m.get("status_type") == "stumps" else (m.get("minute_display") or "FT")
                hname = (m.get("home_name") or "")[:18]
                aname = (m.get("away_name") or "")[:18]
                label = f"{st_lbl}  {hname} {hs} - {aws} {aname}" if aname else f"{st_lbl}  {hname}"
                hbmp = (
                    self.build_match_bitmap(str(m.get("home_id") or ""), str(m.get("away_id") or ""))
                    if self.build_match_bitmap
                    else None
                )
                if hbmp:
                    temp_bitmaps.append(hbmp)
                self._match_urls[cmd_counter] = str(m.get("url") or "")
                self._insert_bitmap_item(hmenu, pos, cmd_counter, label, hbmp)
                pos += 1
                cmd_counter += 1
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            pos += 1

        if upcoming_matches:
            today_date = datetime.now().date()
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, "UPCOMING MATCHES")
            pos += 1
            for m in upcoming_matches[:6]:
                ts = int(m.get("start_ts") or 0)
                if ts:
                    dt = datetime.fromtimestamp(ts)
                    time_txt = dt.strftime("%H:%M") if dt.date() == today_date else dt.strftime("%a %H:%M")
                else:
                    time_txt = "TBD"
                hname = (m.get("home_name") or "")[:18]
                aname = (m.get("away_name") or "")[:18]
                label = f"{time_txt}  {hname} vs {aname}" if aname else f"{time_txt}  {hname}"
                hbmp = (
                    self.build_match_bitmap(str(m.get("home_id") or ""), str(m.get("away_id") or ""))
                    if self.build_match_bitmap
                    else None
                )
                if hbmp:
                    temp_bitmaps.append(hbmp)
                self._match_urls[cmd_counter] = str(m.get("url") or "")
                self._insert_bitmap_item(hmenu, pos, cmd_counter, label, hbmp)
                pos += 1
                cmd_counter += 1
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            pos += 1

        if not live_matches and not ended_matches and not upcoming_matches:
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, status_line)
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)

        user32.AppendMenuW(hmenu, MF_STRING, CMD_MANAGE, "Manage Teams & Settings...")
        user32.AppendMenuW(hmenu, MF_STRING, CMD_REFRESH, "Refresh Schedule Now")

        if self.on_set_provider_mode:
            hprov = user32.CreatePopupMenu()
            prio_lbl = " > ".join(p.title() for p in prov_prio[:3])
            user32.AppendMenuW(
                hprov,
                MF_STRING | (MF_CHECKED if prov_mode == "auto" else 0),
                CMD_PROV_AUTO,
                f"Auto Priority ({prio_lbl})",
            )
            user32.AppendMenuW(hprov, MF_STRING | (MF_CHECKED if prov_mode == "fotmob" else 0), CMD_PROV_FM, "FotMob Only (Football)")
            user32.AppendMenuW(hprov, MF_STRING | (MF_CHECKED if prov_mode == "espn" else 0), CMD_PROV_ES, "ESPN Only (Football)")
            user32.AppendMenuW(hprov, MF_STRING | (MF_CHECKED if prov_mode == "sofascore" else 0), CMD_PROV_SS, "Sofascore Only (No Failover)")
            top_name = (prov_prio[0] if prov_prio else "fotmob").title()
            mode_short = f"Auto: {top_name}" if prov_mode == "auto" else prov_mode.title()
            user32.AppendMenuW(hmenu, MF_POPUP, hprov, f"Data Provider ({mode_short})")

        hmute = user32.CreatePopupMenu()
        user32.AppendMenuW(
            hmute, MF_STRING | (MF_CHECKED if not muted else 0), CMD_MUTE_OFF, "Alerts Active"
        )
        user32.AppendMenuW(hmute, MF_STRING, CMD_MUTE_30M, "Mute for 30 minutes")
        user32.AppendMenuW(hmute, MF_STRING, CMD_MUTE_2H, "Mute for 2 hours")
        user32.AppendMenuW(
            hmute,
            MF_STRING | (MF_CHECKED if mute_until == -1 else 0),
            CMD_MUTE_ALWAYS,
            "Mute Until Unmuted",
        )
        user32.AppendMenuW(
            hmenu, MF_POPUP, hmute, "Mute Alerts (ON)" if muted else "Mute Alerts"
        )

        user32.AppendMenuW(
            hmenu,
            MF_STRING | (MF_CHECKED if autostart else 0),
            CMD_AUTOSTART,
            "Start on Windows Boot",
        )
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, MF_STRING, CMD_EXIT, "Exit")

        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self._hwnd)
        user32.TrackPopupMenu(
            hmenu,
            TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
            pt.x,
            pt.y,
            0,
            self._hwnd,
            None,
        )
        user32.DestroyMenu(hmenu)
        for hbmp in temp_bitmaps:
            gdi32.DeleteObject(hbmp)

    def _wnd_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == self._wm_taskbar_created:
            self._add_tray_icon()
            return 0
        if msg == WM_TRAYICON:
            if lparam == WM_RBUTTONUP or lparam == WM_LBUTTONUP:
                self._show_menu()
            return 0
        if msg == WM_APP_SET_TOOLTIP:
            self._update_tooltip()
            return 0
        if msg == WM_APP_QUIT:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_COMMAND:
            cmd = wparam & 0xFFFF
            self._handle_command(cmd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _handle_command(self, cmd: int) -> None:
        if cmd in self._match_urls:
            url = self._match_urls[cmd]
            if url:
                threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
            return
        if cmd == CMD_MANAGE:
            threading.Thread(target=self.on_manage, daemon=True).start()
        elif cmd == CMD_REFRESH:
            threading.Thread(target=self.on_refresh, daemon=True).start()
        elif cmd == CMD_MUTE_OFF:
            threading.Thread(target=self.on_set_mute, args=(0,), daemon=True).start()
        elif cmd == CMD_MUTE_30M:
            threading.Thread(target=self.on_set_mute, args=(30,), daemon=True).start()
        elif cmd == CMD_MUTE_2H:
            threading.Thread(target=self.on_set_mute, args=(120,), daemon=True).start()
        elif cmd == CMD_MUTE_ALWAYS:
            threading.Thread(target=self.on_set_mute, args=(-1,), daemon=True).start()
        elif cmd == CMD_AUTOSTART:
            threading.Thread(target=self.on_toggle_autostart, daemon=True).start()
        elif cmd == CMD_PROV_AUTO and self.on_set_provider_mode:
            threading.Thread(target=self.on_set_provider_mode, args=("auto",), daemon=True).start()
        elif cmd == CMD_PROV_SS and self.on_set_provider_mode:
            threading.Thread(target=self.on_set_provider_mode, args=("sofascore",), daemon=True).start()
        elif cmd == CMD_PROV_FM and self.on_set_provider_mode:
            threading.Thread(target=self.on_set_provider_mode, args=("fotmob",), daemon=True).start()
        elif cmd == CMD_PROV_ES and self.on_set_provider_mode:
            threading.Thread(target=self.on_set_provider_mode, args=("espn",), daemon=True).start()
        elif cmd == CMD_EXIT:
            threading.Thread(target=self.on_exit, daemon=True).start()
