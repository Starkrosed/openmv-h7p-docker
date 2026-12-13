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
    cam.snapshot(time=1000)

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


def _load_face_cascade():
    for path in ("/rom/haarcascade_frontalface.cascade", "frontalface"):
        try:
            return image.HaarCascade(path, stages=25)
        except Exception:
            pass
    return None


def _val(attr):
    return attr() if callable(attr) else attr


def _draw_string(img, x, y, text, **kwargs):
    try:
        img.draw_string((x, y), text, **kwargs)
    except TypeError:
        img.draw_string(x, y, text, **kwargs)


def _find_haar_faces(img, cascade):
    if cascade is None:
        return []
    try:
        return img.find_features(cascade, threshold=0.75, scale=1.25)
    except TypeError:
        return img.find_features(cascade, threshold=0.75, scale_factor=1.25)


WIDTH, HEIGHT = get_dims()
TOTAL_PIXELS = WIDTH * HEIGHT

# 背景帧与差分工作区预分配到 SDRAM，避免主循环反复分配大块内存
bg_fb = alloc_fb(WIDTH, HEIGHT)
work_fb = alloc_fb(WIDTH, HEIGHT)

# v5+ 优先使用 /rom/ 内置 AI 模型（FOMO 人脸 + MobileNet 人形预筛 + YoloLC 人形定位）
USE_ML = False
fomo_face = None
person_cls = None
yolo_person = None
face_cascade = None
person_label_idx = 1

try:
    import ml
    from ml.postprocessing.darknet import YoloLC
    from ml.postprocessing.edgeimpulse import Fomo

    fomo_face = ml.Model("/rom/fomo_face_detection.tflite", postprocess=Fomo(threshold=0.45))
    person_cls = ml.Model("/rom/person_detect.tflite")
    yolo_person = ml.Model("/rom/yolo_lc_192.tflite", postprocess=YoloLC(threshold=0.50))
    if "person" in person_cls.labels:
        person_label_idx = person_cls.labels.index("person")
    USE_ML = True
except Exception:
    face_cascade = _load_face_cascade()

# 取初始干净背景
bg_fb.replace(snapshot())

clock = time.clock()
frame_idx = 0
motion_streak = 0
face_streak = 0
person_cls_streak = 0
calm_streak = 0
busy_streak = 0
prev_yolo_hit = False

# 参数：连续命中帧数可抑制单帧闪烁误报
MOTION_THRESH = (32, 255)
MOTION_MIN_PIXELS = 260
MOTION_MIN_AREA = 380
MOTION_STREAK_REQ = 2
FACE_STREAK_REQ = 2
PERSON_CLS_VERIFY_THRESH = 0.68
PERSON_CLS_HIGH_THRESH = 0.88
BG_BLEND_ALPHA = 242  # 保留约 94.5% 原背景，缓慢自适应光线变化
SCENE_RESET_STREAK = 250  # 若画面持续变化太久（如灯一直打开），自动重建背景
DETECTOR_TAG = "AI" if USE_ML else "HAAR"

print("watch_alert.py ready ({}x{}, detector={})".format(WIDTH, HEIGHT, DETECTOR_TAG))

try:
    while True:
        clock.tick()
        img = snapshot()
        frame_idx += 1

        # 1. 背景帧差移动物体检测（“有移动的东西”）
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
            motion_pixels += _val(b.pixels)

        # 若整帧超过 85% 突然一起跳变，往往是自动曝光大幅切换，重置背景避免整帧误报
        ae_jump = motion_pixels > int(TOTAL_PIXELS * 0.85)
        if ae_jump:
            bg_fb.replace(img)
            motion_blobs = []
            motion_pixels = 0
            motion_streak = 0

        # 2. 人像 / 人脸检测（“有人”）
        face_rects = []
        yolo_rects = []
        person_score = 0.0

        if USE_ML:
            fomo_out = fomo_face.predict([img])
            for cls_i, dets in enumerate(fomo_out):
                if cls_i == 0:
                    continue
                for rect, score in dets:
                    face_rects.append((rect, score))

            cls_probs = person_cls.predict([img])[0].flatten().tolist()
            if person_label_idx < len(cls_probs):
                person_score = float(cls_probs[person_label_idx])

            if person_score >= PERSON_CLS_HIGH_THRESH:
                person_cls_streak += 1
            else:
                person_cls_streak = 0

            need_yolo = (
                person_score >= PERSON_CLS_VERIFY_THRESH
                or bool(motion_blobs)
                or (frame_idx % 12 == 1)
                or prev_yolo_hit
            )
            if need_yolo:
                yolo_out = yolo_person.predict([img])
                for dets in yolo_out:
                    for rect, score in dets:
                        yolo_rects.append((rect, score))
            prev_yolo_hit = bool(yolo_rects)
            has_person_signal = bool(face_rects) or bool(yolo_rects) or (person_cls_streak >= 2)
        else:
            for rect in _find_haar_faces(img, face_cascade):
                face_rects.append((rect, 1.0))
            has_person_signal = bool(face_rects)

        if has_person_signal:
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
        if not has_person_signal and not motion_blobs:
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
            img.draw_rectangle(_val(b.rect), color=(255, 255, 0), thickness=2)
            _draw_string(img, _val(b.x), max(0, _val(b.y) - 10), "MOVE", color=(255, 255, 0), scale=1)

        for rect, score in yolo_rects:
            img.draw_rectangle(rect, color=(255, 40, 40), thickness=2)
            _draw_string(
                img,
                rect[0],
                max(0, rect[1] - 12),
                "PERSON {}%".format(int(score * 100)),
                color=(255, 40, 40),
                scale=1,
            )

        for rect, score in face_rects:
            img.draw_rectangle(rect, color=(255, 120, 40), thickness=2)
            _draw_string(img, rect[0], max(0, rect[1] - 12), "FACE", color=(255, 120, 40), scale=1)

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
            status_text = "ALERT:{} {:.1f}fps".format(alert_type.upper(), fps)
            if led_red is not None:
                led_red.on()
            if led_green is not None:
                led_green.off()
        else:
            status_color = (0, 255, 160)
            status_text = "{} F:{} {:.1f}fps".format(DETECTOR_TAG, frame_idx, fps)
            if led_red is not None:
                led_red.off()
            if led_green is not None:
                if frame_idx % 4 == 0:
                    led_green.on()
                else:
                    led_green.off()

        _draw_string(
            img,
            4,
            4,
            status_text,
            color=status_color,
            scale=1 if len(status_text) > 19 else 2,
        )
        img.flush()

        # 5. 通过串口发送结构化事件给宿主机
        persons_count = max(len(yolo_rects), 1 if person_cls_streak >= 2 else 0)
        if alert_type:
            payload = {
                "type": alert_type,
                "faces": len(face_rects),
                "persons": persons_count,
                "person_score": round(person_score, 3),
                "motions": len(motion_blobs),
                "area": motion_pixels,
                "detector": "ml" if USE_ML else "haar",
                "frame": frame_idx,
                "fps": round(fps, 1),
            }
            print("OMV_ALERT " + json.dumps(payload))
        elif frame_idx % 20 == 1:
            payload = {
                "frame": frame_idx,
                "fps": round(fps, 1),
                "detector": "ml" if USE_ML else "haar",
                "person_score": round(person_score, 3),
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
