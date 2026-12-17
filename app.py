import os
from io import BytesIO
from datetime import datetime, timezone, timedelta

import requests
from flask import Flask, request, send_file
from PIL import Image, ImageDraw, ImageFont, ImageFilter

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


def draw_luxury_text(base, pos, text, font, top_color, bottom_color, glow_color, glow_radius=5):
    """رسم نص مطابق لـ Style 3: تدرّج معدني + ظل ناعم + توهج خفيف"""
    x, y = pos

    # طبقة الظل والتوهج
    glow_layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)
    # ظل داكن خفيف لإبراز الحروف
    glow_draw.text((x, y + 2), text, font=font, fill=(0, 0, 0, 210), anchor="mm")
    # توهج لوني ناعم مطابق للستايل
    glow_draw.text((x, y), text, font=font, fill=glow_color, anchor="mm")
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=glow_radius))
    base.alpha_composite(glow_layer)

    # إنشاء قناع النص للتدرّج العمودي
    bbox = ImageDraw.Draw(base).textbbox((x, y), text, font=font, anchor="mm")
    x1, y1, x2, y2 = bbox
    tw, th = max(1, x2 - x1), max(1, y2 - y1)

    mask = Image.new("L", (tw, th), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.text((x - x1, y - y1), text, font=font, fill=255, anchor="mm")

    # رسم التدرّج من الأعلى إلى الأسفل
    grad = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    grad_draw = ImageDraw.Draw(grad)
    for row in range(th):
        t = row / max(1, th - 1)
        r = int(top_color[0] * (1 - t) + bottom_color[0] * t)
        g = int(top_color[1] * (1 - t) + bottom_color[1] * t)
        b = int(top_color[2] * (1 - t) + bottom_color[2] * t)
        grad_draw.line([(0, row), (tw, row)], fill=(r, g, b, 255))

    grad.putalpha(mask)
    base.alpha_composite(grad, (x1, y1))


@app.route("/welcome")
def welcome_card():
    avatar_url = request.args.get("avatar", "")
    username = request.args.get("name", "Member")
    member_count = request.args.get("count", "1")
    joined_ts = request.args.get("joined", "")

    # تنسيق التاريخ والوقت
    try:
        dt = datetime.fromtimestamp(int(joined_ts), tz=RIYADH_TZ)
        date_str = dt.strftime("%d/%m/%Y")
        time_str = dt.strftime("%I:%M %p")
    except Exception:
        date_str = "Just now"
        time_str = ""

    base = Image.open(TEMPLATE_PATH).convert("RGBA")
    w, h = base.size

    # 1. وضع صورة العضو داخل الحلقة اليسرى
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

    # 2. أحجام الخطوط مطابقة لتناسب Style 3 (Montserrat Bold)
    name_text = username[:15]
    if len(name_text) <= 9:
        name_font_size = int(w * 0.044)
    elif len(name_text) <= 12:
        name_font_size = int(w * 0.038)
    else:
        name_font_size = int(w * 0.032)

    font_name = load_font(name_font_size)
    font_count = load_font(int(w * 0.052))
    font_date = load_font(int(w * 0.031))
    font_time = load_font(int(w * 0.028))

    # اسم العضو: أبيض ناصع -> فضي لافندر + توهج بنفسجي ناعم
    draw_luxury_text(
        base,
        (int(w * 0.232), int(h * 0.858)),
        name_text,
        font_name,
        top_color=(255, 255, 255),
        bottom_color=(218, 206, 252),
        glow_color=(162, 118, 255, 135),
        glow_radius=5,
    )

    # رقم العضو: ذهبي شامبانيا غني (مطابق لـ Style 3)
    draw_luxury_text(
        base,
        (int(w * 0.500), int(h * 0.858)),
        f"#{member_count}",
        font_count,
        top_color=(255, 245, 204),
        bottom_color=(232, 186, 86),
        glow_color=(235, 185, 75, 150),
        glow_radius=6,
    )

    # تاريخ ووقت الانضمام: أبيض فضي واضح ومتوازن بسطرين
    if time_str:
        draw_luxury_text(
            base,
            (int(w * 0.772), int(h * 0.840)),
            date_str,
            font_date,
            top_color=(255, 255, 255),
            bottom_color=(218, 224, 240),
            glow_color=(160, 180, 240, 100),
            glow_radius=4,
        )
        draw_luxury_text(
            base,
            (int(w * 0.772), int(h * 0.876)),
            time_str,
            font_time,
            top_color=(248, 248, 255),
            bottom_color=(205, 212, 232),
            glow_color=(150, 170, 230, 95),
            glow_radius=4,
        )
    else:
        draw_luxury_text(
            base,
            (int(w * 0.772), int(h * 0.858)),
            date_str,
            font_date,
            top_color=(255, 255, 255),
            bottom_color=(218, 224, 240),
            glow_color=(160, 180, 240, 100),
            glow_radius=4,
        )

    # 3. تصدير الصورة بأعلى وضوح
    base = base.convert("RGB")
    base.thumbnail((1080, 1080))
    output = BytesIO()
    base.save(output, format="JPEG", quality=94, optimize=True)
    output.seek(0)
    return send_file(output, mimetype="image/jpeg")


@app.route("/")
def home():
    return "NEBULA Welcome Card API is running."


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
