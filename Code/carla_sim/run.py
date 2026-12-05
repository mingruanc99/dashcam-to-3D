"""Chạy một scenario closed-loop trên CARLA và xuất report giống sim.run.

Cần server CARLA đang chạy (CarlaUnreal.exe, cổng 2000).

    python -m carla_sim.run scenarios/handmade/lead_brake.json --mode M3
    python -m carla_sim.run scenarios/handmade/cut_in.json --mode M2 --video
    python -m carla_sim.run scenarios/generated/clip02.json --mode M3 --map Town12 --no-render
    python -m carla_sim.run scenarios/handmade/cut_in.json --mode M2 --preset than_trong --set longitudinal.time_gap=2.5

Kết quả: <out>/report.json (thêm mục "carla"), <out>/log.parquet.
--video không kèm đường dẫn thì ghi vào "demo videos/carla/<tên>_<mode>_chase.mp4" ở gốc repo (cùng kiểu tên với
"demo videos/unity/"), file .mp4 đi qua Git LFS.
Map đổi thì server phải load lại (~30 s). Đoạn đường chọn cho scenario được cache ở carla_sim/segments.json.
"""

from __future__ import annotations

import argparse
import json
import os
import time

import carla
import pandas as pd

from av_stack import AVStack
from av_stack.stack import PARAM_SPEC, PRESETS
from eval import metrics
from pipeline.export import load
from sim.world import MODES

from .world import CarlaSimulator

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_MAP = "Town12"
DEMO_DIR = os.path.join(os.path.dirname(ROOT), "demo videos", "carla")


def connect(host: str = "127.0.0.1", port: int = 2000, map_name: str | None = DEFAULT_MAP, timeout: float = 120.0):
    client = carla.Client(host, port)
    client.set_timeout(timeout)
    world = client.get_world()
    if world.get_settings().synchronous_mode:  # lần chạy trước bị ngắt giữa chừng
        st = world.get_settings()
        st.synchronous_mode, st.fixed_delta_seconds = False, None
        world.apply_settings(st)
    if map_name and not world.get_map().name.endswith(map_name):
        print(f"[carla] load map {map_name}...")
        client.load_world(map_name)
    return client


def run(client, scenario: dict, mode: str = "M3", dt: float = 0.05, verbose: bool = False, av=None, **kw):
    sim = CarlaSimulator(client, scenario, mode, av or AVStack(), dt, **kw)
    t0 = time.perf_counter()
    log, incidents = sim.run(verbose)
    report = metrics.compute(log, incidents, mode)
    report["carla"] = {**sim.info(), "wall_s": round(time.perf_counter() - t0, 1)}
    return sim, report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario")
    ap.add_argument("--mode", choices=MODES, default="M3")
    ap.add_argument("--dt", type=float, default=0.05)
    ap.add_argument("--map", default=DEFAULT_MAP, help="Town12 (mặc định), Town15, Town10HD_Opt")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=2000)
    ap.add_argument("--out")
    ap.add_argument("--video", nargs="?", const="", help='quay camera bám đuôi ra mp4 (mặc định "demo videos/carla/<tên>_<mode>_chase.mp4")')
    ap.add_argument("--camera-profile", default="Dashcam",
                    help="profile hậu kỳ của camera video: Dashcam, AutomotiveHDRClean, Cinematic, GoPro...")
    ap.add_argument("--no-render", action="store_true", help="tắt render cho nhanh (không quay video được)")
    ap.add_argument("--no-draw", action="store_true", help="không vẽ path AV và đèn giao thông")
    ap.add_argument("--keep-lanes", action="store_true", help="giữ làn gốc của scenario, không căn theo làn CARLA")
    ap.add_argument("--refresh-segment", action="store_true", help="dò lại đoạn đường, bỏ qua cache")
    ap.add_argument("--preset", choices=list(PRESETS), help="bộ tham số AV có sẵn (av_stack/stack.py: PRESETS)")
    ap.add_argument("--set", nargs="+", default=[], metavar="KEY=VAL",
                    help="đổi tham số AV, ví dụ longitudinal.time_gap=2.5 (danh sách: --list-params)")
    ap.add_argument("--list-params", action="store_true", help="in các tham số AV chỉnh được rồi thoát")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    if a.list_params:
        for d in AVStack().describe_params():
            print(f"{d['key']:28} {d['value']:7.2f}  [{d['min']}, {d['max']}]  {d['label']}")
        return
    av = AVStack()
    try:
        av.set_params({k: float(v) for k, v in (kv.split("=", 1) for kv in a.set)} or None, a.preset)
    except (KeyError, ValueError) as e:
        ap.error(f"--set sai: {e}. Xem --list-params")

    scn = load(a.scenario)
    name = os.path.splitext(os.path.basename(a.scenario))[0]
    out = a.out or os.path.join(ROOT, "runs", f"{name}_{a.mode}_carla")
    os.makedirs(out, exist_ok=True)
    video = None if a.video is None else (a.video or os.path.join(DEMO_DIR, f"{name}_{a.mode}_chase.mp4"))
    if video:
        os.makedirs(os.path.dirname(os.path.abspath(video)), exist_ok=True)
    if video and a.no_render:
        ap.error("--video cần render")
    client = connect(a.host, a.port, a.map)
    sim, report = run(client, scn, a.mode, a.dt, a.verbose, av=av, draw=not a.no_draw, video=video,
                      render=not a.no_render, refresh_segment=a.refresh_segment, align_lanes=not a.keep_lanes,
                      camera_profile=a.camera_profile)
    report["scenario"] = a.scenario
    report["av_params"] = {d["key"]: d["value"] for d in av.describe_params()}
    pd.DataFrame(sim.log).to_parquet(os.path.join(out, "log.parquet"), index=False)
    with open(os.path.join(out, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False, default=float)
    s, c = report["safety"], report["carla"]
    print(f"score={report['score']:.3f}  collisions={s['collisions']} (mesh CARLA: {len(c['carla_collisions'])})  "
          f"red_light={s['red_light_violations']}  min_ttc={s['min_ttc_s']}  min_dist={s['min_distance_m']}  "
          f"progress={report['progress']['ratio']:.2f}  wall={c['wall_s']}s")
    if c["missing_lanes"]:
        print(f"[carla] map thiếu làn: {c['missing_lanes']} (agent ở các làn này chạy ngoài lòng đường)")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
