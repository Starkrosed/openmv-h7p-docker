import gc
import json
import time

try:
    import pyb

    led_red = pyb.LED(1)
    led_green = pyb.LED(2)
except Exception:
    led_red = None
    led_green = None

# 兼容 OpenMV v4.x (sensor) 与 v5+ (csi)
try:
    import csi
    import image

    cam = csi.CSI()
    cam.reset()
    cam.pixformat(csi.RGB565)
    cam.framesize(csi.QVGA)

    def get_dims():
        return 320, 240

    def snapshot():
        return cam.snapshot()

    def alloc_fb(w, h):
        return image.Image(w, h, image.RGB565)

except ImportError:
    import image
    import sensor

    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(sensor.QVGA)
    sensor.skip_frames(time=1500)

    def get_dims():
        return sensor.width(), sensor.height()

    def snapshot():
        return sensor.snapshot()

    def alloc_fb(w, h):
        return sensor.alloc_extra_fb(w, h, sensor.RGB565)


WIDTH, HEIGHT = get_dims()
TOTAL_PIXELS = WIDTH * HEIGHT

# 背景帧与差分工作区预分配到 SDRAM，避免主循环反复分配大块内存
bg_fb = alloc_fb(WIDTH, HEIGHT)
work_fb = alloc_fb(WIDTH, HEIGHT)

# 使用固件内置的 Haar 正脸特征库（无需外置模型文件）
face_cascade = image.HaarCascade("frontalface", stages=25)

# 取初始干净背景
bg_fb.replace(snapshot())

clock = time.clock()
frame_idx = 0
motion_streak = 0
face_streak = 0
calm_streak = 0
busy_streak = 0

# 参数：连续命中帧数可抑制单帧闪烁误报
MOTION_THRESH = (32, 255)
MOTION_MIN_PIXELS = 260
MOTION_MIN_AREA = 380
MOTION_STREAK_REQ = 2
FACE_STREAK_REQ = 1
BG_BLEND_ALPHA = 242  # 保留约 94.5% 原背景，缓慢自适应光线变化
SCENE_RESET_STREAK = 250  # 若画面持续变化太久（如灯一直打开），自动重建背景

print("watch_alert.py ready ({}x{})".format(WIDTH, HEIGHT))

try:
    while True:
        clock.tick()
        img = snapshot()
        frame_idx += 1

        # 1. 人脸检测（“有人”）
        faces = img.find_features(face_cascade, threshold=0.75, scale_factor=1.25)

        # 2. 背景帧差移动物体检测（“有移动的东西”）
        work_fb.replace(img)
        work_fb.difference(bg_fb)
        gray = work_fb.to_grayscale(copy=False)
        raw_blobs = gray.find_blobs(
            [MOTION_THRESH],
            pixels_threshold=MOTION_MIN_PIXELS,
            area_threshold=MOTION_MIN_AREA,
            merge=True,
            margin=15,
        )

        # 过滤掉极小噪点，并统计有效运动块与总像素
        motion_blobs = []
        motion_pixels = 0
        for b in raw_blobs:
            motion_blobs.append(b)
            motion_pixels += b.pixels()

        # 若整帧超过 85% 突然一起跳变，往往是自动曝光大幅切换，重置背景避免整帧误报
        ae_jump = motion_pixels > int(TOTAL_PIXELS * 0.85)
        if ae_jump:
            bg_fb.replace(img)
            motion_blobs = []
            motion_pixels = 0
            motion_streak = 0

        if faces:
            face_streak += 1
        else:
            face_streak = 0

        if motion_blobs:
            motion_streak += 1
        else:
            motion_streak = 0

        person_hit = face_streak >= FACE_STREAK_REQ
        motion_hit = motion_streak >= MOTION_STREAK_REQ

        # 3. 仅在画面平静时缓慢融合更新背景；若持续变化过久则重新学习当前背景
        if not faces and not motion_blobs:
            calm_streak += 1
            busy_streak = 0
            if calm_streak >= 3:
                bg_fb.blend(img, alpha=BG_BLEND_ALPHA)
        else:
            calm_streak = 0
            busy_streak += 1
            if busy_streak >= SCENE_RESET_STREAK:
                bg_fb.replace(img)
                busy_streak = 0
                motion_streak = 0

        # 4. 在图像上绘制告警框与状态栏
        for b in motion_blobs:
            img.draw_rectangle(b.rect(), color=(255, 255, 0), thickness=2)
            img.draw_string(b.x(), max(0, b.y() - 10), "MOVE", color=(255, 255, 0), scale=1)

        for f in faces:
            img.draw_rectangle(f, color=(255, 40, 40), thickness=2)
            img.draw_string(f[0], max(0, f[1] - 12), "PERSON", color=(255, 40, 40), scale=1)

        fps = clock.fps()
        if person_hit and motion_hit:
            alert_type = "person+motion"
        elif person_hit:
            alert_type = "person"
        elif motion_hit:
            alert_type = "motion"
        else:
            alert_type = ""

        if alert_type:
            status_color = (255, 60, 60)
            status_text = "ALERT:{} FPS:{:.1f}".format(alert_type.upper(), fps)
            if led_red is not None:
                led_red.on()
            if led_green is not None:
                led_green.off()
        else:
            status_color = (0, 255, 160)
            status_text = "IDLE F:{} FPS:{:.1f}".format(frame_idx, fps)
            if led_red is not None:
                led_red.off()
            if led_green is not None:
                if frame_idx % 4 == 0:
                    led_green.on()
                else:
                    led_green.off()

        img.draw_string(4, 4, status_text, color=status_color, scale=2)
        img.flush()

        # 5. 通过串口发送结构化事件给宿主机
        if alert_type:
            payload = {
                "type": alert_type,
                "faces": len(faces),
                "motions": len(motion_blobs),
                "area": motion_pixels,
                "frame": frame_idx,
                "fps": round(fps, 1),
            }
            print("OMV_ALERT " + json.dumps(payload))
        elif frame_idx % 20 == 1:
            payload = {
                "frame": frame_idx,
                "fps": round(fps, 1),
                "mem_free": gc.mem_free(),
            }
            print("OMV_STATUS " + json.dumps(payload))

        if frame_idx % 30 == 0:
            gc.collect()
finally:
    if led_red is not None:
        led_red.off()
    if led_green is not None:
        led_green.off()
