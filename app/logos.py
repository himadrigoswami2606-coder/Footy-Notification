"""Lightweight team logo fetcher (PNG/JPEG/WebP) and GDI+ composite HBITMAP builder."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import logging
from pathlib import Path
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request

from app.config import DATA_DIR, ensure_dirs
from app.providers.sofascore import SofascoreProvider

log = logging.getLogger(__name__)

LOGOS_DIR = DATA_DIR / "logos"
MAX_CACHED_LOGOS = 600
CREATE_NO_WINDOW = 0x08000000

_kernel32 = ctypes.windll.kernel32
_ole32 = ctypes.windll.ole32
_gdiplus = ctypes.windll.gdiplus
_gdi32 = ctypes.windll.gdi32

_PixelFormat32bppPARGB = 0xE200B
_InterpolationModeHighQualityBicubic = 7


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", ctypes.c_uint32),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundThread", wintypes.BOOL),
        ("SuppressExternalCodecs", wintypes.BOOL),
    ]


_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_ole32.CreateStreamOnHGlobal.argtypes = [wintypes.HGLOBAL, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)]
_ole32.CreateStreamOnHGlobal.restype = ctypes.c_long
_gdiplus.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(_GdiplusStartupInput), ctypes.c_void_p]
_gdiplus.GdipCreateBitmapFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_gdiplus.GdipCreateBitmapFromScan0.argtypes = [
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
]
_gdiplus.GdipGetImageGraphicsContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_gdiplus.GdipSetInterpolationMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
_gdiplus.GdipDrawImageRectI.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
_gdiplus.GdipCreateHBITMAPFromBitmap.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.HBITMAP), ctypes.c_uint32]
_gdiplus.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
_gdiplus.GdipDisposeImage.argtypes = [ctypes.c_void_p]
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]

_RELEASE_PROTO = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)


def _release_com_stream(stream_ptr: ctypes.c_void_p) -> None:
    """Release an IStream COM interface pointer cleanly (vtable slot 2)."""
    if not stream_ptr or not stream_ptr.value:
        return
    try:
        vtable = ctypes.cast(stream_ptr.value, ctypes.POINTER(ctypes.c_void_p)).contents.value
        func_ptr = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[2]
        _RELEASE_PROTO(func_ptr)(stream_ptr.value)
    except Exception:
        pass


def _bytes_to_stream(data: bytes) -> ctypes.c_void_p | None:
    hmem = _kernel32.GlobalAlloc(0x0002, len(data))
    if not hmem:
        return None
    ptr = _kernel32.GlobalLock(hmem)
    if not ptr:
        _kernel32.GlobalFree(hmem)
        return None
    ctypes.memmove(ptr, data, len(data))
    _kernel32.GlobalUnlock(hmem)
    stream = ctypes.c_void_p()
    hr = _ole32.CreateStreamOnHGlobal(hmem, True, ctypes.byref(stream))
    if hr != 0:
        _kernel32.GlobalFree(hmem)
        return None
    return stream


def _convert_webp_batch_to_png(pairs: list[tuple[bytes, Path]]) -> None:
    """Convert one or more WebP images to PNG via Windows 11 WinRT BitmapDecoder in one PowerShell call."""
    if not pairs:
        return
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        mappings: list[tuple[Path, Path]] = []
        for idx, (raw_bytes, out_path) in enumerate(pairs):
            in_p = tmp_dir / f"in_{idx}.webp"
            in_p.write_bytes(raw_bytes)
            mappings.append((in_p, out_path))

        ps_jobs = "\n".join(
            f"Convert-Webp '{str(in_p)}' '{str(out_p)}'" for in_p, out_p in mappings
        )
        ps_script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' }})[0]
function Await($op, $type) {{
    $t = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
    $t.Wait(); return $t.Result
}}
function Convert-Webp($inPath, $outPath) {{
    try {{
        $fIn = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($inPath)) ([Windows.Storage.StorageFile])
        $sIn = Await ($fIn.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($sIn)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $pix = Await ($dec.GetPixelDataAsync()) ([Windows.Graphics.Imaging.PixelDataProvider])
        $bytes = $pix.DetachPixelData()
        New-Item -ItemType File -Path $outPath -Force | Out-Null
        $fOut = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($outPath)) ([Windows.Storage.StorageFile])
        $sOut = Await ($fOut.OpenAsync([Windows.Storage.FileAccessMode]::ReadWrite)) ([Windows.Storage.Streams.IRandomAccessStream])
        $enc = Await ([Windows.Graphics.Imaging.BitmapEncoder]::CreateAsync([Windows.Graphics.Imaging.BitmapEncoder]::PngEncoderId, $sOut)) ([Windows.Graphics.Imaging.BitmapEncoder])
        $enc.SetPixelData($dec.BitmapPixelFormat, $dec.BitmapAlphaMode, $dec.PixelWidth, $dec.PixelHeight, $dec.DpiX, $dec.DpiY, $bytes)
        $asTaskAction.Invoke($null, @($enc.FlushAsync())).Wait()
        $sIn.Dispose(); $sOut.Dispose()
    }} catch {{}}
}}
{ps_jobs}
"""
        enc_cmd = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        try:
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    enc_cmd,
                ],
                creationflags=CREATE_NO_WINDOW,
                capture_output=True,
                timeout=25,
            )
        except Exception as exc:
            log.debug("Batch WebP conversion failed: %s", exc)


