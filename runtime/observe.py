"""Window capture, region cropping and async vision reading (RT-104,
design.md section 8.2.1).

Capture path is ``PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT)`` so an
occluded window still yields its own pixels; OCR is never the observation
path. Crops follow the locked region ratios, are cached by SHA-256 (an
unchanged picture is never re-asked) and reading runs in a background
thread so the 5s loop is never blocked.
"""

from __future__ import annotations

import hashlib
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from PIL import Image

from .snapshot import VisionReading

#: Region names fixed by design.md 8.2.1 rule 2.
REGION_SIDEBAR = "sidebar"
REGION_HEADER = "header"
REGION_COMPOSER = "composer"
REGION_BANNER = "banner"
REGION_CHAT_TAIL = "chat_tail"  # re-check only
REGION_WINDOW = "window"        # full-window fallback

MAIN_REGIONS = (REGION_SIDEBAR, REGION_HEADER, REGION_COMPOSER, REGION_BANNER)

#: Region ratios (design.md 8.2.1 rule 2).
SIDEBAR_WIDTH_RATIO = 0.28
HEADER_HEIGHT_RATIO = 0.12
COMPOSER_WIDTH_RATIO = 0.22   # each side of the calibration point
COMPOSER_HALF_HEIGHT_PX = 48  # physical pixels above/below the point
BANNER_HEIGHT_RATIO = 0.14
CHAT_TAIL_HEIGHT_RATIO = 0.35

#: PW_RENDERFULLCONTENT (design.md 8.2.1 rule 1).
PW_RENDERFULLCONTENT = 2

#: A capture whose brightest sampled pixel is below this is "all black".
_BLACK_LUMA = 12


@dataclass
class CaptureResult:
    image: Optional[Image.Image]
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.image is not None


