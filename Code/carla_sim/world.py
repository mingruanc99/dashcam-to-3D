"""Sim closed-loop trên CARLA: dùng lại toàn bộ vòng lặp của sim/world.py, chỉ thay phần ego bằng xe CARLA.

Chia việc:
  Python (hệ scenario) : AV stack, agent log/IDM, Director (NPC), đèn giao thông, va chạm hộp L×W, metrics.
                         Giống hệt sim 2D, nên số liệu hai bên so trực tiếp được (compare.py).
  CARLA                : vật lý của ego (Chaos Vehicle), hình 3D của map/xe/người, cảm biến va chạm theo mesh.
Agent và NPC trong CARLA là kinematic (tắt physics, set_transform mỗi bước): quỹ đạo do Python quyết định.

Chạy lockstep: synchronous mode, fixed_delta_seconds = dt, vật lý substep 0.01 s. Mỗi Simulator.step():
  AV(obs ở t) -> AccelController -> apply_control -> đặt agent ở t -> world.tick() -> đọc ego ở t+dt.
Agent hiển thị trễ một bước (dt) so với ego. Chỉ ảnh hưởng hình, không ảnh hưởng số liệu.
"""

from __future__ import annotations

import copy
import math
import queue
import zlib

import carla
import numpy as np

from sim.vehicle import VehicleParams
from sim.world import Simulator

from .frame import AccelController, carla_to_rh
from .road import RoadFit

EGO_BP = "vehicle.lincoln.mkz"
BASE_TYPE = {"car": "car", "motorbike": "motorcycle", "motorcycle": "motorcycle", "bicycle": "bicycle",
             "bus": "bus", "truck": "truck", "van": "van"}
LIGHT_COLOR = {"red": carla.Color(255, 0, 0), "yellow": carla.Color(255, 200, 0), "green": carla.Color(0, 255, 0),
               "unknown": carla.Color(128, 128, 128)}


class CarlaEgo:
    """Thay KinematicBicycle trong Simulator: trạng thái đọc từ xe CARLA, đổi về hệ scenario."""

    def __init__(self, length: float, width: float):
        self.p = VehicleParams(length=length, width=width)
        self.x = self.y = self.yaw = self.v = 0.0
        self.a = self.yaw_rate = self.steer = 0.0

    def state(self) -> dict:
        return {"id": "ego", "x": self.x, "y": self.y, "yaw": self.yaw, "v": self.v,
                "length": self.p.length, "width": self.p.width}


def _z_off(bp_actor) -> float:
    """Gốc actor cách mặt đường bao nhiêu: xe có gốc ở sát đất, người đi bộ có gốc ở giữa thân."""
    bb = bp_actor.bounding_box
    return bb.extent.z - bb.location.z


