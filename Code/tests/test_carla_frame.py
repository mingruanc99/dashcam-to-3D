"""Đổi tọa độ scenario <-> CARLA và bộ điều khiển cấp thấp (carla_sim/frame.py). Không cần server CARLA."""

import math
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from carla_sim.frame import AccelController, RoadWarp, carla_to_rh, rh_to_carla  # noqa: E402
from common.geometry import Polyline  # noqa: E402


def test_handedness():
    # CARLA y dương là bên PHẢI, yaw +90° là quay sang phải -> trong hệ scenario là y âm, yaw −π/2
    X, Y, yaw = carla_to_rh(10.0, 2.0, 90.0)
    assert (X, Y) == (10.0, -2.0) and yaw == pytest.approx(-math.pi / 2)
    assert rh_to_carla(*carla_to_rh(3.0, -4.0, 37.0)) == pytest.approx((3.0, -4.0, 37.0))


def _straight(x0, y0, heading, n=50, step=2.0):
    s = np.arange(n) * step
    return Polyline(np.stack([x0 + np.cos(heading) * s, y0 + np.sin(heading) * s], 1))


def test_warp_rigid_on_straight_road():
    ref_scn = _straight(-20.0, 0.0, 0.0)
    ref_world = _straight(100.0, 50.0, math.radians(30))
    w = RoadWarp(ref_scn, ref_world, s_offset=5.0)
    X, Y, yaw = w.to_world(0.0, 3.5, 0.1)  # s = 20 trên ref_scn, d = 3.5 (trái)
    h = math.radians(30)
    s = 20.0 + 5.0
    assert X == pytest.approx(100 + math.cos(h) * s - math.sin(h) * 3.5)
    assert Y == pytest.approx(50 + math.sin(h) * s + math.cos(h) * 3.5)
    assert yaw == pytest.approx(0.1 + h)
    assert w.to_scn(X, Y, yaw) == pytest.approx((0.0, 3.5, 0.1))


def test_warp_roundtrip_on_curved_road():
    th = np.linspace(0, 0.6, 120)  # cung tròn R = 400 m, dài 240 m
    ref_world = Polyline(np.stack([400 * np.sin(th), 400 * (1 - np.cos(th))], 1))
    w = RoadWarp(_straight(-20.0, 0.0, 0.0, n=130), ref_world, s_offset=0.0)
    for x, y, yaw in [(0.0, 0.0, 0.0), (120.0, 3.25, 0.05), (200.0, -3.25, -0.1)]:
        assert w.to_scn(*w.to_world(x, y, yaw)) == pytest.approx((x, y, yaw), abs=0.05)


def test_controller_signs_and_limits():
    c = AccelController(max_steer_rad=math.radians(70))
    th, br, st = c.step(steer_cmd=0.2, accel_cmd=1.0, v=10.0, dt=0.05)
    assert th > 0 and br == 0 and st < 0  # AV rẽ trái (δ > 0) -> CARLA steer âm
    th, br, st = c.step(steer_cmd=-5.0, accel_cmd=-12.0, v=10.0, dt=0.05)
    assert th == 0 and br == pytest.approx(1.0) and st == 1.0
    c.reset()
    th, br, _ = c.step(0.0, -0.5, v=0.1, dt=0.05)  # đứng yên mà AV muốn dừng -> phanh hết
    assert (th, br) == (0.0, 1.0)


def test_controller_measures_filtered_accel():
    c = AccelController(max_steer_rad=1.0)
    v = 10.0
    for _ in range(40):  # giảm tốc đều 2 m/s² trong 2 s
        c.measure(v, 0.05)
        v -= 2.0 * 0.05
    assert c.a_meas == pytest.approx(-2.0, abs=0.05)
