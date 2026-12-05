"""Tìm trên map CARLA có sẵn một đoạn đường đủ dài, đủ làn cho scenario, rồi khớp làn của scenario vào làn thật.

Yêu cầu làn suy từ scenario: mỗi làn có offset ngang so với l_ego (+1 = làn kề bên trái, −1 = bên phải, đếm theo
thứ tự d) và chiều (direction: 1 cùng chiều ego, −1 ngược chiều; thiếu thì coi là cùng chiều).
Map CARLA chạy bên phải (như Việt Nam), nên làn ngược chiều nằm bên trái, khớp với cách scenario mô tả.

Chọn đoạn: đi từ waypoint bắt đầu theo next(STEP), ở mỗi điểm lấy các làn lái xe hai bên rồi so với yêu cầu.
  khớp(điểm mẫu) = tỉ lệ làn yêu cầu có mặt và đúng chiều
  điểm = 10·mean(khớp) − 2·(số lần qua junction) − Σ|Δψ| (rad, độ cong tổng)
Không đòi khớp đủ: Town12 có rất nhiều cao tốc 3+3 làn nhưng 4+2 chỉ có từng khúc ngắn (làn nhập/ra), nên clip02
(4 xuôi + 2 ngược) được đặt lên 3+3 và thiếu làn ngoài cùng; RoadFit.missing ghi lại làn nào thiếu.
Kết quả cache vào segments.json (theo map + yêu cầu làn + độ dài), lần sau khỏi dò lại.
"""

from __future__ import annotations

import hashlib
import json
import math
import os

import carla
import numpy as np

from common.geometry import Polyline

from .frame import RoadWarp, carla_to_rh

STEP = 2.0
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "segments.json")


# ---------------------------------------------------------------- yêu cầu làn từ scenario
def lane_requirements(lanes: list[dict], ego_lane: str = "l_ego") -> dict:
    """{lane_id: (offset, same_dir)}. Offset đếm theo thứ tự d của các làn quanh l_ego (d > 0 bên trái)."""
    ref = Polyline(next(l for l in lanes if l["id"] == ego_lane)["centerline"])
    s_mid = ref.length / 2
    (p,), _ = ref.to_xy([s_mid], [0.0])
    ds = []
    for l in lanes:
        line = Polyline(l["centerline"])
        s, _, _ = line.project(float(p[0]), float(p[1]))
        (q,), _ = line.to_xy([s], [0.0])
        _, d, _ = ref.project(float(q[0]), float(q[1]))
        ds.append((d, l))
    ds.sort(key=lambda r: r[0])
    i0 = next(i for i, (_, l) in enumerate(ds) if l["id"] == ego_lane)
    ego_dir = next(l for l in lanes if l["id"] == ego_lane).get("direction") or 1
    return {l["id"]: (i - i0, (l.get("direction") or 1) == ego_dir) for i, (_, l) in enumerate(ds)}


def _is_driving(wp) -> bool:
    return wp is not None and wp.lane_type == carla.LaneType.Driving


def lateral_lanes(wp, max_n: int = 5) -> dict:
    """{offset: (waypoint, same_dir)} của các làn lái xe hai bên wp, offset +1 = kề trái.

    get_left_lane() tính theo chiều của chính làn đó, nên khi đã sang làn ngược chiều thì phía "xa tim đường"
    lại là get_right_lane(). Theo dõi cờ flipped để luôn đi ra xa wp gốc.
    """
    out = {0: (wp, True)}
    for side in (+1, -1):
        cur, flipped, n, hops = wp, False, 0, 0
        while n < max_n and hops < 3 * max_n:
            nxt = (cur.get_left_lane() if (side > 0) != flipped else cur.get_right_lane())
            hops += 1
            if nxt is None:
                break
            if (nxt.lane_id > 0) != (cur.lane_id > 0) and nxt.road_id == cur.road_id:
                flipped = not flipped
            cur = nxt
            if nxt.lane_type in (carla.LaneType.Sidewalk, carla.LaneType.Border):
                break
            if not _is_driving(nxt):
                continue  # median/shoulder/parking ở giữa: bỏ qua, không đếm
            n += 1
            same = (nxt.lane_id > 0) == (wp.lane_id > 0) if nxt.road_id == wp.road_id else not flipped
            out[side * n] = (nxt, same)
    return out


