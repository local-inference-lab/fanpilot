"""Piecewise-linear fan curves."""
from __future__ import annotations

from .config import Curve


def interp(x: float, curve: Curve) -> int:
    """Linear interpolation over ``curve`` (list of (x, pwm) points), clamped to
    the endpoints outside the defined range. Returns an integer PWM percent."""
    pts = sorted(curve)
    if not pts:
        return 0
    if x <= pts[0][0]:
        return int(round(pts[0][1]))
    if x >= pts[-1][0]:
        return int(round(pts[-1][1]))
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x <= x2:
            return int(round(y1 + (x - x1) / (x2 - x1) * (y2 - y1)))
    return int(round(pts[-1][1]))
