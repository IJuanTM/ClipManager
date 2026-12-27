import audioop
import ctypes
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import wave
import winsound
from collections import Counter, deque
from contextlib import contextmanager, suppress
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from threading import Lock, Thread
from typing import TYPE_CHECKING

if __name__ != "__main__":
    import obspython as obs

if TYPE_CHECKING:
    # OBS injects script_path() into this module's namespace at load; there is nothing to import.
    def script_path() -> str: ...


SCRIPT_VERSION = "1.3.0"
TOAST_ERROR_FILE = "toast_errors.log"


# -------------------- toast popup (runs as a separate process) --------------------
# Per-pixel alpha via Win32 UpdateLayeredWindow, not tkinter chroma-key, so the shadow can fade out without a fringe.
TOASTS = {
    "replay_saved": {"icon": "success", "self_contained": True, "text": "Replay saved"},
    "replay_failed": {
        "icon": "failure",
        "self_contained": True,
        "text": "Saving failed",
    },
    "buffer_on": {"icon": "record", "self_contained": True, "text": "Replay on"},
    "buffer_off": {
        "icon": "record-slash",
        "self_contained": True,
        "text": "Replay off",
    },
    "game_on": {
        "icon": "game-capture-on",
        "self_contained": False,
        "badge": "#3b82f6",
        "text": "Game clipping on",
    },
    "game_off": {
        "icon": "game-capture-off",
        "self_contained": False,
        "badge": "#6b7280",
        "text": "Game clipping off",
    },
    "game_failed": {
        "icon": "failure",
        "self_contained": True,
        "text": "Capture failed",
    },
    "game_detecting": {
        "icon": "info",
        "self_contained": True,
        "text": "Game detected",
    },
    "game_connecting": {
        "icon": "info",
        "self_contained": True,
        "text": "Connecting capture",
    },
    "game_ending": {
        "icon": "game-capture-off",
        "self_contained": False,
        "badge": "#6b7280",
        "text": "Game closed",
    },
    "warning": {"icon": "warning", "self_contained": True, "text": "Warning"},
    "info": {"icon": "info", "self_contained": True, "text": "Info"},
    "desktop_on": {
        "icon": "display-capture-on",
        "self_contained": False,
        "badge": "#3b82f6",
        "text": "Desktop capture on",
    },
    "desktop_off": {
        "icon": "display-capture-off",
        "self_contained": False,
        "badge": "#6b7280",
        "text": "Desktop capture off",
    },
    "mic_on": {
        "icon": "microphone-on",
        "self_contained": False,
        "badge": "#3b82f6",
        "text": "Microphone on",
    },
    "mic_off": {
        "icon": "microphone-off",
        "self_contained": False,
        "badge": "#6b7280",
        "text": "Microphone off",
    },
    "monitor_on": {
        "icon": "headset-monitor-on",
        "self_contained": False,
        "badge": "#3b82f6",
        "text": "Listening on",
    },
    "monitor_off": {
        "icon": "headset-monitor-off",
        "self_contained": False,
        "badge": "#6b7280",
        "text": "Listening off",
    },
}
# Verbose "still working" toasts - popup only, so they get no per-toast sound picker / sound file.
STATUS_TOAST_KEYS = {"game_detecting", "game_connecting", "game_ending"}
SOUND_DEFAULT_FILES = {
    "replay_saved": "success.wav",
    "replay_failed": "failure.wav",
    "buffer_on": "on.wav",
    "buffer_off": "off.wav",
    "game_on": "on.wav",
    "game_off": "off.wav",
    "game_failed": "failure.wav",
    "warning": "failure.wav",
    "info": "on.wav",
    "desktop_on": "on.wav",
    "desktop_off": "off.wav",
    "mic_on": "on.wav",
    "mic_off": "off.wav",
    "monitor_on": "on.wav",
    "monitor_off": "off.wav",
}
ICON_CANVAS = 512
ICON_CONTENT_REF = 410  # measured content diameter shared across all the icon assets
# Self-contained icons (success/failure/record/record-slash) include their own circle; scale 2.0 matches that circle exactly to the drawn circle behind glyph-only icons.
SELF_CONTAINED_ICON_SCALE = 2.0
GLYPH_ICON_SCALE = 1.1
# Only the "on" (slash-free) variant's bbox is trustworthy for measuring an off-center glyph - the "off" variant's bbox is dominated by its symmetric diagonal slash regardless of where the glyph sits.
ICON_Y_OFFSET_SRC_PX = {
    "display-capture-on": 12.5, "display-capture-off": 12.5}
ICON_Y_NUDGE_PX = 1
TOAST_HOLD_SECONDS = 2.0
# must be >= the distinct toast kinds passed to notify()/show_popup(), one state slot each
TOAST_MAX_SLOTS = 9
STATE_POLL_SECONDS = 0.1
TOAST_MUTEX_NAME = "Local\\ClipManagerToastStateMutex"

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\seguisb.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
]

if __name__ == "__main__" and sys.argv[1:2] == ["--restart-obs"]:
    _, _, obs_pid, obs_dir, obs_cmdline = sys.argv
    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    SYNCHRONIZE, PROCESS_TERMINATE = 0x00100000, 0x0001
    h = k32.OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE, False, int(obs_pid))
    if not h:
        sys.exit(1)
    k32.TerminateProcess(h, 1)
    exited = k32.WaitForSingleObject(h, 30000) == 0
    k32.CloseHandle(h)
    if not exited:
        sys.exit(1)
    # Clears the killed run's unclean-shutdown marker, else the relaunch blocks on OBS's "launch in safe mode?" prompt.
    for f in (Path(os.environ.get("APPDATA", "")) / "obs-studio" / ".sentinel").glob(
        "run_*"
    ):
        with suppress(OSError):
            f.unlink()
    try:
        subprocess.Popen(
            obs_cmdline,
            cwd=obs_dir,
            creationflags=subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    except OSError as e:
        ctypes.windll.user32.MessageBoxW(
            None,
            f"OBS was closed to recover a stuck replay buffer but couldn't be started again:\n{e}",
            "Clip Manager",
            0x30,  # MB_ICONWARNING
        )
        sys.exit(1)
    sys.exit(0)

if __name__ == "__main__":
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageFilter

    # Physical-pixel rendering so the toast isn't DWM-upscaled (soft, undersized) on displays over 100% scaling; safe only because this is a standalone process, not OBS's embedded Python.
    with suppress(Exception):
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

    def round_px(x):
        # Round-half-up, not Python's round-half-to-even, so a .5 doesn't break differently between otherwise-identical toasts depending on parity alone.
        return math.floor(x + 0.5)

    def hex_to_rgb(h):
        h = h.lstrip("#")
        return tuple(int(h[i: i + 2], 16) for i in (0, 2, 4))

    def load_font(size):
        for path in FONT_CANDIDATES:
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        return ImageFont.load_default()

    def thick_line(draw, points, width, fill):
        pts = list(points)
        draw.line(pts, fill=fill, width=width,
                  joint="curve" if len(pts) > 2 else None)
        r = width / 2
        for x, y in (pts[0], pts[-1]):
            draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)

    def load_icon(name):
        return Image.open(Path(__file__).with_name("icons") / f"{name}.png").convert(
            "RGBA"
        )

    def paste_icon(base, icon_name, cx, cy, target_diameter, ss):
        icon = load_icon(icon_name)
        scale = target_diameter / ICON_CONTENT_REF
        size = round_px(ICON_CANVAS * scale)
        icon = icon.resize((size, size), Image.LANCZOS)
        y_correction = round_px(ICON_Y_OFFSET_SRC_PX.get(icon_name, 0) * scale)
        y_nudge = round_px(ICON_Y_NUDGE_PX * ss)
        dest_x = round_px(cx - size / 2)
        dest_y = round_px(cy - size / 2) - y_correction + y_nudge
        base.alpha_composite(icon, dest=(dest_x, dest_y))

    def render_toast(spec, wnd_h, ss=3):
        pad = round_px(wnd_h * 16 / 96)
        rect_h = wnd_h - 2 * pad
        corner_r = rect_h * 0.125
        badge_r = rect_h * (18 / 64)
        divider_x = pad + rect_h
        divider_inset = rect_h * 0.25
        text_x = divider_x + rect_h * 0.1875
        font_size = max(round_px(rect_h * (18 / 64)), 10)

        def S(v): return round_px(v * ss)
        font = load_font(S(font_size))
        tb = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox(
            (0, 0), spec["text"], font=font
        )
        content_inset = rect_h * (0.5 - 18 / 64)
        rect_w = round_px(
            (text_x - pad) + (tb[2] - tb[0]) / ss + content_inset)
        wnd_w = rect_w + 2 * pad

        shadow_margin = round_px(wnd_h * 0.35)
        shadow_dy = round_px(wnd_h * 0.06)
        shadow_blur = round_px(wnd_h * 0.13)

        canvas_w, canvas_h = wnd_w + 2 * shadow_margin, wnd_h + 2 * shadow_margin

        base = Image.new("RGBA", (S(canvas_w), S(canvas_h)), (0, 0, 0, 0))

        shadow = Image.new("RGBA", (S(canvas_w), S(canvas_h)), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            (
                S(shadow_margin + pad),
                S(shadow_margin + pad + shadow_dy),
                S(shadow_margin + pad + rect_w),
                S(shadow_margin + pad + rect_h + shadow_dy),
            ),
            radius=S(corner_r),
            fill=(0, 0, 0, 140),
        )
        base.alpha_composite(shadow.filter(
            ImageFilter.GaussianBlur(S(shadow_blur))))

        mask = Image.new("L", (S(rect_w), S(rect_h)), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, S(rect_w) - 1, S(rect_h) - 1), radius=S(corner_r), fill=255
        )
        grad = Image.new("RGB", (S(rect_w), S(rect_h)))
        top_c, bot_c = (40, 40, 43), (20, 20, 22)
        gd = ImageDraw.Draw(grad)
        for y in range(S(rect_h)):
            t = y / max(S(rect_h) - 1, 1)
            gd.line(
                [(0, y), (S(rect_w), y)],
                fill=tuple(
                    round_px(top_c[i] + (bot_c[i] - top_c[i]) * t) for i in range(3)
                ),
            )
        grad_rgba = grad.convert("RGBA")
        grad_rgba.putalpha(mask)
        base.alpha_composite(
            grad_rgba, dest=(S(shadow_margin + pad), S(shadow_margin + pad))
        )

        draw = ImageDraw.Draw(base)
        bcx, bcy = S(shadow_margin + pad + rect_h /
                     2), S(shadow_margin + wnd_h / 2)
        br = S(badge_r)
        if spec["self_contained"]:
            # Matches the glyph-only badge circle's diameter exactly, so every badge is the same size.
            paste_icon(
                base,
                spec["icon"],
                bcx,
                bcy,
                target_diameter=SELF_CONTAINED_ICON_SCALE * br,
                ss=ss,
            )
        else:
            draw.ellipse(
                (bcx - br, bcy - br, bcx + br, bcy + br), fill=hex_to_rgb(spec["badge"])
            )
            paste_icon(
                base,
                spec["icon"],
                bcx,
                bcy,
                target_diameter=GLYPH_ICON_SCALE * br,
                ss=ss,
            )

        dx = S(shadow_margin + divider_x)
        thick_line(
            draw,
            [
                (dx, S(shadow_margin + pad + divider_inset)),
                (dx, S(shadow_margin + pad + rect_h - divider_inset)),
            ],
            S(2),
            (110, 110, 115, 255),
        )

        center_y = S(shadow_margin + wnd_h / 2)
        text_x_px = S(shadow_margin + text_x)
        # Fixed-reference vertical centering (not each string's own bbox), so labels with and without descenders land on an identical row instead of visibly jumping between toasts.
        ref_bbox = draw.textbbox((0, 0), "Ag", font=font)
        ty = center_y - (ref_bbox[1] + ref_bbox[3]) / 2 + S(2)
        bbox = draw.textbbox((0, 0), spec["text"], font=font)
        draw.text(
            (text_x_px - bbox[0], ty),
            spec["text"],
            font=font,
            fill=(255, 255, 255, 255),
        )

        return (
            base.resize((canvas_w, canvas_h), Image.LANCZOS),
            shadow_margin,
            rect_h,
            wnd_w,
        )

    def to_premultiplied_bgra(img: "Image.Image") -> bytes:
        r, g, b, a = img.split()
        premul = Image.merge(
            "RGBA",
            (
                ImageChops.multiply(b, a),
                ImageChops.multiply(g, a),
                ImageChops.multiply(r, a),
                a,
            ),
        )
        return premul.tobytes("raw", "RGBA")

    # -------------------- Win32 layered window --------------------
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    class SIZE(ctypes.Structure):
        _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER),
                    ("bmiColors", wintypes.DWORD * 3)]

    WS_EX_LAYERED = 0x00080000
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    WS_EX_TOPMOST = 0x00000008
    WS_POPUP = 0x80000000
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    ULW_ALPHA = 0x00000002
    AC_SRC_OVER = 0x00
    AC_SRC_ALPHA = 0x01
    BI_RGB = 0
    HWND_TOPMOST = wintypes.HWND(-1)
    SW_SHOWNA = 8

    # Explicit argtypes throughout - ctypes' default marshalling silently truncates pointer-sized values on 64-bit Windows.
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
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.DeleteDC.argtypes = [wintypes.HDC]

    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]

    user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(POINT),
        ctypes.POINTER(SIZE),
        wintypes.HDC,
        ctypes.POINTER(POINT),
        wintypes.COLORREF,
        ctypes.POINTER(BLENDFUNCTION),
        wintypes.DWORD,
    ]
    user32.UpdateLayeredWindow.restype = wintypes.BOOL

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL

    gdi32.CreateRectRgn.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    gdi32.CreateRectRgn.restype = wintypes.HRGN
    user32.SetWindowRgn.argtypes = [
        wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    user32.SetWindowRgn.restype = ctypes.c_int

    kernel32.CreateMutexW.argtypes = [
        wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    WAIT_OBJECT_0 = 0x0
    WAIT_ABANDONED = 0x80
    WAIT_INFINITE = 0xFFFFFFFF

    def acquire_state_lock():
        # A named mutex (visible across processes by name) prevents two same-kind toasts from both reading "nothing showing yet" and both creating an orphaned window.
        mutex = kernel32.CreateMutexW(None, False, TOAST_MUTEX_NAME)
        result = kernel32.WaitForSingleObject(mutex, WAIT_INFINITE)
        if result not in (WAIT_OBJECT_0, WAIT_ABANDONED):
            # Never took ownership, so close without ReleaseMutex, which on an unowned mutex can corrupt another process's lock.
            kernel32.CloseHandle(mutex)
            return None
        return mutex

    def release_state_lock(mutex):
        if mutex is None:
            return
        kernel32.ReleaseMutex(mutex)
        kernel32.CloseHandle(mutex)

    def push_bitmap(hwnd, img, x, y):
        hdc_screen = user32.GetDC(None)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = img.width
        # Negative = top-down, matching PIL's row order.
        bmi.bmiHeader.biHeight = -img.height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbitmap = gdi32.CreateDIBSection(
            hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0
        )
        if not hbitmap or not bits_ptr.value:
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)
            return
        old_bitmap = gdi32.SelectObject(hdc_mem, hbitmap)

        pixel_data = to_premultiplied_bgra(img)
        ctypes.memmove(bits_ptr, pixel_data, len(pixel_data))

        size = SIZE(img.width, img.height)
        pos = POINT(x, y)
        src_pos = POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

        user32.UpdateLayeredWindow(
            hwnd,
            hdc_screen,
            ctypes.byref(pos),
            ctypes.byref(size),
            hdc_mem,
            ctypes.byref(src_pos),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )

        gdi32.SelectObject(hdc_mem, old_bitmap)
        gdi32.DeleteObject(hbitmap)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)

    def create_layered_window(img, x, y):
        hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
            "STATIC",
            "",
            WS_POPUP,
            x,
            y,
            img.width,
            img.height,
            None,
            None,
            kernel32.GetModuleHandleW(None),
            None,
        )
        if not hwnd:
            return None
        push_bitmap(hwnd, img, x, y)
        user32.ShowWindow(hwnd, SW_SHOWNA)
        return hwnd

    def clip_to_primary_monitor(hwnd, x, y, w, h, screen_w, screen_h):
        # Clips to GetSystemMetrics(0/1) so mid-slide and off-screen animation positions don't land on an adjacent monitor in an extended desktop.
        left = max(0, -x)
        top = max(0, -y)
        right = max(left, min(w, screen_w - x))
        bottom = max(top, min(h, screen_h - y))
        if left == 0 and top == 0 and right >= w and bottom >= h:
            user32.SetWindowRgn(hwnd, None, True)
            return
        hrgn = gdi32.CreateRectRgn(left, top, right, bottom)
        if not user32.SetWindowRgn(hwnd, hrgn, True):
            gdi32.DeleteObject(hrgn)

    def move_window(hwnd, x, y, w, h, screen_w, screen_h):
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, 0,
                            0, SWP_NOSIZE | SWP_NOACTIVATE)
        clip_to_primary_monitor(hwnd, x, y, w, h, screen_w, screen_h)

    def ease_out_cubic(t):
        return 1 - (1 - t) ** 3

    def animate_slide(
        hwnd, x_from, x_to, y, w, h, screen_w, screen_h, duration=0.15, steps=24
    ):
        for i in range(steps + 1):
            t = ease_out_cubic(i / steps)
            move_window(
                hwnd,
                round_px(x_from + (x_to - x_from) * t),
                y,
                w,
                h,
                screen_w,
                screen_h,
            )
            time.sleep(duration / steps)

    # -------------------- cross-process coordination --------------------
    def state_file_path() -> Path:
        return Path(__file__).with_name("toast_state.json")

    def read_state() -> dict:
        with suppress(Exception):
            return json.loads(state_file_path().read_text())
        return {}

    def write_state(state: dict):
        tmp = state_file_path().with_name(f"toast_state.{os.getpid()}.tmp")
        with suppress(Exception):
            tmp.write_text(json.dumps(state))
            os.replace(tmp, state_file_path())

    def prune_dead_entries(state: dict) -> dict:
        return {k: v for k, v in state.items() if user32.IsWindow(v["hwnd"])}

    def claim_slide_out(kind: str, hwnd) -> bool:
        # Re-checked under the lock so a same-kind toast can't repaint this window after it's committed to leaving.
        mutex = acquire_state_lock()
        try:
            state = read_state()
            entry = state.get(kind)
            if not entry or entry.get("hwnd") != hwnd:
                return True
            if time.time() - entry["last_update"] < entry["hold"]:
                return False
            entry["closing"] = True
            write_state(state)
            return True
        finally:
            release_state_lock(mutex)

    def show_toast(kind: str, toast_key: str, cfg: dict):
        spec = TOASTS.get(toast_key)
        if not spec:
            raise ValueError(f"Unknown toast key: {toast_key}")
        if cfg.get("text_override"):
            spec = {**spec, "text": cfg["text_override"]}

        vpos = cfg.get("vpos") or "top"
        hpos = cfg.get("hpos") or "right"
        scale = cfg.get("scale") or 1.0
        hold_seconds = cfg.get("hold_seconds") or TOAST_HOLD_SECONDS
        # `or` would wrongly discard an explicit 0ms (instant slide), which the UI allows.
        slide_in_ms = cfg.get("slide_in_ms")
        slide_out_ms = cfg.get("slide_out_ms")
        slide_in_s = (150 if slide_in_ms is None else slide_in_ms) / 1000
        slide_out_s = (150 if slide_out_ms is None else slide_out_ms) / 1000

        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        wnd_h = round_px((cfg.get("height_override") or screen_h / 12) * scale)

        img, shadow_margin, rect_h, wnd_w = render_toast(spec, wnd_h)
        margin = cfg.get("edge_margin")
        margin_x = margin_y = margin if margin is not None else round_px(
            screen_h / 80)
        # Visible gap is (stack_step - rect_h), since rect_h already excludes the pill's own internal padding.
        desired_gap = cfg.get("stack_gap")
        if desired_gap is None:
            desired_gap = margin_y / 2
        stack_step = rect_h + desired_gap

        if hpos == "left":
            target_x = margin_x - shadow_margin
        elif hpos == "center":
            target_x = (screen_w - wnd_w) // 2 - shadow_margin
        else:
            target_x = screen_w - wnd_w - margin_x - shadow_margin
        start_x = -img.width if hpos == "left" else screen_w

        # Decide-and-create happens inside the cross-process lock - two same-kind toasts arriving together must not both conclude "nothing showing yet".
        mutex = acquire_state_lock()
        try:
            state = prune_dead_entries(read_state())
            existing = state.get(kind)
            if existing and not existing.get("closing"):
                # The owning process animates and times the window, so it needs this toast's x / width / hold, not the ones it was created with.
                existing.update(
                    x=target_x, w=img.width, hold=hold_seconds, last_update=time.time()
                )
                push_bitmap(existing["hwnd"], img, target_x, existing["y"])
                write_state(state)
                hwnd = None
            else:
                used_slots = {v["slot"] for v in state.values()}
                slot = next(
                    (s for s in range(TOAST_MAX_SLOTS) if s not in used_slots), 0
                )
                stack_offset = slot * stack_step
                if vpos == "top":
                    target_y = round_px(
                        margin_y - shadow_margin + stack_offset)
                else:
                    target_y = round_px(
                        screen_h - wnd_h - margin_y - shadow_margin - stack_offset
                    )
                hwnd = create_layered_window(img, start_x, target_y)
                if not hwnd:
                    raise RuntimeError(
                        f"CreateWindowExW failed (error {ctypes.GetLastError()})"
                    )
                state[kind] = {
                    "hwnd": hwnd,
                    "x": target_x,
                    "y": target_y,
                    "w": img.width,
                    "hold": hold_seconds,
                    "slot": slot,
                    "last_update": time.time(),
                }
                write_state(state)
        finally:
            release_state_lock(mutex)

        if not hwnd:
            return

        animate_slide(
            hwnd,
            start_x,
            target_x,
            target_y,
            img.width,
            img.height,
            screen_w,
            screen_h,
            duration=slide_in_s,
        )

        x, w = target_x, img.width
        while True:
            time.sleep(STATE_POLL_SECONDS)
            # Python opens files without FILE_SHARE_DELETE, so an unlocked read here makes a writer's os.replace fail.
            mutex = acquire_state_lock()
            try:
                entry = read_state().get(kind)
            finally:
                release_state_lock(mutex)
            # A missing/changed entry means the state file was lost or reassigned; still tear down the window this process owns.
            if not entry or entry.get("hwnd") != hwnd:
                break
            if (entry["x"], entry["w"]) != (x, w):
                x, w = entry["x"], entry["w"]
                move_window(hwnd, x, target_y, w,
                            img.height, screen_w, screen_h)
            if time.time() - entry["last_update"] >= entry["hold"] and claim_slide_out(
                kind, hwnd
            ):
                break

        animate_slide(
            hwnd,
            x,
            -w if hpos == "left" else screen_w,
            target_y,
            w,
            img.height,
            screen_w,
            screen_h,
            duration=slide_out_s,
        )
        user32.DestroyWindow(hwnd)

        mutex = acquire_state_lock()
        try:
            state = read_state()
            if state.get(kind, {}).get("hwnd") == hwnd:
                del state[kind]
                write_state(state)
        finally:
            release_state_lock(mutex)

    if len(sys.argv) > 3:
        try:
            show_toast(sys.argv[1], sys.argv[2], json.loads(sys.argv[3]))
        except Exception:
            # pythonw has no stderr, so the OBS side relays this file to the Script Log.
            with suppress(OSError), Path(__file__).with_name(TOAST_ERROR_FILE).open(
                "a", encoding="utf-8"
            ) as error_file:
                error_file.write(
                    f"{datetime.now():%H:%M:%S} {sys.argv[1]}/{sys.argv[2]}\n{traceback.format_exc()}"
                )
    sys.exit(0)


