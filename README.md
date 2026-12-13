# OpenMV H7 Plus 容器化开发环境

在宿主机上构建一个独立的 Debian + OpenMV Python 工具容器环境，通过 USB 直接与 OpenMV
H7 Plus R3 通信，无需在宿主机安装全局 Python 包、驱动或 OpenMV IDE。

## 镜像构建

```bash
./scripts/omv.sh build
```

镜像基于 `python:3.11-slim-bookworm`，预装 `openmv`、`mpremote`、`pyusb`、`Pillow` 以及
`dfu-util`、`libusb` 等 USB 工具。构建缓存由 Docker 层缓存管理。

## USB 插拔检测

容器启动时会自动透传当前系统上存在的 `/dev/ttyACM*` 与 `/dev/ttyUSB*`，并放行 USB 设备
类 cgroup（166/189），因此 `openmv.Camera` 与 `mpremote` 可以直接访问相机。

- 新插入的 USB 设备不会自动进入**已经运行**的容器；请执行 `./scripts/omv.sh detect`（或
  重新执行对应命令）让 Docker 把当前节点重新挂载进去。
- `detect` 会打印 `lsusb`、`/dev/ttyACM* /dev/ttyUSB*`、`mpremote connect list` 与
  `dfu-util -l` 的结果。若确实没有设备，它会给出友好提示并以 0 退出。
- 需要调试底层 USB（例如特殊复位时序）时，可使用 `OMV_PRIVILEGED=1` 获得 `--privileged`。

```bash
./scripts/omv.sh detect
```

## 常用命令

```bash
# 在相机上执行示例并通过串口打印心跳
./scripts/omv.sh run examples/cam_smoke.py

# 运行脚本并把第一帧画面保存为 PNG
./scripts/omv.sh capture examples/cam_smoke.py capture.png

# 交互式 Python REPL
./scripts/omv.sh repl
# 或指定端口
./scripts/omv.sh repl /dev/ttyACM0

# 启动有人/移动物体监控并在触发时发邮件提醒（需先按 .env.example 配置 .env）
cp .env.example .env
./scripts/omv.sh watch
# 前台停止直接按 Ctrl-C；若在后台运行，可查看状态或优雅停止：
./scripts/omv.sh status
./scripts/omv.sh stop
# 发送一封带现场截图的测试邮件验证连通性
./scripts/omv.sh watch --test-email
# 仅本地抓图测试，不发送邮件
./scripts/omv.sh watch --dry-run --duration 10

# 运行画面叠加测试 Demo（十字准星、ROI 亮度统计、FPS）
./scripts/omv.sh run test.py --duration 5
./scripts/omv.sh capture test.py test_capture.png --delay 2.0

# 浏览器实时 MJPEG 图传预览（在浏览器打开 http://127.0.0.1:8088）
./scripts/omv.sh preview                  # 默认运行 watch_alert.py
./scripts/omv.sh preview test.py          # 也可预览指定脚本，按 Ctrl-C 或 ./scripts/omv.sh stop 停止

# 烧录固件（板子需要先进入 DFU/bootloader 模式）
./scripts/omv.sh flash OpenMV_Firmware_v5.0.0.bin
```

`run` 会转发 `examples/cam_smoke.py`。需要更多参数时，`omv_run.py` 支持
`--port`、`--save-frame`、`--timeout`、`--max-wait`：

```bash
./scripts/omv.sh run examples/cam_smoke.py --port /dev/ttyACM0 --timeout 8
```

## 固件兼容性与降级

- **自动双协议支持**：`scripts/omv_run.py` 默认使用 `--protocol auto`，会优先检测 **Protocol V1（v4.x，例如 v4.4.3）**，若未响应则自动切到 **Protocol V2（v5.0.0+，`openmv.Camera`）**，因此无论是老固件还是 v5+ 固件，`run` 与 `capture` 都可以直接使用。
- **v5.0.0+（Protocol V2）**：`examples/cam_smoke.py` 使用 `csi.CSI` 驱动。
- **v4.x（Protocol V1）**：`csi` 模块不存在时，`examples/cam_smoke.py` 会自动回退到 `sensor` 模块，同样支持 `run` 打印心跳和 `capture` 抓帧。若需交互式 REPL，可使用 `./scripts/omv.sh repl`（或在 `mpremote` 时加 `resume`）。

## 常见排查

| 现象 | 建议 |
| --- | --- |
| 找不到 `/dev/ttyACM*` | 检查 USB 数据线，重新执行命令；打印 `lsusb` 确认设备已被识别 |
| 权限不足 | 容器默认以 root 运行可绕过宿主机串口组限制；必要时也可加 `OMV_PRIVILEGED=1` |
| Protocol V2 超时 | 提示见 `omv_run.py` 输出；优先用 `repl`，或确认固件版本 |
| 长时间无帧 | 先用 `run` 观察串口心跳，再尝试 `capture`，可调大 `--max-wait` |
