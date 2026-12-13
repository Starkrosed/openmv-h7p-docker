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


_ticks_ms = getattr(time, "ticks_ms", lambda: int(time.time() * 1000))
_ticks_diff = getattr(time, "ticks_diff", lambda a, b: a - b)
_sleep_ms = getattr(time, "sleep_ms", lambda ms: time.sleep(ms / 1000.0))


def _flush_frame(img, quality):
    # 使用 STM32H7 硬件 JPEG 编码控制单帧体积（默认 quality=75 约 8~12KB，比默认体积小一半以上），
    # 显著缩短 12Mbps USB Full-Speed 图传传输耗时。
    if 0 < quality < 100:
        try:
            img.compress(quality=quality)
        except Exception:
            try:
                img.to_jpeg(quality=quality, copy=False)
            except Exception:
                pass
    img.flush()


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
fomo_streak = 0
haar_streak = 0
person_cls_streak = 0
yolo_streak = 0
calm_streak = 0
busy_streak = 0

# 可由宿主机（如 omv_preview.py）注入运行时参数：
# - OMV_STREAM_QUALITY: 板端硬件 JPEG 压缩质量（10~95，默认 75）
# - OMV_PREVIEW_FAST: 实时预览模式下跳过单次 ~480ms 的 YoloLC 全身框模型，避免画面周期性卡顿
STREAM_JPEG_QUALITY = int(globals().get("OMV_STREAM_QUALITY", 75))
PREVIEW_FAST = bool(globals().get("OMV_PREVIEW_FAST", False))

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

# 视频帧与 AI 推理解耦参数：保证高帧率低延迟图传，同时分时轮转单模型推理
AI_ACTIVE_INTERVAL_MS = 180
AI_IDLE_INTERVAL_MS = 300
YOLO_INTERVAL_MS = 1800
BOX_EXPIRE_MS = 1500
YOLO_EXPIRE_MS = 2600
USB_DRAIN_MS = 20
ALERT_PRINT_INTERVAL_MS = 350
STATUS_PRINT_INTERVAL_MS = 3000

DETECTOR_TAG = "AI" if USE_ML else "HAAR"

face_rects = []
yolo_rects = []
person_score = 0.0
ai_turn = 0  # 0: fomo_face, 1: person_cls
pending_yolo = False

boot_ms = _ticks_ms()
last_ai_ms = boot_ms
last_yolo_ms = _ticks_ms() - YOLO_INTERVAL_MS
faces_updated_ms = boot_ms
yolo_updated_ms = boot_ms
last_flush_ms = _ticks_ms() - USB_DRAIN_MS
last_alert_print_ms = _ticks_ms() - ALERT_PRINT_INTERVAL_MS
last_status_print_ms = _ticks_ms() - STATUS_PRINT_INTERVAL_MS
last_alert_type = ""

print("watch_alert.py ready ({}x{}, detector={})".format(WIDTH, HEIGHT, DETECTOR_TAG))

