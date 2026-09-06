"""Native D3D11 presentation of PyAV-owned decoder textures on Windows."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path
from typing import Any


def _renderer_library_candidates() -> list[Path]:
    override = os.environ.get("MINI_KVM_D3D11_RENDERER", "").strip()
    base = Path(__file__).resolve().parent
    candidates = [
        base / "native" / "d3d11_video_renderer.dll",
        base / "d3d11_video_renderer.dll",
    ]
    if override:
        candidates.insert(0, Path(override))
    return candidates


class D3D11TexturePresenter:
    """Small ctypes owner for the native NV12 video-processor renderer."""

    def __init__(self, window_id: int):
        if sys.platform != "win32":
            raise RuntimeError("D3D11 presentation is only available on Windows")
        library_path = next(
            (path for path in _renderer_library_candidates() if path.is_file()),
            None,
        )
        if library_path is None:
            raise RuntimeError("d3d11_video_renderer.dll is not installed")
        library: Any = ctypes.WinDLL(str(library_path))
        library.kvm_d3d11_create.argtypes = [ctypes.c_void_p]
        library.kvm_d3d11_create.restype = ctypes.c_void_p
        library.kvm_d3d11_destroy.argtypes = [ctypes.c_void_p]
        library.kvm_d3d11_destroy.restype = None
        library.kvm_d3d11_error.argtypes = [ctypes.c_void_p]
        library.kvm_d3d11_error.restype = ctypes.c_char_p
        library.kvm_d3d11_present.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        library.kvm_d3d11_present.restype = ctypes.c_int
        handle = library.kvm_d3d11_create(ctypes.c_void_p(int(window_id)))
        if not handle:
            raise RuntimeError("无法为客户端窗口创建 D3D11 显示器")
        self._library = library
        self._handle = int(handle)
        self._lock = threading.Lock()
        self.last_error = ""

    @property
    def available(self) -> bool:
        return bool(self._handle)

    def present(self, frame) -> bool:
        """Present one PyAV D3D11 frame; false also means a nonfatal drop."""
        if getattr(getattr(frame, "format", None), "name", "") != "d3d11":
            return False
        planes = frame.planes
        if len(planes) < 2:
            return False
        texture_pointer = int(planes[0].buffer_ptr)
        array_slice = int(planes[1].buffer_ptr)
        with self._lock:
            if not self._handle:
                return False
            result = self._library.kvm_d3d11_present(
                ctypes.c_void_p(self._handle),
                ctypes.c_void_p(texture_pointer),
                ctypes.c_uint(array_slice),
                ctypes.c_uint(frame.width),
                ctypes.c_uint(frame.height),
            )
            if result < 0:
                raw_error = self._library.kvm_d3d11_error(
                    ctypes.c_void_p(self._handle)
                )
                self.last_error = (
                    raw_error.decode("utf-8", errors="replace")
                    if raw_error
                    else "D3D11 呈现失败"
                )
            return result > 0

    def close(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = 0
            if handle:
                self._library.kvm_d3d11_destroy(ctypes.c_void_p(handle))

