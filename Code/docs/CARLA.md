# Chạy scenario trên CARLA (UE5)

CARLA 1.0 (Unreal Engine 5.8) thay cho Unity làm sim 3D. Phần này dùng **map và xe có sẵn của CARLA**. Quang cảnh tự vẽ sẽ làm sau.

## Cài đặt (một lần)

1. Tải bản đóng gói cho Windows (khoảng 14 GB). Trang GitHub release chỉ có source, nhưng bản đóng gói nằm trên mirror chính thức:
   `https://downloads.carlasim.com/Windows/CARLA_1.0.zip`. Giải nén ra, ví dụ `C:\Users\Admin\Downloads\CARLA_1.0\CARLA_1.0\Carla-1.0-Win64-Shipping\`.
   Không nên build từ source: cần khoảng 400 GB ổ đĩa và bản Unreal Engine riêng của CARLA.
2. Cài Python client vào `.venv` của repo (gói có sẵn wheel cho cp310 đến cp315):
   ```bash
   .venv\Scripts\python -m pip install <CARLA>\PythonAPI\carla\dist\carla-1.0-cp312-cp312-win_amd64.whl
   ```
3. Mở server: `<CARLA>\CarlaUnreal.exe -windowed -ResX=1280 -ResY=720`. Lần đầu mất khoảng 5 phút để biên dịch shader rồi mới mở cổng 2000.
   Chạy không cần xem hình thì thêm `-RenderOffScreen`.

## Chạy

Các lệnh dưới đây chạy trong `Code/`:

```bash
# Một scenario, mode giống sim 2D (M1–M4)
python -m carla_sim.run scenarios/handmade/lead_brake.json --mode M3

# Quay video camera bám đuôi ("demo videos/carla/<tên>_<mode>_chase.mp4" ở gốc repo)
python -m carla_sim.run scenarios/handmade/cut_in.json --mode M2 --video

# So sim 2D với CARLA cho mọi scenario, chạy CARLA 2 lần để kiểm tra tất định
python -m carla_sim.compare --modes M2 M3 --repeat 2 --no-render
```

Kết quả ghi ra `runs/<tên>_<mode>_carla/report.json` (cùng format với `sim.run`, thêm mục `carla`) và `log.parquet`.
`compare` ghi ra `runs/carla_compare.md`.

## Cách hoạt động

```
scenario.json ──▶ RoadFit (carla_sim/road.py): tìm đoạn đường thật trên map, căn làn theo vạch sơn
                        │
                        ▼
      sim/world.py  Simulator  (AV stack, agent log/IDM, Director NPC, đèn, va chạm hộp, metrics)
                        │  advance_ego() bị ghi đè
                        ▼
      carla_sim/world.py  CarlaSimulator: lệnh AV ─▶ AccelController ─▶ xe CARLA (vật lý Chaos)
                                          agent/NPC ─▶ actor CARLA kinematic (set_transform mỗi bước)
                                          world.tick()  (sync mode, dt = 0.05 s, substep 0.01 s)
```

- **Logic giữ nguyên ở Python.** AV, agent, NPC, đèn giao thông, phát hiện va chạm và chấm điểm đều chạy chung code với sim 2D. CARLA chỉ lo vật lý của ego và phần hình. Vì vậy `compare` so được hai sim với nhau.
- **Hệ tọa độ** (`carla_sim/frame.py`): scenario là hệ tay phải (y bên trái, yaw tính bằng rad); CARLA là hệ tay trái (y bên phải, yaw tính bằng độ). Đổi qua lại bằng `X = x, Y = −y, yaw = −radians(yaw_carla)`.
- **Đặt đường** (`RoadWarp`): điểm scenario được đổi sang tọa độ Frenet (s, d) trên làn `l_ego`, rồi đặt lên làn thật của CARLA tại cùng s và d. Cách này dùng được cả với đoạn đường hơi cong.
- **Chọn đoạn đường**: dò mọi điểm trên map, chấm điểm theo tỉ lệ làn khớp, số ngã tư và độ cong. Kết quả cache trong `carla_sim/segments.json`. Map mặc định là `Town12`, có nhiều đoạn cao tốc 3+3 làn thẳng dài.
- **Căn làn** (mặc định bật, tắt bằng `--keep-lanes`): centerline của từng làn trong scenario được thay bằng tâm làn thật của CARLA (Town12 rộng 3.25 m, scenario dùng 3.5 m). Gốc s = 0 và độ dài làn được giữ nguyên, vì NPC được đặt theo `s0` (B41).
- **Bộ điều khiển cấp thấp** (`AccelController`): cùng công thức với `RccDriver.cs` bên Unity, gồm feedforward `a/A_max` và PI trên gia tốc đo được (lọc 80 ms); `steer = −δ/δ_max`.
- **Chạy đà**: trước t = 0, ego chạy đều v0 trong 1.5 s (constant velocity) để bánh xe lăn sẵn, giống B30 bên Unity.
- **Va chạm**: vẫn dùng hộp L×W của Python (giống sim 2D) để chấm điểm. Ngoài ra `sensor.other.collision` báo va chạm theo mesh, ghi ở `report["carla"]["carla_collisions"]`. Agent đã chạm mesh thì "gặp tai nạn" giống Unity: bỏ quỹ đạo log, trượt dừng, xe hai bánh và người ngã xuống, ô tô dừng lại và thành vật cản (B45). Đây chỉ là phần hình, metrics vẫn tính như sim 2D.

## Giới hạn hiện tại

- Mesh xe CARLA không có cùng kích thước với `size` trong scenario. Va chạm mesh và va chạm hộp vì vậy có thể khác nhau ở các tình huống sát ngưỡng (xem B38).
- Người đi bộ được dịch chuyển tức thời mỗi bước nên không có animation đi bộ. Xe kinematic cũng không quay bánh.
- Đèn giao thông chỉ được vẽ bằng debug (chấm màu), chưa có cột đèn thật. Logic đèn nằm trong Python.
- `clip02` cần 4 làn xuôi và 2 làn ngược, nhưng Town12 chỉ có cao tốc 3+3, nên thiếu `l_R3`. Agent ở làn đó chạy trên lề.
- Map lớn (Town12) dùng World Partition. Ego có `role_name = hero` để CARLA nạp các ô map quanh xe.
