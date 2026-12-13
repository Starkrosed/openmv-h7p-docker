import time

# 固件 v5+ 使用 csi.CSI 驱动；旧版 v4.x 仅提供 sensor 模块。
try:
    import csi

    cam = csi.CSI()
    cam.reset()
    cam.pixformat(csi.RGB565)
    cam.framesize(csi.QVGA)

    SENSOR_MODULE = "csi (firmware v5+)"

    def snapshot():
        return cam.snapshot()

except ImportError:
    import sensor

    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(sensor.QVGA)
    sensor.skip_frames(time=2000)

    SENSOR_MODULE = "sensor (firmware v4.x)"

    def snapshot():
        return sensor.snapshot()


# 自动增益/白平衡：部分固件版本没有这两个接口，缺失时忽略即可。
try:
    if SENSOR_MODULE.endswith("v5+)"):
        cam.set_auto_gain(False)
        cam.set_auto_whitebal(False)
    else:
        sensor.set_auto_gain(False)
        sensor.set_auto_whitebal(False)
except (AttributeError, TypeError):
    pass

print("OpenMV H7 Plus camera smoke test")
print("Sensor module:", SENSOR_MODULE)
print("Pixel format: RGB565")
print("Frame size: QVGA (320x240)")

heartbeat = 0
try:
    while True:
        img = snapshot()
        heartbeat += 1
        print(
            "heartbeat={} frame={}x{}".format(
                heartbeat, img.width(), img.height()
            )
        )
        time.sleep_ms(1000)
except KeyboardInterrupt:
    print("Smoke test stopped after {} heartbeat(s)".format(heartbeat))
