"""Đổi tọa độ scenario <-> CARLA và bộ điều khiển cấp thấp. File này không import carla, để test được riêng.

Hệ tọa độ:
  scenario : x tiến, y TRÁI, yaw rad, ngược chiều kim đồng hồ (hệ tay phải)
  CARLA/UE : x tiến, y PHẢI, z lên, yaw ĐỘ, theo chiều kim đồng hồ nhìn từ trên (hệ tay trái)
Đổi qua lại:  X = x,  Y = −y,  yaw_rh = −radians(yaw_carla).
Mọi phép tính bên trong (RoadWarp, AV, Director) đều ở hệ tay phải ("rh"), chỉ đổi dấu ở biên khi gọi API carla.

RoadWarp: đặt đường của scenario lên một làn thật trên map CARLA.
  Điểm scenario (x, y) -> Frenet (s, d) trên làn tham chiếu l_ego của scenario
  -> điểm thế giới = ref_world(s + s_offset) + d · pháp tuyến trái.
Đường của scenario thẳng còn làn CARLA có thể hơi cong, nên đây không phải phép biến đổi cứng: s và d được giữ nguyên
(mét), hướng được cộng thêm độ lệch hướng giữa hai làn tham chiếu tại s:  yaw_w = yaw_s − ψ_scn(s) + ψ_world(s).
"""

from __future__ import annotations

import math

from common.geometry import Polyline, wrap


def carla_to_rh(x: float, y: float, yaw_deg: float = 0.0):
    return x, -y, -math.radians(yaw_deg)


def rh_to_carla(x: float, y: float, yaw: float = 0.0):
    return x, -y, -math.degrees(yaw)


class RoadWarp:
    def __init__(self, ref_scn: Polyline, ref_world: Polyline, s_offset: float = 0.0):
        self.ref_scn = ref_scn
        self.ref_world = ref_world
        self.s_offset = float(s_offset)

    def to_world(self, x: float, y: float, yaw: float = 0.0):
        """scenario -> thế giới (hệ tay phải)."""
        s, d, _ = self.ref_scn.project(x, y)
        (p,), yw = self.ref_world.to_xy([s + self.s_offset], [d])
        _, ys = self.ref_scn.point(s)
        return float(p[0]), float(p[1]), float(wrap(yaw - ys[0] + yw[0]))

    def to_scn(self, X: float, Y: float, yaw: float = 0.0):
        """thế giới (hệ tay phải) -> scenario."""
        sw, d, _ = self.ref_world.project(X, Y)
        s = sw - self.s_offset
        (p,), ys = self.ref_scn.to_xy([s], [d])
        _, yw = self.ref_world.point(sw)
        return float(p[0]), float(p[1]), float(wrap(yaw - yw[0] + ys[0]))


class AccelController:
    """Lệnh AV (δ rad, a m/s²) -> VehicleControl của CARLA (throttle/brake 0..1, steer −1..1).

    Cùng công thức với RccDriver.cs bên Unity (PDF mục 6.4.5, mô hình ngược + PI):
      u = a_cmd / A_max + kp·(a_cmd − a_đo)/A_thr + ki·∫(a_cmd − a_đo)dt     (A_max = A_thr khi a_cmd ≥ 0, A_brk khi < 0)
      u > 0: throttle = u;  u < 0: brake = −u;   a_đo = LPF(dv/dt, τ = 80 ms)
      steer = −δ / δ_max      (AV: δ > 0 rẽ trái; CARLA: steer > 0 rẽ phải)
    Đứng yên mà AV muốn dừng (a_cmd ≤ 0, v < 0.3 m/s) thì phanh 100% để xe không trôi.
    """

    def __init__(self, max_steer_rad: float, a_throttle_max: float = 4.0, a_brake_max: float = 9.0,
                 kp: float = 0.6, ki: float = 0.8, i_limit: float = 0.5, tau: float = 0.08):
        self.max_steer = max_steer_rad
        self.a_thr, self.a_brk = a_throttle_max, a_brake_max
        self.kp, self.ki, self.i_limit, self.tau = kp, ki, i_limit, tau
        self.reset()

    def reset(self):
        self.integ = 0.0
        self.a_meas = 0.0
        self.v_prev = None

    def measure(self, v: float, dt: float) -> float:
        if self.v_prev is not None:
            a_raw = (v - self.v_prev) / max(dt, 1e-4)
            self.a_meas += (a_raw - self.a_meas) * (1.0 - math.exp(-dt / self.tau))
        self.v_prev = v
        return self.a_meas

    def step(self, steer_cmd: float, accel_cmd: float, v: float, dt: float):
        """Trả về (throttle, brake, steer). v là vận tốc dọc thân xe ở bước này; gọi measure(v) sau mỗi tick trước đó."""
        err = accel_cmd - self.a_meas
        lim = self.i_limit / max(self.ki, 1e-3)
        self.integ = min(max(self.integ + err * dt, -lim), lim)
        ff = accel_cmd / self.a_thr if accel_cmd >= 0 else accel_cmd / self.a_brk
        u = ff + self.kp * err / self.a_thr + self.ki * self.integ
        if accel_cmd <= 0 and v < 0.3:
            u, self.integ = -1.0, 0.0
        steer = min(max(-steer_cmd / self.max_steer, -1.0), 1.0)
        return min(max(u, 0.0), 1.0), min(max(-u, 0.0), 1.0), steer
