import os
import json
import re
import html
import random
import textwrap
from io import BytesIO
from datetime import datetime, timezone, timedelta

import requests
import arabic_reshaper
from bidi.algorithm import get_display
from apscheduler.schedulers.background import BackgroundScheduler
from pytz import timezone as pytz_timezone
from flask import Flask, request, send_file
from PIL import Image, ImageDraw, ImageFont, ImageFilter, features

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


def get_tier_colors(level_int: int):
    """إرجاع ألوان الفئة (برونزي / فضي / ذهبي) كـ RGB وRGBA"""
    if level_int < 10:      # الفئة البرونزية (1–9)
        return {
            "ring": (205, 127, 50, 235),
            "ring_light": (243, 193, 141, 255),
            "text_top": (255, 224, 184),
            "text_bottom": (205, 127, 50),
            "glow": (225, 145, 65, 175),
        }
    elif level_int < 20:    # الفئة الفضية (10–19)
        return {
            "ring": (148, 178, 218, 235),
            "ring_light": (226, 238, 255, 255),
            "text_top": (242, 248, 255),
            "text_bottom": (152, 176, 212),
            "glow": (110, 180, 255, 170),
        }
    else:                   # الفئة الذهبية (20+)
        return {
            "ring": (245, 185, 66, 240),
            "ring_light": (255, 234, 160, 255),
            "text_top": (255, 245, 204),
            "text_bottom": (232, 186, 86),
            "glow": (245, 185, 66, 185),
        }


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

    # 2. أحجام الخطوط مطابقة لتناسب بطاقة SAM BOT
    name_text = username[:15]
    if len(name_text) <= 10:
        name_font_size = int(w * 0.028)
    elif len(name_text) <= 13:
        name_font_size = int(w * 0.024)
    else:
        name_font_size = int(w * 0.021)

    font_name = load_font(name_font_size)
    font_count = load_font(int(w * 0.030))
    font_date = load_font(int(w * 0.023))
    font_time = load_font(int(w * 0.021))

    # اسم العضو: أبيض ناصع -> فضي لافندر + توهج بنفسجي ناعم
    draw_luxury_text(
        base,
        (int(w * 0.232), int(h * 0.858)),
        name_text,
        font_name,
        top_color=(255, 255, 255),
        bottom_color=(218, 206, 252),
        glow_color=(162, 118, 255, 135),
        glow_radius=3,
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
        glow_radius=4,
    )

    # تاريخ ووقت الانضمام: أبيض فضي واضح ومتوازن بسطرين
    if time_str:
        draw_luxury_text(
            base,
            (int(w * 0.772), int(h * 0.846)),
            date_str,
            font_date,
            top_color=(255, 255, 255),
            bottom_color=(218, 224, 240),
            glow_color=(160, 180, 240, 100),
            glow_radius=3,
        )
        draw_luxury_text(
            base,
            (int(w * 0.772), int(h * 0.871)),
            time_str,
            font_time,
            top_color=(248, 248, 255),
            bottom_color=(205, 212, 232),
            glow_color=(150, 170, 230, 95),
            glow_radius=3,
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


@app.route("/levelup")
def levelup_card():
    avatar_url = request.args.get("avatar", "")
    raw_level = request.args.get("level", "1")
    try:
        level = int(raw_level)
    except (ValueError, TypeError):
        level = 1

    tier = get_tier_colors(level)

    # دقة مضاعفة (2x) لتنعيم الحواف والتوهج ثم تصغيرها للإخراج النهائي
    SCALE = 2
    W, H = 800 * SCALE, 260 * SCALE

    # 1. خلفية كونية داكنة مع توهّج السديم (Nebula)
    base = Image.new("RGBA", (W, H), (8, 5, 18, 255))

    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-60 * SCALE, -60 * SCALE, 380 * SCALE, 360 * SCALE), fill=(124, 58, 237, 80))
    gd.ellipse((500 * SCALE, -80 * SCALE, 920 * SCALE, 340 * SCALE), fill=(139, 92, 246, 65))
    gd.ellipse((260 * SCALE, 140 * SCALE, 660 * SCALE, 320 * SCALE), fill=(37, 99, 235, 50))
    glow = glow.filter(ImageFilter.GaussianBlur(60 * SCALE))
    base = Image.alpha_composite(base, glow)

    draw = ImageDraw.Draw(base)

    # 2. إطار خارجي وداخلي مزدوج لهوية Nebula
    pad = 12 * SCALE
    draw.rounded_rectangle(
        (pad, pad, W - pad, H - pad),
        radius=26 * SCALE,
        outline=(124, 58, 237, 145),
        width=2 * SCALE,
    )
    draw.rounded_rectangle(
        (pad + 6 * SCALE, pad + 6 * SCALE, W - pad - 6 * SCALE, H - pad - 6 * SCALE),
        radius=20 * SCALE,
        outline=(167, 139, 250, 50),
        width=1 * SCALE,
    )

    # 3. دائرة الصورة الرمزية مع هالة متوهّجة بلون الفئة
    av_size = 152 * SCALE
    av_x = 56 * SCALE
    av_y = (H - av_size) // 2

    av_glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    avg = ImageDraw.Draw(av_glow)
    avg.ellipse(
        (av_x - 10 * SCALE, av_y - 10 * SCALE, av_x + av_size + 10 * SCALE, av_y + av_size + 10 * SCALE),
        outline=tier["ring"],
        width=8 * SCALE,
    )
    av_glow = av_glow.filter(ImageFilter.GaussianBlur(12 * SCALE))
    base = Image.alpha_composite(base, av_glow)

    if avatar_url:
        try:
            resp = requests.get(avatar_url, timeout=8)
            resp.raise_for_status()
            avatar = Image.open(BytesIO(resp.content)).convert("RGBA")
            avatar = avatar.resize((av_size, av_size), Image.LANCZOS)

            mask = Image.new("L", (av_size, av_size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, av_size, av_size), fill=255)
            base.paste(avatar, (av_x, av_y), mask)
        except Exception:
            pass

    draw = ImageDraw.Draw(base)
    draw.ellipse(
        (av_x - 4 * SCALE, av_y - 4 * SCALE, av_x + av_size + 4 * SCALE, av_y + av_size + 4 * SCALE),
        outline=tier["ring_light"],
        width=3 * SCALE,
    )

    # خط فاصل رأسي مضيء بين الصورة والنصوص
    sep_x = av_x + av_size + 44 * SCALE
    draw.line((sep_x, 52 * SCALE, sep_x, H - 52 * SCALE), fill=(167, 139, 250, 85), width=2 * SCALE)
    draw.line((sep_x, 82 * SCALE, sep_x, H - 82 * SCALE), fill=(147, 197, 253, 170), width=1 * SCALE)

    # 4. النصوص بالترتيب المطلوب مع خط المشروع الفاخر (Style 3)
    font_title = load_font(44 * SCALE)
    font_sub = load_font(20 * SCALE)
    font_lvl = load_font(74 * SCALE)
    font_brand = load_font(14 * SCALE)

    text_cx = sep_x + (W - pad - sep_x) // 2

    # السطر الأول: LEVEL UP!
    draw_luxury_text(
        base,
        (text_cx, 68 * SCALE),
        "LEVEL UP!",
        font_title,
        top_color=(255, 255, 255),
        bottom_color=(200, 168, 255),
        glow_color=(158, 102, 255, 165),
        glow_radius=5 * SCALE,
    )

    # السطر الثاني: YOU REACHED LEVEL
    draw_luxury_text(
        base,
        (text_cx, 118 * SCALE),
        "YOU REACHED LEVEL",
        font_sub,
        top_color=(235, 228, 255),
        bottom_color=(180, 165, 225),
        glow_color=(140, 110, 235, 110),
        glow_radius=3 * SCALE,
    )

    # السطر الثالث: رقم المستوى وحده بحجم أكبر وتدرّج بلون الفئة
    draw_luxury_text(
        base,
        (text_cx, 180 * SCALE),
        str(level),
        font_lvl,
        top_color=tier["text_top"],
        bottom_color=tier["text_bottom"],
        glow_color=tier["glow"],
        glow_radius=6 * SCALE,
    )

    # توقيع NEBULA في الزاوية السفلية
    draw = ImageDraw.Draw(base)
    draw.text((W - 44 * SCALE, H - 36 * SCALE), "NEBULA", font=font_brand, fill=(167, 139, 250, 120), anchor="rm")

    # تصغير الصورة للدقة النهائية بجودة عالية
    final = base.resize((W // SCALE, H // SCALE), Image.LANCZOS)
    output = BytesIO()
    final.save(output, format="PNG", optimize=True)
    output.seek(0)
    return send_file(output, mimetype="image/png")


def get_tier_info(level_int: int):
    """إرجاع اسم الفئة والنقاط المطلوبة للمستوى التالي"""
    if level_int < 10:
        return "BRONZE", 500
    elif level_int < 20:
        return "SILVER", 1500
    else:
        return "GOLD", 3000


@app.route("/rank")
def rank_card():
    avatar_url = request.args.get("avatar", "")
    username = request.args.get("name", "Member")
    try:
        level = int(request.args.get("level", 0))
    except (ValueError, TypeError):
        level = 0
    try:
        xp = int(request.args.get("xp", 0))
    except (ValueError, TypeError):
        xp = 0

    # تنظيف الاسم لتجنب المربعات الفارغة في خط Montserrat
    clean_name = "".join(ch for ch in username if ord(ch) < 0x10000 and ch.isprintable()).strip()
    if not clean_name:
        clean_name = "Member"
    clean_name = clean_name[:16]

    tier_name, target_xp = get_tier_info(level)
    tier = get_tier_colors(level)
    progress = max(0.0, min(1.0, xp / target_xp)) if target_xp > 0 else 0.0

    # دقة مضاعفة (2x) لتنعيم الحواف والتوهج
    SCALE = 2
    W, H = 820 * SCALE, 260 * SCALE

    # 1. خلفية كونية داكنة مع