class CarlaSimulator(Simulator):
    def __init__(self, client: carla.Client, scenario: dict, mode: str = "M3", av=None, dt: float = 0.05,
                 warmup: float = 1.5, draw: bool = True, video: str | None = None, render: bool = True,
                 refresh_segment: bool = False, align_lanes: bool = True, follow: bool = True,
                 camera_profile: str = "Dashcam"):
        self.client = client
        self.world = client.get_world()
        self.cmap = self.world.get_map()
        self.bl = self.world.get_blueprint_library()
        self.draw = draw
        self.camera_profile = camera_profile
        self.follow = follow
        self.actors: dict = {}  # agent id -> carla actor
        self.carla_collisions: list[dict] = []
        self._mesh_seen: set = set()
        self._ghosted: set = set()
        self._frame_t: dict = {}
        self._video = None
        self._cam_q = None
        self._spawned: list = []
        self._orig_settings = self.world.get_settings()

        self.fit = RoadFit(self.cmap, scenario, refresh=refresh_segment, align=align_lanes)
        scn = copy.deepcopy(scenario)
        scn["map"]["lanes"] = self.fit.lanes
        super().__init__(scn, mode, av, dt)

        st = self.world.get_settings()
        st.synchronous_mode = True
        st.fixed_delta_seconds = dt
        st.substepping = True
        st.max_substep_delta_time = 0.01
        st.max_substeps = max(10, int(math.ceil(dt / 0.01)))
        st.no_rendering_mode = not render
        self.world.apply_settings(st)
        try:
            self._spawn_ego()
            if video:
                self._attach_camera(video)
            self._warmup(warmup)
        except Exception:
            self.close()
            raise

    # ---------------------------------------------------------------- dựng
    def _spawn_ego(self):
        L, W, _ = self.scn["ego"]["size"]
        bp = self.bl.find(EGO_BP)
        bp.set_attribute("role_name", "hero")  # Town12/Town15: World Partition nạp tile quanh xe hero
        if bp.has_attribute("color"):
            bp.set_attribute("color", "20,90,200")
        s0 = self.ego_log.at(self.t)
        tf = self.fit.transform(s0["x"], s0["y"], s0["yaw"], z_off=0.3)
        self.vehicle = self.world.spawn_actor(bp, tf)
        self._spawned.append(self.vehicle)
        self.world.tick()
        self.bb = self.vehicle.bounding_box
        pc = self.vehicle.get_physics_control()
        max_steer = math.radians(max(w.max_steer_angle for w in pc.wheels))
        self.ctrl = AccelController(max_steer)
        self.ego = CarlaEgo(L, W)
        self.ego_physics = self.mode != "M1"
        if not self.ego_physics:
            self.vehicle.set_simulate_physics(False)
        col = self.world.spawn_actor(self.bl.find("sensor.other.collision"), carla.Transform(), attach_to=self.vehicle)
        col.listen(self._on_collision)
        self._spawned.append(col)

    def _attach_camera(self, path: str, w: int = 1280, h: int = 720):
        import cv2

        bp = self.bl.find("sensor.camera.rgb")
        bp.set_attribute("image_size_x", str(w))
        bp.set_attribute("image_size_y", str(h))
        bp.set_attribute("fov", "90")
        # Profile mặc định của CARLA 1.0 (AutomotiveHDR) có bloom mạnh: đường path AV vẽ bằng debug thành đốm trắng che xe phía trước
        bp.set_attribute("post_process_profile", self.camera_profile)
        ext = self.bb.extent
        tf = carla.Transform(carla.Location(x=-ext.x - 6.0, z=ext.z * 2 + 2.5), carla.Rotation(pitch=-12))
        cam = self.world.spawn_actor(bp, tf, attach_to=self.vehicle,
                                     attachment_type=carla.AttachmentType.SpringArmGhost)
        self._spawned.append(cam)
        self._cam_q = queue.Queue()
        cam.listen(self._cam_q.put)
        self._video = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), round(1 / self.dt), (w, h))

    def _warmup(self, T: float):
        """Cho xe chạy đều v0 trong T giây trước t0, để bánh xe lăn và hộp số vào cấp (giống B30 bên Unity).

        Xe xuất phát lùi về sau v0·T dọc hướng ban đầu, bật constant velocity, nên tới t0 thì đúng vị trí và v0.
        """
        s0 = self.ego_log.at(self.t)
        v0 = s0["v"]
        back = v0 * T
        x = s0["x"] - math.cos(s0["yaw"]) * back
        y = s0["y"] - math.sin(s0["yaw"]) * back
        self.vehicle.set_transform(self.fit.transform(x, y, s0["yaw"], z_off=0.05))
        self._sync_agents()
        if self.ego_physics:
            self.vehicle.enable_constant_velocity(carla.Vector3D(v0, 0.0, 0.0))
        for _ in range(int(round(T / self.dt))):
            self._tick(record=False)
        if self.ego_physics:
            self.vehicle.disable_constant_velocity()
        self.ctrl.reset()
        self._read_ego()
        if not self.ego_physics:  # M1: xe tắt physics nên get_velocity() = 0; lấy trạng thái đầu từ log
            self.ego.x, self.ego.y, self.ego.yaw, self.ego.v = s0["x"], s0["y"], s0["yaw"], v0
            self.ego.yaw_rate = self.ego.steer = 0.0
        self.ctrl.v_prev = self.ego.v

    # ---------------------------------------------------------------- agent
    def _blueprint(self, cls: str, size, key) -> carla.ActorBlueprint:
        h = zlib.crc32(str(key).encode())
        if cls == "pedestrian":
            walkers = sorted(self.bl.filter("walker.pedestrian.*"), key=lambda b: b.id)
            bp = walkers[h % len(walkers)]
            if bp.has_attribute("is_invincible"):
                bp.set_attribute("is_invincible", "true")
            return bp
        if cls == "obstacle":
            return self.bl.find("static.prop.streetbarrier")
        base = BASE_TYPE.get(cls, "car")
        cands = [b for b in self.bl.filter("vehicle.*") if b.has_attribute("base_type")
                 and b.get_attribute("base_type").as_str() == base]
        cands = sorted(cands or self.bl.filter("vehicle.*"), key=lambda b: b.id)
        bp = cands[h % len(cands)]
        if bp.has_attribute("color"):
            rng = np.random.default_rng(h)
            bp.set_attribute("color", ",".join(str(int(c)) for c in rng.integers(30, 230, 3)))
        return bp

    def _spawn_agent(self, a):
        bp = self._blueprint(a.cls, [a.L, a.W], a.id)
        if bp.has_attribute("role_name"):
            bp.set_attribute("role_name", f"agent_{a.id}")
        # Đặt tạm lên cao để khỏi va chạm khi spawn (B29 bên Unity), rồi tắt physics và dịch tới đúng chỗ
        tf = self.fit.transform(a.state["x"], a.state["y"], a.state["yaw"], z_off=200.0 + 5.0 * len(self.actors))
        actor = self.world.try_spawn_actor(bp, tf)
        if actor is None:
            print(f"[carla] không spawn được agent {a.id} ({bp.id})")
            return None
        actor.set_simulate_physics(False)
        self._spawned.append(actor)
        self.actors[a.id] = (actor, _z_off(actor))
        return self.actors[a.id]

    def _sync_agents(self):
        alive = set()
        for a in self.agents:
            if not a.active:
                continue
            alive.add(a.id)
            ent = self.actors.get(a.id) or self._spawn_agent(a)
            if ent is None:
                continue
            actor, zo = ent
            actor.set_transform(self.fit.transform(a.state["x"], a.state["y"], a.state["yaw"], z_off=zo))
        for aid in [k for k in self.actors if k not in alive]:
            actor, _ = self.actors.pop(aid)
            actor.destroy()
            self._spawned.remove(actor)

    def _on_collision(self, ev):
        """Cảm biến bắn sự kiện ở mọi frame còn chạm, nên chỉ giữ lần chạm đầu với mỗi vật."""
        other = ev.other_actor
        aid = next((k for k, (act, _) in self.actors.items() if act.id == other.id), None)
        key = aid if aid is not None else other.type_id
        if key in self._mesh_seen:
            return
        self._mesh_seen.add(key)
        self.carla_collisions.append({"frame": ev.frame, "other": other.type_id, "id": aid})

    def _ghost_collided(self):
        """Agent kinematic đã chạm mesh ego thì tắt va chạm vật lý của nó (như B32 bên Unity, BUG_LOG B40).

        Agent kinematic có khối lượng vô hạn, nếu không tắt thì nó cứ đẩy ego theo quỹ đạo log, làm gia tốc ego
        nhảy tới −15 m/s² và hỏng metrics comfort của phần còn lại của bài. Chỉ tắt sau khi MESH chạm (không theo
        hộp L×W của Python) để vẫn đo được va chạm mesh, dùng đối chiếu với va chạm hộp (B38).
        """
        hit = {c["id"] for c in self.carla_collisions if c["id"] is not None}
        for aid in hit - self._ghosted:
            if aid in self.actors:
                self.actors[aid][0].set_collisions(False)
                self._ghosted.add(aid)

    # ---------------------------------------------------------------- vòng lặp
    def _read_ego(self):
        tf = self.vehicle.get_transform()
        # Tâm hộp xe, không phải gốc actor. transform() SỬA LUÔN đối số (CARLA 1.0, BUG_LOG B39) nên phải truyền bản sao
        bl = self.bb.location
        c = tf.transform(carla.Location(bl.x, bl.y, bl.z))
        X, Y, yaw = carla_to_rh(c.x, c.y, tf.rotation.yaw)
        x, y, yaw = self.fit.warp.to_scn(X, Y, yaw)
        fwd = tf.get_forward_vector()
        vel = self.vehicle.get_velocity()
        self.ego.x, self.ego.y, self.ego.yaw = x, y, yaw
        self.ego.v = max(vel.x * fwd.x + vel.y * fwd.y + vel.z * fwd.z, 0.0)
        self.ego.yaw_rate = -math.radians(self.vehicle.get_angular_velocity().z)
        self.ego.steer = -self.vehicle.get_control().steer * self.ctrl.max_steer

    def _tick(self, record: bool = True):
        frame = self.world.tick()
        self._frame_t[frame] = self.t + self.dt
        if self._cam_q is not None:
            img = self._cam_q.get(timeout=10.0)
            while img.frame < frame:
                img = self._cam_q.get(timeout=10.0)
            if record:
                arr = np.frombuffer(img.raw_data, np.uint8).reshape(img.height, img.width, 4)[:, :, :3]
                self._video.write(np.ascontiguousarray(arr))
        if self.follow and self._cam_q is None:
            tf = self.vehicle.get_transform()
            f = tf.get_forward_vector()
            loc = tf.location - f * 10.0 + carla.Location(z=4.5)
            self.world.get_spectator().set_transform(carla.Transform(loc, carla.Rotation(pitch=-15, yaw=tf.rotation.yaw)))
        return frame

    def advance_ego(self, cmd, ego, dt):
        self._sync_agents()
        self._ghost_collided()
        if self.draw:
            self._draw(cmd)
        if not self.ego_physics or cmd is None:
            super().advance_ego(None, ego, dt)  # M1: theo log, đặt thẳng xe CARLA tới đó
            yaw = self.ego.yaw
            c = self.fit.transform(self.ego.x, self.ego.y, yaw, z_off=0.0)
            # set_transform đặt gốc actor; dời ngược lại offset tâm hộp
            off = c.transform_vector(carla.Vector3D(self.bb.location.x, self.bb.location.y, 0.0))  # vector tạm, sửa tại chỗ không sao
            c.location = carla.Location(c.location.x - off.x, c.location.y - off.y, c.location.z)
            self.vehicle.set_transform(c)
            self._tick()
            return
        throttle, brake, steer = self.ctrl.step(cmd["steer"], cmd["accel"], self.ego.v, dt)
        self.vehicle.apply_control(carla.VehicleControl(throttle=throttle, brake=brake, steer=steer))
        self._tick()
        self._read_ego()
        self.ego.a = self.ctrl.measure(self.ego.v, dt)

    def _draw(self, cmd):
        dbg, life = self.world.debug, self.dt * 1.5
        for tl in self.lights:
            st = self.light_state(tl, self.t)
            tf = self.fit.transform(tl["pos"][0], tl["pos"][1], 0.0, z_off=tl["pos"][2] if len(tl["pos"]) > 2 else 4.5)
            dbg.draw_point(tf.location, size=0.4, color=LIGHT_COLOR.get(st, LIGHT_COLOR["unknown"]), life_time=life)
        path = ((cmd or {}).get("debug") or {}).get("path")
        if path:
            locs = [self.fit.transform(px, py, 0.0, z_off=0.3).location for px, py in path]
            for p, q in zip(locs, locs[1:]):
                dbg.draw_line(p, q, thickness=0.1, color=carla.Color(0, 220, 120), life_time=life)

    def run(self, verbose: bool = False):
        try:
            log, incidents = super().run(verbose)
        finally:
            self.close()
        for c in self.carla_collisions:
            c["t"] = self._frame_t.get(c["frame"])
        return log, incidents

    def close(self):
        """Dọn actor và trả server về async. Quên bước này thì server đứng chờ tick mãi."""
        if self._video is not None:
            self._video.release()
            self._video = None
        for a in reversed(self._spawned):
            try:
                if a.type_id.startswith("sensor."):
                    a.stop()
                a.destroy()
            except RuntimeError:
                pass
        self._spawned.clear()
        self.actors.clear()
        try:
            self.world.apply_settings(self._orig_settings)
        except RuntimeError:
            pass

    def info(self) -> dict:
        loc = self.fit.wps[0].transform.location
        return {"map": self.cmap.name, "segment_start": [round(loc.x, 2), round(loc.y, 2), round(loc.z, 2)],
                "segment_score": round(self.fit.score, 3), "lane_width_m": round(self.fit.lane_width, 2),
                "missing_lanes": self.fit.missing, "ego_blueprint": EGO_BP,
                "carla_collisions": self.carla_collisions}