# -------------------- constants / settings keys --------------------
class CONSTANTS:
    FILENAME_PROHIBITED_CHARS = r'/\:"<>*?|%'
    PATH_PROHIBITED_CHARS = r'"<>*?|%'
    DEFAULT_FILENAME_FORMAT = "%NAME_%d.%m.%Y_%H-%M-%S"


class ConfigTypes:
    PROFILE = 0
    USER = 1


class VARIABLES:
    script_settings = None
    hotkey_ids: dict = {}
    aliases: dict[Path, str] = {}
    clip_exe_history: deque | None = None
    # held source ref keeps its signal handler alive; released on reconnect/unload
    mic_signal_source = None
    buffer_restart_depth = 0
    buffer_restart_lock = Lock()
    auto_buffer_exceptions: set = set()
    window_capture_games: set = set()
    # The info dict holds an open SYNCHRONIZE handle so the PID can't be recycled while tracked.
    linked_games: dict = {}
    handled_games: dict = {}
    game_empty_since = 0.0
    active_game_pid = 0
    pending_hook_pid = 0
    pending_hook_exe = ""
    pending_window_spec = ""
    pending_hook_confirmed = False  # set off-thread by the game-capture "hooked" signal
    pending_hook_deadline = 0.0
    # One in-flight hook at a time, so its retry count is two scalars, not a pid map.
    hook_retry_pid = 0
    hook_retry_count = 0
    # Last [detect] line printed, so the per-poll scan doesn't spam the log.
    detect_note = ""
    detect_rejected: tuple[int, str] | None = None
    # Held source ref for the "hooked" signal; released in end_pending_hook.
    game_hook_source = None
    display_override = False
    display_override_deadline = 0.0
    # Games (pid -> exe) an auto desktop fallback stands in for; the auto-off waits for them to exit.
    display_fallback_games: dict = {}
    buffer_frames = -1
    buffer_wedged_polls = 0
    # (time, skipped, total) at the start of the current encoder lag window.
    encoder_lag_sample: tuple[float, int, int] | None = None
    encoder_lag_warned = False
    save_pending = False
    obs_restart_at = 0.0
    # Messages already surfaced this session, to avoid re-nagging.
    sanity_warned: set = set()
    # Latch so the folder-size warning fires once per threshold crossing.
    disk_over_limit = False
    # Set by the walk thread, surfaced (and cleared) on the OBS thread.
    disk_warn_msg = ""
    last_disk_check = 0.0
    # Set by the renderer check thread, surfaced (and cleared) on the OBS thread.
    popup_warn_msg = ""
    # Last replay_buffer_start() call, so reconcile_buffer waits it out.
    buffer_start_at = 0.0
    # The restart's own start would undo a stop made mid-restart, so the poll re-applies once it settles.
    capture_apply_deferred = False
    # The frontend start is queued, so a restart's STARTED event lands after buffer_restart_depth is back to 0.
    restart_start_pending = False
    restart_stop_pending = False
    restart_loop_s = 0


class PN:
    GR_PATHS = "gr_paths"
    GR_SOURCES = "gr_sources"
    GR_NOTIFICATIONS = "gr_notifications"
    GR_POPUP = "gr_popup"
    GR_SOUNDS = "gr_sounds"
    GR_ALIASES = "gr_aliases"
    GR_CAPTURE = "gr_capture"
    GR_AUTO_BUFFER = "gr_auto_buffer"

    BASE_PATH = "base_path"
    FILENAME_TEMPLATE = "filename_template"
    REPLACE_SPACES = "replace_spaces"

    CLIP_FOLDER_WARN_GB = "clip_folder_warn_gb"

    GAME_SOURCE_NAME = "game_source_name"
    DESKTOP_SOURCE_NAME = "desktop_source_name"
    WINDOW_SOURCE_NAME = "window_source_name"
    MIC_SOURCE_NAME = "mic_source_name"
    DISPLAY_CLIP_FOLDER = "display_clip_folder"
    UNKNOWN_CLIP_FOLDER = "unknown_clip_folder"

    VOLUME_OFFSET_DB = "volume_offset_db"

    NOTIFY_CLIP_SOUND = "notify_clip_sound"
    NOTIFY_CLIP_POPUP = "notify_clip_popup"
    NOTIFY_TOGGLE_SOUND = "notify_toggle_sound"
    NOTIFY_TOGGLE_POPUP = "notify_toggle_popup"
    NOTIFY_CLIP_DISABLED = "notify_clip_disabled"
    NOTIFY_VERBOSE = "notify_verbose"

    POPUP_VPOS = "popup_vpos"
    POPUP_HPOS = "popup_hpos"
    POPUP_SCALE = "popup_scale"
    POPUP_HEIGHT_OVERRIDE = "popup_height_override"
    POPUP_EDGE_MARGIN = "popup_edge_margin"
    POPUP_STACK_GAP = "popup_stack_gap"
    POPUP_HOLD_SECONDS = "popup_hold_seconds"
    POPUP_SLIDE_IN_MS = "popup_slide_in_ms"
    POPUP_SLIDE_OUT_MS = "popup_slide_out_ms"

    ALIASES_LIST = "aliases_list"

    RESTART_BUFFER = "restart_buffer"
    RESTART_BUFFER_LOOP = "restart_buffer_loop"
    AUTO_RESTART_OBS = "auto_restart_obs"

    AUTO_GAME_CLIPPING = "auto_buffer_fullscreen"
    GAME_POLL_MS = "auto_buffer_poll_ms"
    GAME_EXIT_GRACE_S = "auto_buffer_stop_delay_s"
    AUTO_BUFFER_EXCEPTIONS = "auto_buffer_exceptions"
    WINDOW_CAPTURE_GAMES = "window_capture_games"
    AUTO_SWITCH_ON_HOOK_FAIL = "auto_switch_on_hook_fail"
    DISPLAY_OVERRIDE_AUTOOFF_MIN = "display_override_autooff_min"

    HK_GAME_ON = "hk_game_on"
    HK_GAME_OFF = "hk_game_off"
    HK_GAME_TOGGLE = "hk_game_toggle"
    HK_DISPLAY_ON = "hk_display_on"
    HK_DISPLAY_OFF = "hk_display_off"
    HK_DISPLAY_TOGGLE = "hk_display_toggle"
    HK_TOGGLE_MIC = "hk_toggle_mic"
    HK_TOGGLE_MONITOR = "hk_toggle_monitor"