try:
    while True:
        clock.tick()
        now_ms = _ticks_ms()

        # 1. 分时单模型 AI 推理（与高频视频输出解耦）：
        #    - 每次最多运行 1 个模型，避免 3 个模型串行叠加造成 ~630ms 画面冻结；
        #    - 推理前留出 ~20ms USB 排空窗口，避免 C 层算子阻塞上一帧的 USB 读取；
        #    - 推理结束后立刻重新 snapshot() 取最新帧叠加结果并输出，杜绝发送推理前的陈旧画面。
        need_confirm = (fomo_streak == 1) or (person_cls_streak == 1) or (haar_streak == 1)
        ai_interval = (
            AI_ACTIVE_INTERVAL_MS
            if (motion_streak > 0 or need_confirm or pending_yolo)
            else (AI_IDLE_INTERVAL_MS if calm_streak >= 6 else AI_ACTIVE_INTERVAL_MS)
        )
        if _ticks_diff(now_ms, last_ai_ms) >= ai_interval:
            since_flush = _ticks_diff(now_ms, last_flush_ms)
            if 0 <= since_flush < USB_DRAIN_MS:
                _sleep_ms(USB_DRAIN_MS - since_flush)

            ai_img = snapshot()
            if USE_ML:
                if pending_yolo and not PREVIEW_FAST:
                    pending_yolo = False
                    new_yolo = []
                    for dets in yolo_person.predict([ai_img]):
                        for rect, score in dets:
                            new_yolo.append((rect, score))
                    yolo_rects = new_yolo
                    yolo_updated_ms = _ticks_ms()
                    last_yolo_ms = yolo_updated_ms
                    yolo_streak = yolo_streak + 1 if yolo_rects else 0
                else:
                    pending_yolo = False
                    # 若某一路刚出现首次命中，优先复核同一模型以快速完成连续 2 次确认
                    if fomo_streak == 1:
                        run_fomo = True
                    elif person_cls_streak == 1:
                        run_fomo = False
                    else:
                        run_fomo = (ai_turn == 0)
                        ai_turn ^= 1

                    if run_fomo:
                        new_faces = []
                        for cls_i, dets in enumerate(fomo_face.predict([ai_img])):
                            if cls_i == 0:
                                continue
                            for rect, score in dets:
                                new_faces.append((rect, score))
                        face_rects = new_faces
                        faces_updated_ms = _ticks_ms()
                        fomo_streak = fomo_streak + 1 if face_rects else 0
                    else:
                        cls_probs = person_cls.predict([ai_img])[0].flatten().tolist()
                        if person_label_idx < len(cls_probs):
                            person_score = float(cls_probs[person_label_idx])
                        else:
                            person_score = 0.0

                        if person_score >= PERSON_CLS_HIGH_THRESH:
                            person_cls_streak += 1
                        else:
                            person_cls_streak = 0

                        if person_score < 0.45:
                            yolo_rects = []
                            yolo_streak = 0
                        elif (
                            not PREVIEW_FAST
                            and person_score >= PERSON_CLS_VERIFY_THRESH
                            and not face_rects
                            and _ticks_diff(_ticks_ms(), last_yolo_ms) >= YOLO_INTERVAL_MS
                        ):
                            pending_yolo = True
            else:
                new_faces = []
                for rect in _find_haar_faces(ai_img, face_cascade):
                    new_faces.append((rect, 1.0))
                face_rects = new_faces
                faces_updated_ms = _ticks_ms()
                haar_streak = haar_streak + 1 if face_rects else 0

            last_ai_ms = _ticks_ms()

        # 2. 采集最新实时帧并执行轻量背景帧差移动检测（~11ms，每帧实时响应）
        img = snapshot()
        now_ms = _ticks_ms()
        frame_idx += 1

        if face_rects and _ticks_diff(now_ms, faces_updated_ms) > BOX_EXPIRE_MS:
            face_rects = []
        if yolo_rects and _ticks_diff(now_ms, yolo_updated_ms) > YOLO_EXPIRE_MS:
            yolo_rects = []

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

        if motion_blobs:
            motion_streak += 1
        else:
            motion_streak = 0

        if USE_ML:
            has_person_signal = bool(face_rects) or bool(yolo_rects) or (person_cls_streak >= 2)
            person_hit = (
                (fomo_streak >= FACE_STREAK_REQ)
                or (person_cls_streak >= 2)
                or (yolo_streak >= 1)
            )
        else:
            has_person_signal = bool(face_rects)
            person_hit = haar_streak >= FACE_STREAK_REQ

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

        # 4. 在最新实时帧上绘制告警框与状态栏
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
                if frame_idx % 8 == 0:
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
        _flush_frame(img, STREAM_JPEG_QUALITY)
        last_flush_ms = _ticks_ms()

        # 5. 通过串口发送结构化事件给宿主机（新告警立即触发，持续期间按固定间隔节流避免高频刷屏）
        persons_count = max(len(yolo_rects), 1 if (person_cls_streak >= 2 or len(face_rects) > 0) else 0)
        if alert_type:
            if (
                alert_type != last_alert_type
                or _ticks_diff(last_flush_ms, last_alert_print_ms) >= ALERT_PRINT_INTERVAL_MS
            ):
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
                last_alert_print_ms = last_flush_ms
                last_alert_type = alert_type
        else:
            last_alert_type = ""
            if _ticks_diff(last_flush_ms, last_status_print_ms) >= STATUS_PRINT_INTERVAL_MS:
                payload = {
                    "frame": frame_idx,
                    "fps": round(fps, 1),
                    "detector": "ml" if USE_ML else "haar",
                    "person_score": round(person_score, 3),
                    "mem_free": gc.mem_free(),
                }
                print("OMV_STATUS " + json.dumps(payload))
                last_status_print_ms = last_flush_ms

        if frame_idx % 90 == 0:
            gc.collect()
finally:
    if led_red is not None:
        led_red.off()
    if led_green is not None:
        led_green.off()