def _match(wp, req: dict) -> float:
    lat = lateral_lanes(wp)
    return sum(off in lat and lat[off][1] == same for off, same in req.values()) / len(req)


def march(wp0, length: float):
    """Đi theo làn từ wp0, ở rẽ nhánh chọn nhánh thẳng nhất. Trả về list waypoint cách nhau STEP."""
    wps = [wp0]
    while (len(wps) - 1) * STEP < length:
        nxt = wps[-1].next(STEP)
        if not nxt:
            break
        yaw = wps[-1].transform.rotation.yaw
        wps.append(min(nxt, key=lambda w: abs((w.transform.rotation.yaw - yaw + 180) % 360 - 180)))
    return wps


def score_segment(wps, req: dict, length: float) -> float:
    if (len(wps) - 1) * STEP < length - 1:
        return -math.inf
    yaws = np.unwrap(np.radians([w.transform.rotation.yaw for w in wps]))
    turn = float(np.sum(np.abs(np.diff(yaws))))
    junctions = sum(1 for a, b in zip(wps, wps[1:]) if b.is_junction and not a.is_junction)
    sample = wps[::5]
    ok = sum(_match(w, req) for w in sample if not w.is_junction) / max(1, sum(not w.is_junction for w in sample))
    return 10 * ok - 2 * junctions - turn


def find_segment(cmap, req: dict, length: float, spacing: float = 25.0, verbose: bool = True):
    """Dò mọi điểm xuất phát (cách nhau `spacing` m), trả về (waypoint đầu, điểm)."""
    starts = [w for w in cmap.generate_waypoints(spacing) if _is_driving(w) and not w.is_junction and _match(w, req) >= 0.5]
    if verbose:
        print(f"[road] {len(starts)} điểm xuất phát có đủ làn, đang chấm điểm...")
    best, best_sc = None, -math.inf
    for w in starts:
        sc = score_segment(march(w, length), req, length)
        if sc > best_sc:
            best, best_sc = w, sc
    if best is None:
        raise RuntimeError("Map không có đoạn đường nào đủ làn cho scenario")
    return best, best_sc


def _cache_key(map_name: str, req: dict, length: float) -> str:
    sig = json.dumps(sorted((o, s) for o, s in req.values())) + f"|{round(length / 50) * 50}"
    return f"{map_name}|{hashlib.md5(sig.encode()).hexdigest()[:10]}"


def segment_for(cmap, req: dict, length: float, refresh: bool = False):
    """Như find_segment nhưng có cache. Trả về (waypoint đầu, điểm)."""
    cache = {}
    if os.path.exists(CACHE):
        with open(CACHE, encoding="utf-8") as f:
            cache = json.load(f)
    key = _cache_key(cmap.name, req, length)
    if key in cache and not refresh:
        c = cache[key]
        wp = cmap.get_waypoint(carla.Location(*c["loc"]), project_to_road=True, lane_type=carla.LaneType.Driving)
        return wp, c["score"]
    wp, sc = find_segment(cmap, req, length)
    loc = wp.transform.location
    cache[key] = {"loc": [loc.x, loc.y, loc.z], "score": sc, "road_id": wp.road_id, "lane_id": wp.lane_id}
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=1)
    return wp, sc


