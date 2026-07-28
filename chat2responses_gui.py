#!/usr/bin/env python3
"""Native Windows control panel for the chat2responses proxy."""

from __future__ import annotations

import argparse
import base64
import ctypes
import http.client
import json
import logging
import os
import queue
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import chat2responses as core


APP_NAME = "Chat2Responses"
CONFIG_NAME = "chat2responses.config.json"
DOC_NAME = "CODEX_CONFIG.md"
MUTEX_NAME = "Local\\Chat2Responses.ControlPanel"
CONFIG_VERSION = 1

REASONING_MODES = (
    "auto",
    "drop",
    "effort",
    "object",
    "passthrough",
    "enable_thinking",
)
MAX_TOKEN_FIELDS = ("auto", "max_tokens", "max_completion_tokens")
UNKNOWN_FIELD_POLICIES = ("drop", "pass")


def application_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def config_path() -> Path:
    return application_dir() / CONFIG_NAME


def documentation_path() -> Path:
    return application_dir() / DOC_NAME


@dataclass
class AppSettings:
    upstream: str = ""
    api_key: str = ""
    extra_headers_json: str = "{}"
    listen: str = "127.0.0.1"
    port: int = 8765
    timeout: float = 600.0
    reasoning_mode: str = "auto"
    max_tokens_field: str = "auto"
    unknown_fields: str = "drop"
    stream_usage: bool = True
    split_think_tags: bool = True
    verify_tls: bool = True
    ignore_proxy_environment: bool = False
    verbose: bool = False
    log_output: bool = True
    auto_start: bool = False
    remember_key: bool = True


if os.name == "nt":
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p


def _blob_from_bytes(value: bytes) -> tuple[Any, Any]:
    buffer = ctypes.create_string_buffer(value, len(value))
    blob = DATA_BLOB(
        len(value),
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
    )
    return buffer, blob