def _print(*values):
    print(f"[{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}]", *values)


def get_script_dir() -> Path:
    return Path(script_path())


# -------------------- windows process detection --------------------
# Explicit argtypes/restype throughout - ctypes' default int marshalling silently truncates handles and 64-bit counters on Win64.
user32_win = ctypes.windll.user32
kernel32_win = ctypes.windll.kernel32

SW_SHOWMAXIMIZED = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


user32_win.GetWindowRect.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32_win.GetWindowRect.restype = wintypes.BOOL
user32_win.GetSystemMetrics.argtypes = [ctypes.c_int]
user32_win.GetSystemMetrics.restype = ctypes.c_int
user32_win.GetForegroundWindow.restype = wintypes.HWND
user32_win.GetClassNameW.argtypes = [
    wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32_win.GetClassNameW.restype = ctypes.c_int
user32_win.GetWindowTextW.argtypes = [
    wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32_win.GetWindowTextW.restype = ctypes.c_int
user32_win.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.DWORD),
]
user32_win.GetWindowThreadProcessId.restype = wintypes.DWORD
user32_win.GetWindowPlacement.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(WINDOWPLACEMENT),
]
user32_win.GetWindowPlacement.restype = wintypes.BOOL
user32_win.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32_win.GetLastInputInfo.restype = wintypes.BOOL
kernel32_win.OpenProcess.argtypes = [
    wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32_win.OpenProcess.restype = wintypes.HANDLE
kernel32_win.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32_win.CloseHandle.restype = wintypes.BOOL
kernel32_win.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32_win.WaitForSingleObject.restype = wintypes.DWORD
kernel32_win.GetTickCount.restype = wintypes.DWORD
kernel32_win.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32_win.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32_win.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
    ctypes.POINTER(wintypes.FILETIME)
] * 4
kernel32_win.GetProcessTimes.restype = wintypes.BOOL
kernel32_win.GetCommandLineW.restype = wintypes.LPWSTR

# obspython doesn't wrap the skipped-frame counters, so they are read from OBS's own library.
libobs = ctypes.CDLL("obs.dll")
libobs.obs_get_video.argtypes = []
libobs.obs_get_video.restype = ctypes.c_void_p
libobs.video_output_get_skipped_frames.argtypes = [ctypes.c_void_p]
libobs.video_output_get_skipped_frames.restype = ctypes.c_uint32
libobs.video_output_get_total_frames.argtypes = [ctypes.c_void_p]
libobs.video_output_get_total_frames.restype = ctypes.c_uint32


def get_active_window_pid() -> int:
    hwnd = user32_win.GetForegroundWindow()
    pid = wintypes.DWORD()
    user32_win.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def get_window_class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32_win.GetClassNameW(hwnd, buf, 256)
    return buf.value


def get_executable_path(pid: int) -> Path:
    # QueryFullProcessImageNameW + PROCESS_QUERY_LIMITED_INFORMATION resolves elevated / protected processes that GetModuleFileNameEx + VM_READ cannot.
    handle = kernel32_win.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        raise OSError(f"Process {pid} does not exist.")
    # 32767, not MAX_PATH (260) - deeply nested install paths are common.
    buf = ctypes.create_unicode_buffer(32767)
    size = wintypes.DWORD(32767)
    ok = kernel32_win.QueryFullProcessImageNameW(
        handle, 0, buf, ctypes.byref(size))
    kernel32_win.CloseHandle(handle)
    if not ok:
        raise RuntimeError(f"Cannot get executable path for process {pid}.")
    return Path(buf.value)


def get_time_since_last_input() -> int:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if user32_win.GetLastInputInfo(ctypes.byref(info)):
        # 32-bit on both sides: dwTime wraps every 49.7 days, and the mask keeps the difference right across a wrap.
        return ((kernel32_win.GetTickCount() - info.dwTime) & 0xFFFFFFFF) // 1000
    return 0


def open_tracking_handle(pid: int) -> int:
    # SYNCHRONIZE lets WaitForSingleObject report exit; holding the handle blocks PID reuse.
    return kernel32_win.OpenProcess(
        SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
    )


def process_exited(handle: int) -> bool:
    return kernel32_win.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0


def play_sound(path: str):
    if path:
        try:
            winsound.PlaySound(path, winsound.SND_ASYNC)
        except Exception:
            _print(f"[sound] couldn't play {path}:\n" + traceback.format_exc())


def play_sound_with_gain(path: str, db_offset: float):
    if not path:
        return
    if not os.path.exists(path):
        warn_once(f"Sound file missing: {Path(path).name}")
        return
    if abs(db_offset) < 0.01:
        play_sound(path)
        return
    # Own fd-backed file since winsound plays by reference (SND_FILENAME) - a shared temp path could be overwritten mid-playback.
    fd, tmp_path = tempfile.mkstemp(suffix=".wav", prefix="clip_manager_gain_")
    os.close(fd)
    try:
        with wave.open(path, "rb") as wf:
            params = wf.getparams()
            frames = wf.readframes(wf.getnframes())
        adjusted = audioop.mul(frames, params.sampwidth,
                               10 ** (db_offset / 20))
        with wave.open(tmp_path, "wb") as wf_out:
            wf_out.setparams(params)
            wf_out.writeframes(adjusted)
        play_sound(tmp_path)
    except Exception:
        _print("Failed to apply volume offset, playing sound unmodified.")
        _print(traceback.format_exc())
        with suppress(Exception):
            os.remove(tmp_path)
        play_sound(path)
        return
    # SND_ASYNC returns immediately, so delete only after playback would have finished.
    Thread(
        target=_delete_after_delay,
        args=(
            tmp_path,
            (params.nframes / params.framerate if params.framerate else 10) + 2,
        ),
        daemon=True,
    ).start()


def _delete_after_delay(path: str, delay: float):
    time.sleep(delay)
    with suppress(Exception):
        os.remove(path)


def sound_setting_name(toast_key: str) -> str:
    return f"sound_{toast_key}"


def default_sound_path(toast_key: str) -> Path:
    return get_script_dir() / "sounds" / SOUND_DEFAULT_FILES.get(toast_key, "")


def get_sound_path(toast_key: str) -> str:
    s = VARIABLES.script_settings
    custom = obs.obs_data_get_string(
        s, sound_setting_name(toast_key)) if s else ""
    if custom:
        return custom
    return (
        str(default_sound_path(toast_key)
            ) if SOUND_DEFAULT_FILES.get(toast_key) else ""
    )


def play_notification_sound(toast_key: str):
    if not VARIABLES.script_settings:
        return
    play_sound_with_gain(
        get_sound_path(toast_key), _setting_double(PN.VOLUME_OFFSET_DB)
    )


def get_pythonw_path() -> str:
    # Must match the Python OBS was pointed at (Tools > Scripts > Python Settings), not sys.exec_prefix - a mismatch here caused past "Could not load library" failures.
    base = get_obs_config("Python", "Path64bit", str, ConfigTypes.USER)
    if not base:
        _print(
            "OBS Python path (Tools > Scripts > Python Settings) is not set; popups can't render."
        )
        return ""
    return os.path.join(base, "pythonw.exe")


def show_popup(toast_key: str, kind: str, text_override: str = "", hold: float = 0.0):
    pythonw = get_pythonw_path()
    if not pythonw:
        return
    cfg = {
        "vpos": _setting_str(PN.POPUP_VPOS) or "top",
        "hpos": _setting_str(PN.POPUP_HPOS) or "right",
        "scale": _setting_double(PN.POPUP_SCALE),
        "height_override": _setting_int(PN.POPUP_HEIGHT_OVERRIDE),
        "edge_margin": _setting_int(PN.POPUP_EDGE_MARGIN),
        "stack_gap": _setting_int(PN.POPUP_STACK_GAP),
        "hold_seconds": hold or _setting_double(PN.POPUP_HOLD_SECONDS),
        "slide_in_ms": _setting_int(PN.POPUP_SLIDE_IN_MS),
        "slide_out_ms": _setting_int(PN.POPUP_SLIDE_OUT_MS),
        "text_override": text_override,
    }
    try:
        subprocess.Popen(
            [pythonw, __file__, kind, toast_key, json.dumps(cfg)], env=_child_env()
        )
    except Exception:
        _print(traceback.format_exc())


def _child_env() -> dict:
    # Strip OBS's PYTHONHOME/PYTHONPATH (aimed at its embedded interpreter); inherited, they make the spawned pythonw.exe fail to find its own stdlib.
    return {
        k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")
    }