# ---------------------------------------------------------------- đặt scenario lên đoạn đường
class RoadFit:
    """Kết quả khớp: warp scenario<->thế giới, làn đã căn theo map, và cao độ mặt đường."""

    def __init__(self, cmap, scenario: dict, pre: float = 40.0, refresh: bool = False, align: bool = True):
        lanes = scenario["map"]["lanes"]
        ego_lane = next(l for l in lanes if l["id"] == "l_ego")
        ref_scn = Polyline(ego_lane["centerline"])
        self.req = lane_requirements(lanes)
        self.length = pre + ref_scn.length + 20.0
        wp0, self.score = segment_for(cmap, self.req, self.length, refresh)
        self.wps = march(wp0, self.length)
        self.cmap = cmap
        ref_world = Polyline([carla_to_rh(w.transform.location.x, w.transform.location.y)[:2] for w in self.wps])
        self.warp = RoadWarp(ref_scn, ref_world, s_offset=pre)
        self.pre = pre
        self.lane_width = float(np.median([w.lane_width for w in self.wps]))
        self.missing: list[str] = []
        self.lanes = self._aligned_lanes(lanes, ref_scn) if align else lanes

    def _aligned_lanes(self, lanes: list[dict], ref_scn: Polyline) -> list[dict]:
        """Thay centerline của từng làn scenario bằng tâm làn CARLA tương ứng (đổi về hệ scenario).

        Làn của scenario rộng 3.5 m nhưng làn CARLA có thể rộng 3.0–3.7 m và có dải phân cách. Nếu giữ nguyên,
        AV sẽ bám một làn lệch khỏi vạch sơn thật. Làn nào map không có thì giữ nguyên.
        """
        out, self.missing = [], []
        for l in lanes:
            off, _ = self.req[l["id"]]
            pts = []
            for w in self.wps:
                lat = lateral_lanes(w)
                if off in lat:
                    loc = lat[off][0].transform.location
                    X, Y, _ = carla_to_rh(loc.x, loc.y)
                    pts.append(self.warp.to_scn(X, Y)[:2])
            if len(pts) < 0.8 * len(self.wps):
                self.missing.append(l["id"])
                out.append(l)
                continue
            pts = np.array(pts)
            keep = np.r_[True, np.hypot(*np.diff(pts, axis=0).T) > 0.5]
            full = Polyline(pts[keep])
            # Giữ đúng gốc s = 0 và độ dài của làn gốc: NPC đặt theo s0 dọc làn (sim/director.py), nếu làn căn
            # bắt đầu sớm hơn 40 m (đoạn chạy đà) thì NPC bị dời lùi 40 m (BUG_LOG B41).
            orig = np.asarray(l["centerline"], float)
            s_a = full.project(*orig[0])[0]
            s_b = full.project(*orig[-1])[0]
            inner = full.pts[(full.s > s_a + 0.5) & (full.s < s_b - 0.5)]
            pts = np.vstack([full.point(s_a)[0], inner, full.point(s_b)[0]])
            out.append({**l, "centerline": np.round(pts, 3).tolist(),
                        "width": float(np.median([lateral_lanes(w)[off][0].lane_width for w in self.wps[::10]
                                                  if off in lateral_lanes(w)]))})
        return out

    def ground_z(self, X: float, Y: float) -> float:
        """Cao độ mặt đường tại điểm (hệ tay phải)."""
        x, y, _ = (X, -Y, 0.0)
        wp = self.cmap.get_waypoint(carla.Location(x, y, 0.0), project_to_road=True, lane_type=carla.LaneType.Any)
        return wp.transform.location.z if wp else self.wps[0].transform.location.z

    def transform(self, x: float, y: float, yaw: float, z_off: float = 0.0, z: float | None = None) -> carla.Transform:
        """Pose scenario -> carla.Transform (z lấy theo mặt đường + z_off)."""
        X, Y, Yw = self.warp.to_world(x, y, yaw)
        cx, cy, cyaw = X, -Y, -math.degrees(Yw)
        cz = (self.ground_z(X, Y) if z is None else z) + z_off
        return carla.Transform(carla.Location(cx, cy, cz), carla.Rotation(yaw=cyaw))