class LogoManager:
    """Fetches/caches Sofascore team crests on disk (PNG/JPG/WebP) and builds 34x16 HBITMAP icons."""

    def __init__(self, sofascore: SofascoreProvider) -> None:
        ensure_dirs()
        LOGOS_DIR.mkdir(parents=True, exist_ok=True)
        self.sofascore = sofascore
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._missing_ids: set[str] = set()
        self._gdip_token = ctypes.c_void_p()
        si = _GdiplusStartupInput(1, None, False, False)
        _gdiplus.GdiplusStartup(ctypes.byref(self._gdip_token), ctypes.byref(si), None)

    @staticmethod
    def _logo_path(team_id: str) -> Path:
        safe = "".join(ch for ch in str(team_id) if ch.isalnum() or ch in ("_", "-"))
        return LOGOS_DIR / f"{safe}.png"

    def has_logo(self, team_id: str) -> bool:
        return bool(team_id) and self._logo_path(team_id).exists()

    @staticmethod
    def _url_for_team_id(team_id: str) -> str:
        tid = str(team_id or "").strip()
        if tid.startswith("fm_") and tid[3:].isdigit():
            return f"https://images.fotmob.com/image_resources/logo/teamlogo/{tid[3:]}.png"
        if tid.startswith("espn_") and tid[5:].isdigit():
            return f"https://a.espncdn.com/i/teamlogos/soccer/500/{tid[5:]}.png"
        if tid.startswith("cb_") and tid[3:].isdigit():
            return f"https://static.cricbuzz.com/a/img/v1/72x72/i1/c{tid[3:]}/i.jpg"
        if tid.isdigit():
            return f"https://www.sofascore.com/api/v1/team/{tid}/image"
        return ""

    def prefetch_teams(self, team_ids: list[str], block: bool = False) -> None:
        """Download uncached team logos (Sofascore, FotMob, or ESPN), converting WebP to PNG."""
        url_map: dict[str, str] = {}
        for tid in team_ids:
            u = self._url_for_team_id(tid)
            if u:
                url_map[tid] = u
        self.prefetch_logo_urls(url_map, block=block)

    def prefetch_logo_urls(
        self,
        url_map: dict[str, str],
        priority_ids: list[str] | None = None,
        block: bool = False,
    ) -> None:
        """Download team logos from explicit URLs in parallel, prioritizing active/upcoming IDs."""
        ordered_items: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        for tid in (priority_ids or []):
            u = url_map.get(tid) or self._url_for_team_id(tid)
            if tid and u and tid not in seen_keys:
                ordered_items.append((tid, u))
                seen_keys.add(tid)
        for tid, u in url_map.items():
            if tid and u and tid not in seen_keys:
                ordered_items.append((tid, u))
                seen_keys.add(tid)

        needed: list[tuple[str, str]] = []
        with self._lock:
            for tid, url in ordered_items:
                if tid in self._in_flight or tid in self._missing_ids:
                    continue
                if not self._logo_path(tid).exists():
                    self._in_flight.add(tid)
                    needed.append((tid, url))
        if not needed:
            return

        def _fetch_one(pair: tuple[str, str]) -> tuple[str, bytes | None]:
            tid, url = pair
            try:
                if "sofascore.com" in url:
                    resp = self.sofascore._get_session().get(
                        url,
                        headers={"Referer": "https://www.sofascore.com/"},
                        timeout=8,
                    )
                    if resp.status_code == 200:
                        return tid, resp.content or b""
                    if resp.status_code in (403, 404):
                        with self._lock:
                            self._missing_ids.add(tid)
                    return tid, None

                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"},
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    if resp.status == 200:
                        return tid, resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404):
                    with self._lock:
                        self._missing_ids.add(tid)
            except Exception:
                pass
            return tid, None

        def _worker() -> None:
            webp_queue: list[tuple[bytes, Path]] = []
            try:
                has_sofascore = any("sofascore.com" in u for _, u in needed)
                if has_sofascore and not all("sofascore.com" in u for _, u in needed):
                    pub = [p for p in needed if "sofascore.com" not in p[1]]
                    ss = [p for p in needed if "sofascore.com" in p[1]]
                    results: list[tuple[str, bytes | None]] = []
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        results.extend(pool.map(_fetch_one, pub))
                    for p in ss:
                        results.append(_fetch_one(p))
                elif has_sofascore:
                    results = [_fetch_one(p) for p in needed]
                else:
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        results = list(pool.map(_fetch_one, needed))

                for tid, data in results:
                    try:
                        if not data:
                            continue
                        out_p = self._logo_path(tid)
                        if data.startswith(b"\x89PNG") or data.startswith(b"\xff\xd8\xff"):
                            out_p.write_bytes(data)
                        elif data.startswith(b"RIFF") and b"WEBP" in data[:16]:
                            webp_queue.append((data, out_p))
                    finally:
                        with self._lock:
                            self._in_flight.discard(tid)

                if webp_queue:
                    _convert_webp_batch_to_png(webp_queue)
                self._prune_cache()
            finally:
                for tid, _ in needed:
                    with self._lock:
                        self._in_flight.discard(tid)
                self.sofascore.close_current_thread_session()

        if block:
            _worker()
        else:
            threading.Thread(target=_worker, name="LogoURLPrefetch", daemon=True).start()

    @staticmethod
    def _prune_cache() -> None:
        files = sorted(LOGOS_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in files[MAX_CACHED_LOGOS:]:
            try:
                stale.unlink()
            except OSError:
                pass

    def build_match_hbitmap(self, home_id: str, away_id: str) -> int | None:
        """Build a 34x16 32-bit PARGB HBITMAP with consistent Home (x=0) and Away (x=18) slots."""
        p1 = self._logo_path(home_id) if home_id else None
        p2 = self._logo_path(away_id) if away_id else None
        has1 = bool(p1 and p1.exists())
        has2 = bool(p2 and p2.exists())

        # Trigger background fetch if either team wasn't cached yet
        missing = [tid for tid, ok in ((home_id, has1), (away_id, has2)) if tid and not ok]
        if missing:
            self.prefetch_teams(missing)

        if not has1 and not has2:
            return None

        streams: list[ctypes.c_void_p] = []
        images: list[ctypes.c_void_p] = []
        canvas = ctypes.c_void_p()
        gfx = ctypes.c_void_p()
        hbmp = wintypes.HBITMAP()

        try:
            def _load_img(path: Path) -> ctypes.c_void_p | None:
                data = path.read_bytes()
                st = _bytes_to_stream(data)
                if not st:
                    return None
                streams.append(st)
                img = ctypes.c_void_p()
                if _gdiplus.GdipCreateBitmapFromStream(st, ctypes.byref(img)) != 0:
                    return None
                images.append(img)
                return img

            img1 = _load_img(p1) if has1 else None
            img2 = _load_img(p2) if has2 else None
            if not img1 and not img2:
                return None

            # Always keep fixed 34x16 width when away_id exists so Home/Away stay aligned
            width = 34 if away_id else 16
            if _gdiplus.GdipCreateBitmapFromScan0(width, 16, 0, _PixelFormat32bppPARGB, None, ctypes.byref(canvas)) != 0:
                return None
            if _gdiplus.GdipGetImageGraphicsContext(canvas, ctypes.byref(gfx)) != 0:
                return None
            _gdiplus.GdipSetInterpolationMode(gfx, _InterpolationModeHighQualityBicubic)

            if img1:
                _gdiplus.GdipDrawImageRectI(gfx, img1, 0, 0, 16, 16)
            if img2:
                x2 = 18 if away_id and width == 34 else 0
                _gdiplus.GdipDrawImageRectI(gfx, img2, x2, 0, 16, 16)

            if _gdiplus.GdipCreateHBITMAPFromBitmap(canvas, ctypes.byref(hbmp), 0x00000000) != 0:
                return None
            return int(hbmp.value) if hbmp.value else None
        except Exception as exc:
            log.debug("HBITMAP build failed: %s", exc)
            return None
        finally:
            if gfx.value:
                _gdiplus.GdipDeleteGraphics(gfx)
            if canvas.value:
                _gdiplus.GdipDisposeImage(canvas)
            for im in images:
                if im.value:
                    _gdiplus.GdipDisposeImage(im)
            for st in streams:
                _release_com_stream(st)
