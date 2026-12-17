import os
from io import BytesIO
from datetime import datetime, timezone, timedelta

import requests
from flask import Flask, request, send_file
from PIL import Image, ImageDraw, ImageFont

app = Flask(__name__)

TEMPLATE_PATH = "template.jpeg"
FONT_PATH = "font.ttf"

# توقيت السعودية (UTC+3)
RIYADH_TZ = timezone(timedelta(hours=3))


def load_font(size):
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except Exception:
        return ImageFont.load_default()


@app.route("/welcome")
def welcome_card():
    avatar_url = request.args.get("avatar", "")
    username = request.args.get("name", "Member")
    member_count = request.args.get("count", "1")
    joined_ts = request.args.get("joined", "")

    # تنسيق تاريخ ووقت الانضمام بتوقيت السعودية
    try:
        dt = datetime.fromtimestamp(int(joined_ts), tz=RIYADH_TZ)
        joined_text = dt.strftime("%d/%m/%Y\n%I:%M %p")
    except Exception:
        joined_text = "Just now"

    base = Image.open(TEMPLATE_PATH).convert("RGBA")
    w, h = base.size

    # 1. وضع صورة العضو داخل الحلقة اليسرى بدقة متناهية
    if avatar_url:
        try:
            resp = requests.get(avatar_url, timeout=8)
            resp.raise_for_status()
            avatar = Image.open(BytesIO(resp.content)).convert("RGBA")

            avatar_size = int(w * 0.285)
            avatar = avatar.resize((avatar_size, avatar_size), Image.LANCZOS)

            mask = Image.new("L", (avatar_size, avatar_size), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.ellipse((0, 0, avatar_size, avatar_size), fill=255)

            cx = int(w * 0.257)
            cy = int(h * 0.455)
            base.paste(avatar, (cx - avatar_size // 2, cy - avatar_size // 2), mask)
        except Exception:
            pass

    # 2. رسم النصوص داخل الخانات الثلاث السفلية بخط عريض وواضح ومتناسق
    draw = ImageDraw.Draw(base)
    
    # حجم خط عريض وبارز لتسهيل القراءة
    font_val = load_font(int(w * 0.038))
    font_date = load_font(int(w * 0.027))

    # اسم العضو (MEMBER)
    draw.text(
        (int(w * 0.232), int(h * 0.858)),
        username[:14],
        fill="#FFFFFF",
        font=font_val,
        anchor="mm",
    )

    # رقم العضو (MEMBER NUMBER)
    draw.text(
        (int(w * 0.500), int(h * 0.858)),
        f"#{member_count}",
        fill="#FFFFFF",
        font=font_val,
        anchor="mm",
    )

    # تاريخ الانضمام (JOINED AT)
    draw.multiline_text(
        (int(w * 0.772), int(h * 0.856)),
        joined_text,
        fill="#FFFFFF",
        font=font_date,
        anchor="mm",
        align="center",
        spacing=int(h * 0.005),
    )

    # 3. حفظ وإرسال الصورة بجودة عالية مضغوطة
    base = base.convert("RGB")
    base.thumbnail((1080, 1080))
    output = BytesIO()
    base.save(output, format="JPEG", quality=90, optimize=True)
    output.seek(0)
    return send_file(output, mimetype="image/jpeg")


@app.route("/")
def home():
    return "NEBULA Welcome Card API is running."


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
