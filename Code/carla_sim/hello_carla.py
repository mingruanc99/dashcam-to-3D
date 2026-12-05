"""Ví dụ CARLA tối giản để học: nối server, sync mode, spawn xe + cảm biến, vòng lặp điều khiển -> tick -> đọc.

    python -m carla_sim.hello_carla       (cần server CarlaUnreal.exe đang chạy)
"""

import carla

client = carla.Client("127.0.0.1", 2000)        # 1. nối tới server
client.set_timeout(30.0)
world = client.get_world()                       # 2. thế giới hiện tại (map đang load)
print("map:", world.get_map().name)

# 3. sync mode: server chỉ chạy khi mình gọi tick(), mỗi tick = 0.05 s
settings = world.get_settings()
settings.synchronous_mode = True
settings.fixed_delta_seconds = 0.05
world.apply_settings(settings)

actors = []
try:
    bp_lib = world.get_blueprint_library()       # 4. "khuôn" để tạo actor: xe, người, cảm biến
    bp = bp_lib.find("vehicle.lincoln.mkz")
    spawn = world.get_map().get_spawn_points()[0]
    car = world.spawn_actor(bp, spawn)           # 5. tạo xe tại một điểm spawn có sẵn của map
    actors.append(car)

    col = world.spawn_actor(bp_lib.find("sensor.other.collision"), carla.Transform(), attach_to=car)
    col.listen(lambda ev: print("va chạm với", ev.other_actor.type_id))   # 6. cảm biến gắn vào xe
    actors.append(col)

    spectator = world.get_spectator()            # camera của cửa sổ server
    for i in range(100):                         # 7. vòng lặp: điều khiển -> tick -> đọc trạng thái
        car.apply_control(carla.VehicleControl(throttle=0.5, steer=0.0))
        world.tick()
        tf = car.get_transform()
        spectator.set_transform(carla.Transform(tf.location + carla.Location(z=30), carla.Rotation(pitch=-90)))
        if i % 20 == 0:
            v = car.get_velocity()
            print(f"t={i*0.05:.1f}s  x={tf.location.x:.1f}  y={tf.location.y:.1f}  v={(v.x**2+v.y**2)**0.5*3.6:.0f} km/h")
finally:                                         # 8. dọn dẹp + trả server về async, không thì server treo chờ tick
    for a in actors:
        a.destroy()
    settings.synchronous_mode = False
    settings.fixed_delta_seconds = None
    world.apply_settings(settings)