def protect_text(value: str) -> str:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is unavailable")
    raw = value.encode("utf-8")
    input_buffer, input_blob = _blob_from_bytes(raw)
    output_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        APP_NAME,
        None,
        None,
        None,
        0x1,
        ctypes.byref(output_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        protected = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return "dpapi:" + base64.b64encode(protected).decode("ascii")
    finally:
        kernel32.LocalFree(output_blob.pbData)


def unprotect_text(value: str) -> str:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is unavailable")
    if not value.startswith("dpapi:"):
        raise ValueError("Secret is not DPAPI protected")
    raw = base64.b64decode(value[6:].encode("ascii"), validate=True)
    input_buffer, input_blob = _blob_from_bytes(raw)
    output_blob = DATA_BLOB()
    description = wintypes.LPWSTR()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        ctypes.byref(description),
        None,
        None,
        None,
        0x1,
        ctypes.byref(output_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData).decode("utf-8")
    finally:
        if description:
            kernel32.LocalFree(description)
        kernel32.LocalFree(output_blob.pbData)


def settings_to_document(settings: AppSettings) -> dict[str, Any]:
    key = protect_text(settings.api_key) if settings.remember_key and settings.api_key else ""
    headers = (
        protect_text(settings.extra_headers_json)
        if settings.extra_headers_json.strip() and settings.extra_headers_json.strip() != "{}"
        else ""
    )
    return {
        "version": CONFIG_VERSION,
        "upstream": settings.upstream,
        "api_key_protected": key,
        "extra_headers_protected": headers,
        "listen": settings.listen,
        "port": settings.port,
        "timeout": settings.timeout,
        "reasoning_mode": settings.reasoning_mode,
        "max_tokens_field": settings.max_tokens_field,
        "unknown_fields": settings.unknown_fields,
        "stream_usage": settings.stream_usage,
        "split_think_tags": settings.split_think_tags,
        "verify_tls": settings.verify_tls,
        "ignore_proxy_environment": settings.ignore_proxy_environment,
        "verbose": settings.verbose,
        "log_output": settings.log_output,
        "auto_start": settings.auto_start,
        "remember_key": settings.remember_key,
    }


def _choice(value: Any, allowed: tuple[str, ...], default: str) -> str:
    return str(value) if str(value) in allowed else default


def settings_from_document(document: Any) -> tuple[AppSettings, list[str]]:
    warnings: list[str] = []
    if not isinstance(document, dict):
        raise ValueError("配置文件根节点必须是 JSON 对象")
    if document.get("version", CONFIG_VERSION) != CONFIG_VERSION:
        warnings.append("配置文件版本不同，已按当前兼容字段读取")

    def read_secret(name: str, default: str) -> str:
        protected = document.get(name, "")
        if not protected:
            return default
        try:
            return unprotect_text(str(protected))
        except Exception:
            warnings.append(f"无法解密 {name}，已忽略该值")
            return default

    settings = AppSettings(
        upstream=str(document.get("upstream", "")),
        api_key=read_secret("api_key_protected", ""),
        extra_headers_json=read_secret("extra_headers_protected", "{}"),
        listen=str(document.get("listen", "127.0.0.1")),
        port=int(document.get("port", 8765)),
        timeout=float(document.get("timeout", 600.0)),
        reasoning_mode=_choice(document.get("reasoning_mode"), REASONING_MODES, "auto"),
        max_tokens_field=_choice(
            document.get("max_tokens_field"), MAX_TOKEN_FIELDS, "auto"
        ),
        unknown_fields=_choice(
            document.get("unknown_fields"), UNKNOWN_FIELD_POLICIES, "drop"
        ),
        stream_usage=bool(document.get("stream_usage", True)),
        split_think_tags=bool(document.get("split_think_tags", True)),
        verify_tls=bool(document.get("verify_tls", True)),
        ignore_proxy_environment=bool(
            document.get("ignore_proxy_environment", False)
        ),
        verbose=bool(document.get("verbose", False)),
        log_output=bool(document.get("log_output", True)),
        auto_start=bool(document.get("auto_start", False)),
        remember_key=bool(document.get("remember_key", True)),
    )
    return settings, warnings


def load_settings() -> tuple[AppSettings, list[str]]:
    path = config_path()
    if not path.exists():
        return AppSettings(), []
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        return settings_from_document(document)
    except Exception as error:
        return AppSettings(), [f"读取配置失败：{error}"]


def save_settings(settings: AppSettings) -> None:
    path = config_path()
    temporary = path.with_name(path.name + ".tmp")
    payload = json.dumps(
        settings_to_document(settings),
        ensure_ascii=False,
        indent=2,
    )
    temporary.write_text(payload + "\n", encoding="utf-8")
    os.replace(temporary, path)


def parse_headers(value: str) -> dict[str, str]:
    if not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(f"附加请求头不是有效 JSON：{error}") from error
    if not isinstance(parsed, dict):
        raise ValueError("附加请求头必须是 JSON 对象")
    result: dict[str, str] = {}
    for name, header_value in parsed.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("请求头名称不能为空")
        if not isinstance(header_value, (str, int, float, bool)):
            raise ValueError(f"请求头 {name} 的值必须是字符串或标量")
        text = str(header_value)
        if "\r" in name or "\n" in name or "\r" in text or "\n" in text:
            raise ValueError("请求头不能包含换行符")
        result[name] = text
    return result


if os.name == "nt":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(
        LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        WPARAM,
        LPARAM,
    )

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

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", WPARAM),
            ("lParam", LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.WORD
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadCursorW.restype = wintypes.HANDLE
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.UpdateWindow.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SetWindowTextW.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.EnableWindow.restype = wintypes.BOOL
    user32.CheckDlgButton.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT]
    user32.CheckDlgButton.restype = wintypes.BOOL
    user32.IsDlgButtonChecked.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.IsDlgButtonChecked.restype = wintypes.UINT
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT), wintypes.BOOL]
    user32.InvalidateRect.restype = wintypes.BOOL
    user32.AdjustWindowRectEx.argtypes = [ctypes.POINTER(RECT), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.AdjustWindowRectEx.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    gdi32.CreateFontW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL


WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_TABSTOP = 0x00010000
WS_BORDER = 0x00800000
WS_VSCROLL = 0x00200000
WS_CLIPCHILDREN = 0x02000000
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_MINIMIZEBOX = 0x00020000
WS_EX_CLIENTEDGE = 0x00000200

ES_LEFT = 0x0000
ES_MULTILINE = 0x0004
ES_PASSWORD = 0x0020
ES_AUTOVSCROLL = 0x0040
ES_AUTOHSCROLL = 0x0080
ES_READONLY = 0x0800
BS_PUSHBUTTON = 0x0000
BS_AUTOCHECKBOX = 0x0003
BS_GROUPBOX = 0x0007
CBS_DROPDOWNLIST = 0x0003

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_SETFONT = 0x0030
WM_APP_LOG = 0x8001
EM_SETSEL = 0x00B1
EM_REPLACESEL = 0x00C2
EM_SETLIMITTEXT = 0x00C5
EM_SETPASSWORDCHAR = 0x00CC
CB_ADDSTRING = 0x0143
CB_GETCURSEL = 0x0147
CB_SETCURSEL = 0x014E

BST_UNCHECKED = 0
BST_CHECKED = 1
SW_SHOW = 5
COLOR_WINDOW = 5
IDC_ARROW = 32512
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MB_ICONWARNING = 0x00000030
MB_ICONINFORMATION = 0x00000040
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
ERROR_ALREADY_EXISTS = 183

ID_UPSTREAM = 1001
ID_API_KEY = 1002
ID_SHOW_KEY = 1003
ID_HEADERS = 1004
ID_LISTEN = 1005
ID_PORT = 1006
ID_TIMEOUT = 1007
ID_REASONING = 1008
ID_MAX_TOKENS = 1009
ID_UNKNOWN_FIELDS = 1010
ID_STREAM_USAGE = 1011
ID_SPLIT_THINK = 1012
ID_VERIFY_TLS = 1013
ID_IGNORE_PROXY = 1014
ID_VERBOSE = 1015
ID_AUTO_START = 1016
ID_REMEMBER_KEY = 1017
ID_START = 1101
ID_STOP = 1102
ID_SAVE = 1103
ID_COPY_URL = 1104
ID_OPEN_DOC = 1105
ID_CLEAR_LOG = 1106
ID_TOGGLE_LOG = 1107


def scaled(value: int, dpi: int) -> int:
    return max(1, (value * dpi + 48) // 96)


def get_text(handle: Any) -> str:
    length = user32.GetWindowTextLengthW(handle)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(handle, buffer, length + 1)
    return buffer.value


def set_text(handle: Any, value: str) -> None:
    user32.SetWindowTextW(handle, value)


def copy_to_clipboard(owner: Any, value: str) -> None:
    if not user32.OpenClipboard(owner):
        raise ctypes.WinError(ctypes.get_last_error())
    memory = None
    try:
        user32.EmptyClipboard()
        encoded = (value + "\0").encode("utf-16-le")
        memory = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not memory:
            raise ctypes.WinError(ctypes.get_last_error())
        pointer = kernel32.GlobalLock(memory)
        if not pointer:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            ctypes.memmove(pointer, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(memory)
        if not user32.SetClipboardData(CF_UNICODETEXT, memory):
            raise ctypes.WinError(ctypes.get_last_error())
        memory = None
    finally:
        if memory:
            kernel32.GlobalFree(memory)
        user32.CloseClipboard()


def configure_dpi_awareness() -> int:
    awareness_enabled = False
    try:
        awareness = user32.SetProcessDpiAwarenessContext
        awareness.argtypes = [ctypes.c_void_p]
        awareness.restype = wintypes.BOOL
        awareness_enabled = bool(awareness(ctypes.c_void_p(-4)))
    except (AttributeError, OSError):
        try:
            fallback = user32.SetProcessDPIAware
            fallback.argtypes = []
            fallback.restype = wintypes.BOOL
            awareness_enabled = bool(fallback())
        except (AttributeError, OSError):
            pass
    try:
        get_context = user32.GetThreadDpiAwarenessContext
        get_context.argtypes = []
        get_context.restype = ctypes.c_void_p
        get_awareness = user32.GetAwarenessFromDpiAwarenessContext
        get_awareness.argtypes = [ctypes.c_void_p]
        get_awareness.restype = ctypes.c_int
        awareness_enabled = int(get_awareness(get_context())) > 0
    except (AttributeError, OSError):
        pass
    if not awareness_enabled:
        return 96
    try:
        get_dpi = user32.GetDpiForSystem
        get_dpi.argtypes = []
        get_dpi.restype = wintypes.UINT
        return int(get_dpi()) or 96
    except (AttributeError, OSError):
        return 96


class QueueLogHandler(logging.Handler):
    def __init__(self, panel: "ControlPanel") -> None:
        super().__init__()
        self.panel = panel

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stamp = time.strftime("%H:%M:%S", time.localtime(record.created))
            message = record.getMessage()
            self.panel.enqueue_log(f"{stamp}  {record.levelname:<7} {message}")
        except Exception:
            self.handleError(record)


class ControlPanel:
    WINDOW_CLASS = "Chat2ResponsesControlPanel"
    WINDOW_STYLE = WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN

    def __init__(
        self,
        mutex: Any,
        initial_settings: AppSettings | None = None,
    ) -> None:
        self.mutex = mutex
        self.dpi = configure_dpi_awareness()
        self.instance = kernel32.GetModuleHandleW(None)
        self.controls: dict[int, Any] = {}
        self.combo_values: dict[int, tuple[str, ...]] = {}
        self.log_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.server: core.CompatibilityServer | None = None
        self.server_thread: threading.Thread | None = None
        self.server_lock = threading.Lock()
        self.stop_requested = False
        self.closing = False
        if initial_settings is None:
            self.settings, startup_warnings = load_settings()
        else:
            self.settings = initial_settings
            startup_warnings = []
        self.log_output_enabled = self.settings.log_output
        self._wnd_proc_callback = WNDPROC(self._window_proc)
        self.font = self._create_font(9, 400)
        self.title_font = self._create_font(13, 600)
        self.hwnd = self._create_main_window()
        self._create_controls()
        self._apply_settings(self.settings)

        self.log_handler = QueueLogHandler(self)
        core.LOGGER.handlers.clear()
        core.LOGGER.addHandler(self.log_handler)
        core.LOGGER.propagate = False
        core.LOGGER.setLevel(logging.DEBUG if self.settings.verbose else logging.INFO)

        for warning in startup_warnings:
            self.enqueue_log(warning, "WARNING")
        user32.SetTimer(self.hwnd, 1, 500, None)

    def _create_font(self, points: int, weight: int) -> Any:
        height = -max(1, (points * self.dpi + 36) // 72)
        return gdi32.CreateFontW(
            height,
            0,
            0,
            0,
            weight,
            False,
            False,
            False,
            1,
            0,
            0,
            5,
            0,
            "Microsoft YaHei UI",
        )

    def _create_main_window(self) -> Any:
        window_class = WNDCLASSW()
        window_class.style = 0x0003
        window_class.lpfnWndProc = self._wnd_proc_callback
        window_class.hInstance = self.instance
        arrow = ctypes.cast(ctypes.c_void_p(IDC_ARROW), wintypes.LPCWSTR)
        window_class.hCursor = user32.LoadCursorW(None, arrow)
        window_class.hbrBackground = ctypes.cast(
            ctypes.c_void_p(COLOR_WINDOW + 1), wintypes.HBRUSH
        )
        window_class.lpszClassName = self.WINDOW_CLASS
        atom = user32.RegisterClassW(ctypes.byref(window_class))
        if not atom and ctypes.get_last_error() != 1410:
            raise ctypes.WinError(ctypes.get_last_error())

        client_width = scaled(900, self.dpi)
        client_height = scaled(612, self.dpi)
        rectangle = RECT(0, 0, client_width, client_height)
        if not user32.AdjustWindowRectEx(
            ctypes.byref(rectangle), self.WINDOW_STYLE, False, 0
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        width = rectangle.right - rectangle.left
        height = rectangle.bottom - rectangle.top
        x = max(0, (user32.GetSystemMetrics(0) - width) // 2)
        y = max(0, (user32.GetSystemMetrics(1) - height) // 2)
        hwnd = user32.CreateWindowExW(
            0,
            self.WINDOW_CLASS,
            f"{APP_NAME} {core.VERSION}",
            self.WINDOW_STYLE,
            x,
            y,
            width,
            height,
            None,
            None,
            self.instance,
            None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        return hwnd

    def _control(
        self,
        class_name: str,
        text_value: str,
        style: int,
        x: int,
        y: int,
        width: int,
        height: int,
        control_id: int = 0,
        ex_style: int = 0,
        font: Any = None,
    ) -> Any:
        handle = user32.CreateWindowExW(
            ex_style,
            class_name,
            text_value,
            WS_CHILD | WS_VISIBLE | style,
            scaled(x, self.dpi),
            scaled(y, self.dpi),
            scaled(width, self.dpi),
            scaled(height, self.dpi),
            self.hwnd,
            wintypes.HMENU(control_id) if control_id else None,
            self.instance,
            None,
        )
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        user32.SendMessageW(handle, WM_SETFONT, font or self.font, True)
        if control_id:
            self.controls[control_id] = handle
        return handle

    def _label(
        self, text_value: str, x: int, y: int, width: int, height: int = 22
    ) -> Any:
        return self._control("STATIC", text_value, 0, x, y, width, height)

    def _edit(
        self,
        control_id: int,
        x: int,
        y: int,
        width: int,
        height: int = 25,
        style: int = ES_LEFT | ES_AUTOHSCROLL,
    ) -> Any:
        return self._control(
            "EDIT",
            "",
            style | WS_TABSTOP,
            x,
            y,
            width,
            height,
            control_id,
            WS_EX_CLIENTEDGE,
        )

    def _button(
        self, control_id: int, text_value: str, x: int, y: int, width: int
    ) -> Any:
        return self._control(
            "BUTTON",
            text_value,
            BS_PUSHBUTTON | WS_TABSTOP,
            x,
            y,
            width,
            30,
            control_id,
        )

    def _checkbox(
        self, control_id: int, text_value: str, x: int, y: int, width: int
    ) -> Any:
        return self._control(
            "BUTTON",
            text_value,
            BS_AUTOCHECKBOX | WS_TABSTOP,
            x,
            y,
            width,
            22,
            control_id,
        )

    def _combo(
        self,
        control_id: int,
        values: tuple[str, ...],
        x: int,
        y: int,
        width: int,
    ) -> Any:
        handle = self._control(
            "COMBOBOX",
            "",
            CBS_DROPDOWNLIST | WS_TABSTOP | WS_VSCROLL,
            x,
            y,
            width,
            160,
            control_id,
            WS_EX_CLIENTEDGE,
        )
        self.combo_values[control_id] = values
        for value in values:
            value_pointer = ctypes.c_wchar_p(value)
            address = ctypes.cast(value_pointer, ctypes.c_void_p).value or 0
            user32.SendMessageW(handle, CB_ADDSTRING, 0, address)
        return handle

    def _create_controls(self) -> None:
        self._control(
            "STATIC",
            APP_NAME,
            0,
            18,
            13,
            260,
            30,
            font=self.title_font,
        )
        self.status_label = self._control(
            "STATIC", "● 已停止", 0, 744, 18, 135, 24
        )

        self._control("BUTTON", "上游连接", BS_GROUPBOX, 12, 47, 876, 169)
        self._label("上游 URL", 26, 71, 105)
        self._edit(ID_UPSTREAM, 132, 68, 738)
        self._label("API Key", 26, 103, 105)
        self._edit(ID_API_KEY, 132, 100, 590, style=ES_LEFT | ES_AUTOHSCROLL | ES_PASSWORD)
        self._checkbox(ID_SHOW_KEY, "显示", 735, 101, 60)
        self._checkbox(ID_REMEMBER_KEY, "记住 Key", 798, 101, 80)
        self._label("附加请求头", 26, 135, 105)
        self._edit(
            ID_HEADERS,
            132,
            132,
            738,
            43,
            style=ES_LEFT | ES_MULTILINE | ES_AUTOVSCROLL | WS_VSCROLL,
        )
        self._label("监听地址", 26, 186, 105)
        self._edit(ID_LISTEN, 132, 183, 180)
        self._label("端口", 329, 186, 46)
        self._edit(ID_PORT, 375, 183, 75)
        self._label("超时（秒）", 470, 186, 82)
        self._edit(ID_TIMEOUT, 552, 183, 80)

        self._control("BUTTON", "转换选项", BS_GROUPBOX, 12, 221, 876, 112)
        self._label("推理参数", 26, 247, 72)
        self._combo(ID_REASONING, REASONING_MODES, 98, 243, 150)
        self._label("Token 字段", 270, 247, 86)
        self._combo(ID_MAX_TOKENS, MAX_TOKEN_FIELDS, 356, 243, 184)
        self._label("未知字段", 566, 247, 72)
        self._combo(ID_UNKNOWN_FIELDS, UNKNOWN_FIELD_POLICIES, 638, 243, 112)
        self._checkbox(ID_STREAM_USAGE, "流式 usage", 26, 282, 120)
        self._checkbox(ID_SPLIT_THINK, "拆分 <think>", 162, 282, 130)
        self._checkbox(ID_VERIFY_TLS, "验证 TLS", 310, 282, 105)
        self._checkbox(ID_IGNORE_PROXY, "忽略系统代理", 430, 282, 130)
        self._checkbox(ID_VERBOSE, "详细日志", 577, 282, 105)
        self._checkbox(ID_AUTO_START, "启动面板后自动运行", 698, 282, 178)

        self._button(ID_START, "启动代理", 18, 344, 100)
        self._button(ID_STOP, "停止代理", 126, 344, 100)
        self._button(ID_SAVE, "保存配置", 234, 344, 100)
        self._button(ID_COPY_URL, "复制本地 URL", 342, 344, 128)
        self._button(ID_OPEN_DOC, "打开 Codex 配置说明", 478, 344, 176)
        self._button(ID_TOGGLE_LOG, "停止日志输出", 662, 344, 120)
        self._button(ID_CLEAR_LOG, "清空日志", 790, 344, 90)

        self.metrics_label = self._control(
            "STATIC", "请求：0    运行时长：00:00:00", 0, 20, 385, 500, 24
        )
        self._label("运行日志", 20, 414, 100)
        self.log_edit = self._edit(
            1200,
            18,
            436,
            862,
            158,
            style=ES_LEFT | ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY | WS_VSCROLL,
        )
        user32.SendMessageW(self.log_edit, EM_SETLIMITTEXT, 1024 * 1024, 0)
        user32.EnableWindow(self.controls[ID_STOP], False)

    def _set_checkbox(self, control_id: int, checked: bool) -> None:
        user32.CheckDlgButton(
            self.hwnd,
            control_id,
            BST_CHECKED if checked else BST_UNCHECKED,
        )

    def _is_checked(self, control_id: int) -> bool:
        return user32.IsDlgButtonChecked(self.hwnd, control_id) == BST_CHECKED

    def _set_combo(self, control_id: int, value: str) -> None:
        values = self.combo_values[control_id]
        index = values.index(value) if value in values else 0
        user32.SendMessageW(self.controls[control_id], CB_SETCURSEL, index, 0)

    def _get_combo(self, control_id: int) -> str:
        values = self.combo_values[control_id]
        index = int(user32.SendMessageW(self.controls[control_id], CB_GETCURSEL, 0, 0))
        return values[index] if 0 <= index < len(values) else values[0]

    def _apply_settings(self, settings: AppSettings) -> None:
        set_text(self.controls[ID_UPSTREAM], settings.upstream)
        set_text(self.controls[ID_API_KEY], settings.api_key)
        set_text(self.controls[ID_HEADERS], settings.extra_headers_json)
        set_text(self.controls[ID_LISTEN], settings.listen)
        set_text(self.controls[ID_PORT], str(settings.port))
        set_text(self.controls[ID_TIMEOUT], f"{settings.timeout:g}")
        self._set_combo(ID_REASONING, settings.reasoning_mode)
        self._set_combo(ID_MAX_TOKENS, settings.max_tokens_field)
        self._set_combo(ID_UNKNOWN_FIELDS, settings.unknown_fields)
        self._set_checkbox(ID_STREAM_USAGE, settings.stream_usage)
        self._set_checkbox(ID_SPLIT_THINK, settings.split_think_tags)
        self._set_checkbox(ID_VERIFY_TLS, settings.verify_tls)
        self._set_checkbox(ID_IGNORE_PROXY, settings.ignore_proxy_environment)
        self._set_checkbox(ID_VERBOSE, settings.verbose)
        self._set_checkbox(ID_AUTO_START, settings.auto_start)
        self._set_checkbox(ID_REMEMBER_KEY, settings.remember_key)
        self._set_checkbox(ID_SHOW_KEY, False)
        self.log_output_enabled = settings.log_output
        self._update_log_button()

    def _read_settings(self) -> tuple[AppSettings, dict[str, str]]:
        upstream = get_text(self.controls[ID_UPSTREAM]).strip()
        if not upstream:
            raise ValueError("请填写上游 URL")
        core.build_upstream_endpoint(upstream)
        listen = get_text(self.controls[ID_LISTEN]).strip()
        if not listen:
            raise ValueError("监听地址不能为空")
        try:
            port = int(get_text(self.controls[ID_PORT]).strip())
        except ValueError as error:
            raise ValueError("端口必须是整数") from error
        if not 1 <= port <= 65535:
            raise ValueError("端口必须在 1 到 65535 之间")
        try:
            timeout = float(get_text(self.controls[ID_TIMEOUT]).strip())
        except ValueError as error:
            raise ValueError("超时必须是数字") from error
        if not 0.1 <= timeout <= 86400:
            raise ValueError("超时必须在 0.1 到 86400 秒之间")
        headers_json = get_text(self.controls[ID_HEADERS]).strip() or "{}"
        headers = parse_headers(headers_json)
        settings = AppSettings(
            upstream=upstream,
            api_key=get_text(self.controls[ID_API_KEY]).strip(),
            extra_headers_json=headers_json,
            listen=listen,
            port=port,
            timeout=timeout,
            reasoning_mode=self._get_combo(ID_REASONING),
            max_tokens_field=self._get_combo(ID_MAX_TOKENS),
            unknown_fields=self._get_combo(ID_UNKNOWN_FIELDS),
            stream_usage=self._is_checked(ID_STREAM_USAGE),
            split_think_tags=self._is_checked(ID_SPLIT_THINK),
            verify_tls=self._is_checked(ID_VERIFY_TLS),
            ignore_proxy_environment=self._is_checked(ID_IGNORE_PROXY),
            verbose=self._is_checked(ID_VERBOSE),
            log_output=self.log_output_enabled,
            auto_start=self._is_checked(ID_AUTO_START),
            remember_key=self._is_checked(ID_REMEMBER_KEY),
        )
        return settings, headers

    def _message(self, message: str, flags: int = MB_OK) -> None:
        user32.MessageBoxW(self.hwnd, message, APP_NAME, flags)

    def enqueue_log(self, message: str, level: str | None = None) -> None:
        if not self.log_output_enabled:
            return
        if level:
            stamp = time.strftime("%H:%M:%S")
            message = f"{stamp}  {level:<7} {message}"
        self.log_queue.put(message)
        if getattr(self, "hwnd", None):
            user32.PostMessageW(self.hwnd, WM_APP_LOG, 0, 0)

    def _drain_logs(self) -> None:
        lines: list[str] = []
        while True:
            try:
                lines.append(self.log_queue.get_nowait())
            except queue.Empty:
                break
        if not lines:
            return
        current_length = user32.GetWindowTextLengthW(self.log_edit)
        if current_length > 850000:
            existing = get_text(self.log_edit)
            set_text(self.log_edit, existing[-500000:])
            current_length = user32.GetWindowTextLengthW(self.log_edit)
        end = ctypes.c_size_t(-1).value
        user32.SendMessageW(self.log_edit, EM_SETSEL, end, end)
        prefix = "\r\n" if current_length else ""
        text_value = prefix + "\r\n".join(lines)
        text_pointer = ctypes.c_wchar_p(text_value)
        address = ctypes.cast(text_pointer, ctypes.c_void_p).value or 0
        user32.SendMessageW(self.log_edit, EM_REPLACESEL, False, address)

    def _update_log_button(self) -> None:
        label = "停止日志输出" if self.log_output_enabled else "恢复日志输出"
        set_text(self.controls[ID_TOGGLE_LOG], label)

    def _toggle_log_output(self, persist: bool = True) -> None:
        if self.log_output_enabled:
            self.enqueue_log("日志输出已停止", "INFO")
            self.log_output_enabled = False
        else:
            self.log_output_enabled = True
            self.enqueue_log("日志输出已恢复", "INFO")
        self.settings.log_output = self.log_output_enabled
        self._update_log_button()
        if not persist:
            return
        try:
            settings, _headers = self._read_settings()
            save_settings(settings)
            self.settings = settings
        except Exception:
            # Invalid unsaved fields should not prevent changing the session setting.
            pass

    def _local_url(self, settings: AppSettings | None = None) -> str:
        current = settings or self.settings
        host = current.listen
        if host in {"0.0.0.0", "*"}:
            host = "127.0.0.1"
        elif host == "::":
            host = "::1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{current.port}/v1"

    def _save_from_controls(self, show_confirmation: bool) -> bool:
        try:
            settings, _headers = self._read_settings()
            save_settings(settings)
            self.settings = settings
            core.LOGGER.setLevel(logging.DEBUG if settings.verbose else logging.INFO)
            self.enqueue_log(f"配置已保存到 {config_path()}", "INFO")
            if show_confirmation:
                self._message("配置已保存。", MB_OK | MB_ICONINFORMATION)
            return True
        except Exception as error:
            self._message(str(error), MB_OK | MB_ICONERROR)
            return False

    def _set_running_state(self, running: bool) -> None:
        editable = (
            ID_UPSTREAM,
            ID_API_KEY,
            ID_HEADERS,
            ID_LISTEN,
            ID_PORT,
            ID_TIMEOUT,
            ID_REASONING,
            ID_MAX_TOKENS,
            ID_UNKNOWN_FIELDS,
            ID_STREAM_USAGE,
            ID_SPLIT_THINK,
            ID_VERIFY_TLS,
            ID_IGNORE_PROXY,
            ID_VERBOSE,
            ID_AUTO_START,
            ID_REMEMBER_KEY,
            ID_SAVE,
        )
        for control_id in editable:
            user32.EnableWindow(self.controls[control_id], not running)
        user32.EnableWindow(self.controls[ID_SHOW_KEY], not running)
        user32.EnableWindow(self.controls[ID_START], not running)
        user32.EnableWindow(self.controls[ID_STOP], running)
        set_text(self.status_label, "● 运行中" if running else "● 已停止")

    def _start_proxy(self, persist: bool = True) -> None:
        if self.server is not None:
            return
        try:
            settings, headers = self._read_settings()
            config = core.ProxyConfig(
                upstream=settings.upstream,
                listen=settings.listen,
                port=settings.port,
                timeout=settings.timeout,
                api_key=settings.api_key,
                extra_headers=headers,
                reasoning_mode=settings.reasoning_mode,
                max_tokens_field=settings.max_tokens_field,
                unknown_fields=settings.unknown_fields,
                stream_usage=settings.stream_usage,
                split_think_tags=settings.split_think_tags,
                insecure=not settings.verify_tls,
                no_env_proxy=settings.ignore_proxy_environment,
                verbose=settings.verbose,
            )
            server = core.CompatibilityServer(config)
        except Exception as error:
            self._message(f"无法启动代理：{error}", MB_OK | MB_ICONERROR)
            return

        self.settings = settings
        core.LOGGER.setLevel(logging.DEBUG if settings.verbose else logging.INFO)
        if persist:
            try:
                save_settings(settings)
            except Exception as error:
                self.enqueue_log(f"代理可运行，但配置保存失败：{error}", "WARNING")
        with self.server_lock:
            self.server = server
            self.stop_requested = False
            self.server_thread = threading.Thread(
                target=self._serve,
                args=(server,),
                name="chat2responses-http",
                daemon=True,
            )
            self.server_thread.start()
        self._set_running_state(True)
        endpoint = core.public_upstream(server.upstream_endpoint)
        self.enqueue_log(f"代理已启动：{self._local_url(settings)} -> {endpoint}", "INFO")
        if settings.listen not in {"127.0.0.1", "::1", "localhost"}:
            self.enqueue_log(f"当前监听非回环地址：{settings.listen}", "WARNING")
        try:
            prefixed = core.sync_codex_model_prefix(True)
        except Exception as error:
            self.enqueue_log(f"Codex config.toml 前缀同步失败：{error}", "WARNING")
        else:
            if prefixed:
                self.enqueue_log(
                    f"Codex config.toml：已为 {', '.join(prefixed)} 加上 c2r- 前缀", "INFO"
                )

    def _serve(self, server: core.CompatibilityServer) -> None:
        try:
            server.serve_forever(poll_interval=0.25)
        except Exception as error:
            if not self.stop_requested:
                core.LOGGER.error("代理服务异常退出：%s", error)
        finally:
            server.server_close()
            if getattr(self, "hwnd", None):
                user32.PostMessageW(self.hwnd, WM_APP_LOG, 0, 0)

    def _stop_proxy(self, announce: bool = True) -> None:
        with self.server_lock:
            server = self.server
            thread = self.server_thread
            if server is None:
                return
            self.stop_requested = True
        self._capture_metrics(server)
        if thread is not None and thread.is_alive():
            shutdown_complete = getattr(server, "_BaseServer__is_shut_down", None)
            if shutdown_complete is not None and shutdown_complete.is_set():
                setattr(server, "_BaseServer__shutdown_request", True)
            else:
                server.shutdown()
        else:
            server.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self.server_lock:
            if self.server is server:
                self.server = None
                self.server_thread = None
        self._set_running_state(False)
        try:
            restored = core.sync_codex_model_prefix(False)
        except Exception as error:
            self.enqueue_log(f"Codex config.toml 前缀还原失败：{error}", "WARNING")
        else:
            if restored:
                self.enqueue_log(
                    f"Codex config.toml：已移除 {', '.join(restored)} 的 c2r- 前缀", "INFO"
                )
        if announce:
            self.enqueue_log("代理已停止", "INFO")

    def _capture_metrics(self, server: core.CompatibilityServer) -> None:
        elapsed = max(0, int(time.time() - server.started_at))
        self.last_request_count = server.request_count
        self.last_elapsed = elapsed

    def _update_metrics(self) -> None:
        server = self.server
        thread = self.server_thread
        if server is not None and thread is not None and not thread.is_alive():
            unexpected = not self.stop_requested
            self._capture_metrics(server)
            with self.server_lock:
                if self.server is server:
                    self.server = None
                    self.server_thread = None
            self._set_running_state(False)
            if unexpected:
                self.enqueue_log("代理服务已意外停止", "ERROR")
            server = None
        if server is not None:
            requests = server.request_count
            elapsed = max(0, int(time.time() - server.started_at))
        else:
            requests = getattr(self, "last_request_count", 0)
            elapsed = getattr(self, "last_elapsed", 0)
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        set_text(
            self.metrics_label,
            f"请求：{requests}    运行时长：{hours:02d}:{minutes:02d}:{seconds:02d}",
        )

    def _toggle_key_visibility(self) -> None:
        visible = self._is_checked(ID_SHOW_KEY)
        password_character = 0 if visible else ord("*")
        user32.SendMessageW(
            self.controls[ID_API_KEY], EM_SETPASSWORDCHAR, password_character, 0
        )
        user32.InvalidateRect(self.controls[ID_API_KEY], None, True)

    def _copy_local_url(self) -> None:
        try:
            listen = get_text(self.controls[ID_LISTEN]).strip()
            port = int(get_text(self.controls[ID_PORT]).strip())
            if not listen or not 1 <= port <= 65535:
                raise ValueError
            value = self._local_url(AppSettings(listen=listen, port=port))
            copy_to_clipboard(self.hwnd, value)
            self.enqueue_log(f"已复制本地 URL：{value}", "INFO")
        except Exception:
            self._message("监听地址或端口无效。", MB_OK | MB_ICONERROR)

    def _open_documentation(self) -> None:
        path = documentation_path()
        if not path.exists():
            self._message(f"未找到配置说明：\n{path}", MB_OK | MB_ICONERROR)
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except OSError as error:
            self._message(f"无法打开配置说明：{error}", MB_OK | MB_ICONERROR)

    def _handle_command(self, command_id: int) -> None:
        if command_id == ID_SHOW_KEY:
            self._toggle_key_visibility()
        elif command_id == ID_START:
            self._start_proxy()
        elif command_id == ID_STOP:
            self._stop_proxy()
        elif command_id == ID_SAVE:
            self._save_from_controls(show_confirmation=True)
        elif command_id == ID_COPY_URL:
            self._copy_local_url()
        elif command_id == ID_OPEN_DOC:
            self._open_documentation()
        elif command_id == ID_TOGGLE_LOG:
            self._toggle_log_output()
        elif command_id == ID_CLEAR_LOG:
            set_text(self.log_edit, "")

    def _close(self) -> None:
        if self.closing:
            return
        self.closing = True
        user32.KillTimer(self.hwnd, 1)
        self._stop_proxy(announce=False)
        if self.log_handler in core.LOGGER.handlers:
            core.LOGGER.removeHandler(self.log_handler)
        user32.DestroyWindow(self.hwnd)

    def _window_proc(
        self,
        hwnd: Any,
        message: int,
        wparam: int,
        lparam: int,
    ) -> int:
        try:
            if message == WM_COMMAND:
                self._handle_command(int(wparam) & 0xFFFF)
                return 0
            if message == WM_TIMER:
                self._update_metrics()
                self._drain_logs()
                return 0
            if message == WM_APP_LOG:
                self._drain_logs()
                self._update_metrics()
                return 0
            if message == WM_CLOSE:
                self._close()
                return 0
            if message == WM_DESTROY:
                if self.font:
                    gdi32.DeleteObject(self.font)
                    self.font = None
                if self.title_font:
                    gdi32.DeleteObject(self.title_font)
                    self.title_font = None
                user32.PostQuitMessage(0)
                return 0
        except Exception as error:
            try:
                self.enqueue_log(f"面板操作失败：{error}", "ERROR")
                self._message(str(error), MB_OK | MB_ICONERROR)
            except Exception:
                pass
            return 0
        return int(user32.DefWindowProcW(hwnd, message, wparam, lparam))

    def run(self) -> int:
        user32.ShowWindow(self.hwnd, SW_SHOW)
        user32.UpdateWindow(self.hwnd)
        if self.settings.auto_start:
            user32.PostMessageW(self.hwnd, WM_COMMAND, ID_START, 0)
        message = MSG()
        while True:
            result = int(user32.GetMessageW(ctypes.byref(message), None, 0, 0))
            if result == 0:
                return 0
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            user32.TranslateMessage(ctypes.byref(message))
            user32.DispatchMessageW(ctypes.byref(message))


def self_test() -> None:
    import tempfile

    # 让面板启动/停止代理时的 Codex 前缀同步只作用于临时目录，不碰真实配置。
    codex_home = tempfile.mkdtemp(prefix="c2r-selftest-")
    previous_codex_home = os.environ.get("CODEX_HOME")
    os.environ["CODEX_HOME"] = codex_home
    with open(os.path.join(codex_home, "config.toml"), "w", encoding="utf-8") as handle:
        handle.write('model = "gpt-5.6-sol"\n')

    sample_value = "self-test-value"
    settings = AppSettings(
        upstream="http://127.0.0.1:1/v1",
        api_key=sample_value,
        extra_headers_json='{"X-Self-Test":"ok"}',
        port=8765,
        log_output=False,
    )
    document = settings_to_document(settings)
    assert str(document["api_key_protected"]).startswith("dpapi:")
    assert str(document["extra_headers_protected"]).startswith("dpapi:")
    restored, warnings = settings_from_document(document)
    assert not warnings
    assert restored.api_key == sample_value
    assert restored.extra_headers_json == settings.extra_headers_json
    assert restored.log_output is False

    config = core.ProxyConfig(
        upstream=settings.upstream,
        listen="127.0.0.1",
        port=0,
        api_key=sample_value,
        extra_headers={"X-Self-Test": "ok"},
        no_env_proxy=True,
    )
    server = core.CompatibilityServer(config)
    bound_port = int(server.server_address[1])
    expected_authorization = "Bearer " + sample_value
    assert server.upstream_headers({}, False)["Authorization"] == expected_authorization
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1], timeout=2
        )
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        connection.close()
        assert response.status == 200
        assert payload == {"ok": True}
    finally:
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    rebound = core.CompatibilityServer(
        core.ProxyConfig(
            upstream=settings.upstream,
            listen="127.0.0.1",
            port=bound_port,
            no_env_proxy=True,
        )
    )
    rebound.server_close()
    panel = ControlPanel(
        None,
        AppSettings(
            upstream=settings.upstream,
            api_key=sample_value,
            listen="127.0.0.1",
            port=bound_port,
            ignore_proxy_environment=True,
        ),
    )
    assert panel.hwnd
    assert get_text(panel.controls[ID_REASONING]) == "auto"
    assert get_text(panel.controls[ID_UNKNOWN_FIELDS]) == "drop"
    assert get_text(panel.controls[ID_TOGGLE_LOG]) == "停止日志输出"
    panel._toggle_log_output(persist=False)
    assert panel.log_output_enabled is False
    assert get_text(panel.controls[ID_TOGGLE_LOG]) == "恢复日志输出"
    panel._toggle_log_output(persist=False)
    assert panel.log_output_enabled is True
    panel._start_proxy(persist=False)
    assert panel.server is not None
    with open(os.path.join(codex_home, "config.toml"), "r", encoding="utf-8") as handle:
        assert 'model = "c2r-gpt-5.6-sol"' in handle.read()
    panel_connection = http.client.HTTPConnection("127.0.0.1", bound_port, timeout=2)
    panel_connection.request("GET", "/healthz")
    panel_response = panel_connection.getresponse()
    panel_response.read()
    panel_connection.close()
    assert panel_response.status == 200
    panel._stop_proxy(announce=False)
    assert panel.server is None
    with open(os.path.join(codex_home, "config.toml"), "r", encoding="utf-8") as handle:
        assert 'model = "gpt-5.6-sol"' in handle.read()
    if previous_codex_home is None:
        del os.environ["CODEX_HOME"]
    else:
        os.environ["CODEX_HOME"] = previous_codex_home
    released = core.CompatibilityServer(
        core.ProxyConfig(
            upstream=settings.upstream,
            listen="127.0.0.1",
            port=bound_port,
            no_env_proxy=True,
        )
    )
    released.server_close()
    panel._close()
    print("gui self-test: ok")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Chat2Responses Windows control panel")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {core.VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    if os.name != "nt":
        print("Chat2Responses control panel requires Windows", file=sys.stderr)
        return 2
    if args.self_test:
        self_test()
        return 0

    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    mutex_error = ctypes.get_last_error()
    if not mutex:
        user32.MessageBoxW(
            None,
            "无法创建单实例锁。",
            APP_NAME,
            MB_OK | MB_ICONERROR,
        )
        return 2
    if mutex_error == ERROR_ALREADY_EXISTS:
        user32.MessageBoxW(
            None,
            "控制面板已经在运行。",
            APP_NAME,
            MB_OK | MB_ICONINFORMATION,
        )
        kernel32.CloseHandle(mutex)
        return 1
    try:
        panel = ControlPanel(mutex)
        return panel.run()
    except Exception as error:
        user32.MessageBoxW(
            None,
            f"控制面板启动失败：{error}",
            APP_NAME,
            MB_OK | MB_ICONERROR,
        )
        return 2
    finally:
        kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
