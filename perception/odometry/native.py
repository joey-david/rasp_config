"""ctypes front for native/tracker.cpp: the robot's per-frame flow work in C++.

``load()`` returns None where the library is not built (a laptop, tests); the
Python estimators in this package remain the reference implementation.
"""

import ctypes
import math
from pathlib import Path

import numpy as np

LIB = Path(__file__).resolve().parents[2] / "native" / "libmischief_track.so"


class Odometry(ctypes.Structure):
    _fields_ = [
        ("ready", ctypes.c_int),
        ("heading", ctypes.c_double), ("heading_rate", ctypes.c_double),
        ("heading_points", ctypes.c_int), ("heading_fresh", ctypes.c_int),
        ("ttc", ctypes.c_double * 3), ("ttc_fresh", ctypes.c_int),
        ("dx", ctypes.c_double), ("angular_score", ctypes.c_double),
        ("dy", ctypes.c_double), ("linear_score", ctypes.c_double), ("dt", ctypes.c_double),
    ]


_lib = None


def load():
    global _lib
    if _lib is None and LIB.exists():
        lib = ctypes.CDLL(str(LIB))
        lib.mt_new.restype = ctypes.c_void_p
        lib.mt_new.argtypes = [ctypes.c_double]
        lib.mt_free.argtypes = [ctypes.c_void_p]
        lib.mt_restart.argtypes = [ctypes.c_void_p]
        lib.mt_update.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_double, ctypes.POINTER(Odometry)]
        lib.mt_band_rates.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_double, ctypes.POINTER(ctypes.c_double * 3)]
        _lib = lib
    return _lib


class Tracker:
    """Heading, looming and the two phase shifts for one camera, frame by frame."""

    def __init__(self, fx_px):
        self.lib = load()
        self.ptr = self.lib.mt_new(fx_px)
        self.out = Odometry()

    def __del__(self):
        if getattr(self, "ptr", None):
            self.lib.mt_free(self.ptr)

    def restart(self):
        self.lib.mt_restart(self.ptr)

    def update(self, gray, t):
        gray = np.ascontiguousarray(gray, dtype=np.uint8)
        h, w = gray.shape
        self.lib.mt_update(self.ptr, gray.ctypes.data, w, h, gray.strides[0], t, ctypes.byref(self.out))
        return self.out


def band_rates(before, after, dt):
    """Same contract as hardware.safety.danger.band_rates (None for a thin band)."""
    lib = load()
    a = np.ascontiguousarray(before, dtype=np.uint8)
    b = np.ascontiguousarray(after, dtype=np.uint8)
    out = (ctypes.c_double * 3)()
    lib.mt_band_rates(a.ctypes.data, b.ctypes.data, a.shape[1], a.shape[0], a.strides[0], dt, ctypes.byref(out))
    return [None if math.isnan(v) else v for v in out]