def compute_crops(
    width: int,
    height: int,
    title_bar_height: int,
    focus_x_ratio: float,
    focus_y_from_bottom: float,
) -> Dict[str, Tuple[int, int, int, int]]:
    """Locked crop geometry over the captured window bitmap (8.2.1 rule 2).

    Ratios are of the window bitmap; the composer/banner anchor on the
    calibration point (``offset_x_ratio`` of width, ``offset_y_from_bottom``
    physical pixels up from the bottom, design.md 6.4). Boxes are clamped to
    the bitmap; a zero-area box means "out of bounds" and is reported as
    ``(0, 0, 0, 0)`` so the caller can mark the read unclear.
    """
    width = max(1, int(width))
    height = max(1, int(height))
    title = max(0, min(int(title_bar_height), height - 1))

    def clamp(box: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        l, t, r, b = (int(v) for v in box)
        l = max(0, min(l, width))
        r = max(0, min(r, width))
        t = max(0, min(t, height))
        b = max(0, min(b, height))
        if r <= l or b <= t:
            return (0, 0, 0, 0)
        return (l, t, r, b)

    sidebar_x = int(round(width * SIDEBAR_WIDTH_RATIO))
    header_h = int(round(height * HEADER_HEIGHT_RATIO))

    cx = int(round(width * float(focus_x_ratio)))
    cy = int(round(height - float(focus_y_from_bottom)))
    composer_half_w = int(round(width * COMPOSER_WIDTH_RATIO))
    composer = clamp((cx - composer_half_w, cy - COMPOSER_HALF_HEIGHT_PX,
                      cx + composer_half_w, cy + COMPOSER_HALF_HEIGHT_PX))

    banner_h = int(round(height * BANNER_HEIGHT_RATIO))
    if composer[2] > composer[0]:
        banner = clamp((composer[0], max(title, composer[1] - banner_h),
                        composer[2], composer[1]))
    else:
        banner = (0, 0, 0, 0)

    chat_tail_h = int(round((height - title) * CHAT_TAIL_HEIGHT_RATIO))
    chat_tail = clamp((sidebar_x, height - chat_tail_h, width, height))

    return {
        REGION_SIDEBAR: clamp((0, title, sidebar_x, height)),
        REGION_HEADER: clamp((sidebar_x, title, width, title + header_h)),
        REGION_COMPOSER: composer,
        REGION_BANNER: banner,
        REGION_CHAT_TAIL: chat_tail,
    }


def crop_image(image: Image.Image, box: Tuple[int, int, int, int]) -> Optional[Image.Image]:
    l, t, r, b = box
    if r <= l or b <= t:
        return None
    return image.crop((l, t, r, b))


def capture_is_black(image: Image.Image) -> bool:
    """All-black / degenerate capture detection (8.2.1 rule 1 -> unknown)."""
    if image is None or image.width < 8 or image.height < 8:
        return True
    sample = image.convert("L")
    if sample.width > 64 or sample.height > 64:
        sample = sample.resize((64, 64))
    pixels = list(sample.getdata())
    if not pixels:
        return True
    return max(pixels) < _BLACK_LUMA


def capture_window(hwnd: int, probe: Optional[Callable[[int], Any]] = None) -> CaptureResult:
    """Capture one window with ``PrintWindow``; ``None`` image on failure.

    ``probe`` injects the Win32 capture (tests / non-Windows). Failure, an
    all-black frame or an abnormally small area all yield ``ok == False`` so
    the caller records ``unknown`` (design.md 8.2.1 rule 1).
    """
    if probe is not None:
        image = probe(hwnd)
        if image is None:
            return CaptureResult(None, "PrintWindow 失败")
        if not isinstance(image, Image.Image):
            return CaptureResult(None, "截图输出不是图像")
        if capture_is_black(image):
            return CaptureResult(None, "截图全黑或面积异常")
        return CaptureResult(image)
    from . import windows as win32  # local import: keeps module importable anywhere

    captured = win32_print_window(hwnd)
    if captured is None:
        return CaptureResult(None, "PrintWindow 失败")
    if capture_is_black(captured):
        return CaptureResult(None, "截图全黑或面积异常")
    return CaptureResult(captured)


def win32_print_window(hwnd: int) -> Optional[Image.Image]:
    """Real Win32 capture; returns None on any failure (never raises)."""
    try:
        import ctypes
        import ctypes.wintypes as wt
        from PIL import Image

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        rect = ctypes.wintypes.RECT()
        if not user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect)):
            return None
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        if width < 8 or height < 8:
            return None

        hdc_window = user32.GetWindowDC(wt.HWND(hwnd))
        hdc_mem = gdi32.CreateCompatibleDC(hdc_window)
        bitmap = gdi32.CreateCompatibleBitmap(hdc_window, width, height)
        gdi32.SelectObject(hdc_mem, bitmap)
        try:
            if not user32.PrintWindow(wt.HWND(hwnd), hdc_mem, PW_RENDERFULLCONTENT):
                return None
            bits = ctypes.create_string_buffer(width * height * 4)
            bmi = _BITMAPINFO(width, height)
            got = gdi32.GetDIBits(
                hdc_mem, bitmap, 0, height, bits, ctypes.byref(bmi), 0  # DIB_RGB_COLORS
            )
            if got == 0:
                return None
            image = Image.frombuffer("RGBA", (width, height), bits.raw, "raw", "BGRA", 0, 1)
            return image.convert("RGB")
        finally:
            gdi32.DeleteObject(bitmap)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(wt.HWND(hwnd), hdc_window)
    except Exception:
        return None


def _build_bitmapinfo_struct():
    import ctypes

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]

    return BITMAPINFO


try:  # pragma: no cover - platform-dependent definition
    _BITMAPINFO = _build_bitmapinfo_struct()
except Exception:  # pragma: no cover
    _BITMAPINFO = None


def crops_sha256(crops: Dict[str, Optional[Image.Image]]) -> str:
    """SHA-256 over the four main crops (design.md 8.2.1 rule 5).

    When all four hashes are unchanged from the previous cycle the stored
    reading is reused and the model is not asked again.
    """
    digest = hashlib.sha256()
    for name in MAIN_REGIONS:
        image = crops.get(name)
        if image is None:
            digest.update(b"<missing>")
            continue
        digest.update("{}:".format(name).encode("utf-8"))
        digest.update(image.tobytes())
    return digest.hexdigest()


@dataclass
class ObservationRecord:
    """One member's latest observation outcome for a cycle."""

    actor: str
    hwnd: int
    crops: Dict[str, Optional[Image.Image]]
    crop_hash: str
    reading: Optional[VisionReading]
    reused: bool = False
    pending: bool = False
    reason: str = ""


