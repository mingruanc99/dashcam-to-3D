"""So sim 2D với CARLA trên cùng scenario, cùng AV, cùng làn (làn đã căn theo map CARLA).

    python -m carla_sim.compare                               # mọi scenario, mode M2 và M3
    python -m carla_sim.compare scenarios/handmade/cut_in.json --modes M2 --repeat 3

Mỗi dòng: va chạm (hộp Python / mesh CARLA), min khoảng cách, min TTC, score của từng sim, và độ lệch vị trí ego
giữa hai sim theo cùng t (trung bình / lớn nhất, và lớn nhất tính tới va chạm đầu tiên của một trong hai sim:
sau va chạm hai sim xử lý tiếp xúc khác hẳn nhau nên lệch xa là bình thường). --repeat N chạy CARLA N lần để xem có tất định không (B37):
cột "lặp" là độ lệch vị trí lớn nhất giữa lần 1 và các lần sau.
Kết quả ghi ra runs/carla_compare.md và runs/carla_compare.json.
"""

from __future__ import annotations

import argparse
import glob
import json
import os

import numpy as np
import pandas as pd

from av_stack import AVStack
from pipeline.export import load
from sim import run as sim2d

from . import run as crun

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _pos_diff(a: list[dict], b: list[dict], t_max: float = np.inf):
    A, B = pd.DataFrame(a), pd.DataFrame(b)
    m = A.assign(k=A.t.round(3)).merge(B.assign(k=B.t.round(3)), on="k", suffixes=("_a", "_b"))
    m = m[m.k <= t_max]
    d = np.hypot(m.x_a - m.x_b, m.y_a - m.y_b)
    return float(d.mean()), float(d.max())


def _t_first_collision(*reps) -> float:
    ts = [c["t"] for r in reps for c in r["safety"]["collision_details"]]
    return min(ts, default=np.inf)


def _first_collision(rep: dict):
    c = rep["safety"]["collision_details"]
    return f"{c[0]['t']:.2f}s #{c[0]['id']} {c[0]['zone']}" if c else "-"


def compare_one(client, path: str, mode: str, repeat: int = 1, **kw) -> dict:
    scn = load(path)
    runs = [crun.run(client, scn, mode, render=kw.get("render", True), draw=False) for _ in range(repeat)]
    csim, crep = runs[0]
    s2d, rep2d = sim2d.run(csim.scn, mode, av=AVStack())  # cùng làn đã căn
    mean_d, max_d = _pos_diff(s2d.log, csim.log)
    _, pre_d = _pos_diff(s2d.log, csim.log, _t_first_collision(rep2d, crep))
    rep_d = max((_pos_diff(csim.log, r[0].log)[1] for r in runs[1:]), default=None)
    mesh = crep["carla"]["carla_collisions"]
    return {
        "scenario": os.path.splitext(os.path.basename(path))[0], "mode": mode,
        "col_2d": _first_collision(rep2d), "col_carla": _first_collision(crep),
        "mesh_carla": ", ".join(f"{c['t']:.2f}s {c['id'] if c['id'] is not None else c['other']}" for c in mesh) or "-",
        "min_dist_2d": rep2d["safety"]["min_distance_m"], "min_dist_carla": crep["safety"]["min_distance_m"],
        "min_ttc_2d": rep2d["safety"]["min_ttc_s"], "min_ttc_carla": crep["safety"]["min_ttc_s"],
        "red_2d": rep2d["safety"]["red_light_violations"], "red_carla": crep["safety"]["red_light_violations"],
        "score_2d": rep2d["score"], "score_carla": crep["score"],
        "dpos_mean": round(mean_d, 2), "dpos_max": round(max_d, 2), "dpos_pre_col": round(pre_d, 2),
        "repeat_dmax": None if rep_d is None else round(rep_d, 3),
        "missing_lanes": crep["carla"]["missing_lanes"], "wall_s": crep["carla"]["wall_s"],
    }


def to_markdown(rows: list[dict]) -> str:
    cols = [("scenario", "scenario"), ("mode", "mode"), ("va chạm 2D", "col_2d"), ("va chạm CARLA", "col_carla"),
            ("mesh CARLA", "mesh_carla"), ("min dist 2D/CARLA", ("min_dist_2d", "min_dist_carla")),
            ("min TTC 2D/CARLA", ("min_ttc_2d", "min_ttc_carla")), ("đèn đỏ 2D/CARLA", ("red_2d", "red_carla")),
            ("score 2D/CARLA", ("score_2d", "score_carla")), ("lệch ego TB/max (m)", ("dpos_mean", "dpos_max")), ("lệch max trước va chạm (m)", "dpos_pre_col"),
            ("lặp (m)", "repeat_dmax")]
    out = ["| " + " | ".join(c for c, _ in cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        cells = [" / ".join(str(r[k]) for k in key) if isinstance(key, tuple) else str(r[key]) for _, key in cols]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("scenarios", nargs="*")
    ap.add_argument("--modes", nargs="+", default=["M2", "M3"])
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--map", default=crun.DEFAULT_MAP)
    ap.add_argument("--no-render", action="store_true")
    a = ap.parse_args(argv)
    paths = a.scenarios or sorted([p for p in glob.glob(os.path.join(ROOT, "scenarios", "*", "*.json")) if "schema" not in p])
    client = crun.connect(map_name=a.map)
    rows = []
    for p in paths:
        for m in a.modes:
            r = compare_one(client, p, m, a.repeat, render=not a.no_render)
            rows.append(r)
            print(f"{r['scenario']:18} {m}  2D: {r['col_2d']:24} CARLA: {r['col_carla']:24} "
                  f"score {r['score_2d']:.3f}/{r['score_carla']:.3f}  Δpos {r['dpos_mean']}/{r['dpos_max']} m"
                  + (f"  lặp {r['repeat_dmax']} m" if r["repeat_dmax"] is not None else ""), flush=True)
    os.makedirs(os.path.join(ROOT, "runs"), exist_ok=True)
    with open(os.path.join(ROOT, "runs", "carla_compare.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1, ensure_ascii=False, default=float)
    md = to_markdown(rows)
    with open(os.path.join(ROOT, "runs", "carla_compare.md"), "w", encoding="utf-8") as f:
        f.write(md + "\n")
    print(md)


if __name__ == "__main__":
    main()
