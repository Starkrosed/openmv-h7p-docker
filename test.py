import gc
import time

try:
    import pyb

    led_green = pyb.LED(2)
    led_blue = pyb.LED(3)
except Exception:
    led_green = None
    led_blue = None

# 兼容 OpenMV v4.x (sensor) 与 v5+ (csi)
try:
    import csi

    cam = csi.CSI()
    cam.reset()
    cam.pixformat(csi.RGB565)
    cam.framesize(csi.QVGA)
    cam.snapshot(time=800)

    def snapshot():
        return cam.snapshot()

except ImportError:
    import sensor

    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(sensor.QVGA)
    sensor.skip_frames(time=1000)

    def snapshot():
        return sensor.snapshot()


def _val(attr):
    return attr() if callable(attr) else attr


def _draw_cross(img, x, y, **kwargs):
    try:
        img.draw_cross((x, y), **kwargs)
    except TypeError:
        img.draw_cross(x, y, **kwargs)


def _draw_string(img, x, y, text, **kwargs):
    try:
        img.draw_string((x, y), text, **kwargs)
    except TypeError:
        img.draw_string(x, y, text, **kwargs)


clock = time.clock()
frame_idx = 0

print("test.py started on OpenMV H7 Plus")

try:
    while True:
        clock.tick()
        img = snapshot()
        frame_idx += 1

        # 读取中心区域亮度统计并在画面叠加准星、检测框与状态文字
        w, h = img.width(), img.height()
        roi = (w // 2 - 50, h // 2 - 50, 100, 100)
        stats = img.get_statistics(roi=roi)
        l_mean = _val(stats.l_mean)
        fps = clock.fps()

        img.draw_rectangle(roi, color=(255, 255, 0), thickness=2)
        _draw_cross(img, w // 2, h // 2, color=(0, 255, 0), size=12, thickness=2)
        _draw_string(
            img,
            6,
            6,
            "F:{} FPS:{:.1f} L:{}".format(frame_idx, fps, l_mean),
            color=(0, 255, 255),
            scale=2,
        )
        # 把叠加后的图像刷入帧缓冲，确保桌面/抓取工具拿到带标注的画面
        img.flush()

        # 绿色 LED 随心跳闪烁
        if led_green is not None:
            if frame_idx % 2 == 0:
                led_green.on()
            else:
                led_green.off()

        if frame_idx % 5 == 1 or frame_idx <= 3:
            print(
                "frame={} size={}x{} fps={:.2f} center_L={} mem_free={}".format(
                    frame_idx, w, h, fps, l_mean, gc.mem_free()
                )
            )
finally:
    if led_green is not None:
        led_green.off()
    if led_blue is not None:
        led_blue.off()