class VisionObserver:
    """Async, cache-aware vision reading per bound window (8.2.1 rules 5-6).

    * Reading runs on a background executor; ``submit`` never blocks the
      scheduling cycle and ``poll`` returns the fresh result when ready.
    * Unchanged crops (SHA-256) reuse the previous reading — the same window
      with the same picture is never asked twice.
    * No new result this cycle -> the previous result is kept; with no
      previous result the caller records ``unknown``.
    """

    def __init__(
        self,
        analyst: Any,
        *,
        max_workers: int = 2,
        save_crops: Optional[Callable[[str, Dict[str, Optional[Image.Image]]], None]] = None,
    ) -> None:
        self.analyst = analyst
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="vision")
        self._lock = threading.Lock()
        self._cache: Dict[Tuple[str, int], Tuple[str, Optional[VisionReading]]] = {}
        self._pending: Dict[Tuple[str, int], Tuple[str, Dict[str, Optional[Image.Image]], Future]] = {}
        self._save_crops = save_crops

    # -- cropping / saving ----------------------------------------------------
    def prepare_and_save(
        self,
        actor: str,
        image: Image.Image,
        title_bar_height: int,
        focus_x_ratio: float,
        focus_y_from_bottom: float,
        include_tail: bool = False,
    ) -> Dict[str, Optional[Image.Image]]:
        boxes = compute_crops(
            image.width, image.height, title_bar_height, focus_x_ratio, focus_y_from_bottom
        )
        crops = {name: crop_image(image, box) for name, box in boxes.items()}
        if not include_tail:
            crops.pop(REGION_CHAT_TAIL, None)
        if self._save_crops is not None:
            try:
                self._save_crops(actor, crops)
            except OSError:
                pass  # crop saving is best-effort; observation continues
        return crops

    # -- async lifecycle ---------------------------------------------------------
    def submit(
        self,
        actor: str,
        hwnd: int,
        crops: Dict[str, Optional[Image.Image]],
        *,
        extra_note: str = "",
        force: bool = False,
    ) -> ObservationRecord:
        """Queue a read unless the cached picture hash says it is unchanged."""
        key = (actor, int(hwnd))
        crop_hash = crops_sha256(crops)
        with self._lock:
            cached = self._cache.get(key)
            if not force and cached is not None and cached[0] == crop_hash:
                return ObservationRecord(
                    actor=actor, hwnd=hwnd, crops=crops, crop_hash=crop_hash,
                    reading=cached[1], reused=True,
                    reason="四块局部图哈希未变，复用上一周期结果",
                )
            existing = self._pending.get(key)
            if existing is not None and not existing[2].done():
                # A read for this window is already in flight; keep it.
                return ObservationRecord(
                    actor=actor, hwnd=hwnd, crops=crops, crop_hash=crop_hash,
                    reading=None, pending=True, reason="读图进行中，本周期沿用上一结果",
                )
            future = self._executor.submit(self._read, crops, extra_note)
            self._pending[key] = (crop_hash, crops, future)
            return ObservationRecord(
                actor=actor, hwnd=hwnd, crops=crops, crop_hash=crop_hash,
                reading=None, pending=True, reason="已提交后台读图",
            )

    def _read(
        self, crops: Dict[str, Optional[Image.Image]], extra_note: str
    ) -> Optional[VisionReading]:
        encoded: Dict[str, str] = {}
        for name, image in crops.items():
            if image is None:
                continue
            encoded[name] = _image_to_b64(image)
        if not encoded:
            return None
        try:
            return self.analyst.read_vision(encoded, extra_note=extra_note)
        except Exception:
            # Model timeout / error -> unknown; the observation loop keeps
            # running and this cycle does not inject (design.md 12).
            return None

    def poll(self, actor: str, hwnd: int) -> Optional[ObservationRecord]:
        """Return the fresh record when the background read finished."""
        key = (actor, int(hwnd))
        with self._lock:
            entry = self._pending.get(key)
            if entry is None:
                return None
            crop_hash, crops, future = entry
            if not future.done():
                return None
            self._pending.pop(key, None)
        try:
            reading = future.result()
        except Exception:
            reading = None
        with self._lock:
            if reading is not None:
                # Cache only accepted readings; a failed read must not freeze
                # the "unchanged picture" shortcut on a bad result.
                self._cache[key] = (crop_hash, reading)
        return ObservationRecord(
            actor=actor, hwnd=hwnd, crops=crops, crop_hash=crop_hash,
            reading=reading, reason="后台读图完成",
        )

    def latest(self, actor: str, hwnd: int) -> Optional[ObservationRecord]:
        """Previous-cycle reading used when this cycle has no fresh result."""
        key = (actor, int(hwnd))
        with self._lock:
            cached = self._cache.get(key)
        if cached is None:
            return None
        return ObservationRecord(
            actor=actor, hwnd=hwnd, crops={}, crop_hash=cached[0],
            reading=cached[1], reused=True, reason="沿用上一周期读图结果",
        )

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)


def _image_to_b64(image: Image.Image) -> str:
    import base64
    import io

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")