def _popup_check_worker(pythonw: str):
    # Runs off-thread: no obs.* calls. A failing popup process is otherwise invisible, since pythonw has no console and show_popup doesn't wait for it.
    try:
        result = subprocess.run(
            [pythonw, "-c", "import PIL.Image"],
            env=_child_env(),
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return
    except OSError:
        VARIABLES.popup_warn_msg = f"Popups can't render: couldn't run {pythonw}"
        return
    if result.returncode != 0:
        VARIABLES.popup_warn_msg = f'Popups can\'t render: Pillow failed to import. Run: "{pythonw}" -m pip install pillow'


def check_popup_renderer():
    if not (
        _setting_bool(PN.NOTIFY_TOGGLE_POPUP) or _setting_bool(
            PN.NOTIFY_CLIP_POPUP)
    ):
        return
    if pythonw := get_pythonw_path():
        Thread(target=_popup_check_worker, args=(
            pythonw,), daemon=True).start()


def relay_toast_errors():
    path = get_script_dir() / TOAST_ERROR_FILE
    if not path.exists():
        return
    reading = path.with_suffix(".reading")
    try:
        os.replace(path, reading)
        text = reading.read_text(encoding="utf-8", errors="replace")
        reading.unlink()
    except OSError:
        return  # a popup process is mid-write; the next poll retries
    _print(f"[popup] a popup failed to render:\n{text.rstrip()}")


# -------------------- obs config helpers --------------------
OBS_VERSION_MAJOR = int(obs.obs_get_version_string().split(".")[0])


def get_obs_config(
    section: str,
    param: str,
    value_type: type = str,
    config_type: int = ConfigTypes.PROFILE,
):
    if config_type == ConfigTypes.PROFILE:
        cfg = obs.obs_frontend_get_profile_config()
    else:
        cfg = (
            obs.obs_frontend_get_user_config()
            if OBS_VERSION_MAJOR >= 31
            else obs.obs_frontend_get_global_config()
        )

    if not section or not param:
        return cfg
    return {
        str: obs.config_get_string,
        int: obs.config_get_int,
        bool: obs.config_get_bool,
    }[value_type](cfg, section, param)


def get_base_path(settings=None) -> Path:
    settings = settings if settings is not None else VARIABLES.script_settings
    # script_defaults() runs before script_settings is populated, and obs_data_get_string(None, ...) crashes OBS outright.
    script_path_setting = (
        obs.obs_data_get_string(
            settings, PN.BASE_PATH) if settings is not None else ""
    )
    if script_path_setting:
        return Path(script_path_setting)
    mode = get_obs_config("Output", "Mode")
    return Path(
        get_obs_config("SimpleOutput", "FilePath")
        if mode == "Simple"
        else get_obs_config("AdvOut", "RecFilePath")
    )


def get_replay_buffer_max_time() -> int:
    mode = get_obs_config("Output", "Mode")
    seconds = (
        get_obs_config("SimpleOutput", "RecRBTime", int)
        if mode == "Simple"
        else get_obs_config("AdvOut", "RecRBTime", int)
    )
    if not seconds:
        _print("Replay buffer length unreadable; assuming 300s.")
        return 300
    return seconds


def get_last_replay_file_name() -> str:
    output = obs.obs_frontend_get_replay_buffer_output()
    if not output:
        return ""
    cd = obs.calldata_create()
    try:
        obs.proc_handler_call(
            obs.obs_output_get_proc_handler(output), "get_last_replay", cd
        )
        return obs.calldata_string(cd, "path")
    finally:
        obs.calldata_destroy(cd)
        obs.obs_output_release(output)


# -------------------- aliases (path > name overrides for exe-derived names) --------------------
def load_aliases(script_settings_dict: dict):
    new_aliases = {}
    for entry in script_settings_dict.get(PN.ALIASES_LIST) or []:
        value = entry.get("value", "")
        if ">" not in value:
            _print(f"[alias] skipped '{value}': expected 'path > name'")
            continue
        path_str, name = (part.strip() for part in value.split(">", 1))
        path_str = os.path.expandvars(path_str)
        if any(c in path_str for c in CONSTANTS.PATH_PROHIBITED_CHARS):
            _print(
                f"[alias] skipped '{value}': path has a prohibited character")
            continue
        if any(c in name for c in CONSTANTS.FILENAME_PROHIBITED_CHARS):
            _print(
                f"[alias] skipped '{value}': name has a prohibited character")
            continue
        new_aliases[Path(path_str)] = name
    VARIABLES.aliases = new_aliases
    _print(f"{len(VARIABLES.aliases)} aliases loaded.")


def get_alias(executable_path: Path) -> str | None:
    if executable_path in VARIABLES.aliases:
        return VARIABLES.aliases[executable_path]
    for parent in executable_path.parents:
        if parent in VARIABLES.aliases:
            return VARIABLES.aliases[parent]
    return None


# -------------------- auto buffer (fullscreen detection) --------------------
# One bare exe name per browser covers every channel - on Windows they differ by install folder, not binary name.
DEFAULT_AUTO_BUFFER_EXCEPTIONS = (
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "explorer.exe",
    "LockApp.exe",
    "SnippingTool.exe",
    "ScreenClippingHost.exe",
    "ScreenSketch.exe",
    "vlc.exe",
    "mpv.exe",
    "mpc-hc64.exe",
    "mpc-hc.exe",
    "PotPlayerMini64.exe",
)
DEFAULT_AUTO_BUFFER_EXCEPTIONS_TEXT = "\n".join(DEFAULT_AUTO_BUFFER_EXCEPTIONS)
DEFAULT_WINDOW_CAPTURE_GAMES_TEXT = "cs2.exe"


def _parse_exe_list(text: str) -> set:
    return {
        line.lower()
        for line in (line.strip() for line in text.splitlines())
        if line and not line.startswith("#")
    }


def load_auto_buffer_exceptions(settings):
    # Plain multiline string, never an obs_data_array: OBS AV'd rendering the old editable-list's default array on every script reload (frontend-tools RefreshProperties -> AddEditableList).
    VARIABLES.auto_buffer_exceptions = _parse_exe_list(
        obs.obs_data_get_string(settings, PN.AUTO_BUFFER_EXCEPTIONS)
        if settings is not None
        else DEFAULT_AUTO_BUFFER_EXCEPTIONS_TEXT
    )


def load_window_capture_games(settings):
    VARIABLES.window_capture_games = _parse_exe_list(
        obs.obs_data_get_string(settings, PN.WINDOW_CAPTURE_GAMES)
    )


def _exe_in_list(exe_path: Path, entries: set) -> bool:
    name = exe_path.name.lower()
    full = str(exe_path).lower().replace("/", "\\")
    for entry in entries:
        e = entry.replace("/", "\\").rstrip("\\")
        if name == e or full == e or full.startswith(e + "\\"):
            return True
    return False


def is_exe_excepted(exe_path: Path) -> bool:
    return _exe_in_list(exe_path, VARIABLES.auto_buffer_exceptions)


def is_foreground_window_fullscreen() -> tuple[bool, int, str]:
    hwnd = user32_win.GetForegroundWindow()
    if not hwnd:
        return False, 0, ""
    # The desktop shell window (Progman/WorkerW) spans the screen and isn't maximized, so it clears every check below and gets hooked as a fullscreen game.
    if get_window_class(hwnd) in ("Progman", "WorkerW"):
        return False, 0, ""
    pid = wintypes.DWORD()
    user32_win.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == os.getpid():
        return False, pid.value, ""  # OBS itself
    # A maximized window's rect also covers the screen, so exclude it - only borderless/exclusive fullscreen should count.
    placement = WINDOWPLACEMENT()
    placement.length = ctypes.sizeof(WINDOWPLACEMENT)
    if (
        user32_win.GetWindowPlacement(hwnd, ctypes.byref(placement))
        and placement.showCmd == SW_SHOWMAXIMIZED
    ):
        return False, pid.value, "its window is maximized, not fullscreen"
    rect = wintypes.RECT()
    if not user32_win.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False, pid.value, "its window size couldn't be read"
    # Primary monitor only, not wherever the window happens to be - GetSystemMetrics(0/1) is the primary monitor's size with its top-left always at the desktop origin (0,0).
    screen_w = user32_win.GetSystemMetrics(0)
    screen_h = user32_win.GetSystemMetrics(1)
    if (
        rect.left <= 0
        and rect.top <= 0
        and rect.right >= screen_w
        and rect.bottom >= screen_h
    ):
        return True, pid.value, ""
    return (
        False,
        pid.value,
        f"its window ({rect.left},{rect.top})-({rect.right},{rect.bottom}) doesn't cover the {screen_w}x{screen_h} primary monitor",
    )


# -------------------- capture state machine --------------------
def _setting_str(key: str) -> str:
    return obs.obs_data_get_string(VARIABLES.script_settings, key)


def _setting_bool(key: str) -> bool:
    return obs.obs_data_get_bool(VARIABLES.script_settings, key)


def _setting_int(key: str) -> int:
    return obs.obs_data_get_int(VARIABLES.script_settings, key)


def _setting_double(key: str) -> float:
    return obs.obs_data_get_double(VARIABLES.script_settings, key)


@contextmanager
def _source_ref(name: str):
    src = obs.obs_get_source_by_name(name) if name else None
    try:
        yield src
    finally:
        if src:
            obs.obs_source_release(src)


def source_width(name: str) -> int:
    with _source_ref(name) as src:
        return obs.obs_source_get_width(src) if src else 0


def set_scene_source_visible(name: str, visible: bool):
    if not name:
        return
    scene_source = obs.obs_frontend_get_current_scene()
    if not scene_source:
        return
    try:
        item = obs.obs_scene_find_source(
            obs.obs_scene_from_source(scene_source), name)
        if item and obs.obs_sceneitem_visible(item) != visible:
            obs.obs_sceneitem_set_visible(item, visible)
    finally:
        obs.obs_source_release(scene_source)


def source_exists(name: str) -> bool:
    with _source_ref(name) as src:
        return bool(src)


def source_in_current_scene(name: str) -> bool:
    scene_source = obs.obs_frontend_get_current_scene()
    if not scene_source:
        return False
    try:
        scene = obs.obs_scene_from_source(scene_source)
        return bool(obs.obs_scene_find_source(scene, name))
    finally:
        obs.obs_source_release(scene_source)


DEVICE_SETTING_KEYS = {
    "wasapi_input_capture": "device_id",
    "wasapi_output_capture": "device_id",
    "monitor_capture": "monitor_id",
}


def _device_missing(source, key: str) -> bool:
    settings = obs.obs_source_get_settings(source)
    current = obs.obs_data_get_string(settings, key)
    obs.obs_data_release(settings)
    if not current or current == "default":
        return False
    props = obs.obs_source_properties(source)
    try:
        prop = obs.obs_properties_get(props, key)
        if not prop:
            return False
        return not any(
            obs.obs_property_list_item_string(prop, i) == current
            and not obs.obs_property_list_item_disabled(prop, i)
            for i in range(obs.obs_property_list_item_count(prop))
        )
    finally:
        obs.obs_properties_destroy(props)


def sources_missing_device() -> list:
    # OBS binds audio/display sources by device ID, and Sonar/driver updates re-create devices under new IDs, silently leaving the source capturing nothing.
    missing = []
    sources = obs.obs_enum_sources()
    try:
        for src in sources or []:
            key = DEVICE_SETTING_KEYS.get(
                obs.obs_source_get_unversioned_id(src))
            if key and _device_missing(src, key):
                missing.append(obs.obs_source_get_name(src))
    finally:
        obs.source_list_release(sources)
    return missing


def missing_device_message() -> str:
    missing = sources_missing_device()
    if not missing:
        return ""
    _print(f"[devices] no device found for: {', '.join(missing)}")
    return f"Device not found for {', '.join(missing)} - reselect it in OBS"


def source_problem(label: str, name: str) -> str:
    if not name:
        return f"No {label.lower()} source set."
    if not source_exists(name):
        return f"{label} source '{name}' not found."
    if not source_in_current_scene(name):
        return f"{label} source '{name}' is not in the current scene."
    return ""


def warn_once(msg: str, toast_key: str = "warning"):
    if msg in VARIABLES.sanity_warned:
        return
    VARIABLES.sanity_warned.add(msg)
    _print(f"[{toast_key}] {msg}")
    notify(toast_key, toast_key, msg, hold=6.0)


def capture_target() -> str:
    if VARIABLES.display_override:
        return "display"
    if not VARIABLES.linked_games:
        return "off"
    active = VARIABLES.linked_games.get(VARIABLES.active_game_pid)
    return "window" if active and active.get("window") else "game"


def apply_capture_state():
    target = capture_target()
    set_scene_source_visible(_setting_str(
        PN.GAME_SOURCE_NAME), target == "game")
    set_scene_source_visible(
        _setting_str(PN.WINDOW_SOURCE_NAME),
        target == "window" or bool(VARIABLES.pending_window_spec),
    )
    set_scene_source_visible(_setting_str(
        PN.DESKTOP_SOURCE_NAME), target == "display")
    if VARIABLES.buffer_restart_depth > 0:
        VARIABLES.capture_apply_deferred = True
        return
    running = obs.obs_frontend_replay_buffer_active()
    if target == "off" and running:
        _print("[capture] nothing to capture; stopping replay buffer")
        VARIABLES.game_empty_since = 0.0
        obs.obs_frontend_replay_buffer_stop()
        notify("buffer_off", "buffer")
    elif target != "off" and not running:
        _print(f"[capture] target '{target}'; starting replay buffer")
        obs.obs_frontend_replay_buffer_start()
        VARIABLES.buffer_start_at = time.time()
        notify("buffer_on", "buffer")


def _close_handles(*handles):
    for h in handles:
        with suppress(Exception):
            kernel32_win.CloseHandle(h)


def _clear_hook_retry():
    VARIABLES.hook_retry_pid = 0
    VARIABLES.hook_retry_count = 0


def clear_capture_tracking():
    _close_handles(*(g["handle"] for g in VARIABLES.linked_games.values()))
    _close_handles(*VARIABLES.handled_games.values())
    VARIABLES.linked_games = {}
    VARIABLES.handled_games = {}
    VARIABLES.active_game_pid = 0
    _clear_hook_retry()
    VARIABLES.game_empty_since = 0.0
    end_pending_hook()


def _linked_label(info: dict) -> str:
    exe = info.get("exe")
    return exe.stem if exe else "game"


def _pid_alive(pid: int) -> bool:
    h = kernel32_win.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    kernel32_win.CloseHandle(h)
    return True


def _process_start_ticks(pid: int) -> int:
    # Creation time as FILETIME ticks (0 if unreadable) - the only thing that tells a recycled PID apart from the original.
    h = kernel32_win.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return 0
    try:
        created, other = wintypes.FILETIME(), wintypes.FILETIME()
        if kernel32_win.GetProcessTimes(
            h, ctypes.byref(created), *([ctypes.byref(other)] * 3)
        ):
            return created.dwHighDateTime << 32 | created.dwLowDateTime
        return 0
    finally:
        kernel32_win.CloseHandle(h)


def _capture_target_gone(handle: int, pid: int, start: int = 0) -> bool:
    # Real wait handle: authoritative. No handle (protected process): gone if the PID vanished, or if it now belongs to a different process (recycled).
    if handle:
        return process_exited(handle)
    if not _pid_alive(pid):
        return True
    return bool(start) and _process_start_ticks(pid) != start


def reap_dead_games():
    had_linked = bool(VARIABLES.linked_games)
    for pid, info in list(VARIABLES.linked_games.items()):
        if _capture_target_gone(info["handle"], pid, info.get("start", 0)):
            _print(
                f"[capture] linked game exited: {_linked_label(info)} (pid {pid})")
            _close_handles(VARIABLES.linked_games.pop(pid)["handle"])
    for pid, handle in list(VARIABLES.handled_games.items()):
        if _capture_target_gone(handle, pid):
            _print(
                f"[capture] dismissed game exited (pid {pid}); it can be auto-detected again"
            )
            _close_handles(VARIABLES.handled_games.pop(pid))
            note_fallback_game_exit(pid)
    # Start the grace clock only on the transition to "no linked game", not for an idle session.
    if had_linked and not VARIABLES.linked_games and not VARIABLES.game_empty_since:
        VARIABLES.game_empty_since = time.time()
        _print(
            f"[capture] no games left; stopping capture in {grace_seconds()}s unless one comes back"
        )
        notify_status("game_ending")


def manual_override() -> bool:
    return VARIABLES.display_override and not VARIABLES.display_fallback_games


def fallback_game_running() -> bool:
    return any(
        pid in VARIABLES.handled_games or pid == VARIABLES.pending_hook_pid
        for pid in VARIABLES.display_fallback_games
    )


def note_fallback_game_exit(pid: int):
    if pid not in VARIABLES.display_fallback_games or fallback_game_running():
        return
    VARIABLES.display_override_deadline = time.time() + grace_seconds()
    _print(
        f"[display] fallback game exited; stopping desktop capture in {grace_seconds()}s"
    )
    notify_status("game_ending")


def grace_seconds() -> int:
    v = _setting_int(PN.GAME_EXIT_GRACE_S)
    return v if v >= 0 else 30


def maybe_stop_after_grace():
    if (
        VARIABLES.game_empty_since
        and not VARIABLES.linked_games
        # a new game is hooking; don't stop then restart
        and not VARIABLES.pending_hook_pid
        and not VARIABLES.display_override
        and obs.obs_frontend_replay_buffer_active()
        and time.time() - VARIABLES.game_empty_since >= grace_seconds()
    ):
        VARIABLES.game_empty_since = 0.0
        _print("[capture] grace elapsed with no game; stopping capture")
        apply_capture_state()
        notify("game_off", "game")


# Short first window frees the source fast on a misdetect; the long retry covers games that take a minute to become hookable.
HOOK_FIRST_TIMEOUT_S = 30
HOOK_CONFIRM_TIMEOUT_S = 120
HOOK_MAX_ATTEMPTS = 2
# Unlike a hook, window capture doesn't wait for the game to finish loading, so failing to start within this is final.
WINDOW_CAPTURE_TIMEOUT_S = 15
# Values of OBS's window_capture_method and window_priority enums.
WINDOW_METHOD_WGC = 2
WINDOW_PRIORITY_EXE = 2


def on_game_capture_hooked(calldata):
    # Fires on OBS's capture thread - touch a plain flag only; resolve_pending_hook (poll thread) acts on it.
    exe = os.path.basename(
        (obs.calldata_string(calldata, "executable") or "").lower())
    want = VARIABLES.pending_hook_exe
    if not want or not exe or exe == want:
        VARIABLES.pending_hook_confirmed = True


def connect_game_hook_signal():
    src_name = _setting_str(PN.GAME_SOURCE_NAME)
    src = obs.obs_get_source_by_name(src_name) if src_name else None
    if not src:
        return
    obs.signal_handler_connect(
        obs.obs_source_get_signal_handler(
            src), "hooked", on_game_capture_hooked
    )
    # Keep the ref (don't release) so the handler outlives this call.
    VARIABLES.game_hook_source = src


def end_pending_hook():
    if VARIABLES.game_hook_source is not None:
        with suppress(Exception):
            obs.signal_handler_disconnect(
                obs.obs_source_get_signal_handler(VARIABLES.game_hook_source),
                "hooked",
                on_game_capture_hooked,
            )
        obs.obs_source_release(VARIABLES.game_hook_source)
    VARIABLES.game_hook_source = None
    VARIABLES.pending_hook_pid = 0
    VARIABLES.pending_hook_exe = ""
    VARIABLES.pending_window_spec = ""
    VARIABLES.pending_hook_confirmed = False
    VARIABLES.pending_hook_deadline = 0.0


def window_source_problem(name: str) -> str:
    if problem := source_problem("Window capture", name):
        return problem
    with _source_ref(name) as src:
        if obs.obs_source_get_unversioned_id(src) != "window_capture":
            return f"'{name}' is not a Window Capture source."
    return ""


def _window_capture_spec(pid: int) -> str:
    # OBS's "window" setting is title:class:exe with '#' and ':' escaped in each field.
    hwnd = user32_win.GetForegroundWindow()
    owner = wintypes.DWORD()
    user32_win.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    if owner.value != pid:
        return ""
    title = ctypes.create_unicode_buffer(512)
    user32_win.GetWindowTextW(hwnd, title, 512)
    with suppress(Exception):
        fields = (title.value, get_window_class(
            hwnd), get_executable_path(pid).name)
        return ":".join(f.replace("#", "#22").replace(":", "#3A") for f in fields)
    return ""


def point_window_source(spec: str):
    settings = obs.obs_data_create()
    obs.obs_data_set_string(settings, "window", spec)
    obs.obs_data_set_int(settings, "method", WINDOW_METHOD_WGC)
    obs.obs_data_set_int(settings, "priority", WINDOW_PRIORITY_EXE)
    with _source_ref(_setting_str(PN.WINDOW_SOURCE_NAME)) as src:
        if src:
            obs.obs_source_update(src, settings)
    obs.obs_data_release(settings)


def begin_window_capture(pid: int):
    end_pending_hook()
    label = _exe_label(pid)
    name = _setting_str(PN.WINDOW_SOURCE_NAME)
    spec = _window_capture_spec(pid)
    problem = window_source_problem(name)
    if problem or not spec:
        if problem:
            warn_once(problem)
        _print(
            f"[window] can't start window capture for {label}: {problem or 'its window is no longer in the foreground'}"
        )
        give_up_on_capture(pid, by_window=True)
        return
    VARIABLES.pending_hook_pid = pid
    VARIABLES.pending_window_spec = spec
    VARIABLES.pending_hook_deadline = time.time() + WINDOW_CAPTURE_TIMEOUT_S
    with suppress(Exception):
        VARIABLES.pending_hook_exe = get_executable_path(pid).name.lower()
    point_window_source(spec)
    # A visible Game Capture source would keep trying to inject into the game this path exists to leave alone.
    set_scene_source_visible(
        _setting_str(PN.GAME_SOURCE_NAME), capture_target() == "game"
    )
    set_scene_source_visible(name, True)
    _print(
        f"[window] {label} (pid {pid}) detected; capturing its window, no hook")
    notify_status("game_detecting", f"{label} detected")


def begin_game_capture(pid: int):
    exe = None
    with suppress(Exception):
        exe = get_executable_path(pid)
    if exe and _exe_in_list(exe, VARIABLES.window_capture_games):
        begin_window_capture(pid)
    else:
        begin_game_hook(pid)


def sync_active_game():
    # Each capture source shows one game at a time, so the visible one follows whichever linked game was last in the foreground.
    linked = VARIABLES.linked_games
    fg = get_active_window_pid()
    pid = fg if fg in linked else VARIABLES.active_game_pid
    if pid not in linked:
        pid = next(iter(linked), 0)
    if pid == VARIABLES.active_game_pid:
        return
    VARIABLES.active_game_pid = pid
    if not pid:
        return
    if spec := linked[pid].get("window"):
        point_window_source(spec)
    _print(f"[capture] now showing {_linked_label(linked[pid])} (pid {pid})")
    apply_capture_state()


def begin_game_hook(pid: int):
    end_pending_hook()
    first_try = pid != VARIABLES.hook_retry_pid
    wait = HOOK_FIRST_TIMEOUT_S if first_try else HOOK_CONFIRM_TIMEOUT_S
    VARIABLES.pending_hook_pid = pid
    VARIABLES.pending_hook_deadline = time.time() + wait
    with suppress(Exception):
        VARIABLES.pending_hook_exe = get_executable_path(pid).name.lower()
    set_scene_source_visible(_setting_str(PN.GAME_SOURCE_NAME), True)
    connect_game_hook_signal()
    label = _exe_label(pid)
    if first_try:
        _print(
            f"[hook] {label} (pid {pid}) detected; game source on, waiting up to {wait}s for OBS to capture it"
        )
        notify_status("game_detecting", f"{label} detected")
    else:
        _print(
            f"[hook] re-arming capture hook for {label} (pid {pid}); {wait}s window")


def resolve_pending_hook():
    pid = VARIABLES.pending_hook_pid
    if not pid:
        return
    if manual_override():
        _print("[hook] display override took over; abandoning the pending hook")
        end_pending_hook()
        _clear_hook_retry()  # give the game a fresh retry budget when override ends
        apply_capture_state()
        return
    via_signal = VARIABLES.pending_hook_confirmed
    window_spec = VARIABLES.pending_window_spec
    source = PN.WINDOW_SOURCE_NAME if window_spec else PN.GAME_SOURCE_NAME
    hooked = via_signal or source_width(_setting_str(source)) > 0
    if not hooked:
        # pending_hook_exe set means it was openable at detect, so a failed re-open now = it exited (crash / closed on a loading screen), not just protected.
        if VARIABLES.pending_hook_exe and not _pid_alive(pid):
            _print(
                f"[hook] pending game (pid {pid}) exited before it hooked; abandoning"
            )
            end_pending_hook()
            _clear_hook_retry()
            note_fallback_game_exit(pid)
            # every other terminal hook path reconciles source visibility; this one must too
            apply_capture_state()
            return
        if time.time() < VARIABLES.pending_hook_deadline:
            return
    else:
        _print(
            f"[hook] capture confirmed via {'OBS signal' if via_signal else 'source width'}"
        )
    end_pending_hook()
    try:
        finish_game_hook(pid, hooked, window_spec)
    except Exception:
        _print("[hook] error finishing the hook:\n" + traceback.format_exc())


def _exe_label(pid: int) -> str:
    with suppress(Exception):
        return get_executable_path(pid).stem
    return "game"


def finish_game_hook(pid: int, hooked: bool, window_spec: str = ""):
    exe = None
    with suppress(Exception):
        exe = get_executable_path(pid)
    if hooked:
        # open may fail for a protected process - link anyway (OBS is capturing it) and note its start time so reap_dead_games can still tell when it exits.
        handle = open_tracking_handle(pid)
        info: dict = {"handle": handle, "exe": exe}
        if not handle:
            info["start"] = _process_start_ticks(pid)
        if window_spec:
            info["window"] = window_spec
        VARIABLES.linked_games[pid] = info
        VARIABLES.active_game_pid = pid
        VARIABLES.game_empty_since = 0.0
        _clear_hook_retry()
        _print(
            f"[hook] linked {exe.stem if exe else pid}{' by window' if window_spec else ''}{' (no wait handle)' if not handle else ''}; capture is live ({len(VARIABLES.linked_games)} game(s) tracked)"
        )
        if pid in VARIABLES.display_fallback_games or (
            VARIABLES.display_fallback_games and not fallback_game_running()
        ):
            disable_display_override("game captured")
            return
        apply_capture_state()
        if not VARIABLES.display_override:
            notify("game_on", "game")
        return
    if window_spec:
        _print(
            f"[window] no capture of {_exe_label(pid)} after {WINDOW_CAPTURE_TIMEOUT_S}s; it may be in exclusive fullscreen or minimized"
        )
        give_up_on_capture(pid, by_window=True)
        return
    label = exe.stem if exe else "game"
    attempt = VARIABLES.hook_retry_count + \
        1 if pid == VARIABLES.hook_retry_pid else 1
    VARIABLES.hook_retry_pid = pid
    VARIABLES.hook_retry_count = attempt
    if attempt < HOOK_MAX_ATTEMPTS:
        # Re-arm here, not via detect_new_game() - that's gated behind AUTO_GAME_CLIPPING and the manual hotkey path needs the retry too.
        _print(
            f"[hook] no capture yet for {label} (try {attempt}/{HOOK_MAX_ATTEMPTS}); keeping the source up and retrying"
        )
        notify_status(
            "game_connecting",
            f"Still connecting {label} ({attempt}/{HOOK_MAX_ATTEMPTS})",
        )
        begin_game_hook(pid)
        return
    _clear_hook_retry()
    _print(f"[hook] giving up on {label} after {HOOK_MAX_ATTEMPTS} tries")
    give_up_on_capture(pid)


def give_up_on_capture(pid: int, by_window: bool = False):
    exe = None
    with suppress(Exception):
        exe = get_executable_path(pid)
    label = exe.stem if exe else "game"
    target = capture_target()
    game_name = _setting_str(PN.GAME_SOURCE_NAME)
    set_scene_source_visible(game_name, target == "game")
    set_scene_source_visible(_setting_str(
        PN.WINDOW_SOURCE_NAME), target == "window")
    # open may fail (protected process) - still record the pid so it isn't re-detected every poll.
    VARIABLES.handled_games[pid] = open_tracking_handle(pid)
    if not by_window:
        if problem := source_problem("Game capture", game_name):
            warn_once(problem)
        else:
            _print(
                f"[game] OBS's hook never loaded into {label} - anti-cheat may be refusing it (add the game to 'Capture by window'), "
                f"or check that '{game_name}' has Mode 'Capture any fullscreen application'"
            )
    notify("game_failed", "game", f"Couldn't capture {label}")
    if _setting_bool(PN.AUTO_SWITCH_ON_HOOK_FAIL):
        _print(
            "[hook] 'Fall back to desktop on fail' is on; switching to display capture"
        )
        enable_display_override(fallback_pid=pid, fallback_exe=exe)
    else:
        _print(
            f"[hook] {label} left in the dismissed list; use the Game clipping hotkey to try again"
        )


def _detect_log(msg: str):
    # De-duped: the poll runs every few seconds and would otherwise repeat the same line forever.
    if msg != VARIABLES.detect_note:
        VARIABLES.detect_note = msg
        _print(f"[detect] {msg}")


def _log_detect_rejection(pid: int, reason: str):
    # Keyed on pid + reason so the exe lookup and the line only happen when the foreground changes, not every poll.
    if not reason or (pid, reason) == VARIABLES.detect_rejected:
        return
    VARIABLES.detect_rejected = (pid, reason)
    label = f"pid {pid}"
    with suppress(Exception):
        exe_path = get_executable_path(pid)
        if is_exe_excepted(exe_path):
            return
        label = exe_path.stem
    _print(f"[detect] not treating {label} as a game: {reason}")


def detect_new_game():
    if VARIABLES.pending_hook_pid:
        return
    fullscreen, pid, reason = is_foreground_window_fullscreen()
    if not (fullscreen and pid):
        # Foreground isn't a fullscreen game; let the next real event log fresh.
        VARIABLES.detect_note = ""
        _log_detect_rejection(pid, reason)
        return
    VARIABLES.detect_rejected = None
    # Cheap membership checks first; only resolve the exe name (a syscall) once the pid is actually new.
    if pid in VARIABLES.linked_games:
        _detect_log(
            f"{_linked_label(VARIABLES.linked_games[pid])} already linked")
        return
    if pid in VARIABLES.handled_games:
        _detect_log(
            f"pid {pid} was dismissed this session; press the Game clipping hotkey to re-enable"
        )
        return
    # One path lookup for both the label and the exception check. Fail open (not-excepted) if it fails - elevated / protected games are exactly the ones this matters for.
    label, excepted = "game", False
    with suppress(Exception):
        exe_path = get_executable_path(pid)
        label, excepted = exe_path.stem, is_exe_excepted(exe_path)
    if excepted:
        _detect_log(f"ignoring {label} - it's in the exceptions list")
        return
    VARIABLES.detect_note = ""
    _print(f"[detect] fullscreen game in foreground: {label} (pid {pid})")
    begin_game_capture(pid)


def reconcile_buffer():
    # The 8 s wait lets a queued start (ours or a restart's) land before the buffer state is judged.
    if (
        VARIABLES.buffer_restart_depth > 0
        or time.time() - VARIABLES.buffer_start_at < 8.0
    ):
        return
    if VARIABLES.capture_apply_deferred:
        VARIABLES.capture_apply_deferred = False
        _print("[buffer] re-applying capture state deferred by a buffer restart")
        apply_capture_state()
    elif capture_target() != "off" and not obs.obs_frontend_replay_buffer_active():
        _print(
            "[buffer] replay buffer was down while capture is active; restarting it")
        obs.obs_frontend_replay_buffer_start()
        VARIABLES.buffer_start_at = time.time()
        notify("buffer_on", "buffer")


BUFFER_WEDGE_S = 30


def check_buffer_health():
    output = obs.obs_frontend_get_replay_buffer_output()
    if not output:
        return
    try:
        active = obs.obs_output_active(output)
        frames = obs.obs_output_get_total_frames(output)
        if not active:
            VARIABLES.buffer_frames = -1
            VARIABLES.buffer_wedged_polls = 0
            return
        # Frames freeze both when the encoder dies and when a stop can't land (it waits for a packet past the stop point), so this one check covers both.
        stalled = frames == VARIABLES.buffer_frames
        VARIABLES.buffer_frames = frames
        if not stalled:
            VARIABLES.buffer_wedged_polls = 0
            return
        VARIABLES.buffer_wedged_polls += 1
        # Counted in polls, not wall time, so a sleep/resume gap can't read as a stall.
        if (
            VARIABLES.buffer_wedged_polls *
                (_setting_int(PN.GAME_POLL_MS) or 3000)
            < BUFFER_WEDGE_S * 1000
        ):
            return
        VARIABLES.buffer_wedged_polls = 0
    finally:
        obs.obs_output_release(output)
    _print(
        f"[buffer] replay buffer has encoded no video for {BUFFER_WEDGE_S}s; OBS's encoder stopped producing output "
        "(usually a lost GPU device - look for 887A0005 in the OBS log)"
    )
    recover_wedged_buffer()


ENCODER_LAG_WINDOW_S = 30
ENCODER_LAG_RATIO = 0.2


def check_encoder_lag():
    if VARIABLES.encoder_lag_warned:
        return
    video = libobs.obs_get_video()
    if not video or not obs.obs_frontend_replay_buffer_active():
        VARIABLES.encoder_lag_sample = None
        return
    now = time.time()
    skipped = libobs.video_output_get_skipped_frames(video)
    total = libobs.video_output_get_total_frames(video)
    # OBS zeroes both counters whenever its video output restarts.
    if not VARIABLES.encoder_lag_sample or total < VARIABLES.encoder_lag_sample[2]:
        VARIABLES.encoder_lag_sample = (now, skipped, total)
        return
    since, old_skipped, old_total = VARIABLES.encoder_lag_sample
    if now - since < ENCODER_LAG_WINDOW_S:
        return
    VARIABLES.encoder_lag_sample = (now, skipped, total)
    new_skipped, new_total = skipped - old_skipped, total - old_total
    if new_skipped <= new_total * ENCODER_LAG_RATIO:
        return
    VARIABLES.encoder_lag_warned = True
    _print(
        f"[buffer] encoder can't keep up: skipped {new_skipped} of {new_total} frames in {now - since:.0f}s; "
        "clips will be choppy and save late (use a hardware encoder in Settings > Output)"
    )
    notify("warning", "warning",
           "Encoder can't keep up - clips will be delayed", hold=8.0)


SAVE_LATE_S = 10


def clear_pending_save():
    obs.timer_remove(save_late_callback)
    VARIABLES.save_pending = False


def save_late_callback():
    clear_pending_save()
    _print(
        f"[clip] OBS hasn't finished the save requested {SAVE_LATE_S}s ago; its encoder or the disk is behind")
    # Every new save request moves OBS's save point forward, delaying the clip further.
    notify("warning", "warning",
           "Clip still saving - don't press again", hold=8.0)


def on_buffer_saving_callback(event):
    # A repeat press keeps the first press's timer, or mashing the key would hold the warning off.
    if event != obs.OBS_FRONTEND_EVENT_REPLAY_BUFFER_SAVING or VARIABLES.save_pending:
        return
    VARIABLES.save_pending = True
    obs.timer_add(save_late_callback, SAVE_LATE_S * 1000)


OBS_RESTART_GIVEUP_S = 90


def recover_wedged_buffer():
    since = VARIABLES.obs_restart_at
    if since and time.time() - since < OBS_RESTART_GIVEUP_S:
        return
    # A restart that was launched but left OBS running means the helper couldn't kill it, so fall back to telling the user.
    if since or not restart_obs():
        warn_once("Replay buffer is stuck - restart OBS")


def restart_obs() -> bool:
    if not _setting_bool(PN.AUTO_RESTART_OBS):
        return False
    if (
        obs.obs_frontend_streaming_active()
        or obs.obs_frontend_recording_active()
        or obs.obs_frontend_virtualcam_active()
    ):
        _print(
            "[buffer] not restarting OBS while streaming, recording or virtual camera is on"
        )
        return False
    pythonw = get_pythonw_path()
    if not pythonw:
        return False
    try:
        args = [
            pythonw,
            __file__,
            "--restart-obs",
            str(os.getpid()),
            str(get_executable_path(os.getpid()).parent),
            kernel32_win.GetCommandLineW(),
        ]
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        # Breakaway keeps the helper alive if OBS runs inside a kill-on-close job (Steam); a job that forbids breakaway rejects the flag.
        try:
            subprocess.Popen(
                args,
                env=_child_env(),
                creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB,
            )
        except OSError:
            subprocess.Popen(args, env=_child_env(), creationflags=flags)
    except Exception:
        _print("[buffer] couldn't launch the OBS restart:\n" +
               traceback.format_exc())
        return False
    VARIABLES.obs_restart_at = time.time()
    _print("[buffer] restarting OBS to recover the replay buffer")
    notify("warning", "warning", "Replay buffer stuck - restarting OBS", hold=4.0)
    return True


def game_poll_callback():
    relay_toast_errors()
    if VARIABLES.disk_warn_msg:
        msg, VARIABLES.disk_warn_msg = VARIABLES.disk_warn_msg, ""
        _print(f"[warning] {msg}")
        notify("warning", "warning", msg, hold=8.0)
    if VARIABLES.popup_warn_msg:
        msg, VARIABLES.popup_warn_msg = VARIABLES.popup_warn_msg, ""
        warn_once(msg)
    if VARIABLES.buffer_restart_depth > 0:
        return
    try:
        reap_dead_games()
        resolve_pending_hook()
        sync_active_game()
        if VARIABLES.display_override:
            check_display_override_timeout()
        if _setting_bool(PN.AUTO_GAME_CLIPPING) and not manual_override():
            detect_new_game()
        maybe_stop_after_grace()
        reconcile_buffer()
        check_buffer_health()
        check_encoder_lag()
    except Exception:
        _print("[poll] unhandled error in the capture poll:\n" +
               traceback.format_exc())


def setup_game_poll_timer():
    obs.timer_remove(game_poll_callback)
    obs.timer_add(game_poll_callback, _setting_int(PN.GAME_POLL_MS) or 3000)


# -------------------- sanity checks + disk warning --------------------
def run_sanity_checks():
    game = _setting_str(PN.GAME_SOURCE_NAME)
    desktop = _setting_str(PN.DESKTOP_SOURCE_NAME)
    mic = _setting_str(PN.MIC_SOURCE_NAME)
    auto = _setting_bool(PN.AUTO_GAME_CLIPPING)

    if auto and not game:
        warn_once(
            "Auto game clipping is on but no game capture source is set.", "info")
    for label, name in (("Game capture", game), ("Display capture", desktop)):
        if name and (problem := source_problem(label, name)):
            warn_once(problem)
    window = _setting_str(PN.WINDOW_SOURCE_NAME)
    if window and (problem := window_source_problem(window)):
        warn_once(problem)
    if mic and not source_exists(mic):
        warn_once(f"Mic source '{mic}' not found.")
    if msg := missing_device_message():
        warn_once(msg)


def _folder_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            with suppress(OSError):
                total += os.path.getsize(os.path.join(dirpath, f))
    return total


def _disk_check_worker(base: Path, limit_gb: int):
    # Runs off-thread: os.* only, no obs.* calls. The toast is surfaced by game_poll_callback.
    with suppress(Exception):
        if not base.is_dir():
            return
        used_gb = _folder_bytes(base) / 1024**3
        if used_gb >= limit_gb:
            if not VARIABLES.disk_over_limit:
                VARIABLES.disk_over_limit = True
                VARIABLES.disk_warn_msg = (
                    f"Clips folder is {used_gb:.0f} GB - over your {limit_gb} GB limit"
                )
        else:
            VARIABLES.disk_over_limit = False


def disk_check_tick():
    if time.time() - VARIABLES.last_disk_check < 60:
        return
    limit_gb = _setting_int(PN.CLIP_FOLDER_WARN_GB)
    if limit_gb <= 0:
        return
    VARIABLES.last_disk_check = time.time()
    Thread(
        target=_disk_check_worker, args=(get_base_path(), limit_gb), daemon=True
    ).start()


# -------------------- capture actions (hotkeys) --------------------
def game_clipping_on():
    _print("[hotkey] Game clipping on")
    if manual_override():
        _print("[hotkey] ignored - display override is active; turn that off first")
        notify("info", "info", "Desktop capture is on - turn it off first")
        return
    fg = get_active_window_pid()
    # A fallback game stays in handled_games until its hook re-arms below, or an early return would leave the fallback tracking nothing.
    if fg in VARIABLES.handled_games and fg not in VARIABLES.display_fallback_games:
        _print(f"[hotkey] clearing {_exe_label(fg)} from the dismissed list")
        _close_handles(VARIABLES.handled_games.pop(fg))
    if fg in VARIABLES.linked_games or VARIABLES.pending_hook_pid:
        _print("[hotkey] ignored - a game is already linked or hooking")
        return
    fullscreen, pid, reason = is_foreground_window_fullscreen()
    if not (fullscreen and pid):
        _print(
            f"[hotkey] no fullscreen game in the foreground{f': {reason}' if reason else ''}"
        )
        notify("game_failed", "game", "No fullscreen game found")
        return
    if pid in VARIABLES.linked_games:
        # already clipping it (foreground raced between the two GetForegroundWindow calls)
        return
    if pid in VARIABLES.handled_games:
        _close_handles(VARIABLES.handled_games.pop(pid))
    begin_game_capture(pid)


def game_clipping_off():
    _print("[hotkey] Game clipping off")
    pending = VARIABLES.pending_hook_pid
    if pending:
        end_pending_hook()
        _clear_hook_retry()
        VARIABLES.handled_games[pending] = open_tracking_handle(pending)
    fg = get_active_window_pid()
    targets = [fg] if fg in VARIABLES.linked_games else list(
        VARIABLES.linked_games)
    if not targets and not pending and not VARIABLES.display_fallback_games:
        _print("[hotkey] nothing to stop")
        return
    for pid in targets:
        _print(
            f"[hotkey] dismissing {_linked_label(VARIABLES.linked_games[pid])} (pid {pid})"
        )
        VARIABLES.handled_games[pid] = VARIABLES.linked_games.pop(pid)[
            "handle"]
    sync_active_game()
    VARIABLES.game_empty_since = 0.0  # deliberate stop, no grace
    if VARIABLES.display_fallback_games:
        disable_display_override("game clipping off")
    apply_capture_state()
    notify("game_off", "game")


def game_clipping_toggle():
    # During a desktop fallback the toggle only ever retries the hook; desktop capture ends on a successful hook, the off hotkey, or the game exiting.
    if VARIABLES.display_fallback_games:
        game_clipping_on()
    elif VARIABLES.linked_games or VARIABLES.pending_hook_pid:
        game_clipping_off()
    else:
        game_clipping_on()


def _reset_override_deadline():
    mins = _setting_int(PN.DISPLAY_OVERRIDE_AUTOOFF_MIN)
    VARIABLES.display_override_deadline = time.time() + mins * 60 if mins > 0 else 0.0


def enable_display_override(fallback_pid: int = 0, fallback_exe: Path | None = None):
    if VARIABLES.display_override:
        if not fallback_pid:
            if VARIABLES.display_fallback_games:
                VARIABLES.display_fallback_games = {}
                _print(
                    "[display] fallback taken over manually; normal auto-off applies"
                )
            _reset_override_deadline()
        elif VARIABLES.display_fallback_games:
            VARIABLES.display_fallback_games[fallback_pid] = fallback_exe
            _print(f"[display] fallback now also covers pid {fallback_pid}")
        return
    VARIABLES.display_override = True
    if fallback_pid:
        VARIABLES.display_fallback_games = {fallback_pid: fallback_exe}
    _reset_override_deadline()
    _print(
        f"[display] override ON ({'auto - game hook failed' if fallback_pid else 'manual'})"
    )
    apply_capture_state()
    notify(
        "desktop_on", "desktop", "Switched to desktop capture" if fallback_pid else ""
    )
    if problem := source_problem(
        "Display capture", _setting_str(PN.DESKTOP_SOURCE_NAME)
    ):
        warn_once(problem)


def disable_display_override(reason: str = "manual"):
    if not VARIABLES.display_override:
        return
    VARIABLES.display_override = False
    VARIABLES.display_override_deadline = 0.0
    VARIABLES.display_fallback_games = {}
    _print(f"[display] override OFF ({reason})")
    apply_capture_state()
    notify(
        "desktop_off",
        "desktop",
        "Desktop capture timed out" if reason == "timed out" else "",
    )
    if VARIABLES.linked_games:
        _print("[display] a game is still linked; game clipping resumes")
        notify("game_on", "game")


def display_override_toggle():
    if VARIABLES.display_override:
        disable_display_override()
    else:
        enable_display_override()


def check_display_override_timeout():
    fallback = bool(VARIABLES.display_fallback_games)
    # Any pending hook holds a fallback open: it either links (ends the fallback) or fails into it, so stopping now would just bounce the buffer.
    if fallback and (VARIABLES.pending_hook_pid or fallback_game_running()):
        return
    d = VARIABLES.display_override_deadline
    if d and time.time() >= d:
        disable_display_override("game exited" if fallback else "timed out")


# -------------------- clip naming and moving --------------------
def _foregrounded_linked_exe() -> Path | None:
    if not VARIABLES.linked_games:
        return None
    fg = VARIABLES.linked_games.get(get_active_window_pid())
    info = fg or next(iter(VARIABLES.linked_games.values()))
    return info.get("exe")


def _fallback_exe() -> Path | None:
    games = VARIABLES.display_fallback_games
    if not games:
        return None
    return games.get(get_active_window_pid()) or next(
        (exe for exe in games.values() if exe), None
    )


def gen_clip_base_name() -> str:
    # Prefer the linked game's exe; else the most-recorded buffer-window process, not the one focused right now (alt-tab at save time would misname it).
    exe_path, source = _foregrounded_linked_exe(), "the linked game"
    if exe_path is None:
        exe_path, source = _fallback_exe(), "the game that failed to hook"
    if exe_path is None and VARIABLES.clip_exe_history:
        exe_path = Counter(VARIABLES.clip_exe_history).most_common(1)[0][0]
        source = "the most-focused app during the buffer"
    if exe_path is None:
        source = "the foreground app"
        try:
            exe_path = get_executable_path(get_active_window_pid())
        except Exception as e:
            # elevated / protected process we could never resolve
            name = _setting_str(PN.UNKNOWN_CLIP_FOLDER) or "Unknown"
            _print(f"[clip] named '{name}': no game or focus history, and {e}")
            return name
    name = get_alias(exe_path) or exe_path.stem
    _print(f"[clip] named '{name}' after {source}")
    return name


def gen_filename(base_name: str, template: str) -> str:
    filename = template.replace("%NAME", base_name)
    filename = datetime.now().strftime(filename)
    if any(c in filename for c in CONSTANTS.FILENAME_PROHIBITED_CHARS):
        raise ValueError(
            f"Generated filename contains prohibited characters: {filename}"
        )
    return filename


def ensure_unique_filename(file_path: Path) -> Path:
    parent, stem, suffix = file_path.parent, file_path.stem, file_path.suffix
    counter = 1
    while file_path.exists():
        file_path = parent / f"{stem} ({counter}){suffix}"
        counter += 1
    return file_path


def move_clip_file() -> Path:
    old_path = get_last_replay_file_name()
    if not old_path:
        raise RuntimeError("Replay buffer reported no saved file.")
    _print(f"[clip] OBS saved {old_path}")
    if manual_override() and not VARIABLES.linked_games:
        clip_name = _setting_str(PN.DISPLAY_CLIP_FOLDER) or "Desktop"
        _print(f"[clip] named '{clip_name}' after the display override folder")
    else:
        clip_name = gen_clip_base_name()

    filename = (
        gen_filename(clip_name, _setting_str(PN.FILENAME_TEMPLATE))
        + Path(old_path).suffix
    )
    clip_name_folder = clip_name
    if _setting_bool(PN.REPLACE_SPACES):
        filename = filename.replace(" ", "_")
        clip_name_folder = clip_name_folder.replace(" ", "_")
    if clip_name_folder in (".", "..") or any(
        c in clip_name_folder for c in CONSTANTS.FILENAME_PROHIBITED_CHARS
    ):
        raise ValueError(f"Unsafe clip folder name: {clip_name_folder!r}")

    folder = get_base_path() / clip_name_folder
    os.makedirs(str(folder), exist_ok=True)
    new_path = ensure_unique_filename(folder / filename)

    shutil.move(old_path, str(new_path))
    _print(f"Clip moved to {new_path}")
    return new_path


# -------------------- notifications (never allowed to break the save/toggle flow) --------------------
def notify_clip(success: bool):
    toast_key = "replay_saved" if success else "replay_failed"
    try:
        if _setting_bool(PN.NOTIFY_CLIP_SOUND):
            play_notification_sound(toast_key)
        if _setting_bool(PN.NOTIFY_CLIP_POPUP):
            show_popup(toast_key, "replay")
    except Exception:
        _print(f"[notify] {toast_key} failed:\n" + traceback.format_exc())


def notify(
    toast_key: str,
    kind: str,
    text_override: str = "",
    hold: float = 0.0,
    silent: bool = False,
):
    try:
        if not silent and _setting_bool(PN.NOTIFY_TOGGLE_SOUND):
            play_notification_sound(toast_key)
        if _setting_bool(PN.NOTIFY_TOGGLE_POPUP):
            show_popup(toast_key, kind, text_override, hold)
    except Exception:
        _print(f"[notify] {toast_key} failed:\n" + traceback.format_exc())


def notify_status(toast_key: str, text_override: str = "", hold: float = 0.0):
    # Own "status" popup slot so these never overwrite a real capture / warning toast.
    if _setting_bool(PN.NOTIFY_VERBOSE):
        notify(toast_key, "status", text_override, hold, silent=True)


# -------------------- replay buffer save flow --------------------
def restart_replay_buffering():
    with VARIABLES.buffer_restart_lock:
        if VARIABLES.buffer_restart_depth > 0:
            return  # a restart is already cycling the buffer; it ends with the buffer running
        VARIABLES.buffer_restart_depth += 1
    _print("[buffer] restarting replay buffering (periodic / post-save refresh)")
    try:
        replay_output = obs.obs_frontend_get_replay_buffer_output()
        VARIABLES.restart_stop_pending = obs.obs_frontend_replay_buffer_active()
        obs.obs_frontend_replay_buffer_stop()
        stopped = True
        if replay_output is not None:
            # Bounded so a wedged output can't pin buffer_restart_depth above zero forever.
            deadline = time.time() + 10
            while (
                not (stopped := obs.obs_output_can_begin_data_capture(
                    replay_output, 0))
                and time.time() < deadline
            ):
                time.sleep(0.1)
            obs.obs_output_release(replay_output)
        if not stopped:
            VARIABLES.restart_stop_pending = False
            _print(
                "[buffer] restart aborted - the replay buffer never finished stopping"
            )
            return
        VARIABLES.restart_start_pending = True
        obs.obs_frontend_replay_buffer_start()
        VARIABLES.buffer_start_at = time.time()
    finally:
        with VARIABLES.buffer_restart_lock:
            VARIABLES.buffer_restart_depth -= 1
    _print("Replay buffering restarted.")


def restart_replay_buffering_callback():
    obs.timer_remove(restart_replay_buffering_callback)
    replay_length = get_replay_buffer_max_time()
    idle = get_time_since_last_input()
    if idle < replay_length:
        obs.timer_add(
            restart_replay_buffering_callback, max(
                (replay_length - idle) * 1000, 2000)
        )
        return
    Thread(target=restart_replay_buffering, daemon=True).start()


def append_clip_exe_history():
    with suppress(Exception):
        VARIABLES.clip_exe_history.appendleft(
            get_executable_path(get_active_window_pid())
        )


def on_buffer_save_callback(event):
    if event != obs.OBS_FRONTEND_EVENT_REPLAY_BUFFER_SAVED:
        return
    clear_pending_save()
    # game_empty_since keeps clips saving through the exit-grace window, where capture_target() is already "off" but the user still wants the last play.
    if capture_target() == "off" and not VARIABLES.game_empty_since:
        _print("Replay saved while clipping is disabled; leaving the clip untouched.")
        if _setting_bool(PN.NOTIFY_CLIP_DISABLED):
            show_popup("info", "info", "Clipping is disabled")
        return
    _print("Replay buffer saved, moving clip...")
    try:
        move_clip_file()
        if _setting_bool(PN.RESTART_BUFFER):
            Thread(target=restart_replay_buffering, daemon=True).start()
        if manual_override():
            _reset_override_deadline()
        notify_clip(True)
    except Exception:
        _print("Failed to move clip file; it stays where OBS saved it.")
        _print(traceback.format_exc())
        notify_clip(False)


def on_buffer_started_callback(event):
    if event != obs.OBS_FRONTEND_EVENT_REPLAY_BUFFER_STARTED:
        return
    VARIABLES.clip_exe_history = deque([], maxlen=get_replay_buffer_max_time())
    # This event also fires from the restart cycle.
    obs.timer_remove(append_clip_exe_history)
    obs.timer_remove(restart_replay_buffering_callback)
    obs.timer_add(append_clip_exe_history, 1000)
    VARIABLES.restart_loop_s = _setting_int(PN.RESTART_BUFFER_LOOP)
    if VARIABLES.restart_loop_s:
        obs.timer_add(
            restart_replay_buffering_callback, VARIABLES.restart_loop_s * 1000
        )
    from_restart, VARIABLES.restart_start_pending = (
        VARIABLES.restart_start_pending,
        False,
    )
    VARIABLES.encoder_lag_sample = None
    if not from_restart:
        VARIABLES.encoder_lag_warned = False
    # Not warn_once: a missing device means every clip from this buffer is silent or blank, so repeat it each time capture starts.
    if not from_restart and (msg := missing_device_message()):
        notify("warning", "warning", msg, hold=8.0)


def on_buffer_stopped_callback(event):
    if event != obs.OBS_FRONTEND_EVENT_REPLAY_BUFFER_STOPPED:
        return
    clear_pending_save()
    obs.timer_remove(append_clip_exe_history)
    obs.timer_remove(restart_replay_buffering_callback)
    if VARIABLES.clip_exe_history is not None:
        VARIABLES.clip_exe_history.clear()
    from_restart, VARIABLES.restart_stop_pending = VARIABLES.restart_stop_pending, False
    # A stop from outside the restart cycle (e.g. by hand mid-grace) ends the grace, or its stale clock would later kill a hand-started buffer.
    if not from_restart:
        VARIABLES.game_empty_since = 0.0


# -------------------- reactive mic notifications --------------------
# React to OBS's own mute signal so the toast fires regardless of trigger - our hotkey, OBS's native per-source hotkey, a Stream Deck, the Sources dock.
def on_mic_mute_signal(calldata):
    muted = obs.calldata_bool(calldata, "muted")
    _print(f"[mic] {'muted' if muted else 'unmuted'}")
    notify("mic_off" if muted else "mic_on", "mic")


def disconnect_mic_signal():
    if VARIABLES.mic_signal_source is None:
        return
    with suppress(Exception):
        obs.signal_handler_disconnect(
            obs.obs_source_get_signal_handler(VARIABLES.mic_signal_source),
            "mute",
            on_mic_mute_signal,
        )
    obs.obs_source_release(VARIABLES.mic_signal_source)
    VARIABLES.mic_signal_source = None


def connect_mic_signal():
    name = _setting_str(PN.MIC_SOURCE_NAME)
    source = obs.obs_get_source_by_name(name) if name else None
    if name and not source:
        # Don't tear down a working connection just because the source is briefly unresolvable.
        _print(
            f"[mic] source '{name}' not found; keeping any existing connection")
        return
    disconnect_mic_signal()
    if not source:
        _print("[mic] no mic source name set")
        return
    obs.signal_handler_connect(
        obs.obs_source_get_signal_handler(source), "mute", on_mic_mute_signal
    )
    # Keep the ref so the signal handler can't be freed under us.
    VARIABLES.mic_signal_source = source
    _print(f"[mic] mute signal connected to '{name}'")


def on_frontend_event_callback(event):
    # Both events can leave the mic signal bound to a source that doesn't exist yet (load) or no longer exists (collection swap).
    if event in (
        obs.OBS_FRONTEND_EVENT_FINISHED_LOADING,
        obs.OBS_FRONTEND_EVENT_SCENE_COLLECTION_CHANGED,
    ):
        connect_mic_signal()
        run_sanity_checks()
        if event == obs.OBS_FRONTEND_EVENT_FINISHED_LOADING:
            disk_check_tick()


# -------------------- hotkeys --------------------
def _warn_mic_missing():
    _print("[mic] mic source is not set or not found")
    notify("warning", "warning", "Mic source not found")


def toggle_mic_mute():
    _print("[hotkey] Mic mute toggle")
    with _source_ref(_setting_str(PN.MIC_SOURCE_NAME)) as source:
        if not source:
            return _warn_mic_missing()
        obs.obs_source_set_muted(source, not obs.obs_source_muted(source))


def toggle_mic_monitoring():
    _print("[hotkey] Mic monitoring toggle")
    with _source_ref(_setting_str(PN.MIC_SOURCE_NAME)) as source:
        if not source:
            return _warn_mic_missing()
        currently_on = (
            obs.obs_source_get_monitoring_type(
                source) != obs.OBS_MONITORING_TYPE_NONE
        )
        obs.obs_source_set_monitoring_type(
            source,
            (
                obs.OBS_MONITORING_TYPE_NONE
                if currently_on
                else obs.OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT
            ),
        )
    _print(f"[mic] monitoring {'off' if currently_on else 'on'}")
    # No OBS signal fires for a monitoring-type change (unlike mute), so this notifies directly.
    notify("monitor_off" if currently_on else "monitor_on", "monitor")


def _hk(action):
    return lambda pressed: action() if pressed else None


def load_hotkeys():
    keys = (
        (PN.HK_GAME_ON, "[Clip Manager] Game clipping on",
         _hk(game_clipping_on)),
        (PN.HK_GAME_OFF, "[Clip Manager] Game clipping off",
         _hk(game_clipping_off)),
        (
            PN.HK_GAME_TOGGLE,
            "[Clip Manager] Game clipping toggle",
            _hk(game_clipping_toggle),
        ),
        (
            PN.HK_DISPLAY_ON,
            "[Clip Manager] Display override on",
            _hk(enable_display_override),
        ),
        (
            PN.HK_DISPLAY_OFF,
            "[Clip Manager] Display override off",
            _hk(disable_display_override),
        ),
        (
            PN.HK_DISPLAY_TOGGLE,
            "[Clip Manager] Display override toggle",
            _hk(display_override_toggle),
        ),
        (PN.HK_TOGGLE_MIC, "[Clip Manager] Toggle mic mute", _hk(
            toggle_mic_mute)),
        (
            PN.HK_TOGGLE_MONITOR,
            "[Clip Manager] Toggle mic monitoring",
            _hk(toggle_mic_monitoring),
        ),
    )
    for name, desc, callback in keys:
        hotkey_id = obs.obs_hotkey_register_frontend(name, desc, callback)
        VARIABLES.hotkey_ids[name] = hotkey_id
        data = obs.obs_data_get_array(VARIABLES.script_settings, name)
        obs.obs_hotkey_load(hotkey_id, data)
        obs.obs_data_array_release(data)


# -------------------- properties UI --------------------
def update_aliases_callback(p, prop, data):
    load_aliases(json.loads(obs.obs_data_get_json(data)))
    return True


def update_auto_buffer_exceptions_callback(p, prop, data):
    load_auto_buffer_exceptions(data)
    return True


def update_window_capture_games_callback(p, prop, data):
    load_window_capture_games(data)
    return True


def update_game_poll_timer_callback(p, prop, data):
    setup_game_poll_timer()
    return True


def update_mic_source_callback(p, prop, data):
    connect_mic_signal()
    return True


def update_restart_loop_callback(p, prop, data):
    loop_time = obs.obs_data_get_int(data, PN.RESTART_BUFFER_LOOP)
    # Only a real value change reschedules; re-adding on a no-op call (properties rebuild) would push the pending restart back.
    if loop_time == VARIABLES.restart_loop_s:
        return True
    VARIABLES.restart_loop_s = loop_time
    obs.timer_remove(restart_replay_buffering_callback)
    if loop_time and obs.obs_frontend_replay_buffer_active():
        obs.timer_add(restart_replay_buffering_callback, loop_time * 1000)
    return True


def add_source_dropdown(g, prop_name, label):
    prop = obs.obs_properties_add_list(
        g, prop_name, label, obs.OBS_COMBO_TYPE_EDITABLE, obs.OBS_COMBO_FORMAT_STRING
    )
    sources = obs.obs_enum_sources()
    if sources:
        for source in sources:
            name = obs.obs_source_get_name(source)
            obs.obs_property_list_add_string(prop, name, name)
        obs.source_list_release(sources)
    return prop


def setup_paths_group(g):
    obs.obs_properties_add_path(
        g,
        PN.BASE_PATH,
        "Clips folder",
        obs.OBS_PATH_DIRECTORY,
        None,
        str(get_base_path()),
    )
    obs.obs_properties_add_text(
        g, PN.FILENAME_TEMPLATE, "Filename template", obs.OBS_TEXT_DEFAULT
    )
    obs.obs_properties_add_text(
        g, PN.DISPLAY_CLIP_FOLDER, "Desktop clips subfolder", obs.OBS_TEXT_DEFAULT
    )
    obs.obs_properties_add_text(
        g, PN.UNKNOWN_CLIP_FOLDER, "Unresolved-game subfolder", obs.OBS_TEXT_DEFAULT
    )
    obs.obs_properties_add_bool(g, PN.REPLACE_SPACES, "Spaces to underscores")
    obs.obs_properties_add_int(
        g, PN.CLIP_FOLDER_WARN_GB, "Warn over folder size (GB, 0 = off)", 0, 10000, 10
    )
    obs.obs_properties_add_text(
        g, "paths_info", "Template takes %NAME and strftime codes.", obs.OBS_TEXT_INFO
    )


def setup_sources_group(g):
    add_source_dropdown(g, PN.GAME_SOURCE_NAME, "Game capture source")
    add_source_dropdown(g, PN.DESKTOP_SOURCE_NAME, "Display capture source")
    add_source_dropdown(g, PN.WINDOW_SOURCE_NAME, "Window capture source")
    mic_prop = add_source_dropdown(g, PN.MIC_SOURCE_NAME, "Mic source")
    obs.obs_properties_add_text(
        g,
        "sources_info",
        'Bind keys in Settings > Hotkeys ("Clip Manager").',
        obs.OBS_TEXT_INFO,
    )
    # Mic signal binds to one named source, so a name change needs a reconnect.
    obs.obs_property_set_modified_callback(
        mic_prop, update_mic_source_callback)


def setup_notifications_group(g):
    obs.obs_properties_add_bool(
        g, PN.NOTIFY_CLIP_SOUND, "Sound on clip saved / failed")
    obs.obs_properties_add_bool(
        g, PN.NOTIFY_CLIP_POPUP, "Popup on clip saved / failed")
    obs.obs_properties_add_bool(
        g, PN.NOTIFY_TOGGLE_SOUND, "Sound on capture toggles")
    obs.obs_properties_add_bool(
        g, PN.NOTIFY_TOGGLE_POPUP, "Popup on capture toggles")
    obs.obs_properties_add_bool(
        g, PN.NOTIFY_VERBOSE, "Extra status popups (detecting / connecting / closing)"
    )
    obs.obs_properties_add_bool(
        g, PN.NOTIFY_CLIP_DISABLED, "Popup when saving with clipping off"
    )
    obs.obs_properties_add_text(
        g,
        "notify_info",
        "Status popups need 'Popup on capture toggles' on too. The OBS Script Log has the full detail.",
        obs.OBS_TEXT_INFO,
    )


def setup_popup_group(g):
    vpos = obs.obs_properties_add_list(
        g,
        PN.POPUP_VPOS,
        "Position (vertical)",
        obs.OBS_COMBO_TYPE_LIST,
        obs.OBS_COMBO_FORMAT_STRING,
    )
    obs.obs_property_list_add_string(vpos, "Top", "top")
    obs.obs_property_list_add_string(vpos, "Bottom", "bottom")

    hpos = obs.obs_properties_add_list(
        g,
        PN.POPUP_HPOS,
        "Position (horizontal)",
        obs.OBS_COMBO_TYPE_LIST,
        obs.OBS_COMBO_FORMAT_STRING,
    )
    obs.obs_property_list_add_string(hpos, "Left", "left")
    obs.obs_property_list_add_string(hpos, "Center", "center")
    obs.obs_property_list_add_string(hpos, "Right", "right")

    obs.obs_properties_add_float_slider(
        g, PN.POPUP_SCALE, "Scale", 0.5, 2.0, 0.05)
    obs.obs_properties_add_int(
        g, PN.POPUP_HEIGHT_OVERRIDE, "Height (px, 0 = auto)", 0, 800, 5
    )
    obs.obs_properties_add_int(
        g, PN.POPUP_EDGE_MARGIN, "Edge margin (px)", 0, 300, 1)
    obs.obs_properties_add_int(
        g, PN.POPUP_STACK_GAP, "Stack gap (px)", 0, 200, 1)
    obs.obs_properties_add_float_slider(
        g, PN.POPUP_HOLD_SECONDS, "Time on screen (s)", 0.5, 10.0, 0.1
    )
    obs.obs_properties_add_int(
        g, PN.POPUP_SLIDE_IN_MS, "Slide-in (ms)", 0, 1000, 10)
    obs.obs_properties_add_int(
        g, PN.POPUP_SLIDE_OUT_MS, "Slide-out (ms)", 0, 1000, 10)
    obs.obs_properties_add_text(
        g,
        "popup_size_info",
        "Width auto-fits the text; Scale multiplies height and text.",
        obs.OBS_TEXT_INFO,
    )


def setup_sounds_group(g):
    obs.obs_properties_add_float_slider(
        g, PN.VOLUME_OFFSET_DB, "Volume offset (dB)", -40.0, 12.0, 0.5
    )
    for toast_key, spec in TOASTS.items():
        if toast_key in STATUS_TOAST_KEYS:
            continue
        obs.obs_properties_add_path(
            g,
            sound_setting_name(toast_key),
            spec["text"],
            obs.OBS_PATH_FILE,
            "WAV (*.wav)",
            str(default_sound_path(toast_key)),
        )


def setup_aliases_group(g):
    obs.obs_properties_add_text(
        g, "aliases_info", "path > Display Name, one per line.", obs.OBS_TEXT_INFO
    )
    aliases_list = obs.obs_properties_add_editable_list(
        g, PN.ALIASES_LIST, "Aliases", obs.OBS_EDITABLE_LIST_TYPE_STRINGS, None, None
    )
    obs.obs_property_set_modified_callback(
        aliases_list, update_aliases_callback)


def setup_capture_group(g):
    obs.obs_properties_add_bool(g, PN.AUTO_GAME_CLIPPING, "Auto game clipping")
    poll_prop = obs.obs_properties_add_int(
        g, PN.GAME_POLL_MS, "Detection interval (ms)", 500, 10000, 100
    )
    obs.obs_properties_add_int(
        g, PN.GAME_EXIT_GRACE_S, "Grace after game exits (s)", 0, 600, 5
    )
    obs.obs_properties_add_bool(
        g, PN.AUTO_SWITCH_ON_HOOK_FAIL, "Fall back to desktop on fail"
    )
    obs.obs_properties_add_int(
        g, PN.DISPLAY_OVERRIDE_AUTOOFF_MIN, "Desktop auto-off (min)", 0, 1440, 5
    )
    obs.obs_properties_add_text(
        g,
        "capture_info",
        "Detects a fullscreen app on the primary monitor. Desktop auto-off 0 = never; a fallback lasts until its game exits.",
        obs.OBS_TEXT_INFO,
    )
    obs.obs_properties_add_text(
        g,
        "exceptions_info",
        "Fullscreen apps to ignore: exe name or folder path, one per line ('#' starts a "
        "comment). Pre-filled with browsers and media players; edit freely.",
        obs.OBS_TEXT_INFO,
    )
    exceptions_list = obs.obs_properties_add_text(
        g, PN.AUTO_BUFFER_EXCEPTIONS, "Exceptions", obs.OBS_TEXT_MULTILINE
    )
    obs.obs_properties_add_text(
        g,
        "window_capture_info",
        "Games that refuse OBS's hook (anti-cheat), run borderless: exe name or folder path, one per line.",
        obs.OBS_TEXT_INFO,
    )
    window_games = obs.obs_properties_add_text(
        g, PN.WINDOW_CAPTURE_GAMES, "Capture by window", obs.OBS_TEXT_MULTILINE
    )
    obs.obs_property_set_modified_callback(
        window_games, update_window_capture_games_callback
    )
    obs.obs_property_set_modified_callback(
        poll_prop, update_game_poll_timer_callback)
    obs.obs_property_set_modified_callback(
        exceptions_list, update_auto_buffer_exceptions_callback
    )


def setup_replay_buffer_group(g):
    obs.obs_properties_add_bool(
        g, PN.RESTART_BUFFER, "Restart after every save")
    loop_prop = obs.obs_properties_add_int(
        g, PN.RESTART_BUFFER_LOOP, "Periodic restart (s, 0 = off)", 0, 7200, 10
    )
    obs.obs_properties_add_bool(
        g, PN.AUTO_RESTART_OBS, "Restart OBS if the buffer locks up"
    )
    obs.obs_properties_add_text(
        g,
        "restart_info",
        "Periodic restart works around an OBS bug in long sessions.",
        obs.OBS_TEXT_INFO,
    )
    obs.obs_properties_add_text(
        g,
        "lockup_info",
        "Lock-up restart is skipped while streaming, recording or virtual camera is on.",
        obs.OBS_TEXT_INFO,
    )
    obs.obs_property_set_modified_callback(
        loop_prop, update_restart_loop_callback)


def script_properties():
    p = obs.obs_properties_create()
    obs.obs_properties_add_text(
        p, "version_info", f"Clip Manager v{SCRIPT_VERSION}", obs.OBS_TEXT_INFO
    )
    groups = {
        PN.GR_SOURCES: ("Sources", setup_sources_group),
        PN.GR_CAPTURE: ("Capture", setup_capture_group),
        PN.GR_PATHS: ("Clip files", setup_paths_group),
        PN.GR_AUTO_BUFFER: ("Replay buffer", setup_replay_buffer_group),
        PN.GR_NOTIFICATIONS: ("Notifications", setup_notifications_group),
        PN.GR_POPUP: ("Popup", setup_popup_group),
        PN.GR_SOUNDS: ("Sounds", setup_sounds_group),
        PN.GR_ALIASES: ("Aliases", setup_aliases_group),
    }
    for key, (label, setup_fn) in groups.items():
        sub = obs.obs_properties_create()
        obs.obs_properties_add_group(p, key, label, obs.OBS_GROUP_NORMAL, sub)
        setup_fn(sub)
    return p


def script_defaults(s):
    obs.obs_data_set_default_string(s, PN.BASE_PATH, str(get_base_path(s)))
    obs.obs_data_set_default_string(
        s, PN.FILENAME_TEMPLATE, CONSTANTS.DEFAULT_FILENAME_FORMAT
    )
    obs.obs_data_set_default_bool(s, PN.REPLACE_SPACES, True)
    obs.obs_data_set_default_string(s, PN.DISPLAY_CLIP_FOLDER, "Desktop")
    obs.obs_data_set_default_string(s, PN.UNKNOWN_CLIP_FOLDER, "Unknown")
    obs.obs_data_set_default_int(s, PN.CLIP_FOLDER_WARN_GB, 100)
    obs.obs_data_set_default_bool(s, PN.NOTIFY_CLIP_SOUND, True)
    obs.obs_data_set_default_bool(s, PN.NOTIFY_CLIP_POPUP, True)
    obs.obs_data_set_default_bool(s, PN.NOTIFY_TOGGLE_SOUND, True)
    obs.obs_data_set_default_bool(s, PN.NOTIFY_TOGGLE_POPUP, True)
    obs.obs_data_set_default_bool(s, PN.NOTIFY_VERBOSE, True)
    obs.obs_data_set_default_bool(s, PN.NOTIFY_CLIP_DISABLED, False)
    obs.obs_data_set_default_string(s, PN.POPUP_VPOS, "top")
    obs.obs_data_set_default_string(s, PN.POPUP_HPOS, "right")
    obs.obs_data_set_default_double(s, PN.POPUP_SCALE, 1.0)
    obs.obs_data_set_default_int(s, PN.POPUP_HEIGHT_OVERRIDE, 0)
    obs.obs_data_set_default_int(s, PN.POPUP_EDGE_MARGIN, 16)
    obs.obs_data_set_default_int(s, PN.POPUP_STACK_GAP, 8)
    obs.obs_data_set_default_double(s, PN.POPUP_HOLD_SECONDS, 2.0)
    obs.obs_data_set_default_int(s, PN.POPUP_SLIDE_IN_MS, 150)
    obs.obs_data_set_default_int(s, PN.POPUP_SLIDE_OUT_MS, 150)
    obs.obs_data_set_default_double(s, PN.VOLUME_OFFSET_DB, 0.0)
    for toast_key in TOASTS:
        if toast_key in STATUS_TOAST_KEYS:
            continue
        obs.obs_data_set_default_string(
            s, sound_setting_name(toast_key), str(
                default_sound_path(toast_key))
        )
    obs.obs_data_set_default_bool(s, PN.RESTART_BUFFER, False)
    obs.obs_data_set_default_int(s, PN.RESTART_BUFFER_LOOP, 3600)
    obs.obs_data_set_default_bool(s, PN.AUTO_RESTART_OBS, True)
    obs.obs_data_set_default_bool(s, PN.AUTO_GAME_CLIPPING, True)
    obs.obs_data_set_default_int(s, PN.GAME_POLL_MS, 3000)
    obs.obs_data_set_default_int(s, PN.GAME_EXIT_GRACE_S, 30)
    obs.obs_data_set_default_bool(s, PN.AUTO_SWITCH_ON_HOOK_FAIL, True)
    obs.obs_data_set_default_int(s, PN.DISPLAY_OVERRIDE_AUTOOFF_MIN, 60)
    obs.obs_data_set_default_string(
        s, PN.AUTO_BUFFER_EXCEPTIONS, DEFAULT_AUTO_BUFFER_EXCEPTIONS_TEXT
    )
    obs.obs_data_set_default_string(
        s, PN.WINDOW_CAPTURE_GAMES, DEFAULT_WINDOW_CAPTURE_GAMES_TEXT
    )


def script_update(settings):
    VARIABLES.script_settings = settings


def script_save(settings):
    for name, hotkey_id in VARIABLES.hotkey_ids.items():
        arr = obs.obs_hotkey_save(hotkey_id)
        obs.obs_data_set_array(settings, name, arr)
        obs.obs_data_array_release(arr)


def script_load(settings):
    VARIABLES.script_settings = settings
    _print(f"Clip Manager v{SCRIPT_VERSION} loading")
    load_aliases(json.loads(obs.obs_data_get_json(settings)))
    load_auto_buffer_exceptions(settings)
    load_window_capture_games(settings)

    # Stale HWNDs here belong to a previous OBS session and Windows can recycle HWND values, so a leftover entry could make a fresh toast overwrite an unrelated window - clear it on every load.
    with suppress(Exception):
        (get_script_dir() / "toast_state.json").unlink(missing_ok=True)

    obs.obs_frontend_add_event_callback(on_buffer_saving_callback)
    obs.obs_frontend_add_event_callback(on_buffer_save_callback)
    obs.obs_frontend_add_event_callback(on_buffer_started_callback)
    obs.obs_frontend_add_event_callback(on_buffer_stopped_callback)
    obs.obs_frontend_add_event_callback(on_frontend_event_callback)
    load_hotkeys()

    connect_mic_signal()
    setup_game_poll_timer()
    obs.timer_add(disk_check_tick, 3_600_000)
    disk_check_tick()
    check_popup_renderer()

    if obs.obs_frontend_replay_buffer_active():
        on_buffer_started_callback(
            obs.OBS_FRONTEND_EVENT_REPLAY_BUFFER_STARTED)


def script_unload():
    obs.timer_remove(append_clip_exe_history)
    obs.timer_remove(restart_replay_buffering_callback)
    obs.timer_remove(game_poll_callback)
    obs.timer_remove(disk_check_tick)
    clear_pending_save()
    disconnect_mic_signal()
    # Without these, a reload leaves the old callbacks/hotkeys registered alongside the new ones - every replay save / scene change / bound key would then fire twice.
    obs.obs_frontend_remove_event_callback(on_buffer_saving_callback)
    obs.obs_frontend_remove_event_callback(on_buffer_save_callback)
    obs.obs_frontend_remove_event_callback(on_buffer_started_callback)
    obs.obs_frontend_remove_event_callback(on_buffer_stopped_callback)
    obs.obs_frontend_remove_event_callback(on_frontend_event_callback)
    for hotkey_id in VARIABLES.hotkey_ids.values():
        obs.obs_hotkey_unregister(hotkey_id)
    VARIABLES.hotkey_ids = {}
    clear_capture_tracking()


def script_description():
    return f"""<div style="font-size: 20pt;">Clip Manager <span style="font-size: 11pt; opacity: 0.7;">v{SCRIPT_VERSION}</span></div>
<div style="font-size: 10pt;">
Saves replay buffer clips into per-game folders (named from the captured game, with alias
overrides), with popup + sound notifications. Use OBS's own Save Replay Buffer hotkey to
save clips - the naming and moving runs off OBS's save event, not a hotkey of ours.
<br/><br/>
<b>Game clipping</b> (on by default) starts the replay buffer and shows the game capture
source when a fullscreen app is detected on the primary monitor, and stops when it exits.
An exceptions list keeps browsers etc. from counting. Games that refuse OBS's hook can be
listed under Capture by window to skip it. If a game still can't be captured it says so and
can fall back to desktop capture until the game exits.
<br/><br/>
<b>Display override</b> is a manual hotkey: shows the display capture source and buffer
regardless of game detection, auto-off after a configurable time. Its clips go to their
own subfolder.
<br/><br/>
Bind "Game clipping on/off/toggle", "Display override on/off/toggle", "Toggle mic mute",
and "Toggle mic monitoring" under Settings &gt; Hotkeys (search "Clip Manager").
<br/><br/>
Sound files and a volume offset (dB) are configurable per notification under Sounds.
A locked-up replay buffer (lost GPU device) makes the script restart OBS.
Source name fields are editable dropdowns. Popups require Pillow in OBS's configured
Python: pythonw.exe -m pip install pillow
</div>"""
