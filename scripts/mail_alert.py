#!/usr/bin/env python3
"""通过 SMTP SSL 发送带现场截图的 OpenMV 监控告警邮件。"""

from dataclasses import dataclass
from datetime import datetime
from email.header import Header
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
import os
import smtplib


DEFAULT_ENV_PATHS = (
    "/run/secrets/mail.env",
    ".env",
    os.path.expanduser("~/.config/openmv/mail.env"),
)


@dataclass
class MailConfig:
    smtp_server: str
    smtp_port: int
    sender_email: str
    auth_code: str
    receiver_email: str
    source_path: str


def _parse_dotenv(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            values[key] = val
    return values


def load_mail_config(env_file: str | None = None, to_override: str | None = None) -> MailConfig:
    """只读取发件配置与个人主收件箱（PRIMARY_RECEIVER），避免误发给其他列表。"""
    candidates = [env_file] if env_file else []
    if os.environ.get("OMV_MAIL_ENV"):
        candidates.append(os.environ["OMV_MAIL_ENV"])
    candidates.extend(DEFAULT_ENV_PATHS)

    parsed: dict[str, str] = {}
    used_path = "<environment>"
    for path in candidates:
        if path and os.path.isfile(path):
            parsed = _parse_dotenv(path)
            used_path = path
            break

    def get_val(name: str, default: str = "") -> str:
        return os.environ.get(name) or parsed.get(name) or default

    smtp_server = get_val("SMTP_SERVER", "smtp.qq.com")
    try:
        smtp_port = int(get_val("SMTP_PORT", "465"))
    except ValueError:
        smtp_port = 465

    sender_email = get_val("SENDER_EMAIL")
    auth_code = get_val("AUTH_CODE")
    receiver_email = (
        to_override
        or os.environ.get("OMV_ALERT_TO")
        or get_val("PRIMARY_RECEIVER")
        or get_val("ALERT_TO")
        or ""
    )

    if not sender_email or not auth_code:
        raise RuntimeError(
            "未找到 SENDER_EMAIL 或 AUTH_CODE（请参考 .env.example 配置 .env 或通过 OMV_MAIL_ENV 指定）"
        )
    if not receiver_email:
        raise RuntimeError("未找到收件邮箱（请在 .env 设置 PRIMARY_RECEIVER 或通过 --to / OMV_ALERT_TO 指定）")

    return MailConfig(
        smtp_server=smtp_server,
        smtp_port=smtp_port,
        sender_email=sender_email,
        auth_code=auth_code,
        receiver_email=receiver_email,
        source_path=used_path,
    )


def send_alert_email(
    cfg: MailConfig,
    alert_type: str,
    details: dict,
    image_path: str | None = None,
    subject_prefix: str = "",
) -> bool:
    """通过 QQ 邮箱 SMTP_SSL 发送含内嵌截图与附件的监控告警邮件。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    type_label_map = {
        "person": "检测到人像",
        "motion": "检测到移动物体",
        "person+motion": "检测到人像与移动物体",
        "test": "连通性测试",
    }
    label = type_label_map.get(alert_type, alert_type)
    subject = f"{subject_prefix}📷 OpenMV 监控提醒：{label}（{now_str}）"

    faces = details.get("faces", 0)
    persons = details.get("persons", 0)
    motions = details.get("motions", 0)
    area = details.get("area", 0)
    detector = details.get("detector", "")
    frame_no = details.get("frame", "-")
    fps = details.get("fps", "-")

    plain_text = (
        f"OpenMV H7 Plus 监控告警\n"
        f"时间: {now_str}\n"
        f"触发类型: {label} ({alert_type})\n"
        f"AI 检测人形数: {persons}\n"
        f"人脸数: {faces}\n"
        f"移动目标块数: {motions}\n"
        f"运动像素面积: {area}\n"
        f"帧号 / FPS: {frame_no} / {fps}" + (f" ({detector})" if detector else "") + "\n"
    )

    img_block = ""
    if image_path and os.path.isfile(image_path):
        img_block = (
            '<p style="margin-top:12px;"><strong>现场抓拍画面：</strong></p>'
            '<p><img src="cid:omv_snapshot" alt="OpenMV Snapshot" '
            'style="max-width:480px;border:1px solid #ddd;border-radius:6px;"/></p>'
        )

    html_body = f"""\
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; color: #222; line-height: 1.6;">
  <h3 style="margin:0 0 8px 0; color:#c62828;">📷 OpenMV 监控提醒：{label}</h3>
  <table style="border-collapse:collapse; font-size:14px;">
    <tr><td style="padding:4px 12px 4px 0; color:#666;">触发时间</td><td>{now_str}</td></tr>
    <tr><td style="padding:4px 12px 4px 0; color:#666;">检测类型</td><td><strong>{label}</strong> ({alert_type})</td></tr>
    <tr><td style="padding:4px 12px 4px 0; color:#666;">AI 人形 / 人脸</td><td>{persons} / {faces}</td></tr>
    <tr><td style="padding:4px 12px 4px 0; color:#666;">移动目标块</td><td>{motions}（面积 {area} px）</td></tr>
    <tr><td style="padding:4px 12px 4px 0; color:#666;">帧号 / 帧率</td><td>{frame_no} / {fps} FPS</td></tr>
  </table>
  {img_block}
</body>
</html>
"""

    msg = MIMEMultipart("related")
    msg["From"] = formataddr((Header("OpenMV 监控助手", "utf-8").encode(), cfg.sender_email))
    msg["To"] = formataddr((Header("主人", "utf-8").encode(), cfg.receiver_email))
    msg["Subject"] = Header(subject, "utf-8").encode()
    msg["Date"] = formatdate(localtime=True)
    msgid_domain = cfg.smtp_server.split(".", 1)[-1] if "." in cfg.smtp_server else None
    msg["Message-ID"] = make_msgid(domain=msgid_domain)

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_text, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    if image_path and os.path.isfile(image_path):
        with open(image_path, "rb") as img_f:
            img_data = img_f.read()
        inline_img = MIMEImage(img_data, _subtype="png")
        inline_img.add_header("Content-ID", "<omv_snapshot>")
        inline_img.add_header("Content-Disposition", "inline", filename=os.path.basename(image_path))
        msg.attach(inline_img)

    server = smtplib.SMTP_SSL(cfg.smtp_server, cfg.smtp_port, timeout=25)
    try:
        server.login(cfg.sender_email, cfg.auth_code)
        refused = server.sendmail(cfg.sender_email, [cfg.receiver_email], msg.as_string())
        if refused:
            raise RuntimeError(f"SMTP 拒收: {refused}")
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return True
