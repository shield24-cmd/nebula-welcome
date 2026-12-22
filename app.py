import os
import json
import re
import html
import random
import textwrap
import time
from functools import lru_cache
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

@app.route("/health")
def health():
    return "ok", 200
    
TEMPLATE_PATH = "template.jpeg"
FONT_PATH = "font.ttf"

# توقيت السعودية (UTC+3)
RIYADH_TZ = timezone(timedelta(hours=3))

# جلسة HTTP مشتركة لتسريع تحميل صور الأعضاء من ديسكورد
HTTP_SESSION = requests.Session()

# تحميل القالب وتجهيز أبعاده وقناع الدائرة مرة واحدة عند الإقلاع
_raw_tpl = Image.open(TEMPLATE_PATH).convert("RGBA")
_raw_tpl.thumbnail((1080, 1080), Image.LANCZOS)
WELCOME_TEMPLATE = _raw_tpl
WELCOME_W, WELCOME_H = WELCOME_TEMPLATE.size

AVATAR_SIZE = int(WELCOME_W * 0.285)
AVATAR_POS = (
    int(WELCOME_W * 0.257) - AVATAR_SIZE // 2,
    int(WELCOME_H * 0.455) - AVATAR_SIZE // 2,
)
AVATAR_MASK = Image.new("L", (AVATAR_SIZE, AVATAR_SIZE), 0)
ImageDraw.Draw(AVATAR_MASK).ellipse((0, 0, AVATAR_SIZE, AVATAR_SIZE), fill=255)


@lru_cache(maxsize=64)
def load_font(size):
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except Exception:
        return ImageFont.load_default()


def draw_luxury_text(base, pos, text, font, top_color, bottom_color, glow_color, glow_radius=5):
    """رسم نص مطابق لـ Style 3 بسرعة أعلى عبر اقتصاص منطقة التوهج فقط"""
    x, y = pos
    draw = ImageDraw.Draw(base)
    bbox = draw.textbbox((x, y), text, font=font, anchor="mm")
    x1, y1, x2, y2 = bbox
    tw, th = max(1, x2 - x1), max(1, y2 - y1)

    # طبقة الظل والتوهج على منطقة النص فقط بدلاً من الصورة كاملة
    pad = max(8, int(glow_radius * 3) + 4)
    gx1 = max(0, x1 - pad)
    gy1 = max(0, y1 - pad)
    gx2 = min(base.width, x2 + pad)
    gy2 = min(base.height, y2 + pad)

    glow_layer = Image.new("RGBA", (gx2 - gx1, gy2 - gy1), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)
    lx, ly = x - gx1, y - gy1
    glow_draw.text((lx, ly + 2), text, font=font, fill=(0, 0, 0, 210), anchor="mm")
    glow_draw.text((lx, ly), text, font=font, fill=glow_color, anchor="mm")
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=glow_radius))
    base.alpha_composite(glow_layer, (gx1, gy1))

    # إنشاء قناع النص للتدرّج العمودي
    mask = Image.new("L", (tw, th), 0)
    ImageDraw.Draw(mask).text((x - x1, y - y1), text, font=font, fill=255, anchor="mm")

    # رسم التدرّج من الأعلى إلى الأسفل
    grad = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    grad_draw = ImageDraw.Draw(grad)
    denom = max(1, th - 1)
    for row in range(th):
        t = row / denom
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
    t0 = time.perf_counter()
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

    base = WELCOME_TEMPLATE.copy()
    w, h = WELCOME_W, WELCOME_H

    # 1. وضع صورة العضو داخل الحلقة اليسرى
    if avatar_url:
        try:
            resp = HTTP_SESSION.get(avatar_url, timeout=5)
            resp.raise_for_status()
            avatar = Image.open(BytesIO(resp.content)).convert("RGBA")
            avatar = avatar.resize((AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)
            base.paste(avatar, AVATAR_POS, AVATAR_MASK)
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

    # 3. تصدير الصورة بسرعة عالية مع وضوح ممتاز
    output = BytesIO()
    base.convert("RGB").save(output, format="JPEG", quality=88)
    output.seek(0)
    print(f"[Welcome] generated in {time.perf_counter() - t0:.2f}s")
    return send_file(output, mimetype="image/jpeg")


# تجهيز خلفية بطاقة /levelup الثابتة مرة واحدة عند الإقلاع
_LEVELUP_SCALE = 2
_LEVELUP_W, _LEVELUP_H = 800 * _LEVELUP_SCALE, 260 * _LEVELUP_SCALE


def _build_levelup_base():
    S, W, H = _LEVELUP_SCALE, _LEVELUP_W, _LEVELUP_H
    base = Image.new("RGBA", (W, H), (8, 5, 18, 255))

    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-60 * S, -60 * S, 380 * S, 360 * S), fill=(124, 58, 237, 80))
    gd.ellipse((500 * S, -80 * S, 920 * S, 340 * S), fill=(139, 92, 246, 65))
    gd.ellipse((260 * S, 140 * S, 660 * S, 320 * S), fill=(37, 99, 235, 50))
    glow = glow.filter(ImageFilter.GaussianBlur(60 * S))
    base = Image.alpha_composite(base, glow)

    draw = ImageDraw.Draw(base)
    pad = 12 * S
    draw.rounded_rectangle(
        (pad, pad, W - pad, H - pad),
        radius=26 * S,
        outline=(124, 58, 237, 145),
        width=2 * S,
    )
    draw.rounded_rectangle(
        (pad + 6 * S, pad + 6 * S, W - pad - 6 * S, H - pad - 6 * S),
        radius=20 * S,
        outline=(167, 139, 250, 50),
        width=1 * S,
    )

    av_size = 152 * S
    av_x = 56 * S
    sep_x = av_x + av_size + 44 * S
    draw.line((sep_x, 52 * S, sep_x, H - 52 * S), fill=(167, 139, 250, 85), width=2 * S)
    draw.line((sep_x, 82 * S, sep_x, H - 82 * S), fill=(147, 197, 253, 170), width=1 * S)
    return base


LEVELUP_BASE = _build_levelup_base()


@app.route("/levelup")
def levelup_card():
    t0 = time.perf_counter()
    avatar_url = request.args.get("avatar", "")
    raw_level = request.args.get("level", "1")
    try:
        level = int(raw_level)
    except (ValueError, TypeError):
        level = 1

    tier = get_tier_colors(level)

    SCALE = _LEVELUP_SCALE
    W, H = _LEVELUP_W, _LEVELUP_H
    base = LEVELUP_BASE.copy()

    # دائرة الصورة الرمزية مع هالة مقصوصة حول الدائرة فقط
    av_size = 152 * SCALE
    av_x = 56 * SCALE
    av_y = (H - av_size) // 2

    gpad = 40 * SCALE
    gx1, gy1 = max(0, av_x - gpad), max(0, av_y - gpad)
    gx2, gy2 = min(W, av_x + av_size + gpad), min(H, av_y + av_size + gpad)
    av_glow = Image.new("RGBA", (gx2 - gx1, gy2 - gy1), (0, 0, 0, 0))
    avg = ImageDraw.Draw(av_glow)
    lx, ly = av_x - gx1, av_y - gy1
    avg.ellipse(
        (lx - 10 * SCALE, ly - 10 * SCALE, lx + av_size + 10 * SCALE, ly + av_size + 10 * SCALE),
        outline=tier["ring"],
        width=8 * SCALE,
    )
    av_glow = av_glow.filter(ImageFilter.GaussianBlur(12 * SCALE))
    base.alpha_composite(av_glow, (gx1, gy1))

    if avatar_url:
        try:
            resp = HTTP_SESSION.get(avatar_url, timeout=5)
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

    pad = 12 * SCALE
    sep_x = av_x + av_size + 44 * SCALE
    font_title = load_font(44 * SCALE)
    font_sub = load_font(20 * SCALE)
    font_lvl = load_font(74 * SCALE)
    font_brand = load_font(14 * SCALE)

    text_cx = sep_x + (W - pad - sep_x) // 2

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

    draw = ImageDraw.Draw(base)
    draw.text((W - 44 * SCALE, H - 36 * SCALE), "NEBULA", font=font_brand, fill=(167, 139, 250, 120), anchor="rm")

    final = base.resize((W // SCALE, H // SCALE), Image.LANCZOS)
    output = BytesIO()
    final.save(output, format="PNG")
    output.seek(0)
    print(f"[LevelUp] generated in {time.perf_counter() - t0:.2f}s")
    return send_file(output, mimetype="image/png")


def get_tier_info(level_int: int):
    """إرجاع اسم الفئة والنقاط المطلوبة للمستوى التالي"""
    if level_int < 10:
        return "BRONZE", 500
    elif level_int < 20:
        return "SILVER", 1500
    else:
        return "GOLD", 3000


# تجهيز خلفية بطاقة /rank الثابتة مرة واحدة عند الإقلاع
_RANK_SCALE = 2
_RANK_W, _RANK_H = 820 * _RANK_SCALE, 260 * _RANK_SCALE


def _build_rank_base():
    S, W, H = _RANK_SCALE, _RANK_W, _RANK_H
    base = Image.new("RGBA", (W, H), (8, 5, 18, 255))

    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-60 * S, -60 * S, 380 * S, 360 * S), fill=(124, 58, 237, 80))
    gd.ellipse((520 * S, -80 * S, 940 * S, 340 * S), fill=(139, 92, 246, 65))
    gd.ellipse((260 * S, 140 * S, 680 * S, 320 * S), fill=(37, 99, 235, 50))
    glow = glow.filter(ImageFilter.GaussianBlur(60 * S))
    base = Image.alpha_composite(base, glow)

    draw = ImageDraw.Draw(base)
    pad = 12 * S
    draw.rounded_rectangle(
        (pad, pad, W - pad, H - pad),
        radius=26 * S,
        outline=(124, 58, 237, 145),
        width=2 * S,
    )
    draw.rounded_rectangle(
        (pad + 6 * S, pad + 6 * S, W - pad - 6 * S, H - pad - 6 * S),
        radius=20 * S,
        outline=(167, 139, 250, 50),
        width=1 * S,
    )

    av_size = 150 * S
    av_x = 52 * S
    sep_x = av_x + av_size + 38 * S
    draw.line((sep_x, 52 * S, sep_x, H - 52 * S), fill=(167, 139, 250, 85), width=2 * S)
    draw.line((sep_x, 82 * S, sep_x, H - 82 * S), fill=(147, 197, 253, 170), width=1 * S)
    return base


RANK_BASE = _build_rank_base()


@app.route("/rank")
def rank_card():
    t0 = time.perf_counter()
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

    clean_name = "".join(ch for ch in username if ord(ch) < 0x10000 and ch.isprintable()).strip()
    if not clean_name:
        clean_name = "Member"
    clean_name = clean_name[:16]

    tier_name, target_xp = get_tier_info(level)
    tier = get_tier_colors(level)
    progress = max(0.0, min(1.0, xp / target_xp)) if target_xp > 0 else 0.0

    SCALE = _RANK_SCALE
    W, H = _RANK_W, _RANK_H
    base = RANK_BASE.copy()

    # الصورة الرمزية مع هالة مقصوصة حول الدائرة فقط
    av_size = 150 * SCALE
    av_x = 52 * SCALE
    av_y = (H - av_size) // 2

    gpad = 40 * SCALE
    gx1, gy1 = max(0, av_x - gpad), max(0, av_y - gpad)
    gx2, gy2 = min(W, av_x + av_size + gpad), min(H, av_y + av_size + gpad)
    av_glow = Image.new("RGBA", (gx2 - gx1, gy2 - gy1), (0, 0, 0, 0))
    avg = ImageDraw.Draw(av_glow)
    lx, ly = av_x - gx1, av_y - gy1
    avg.ellipse(
        (lx - 10 * SCALE, ly - 10 * SCALE, lx + av_size + 10 * SCALE, ly + av_size + 10 * SCALE),
        outline=tier["ring"],
        width=8 * SCALE,
    )
    av_glow = av_glow.filter(ImageFilter.GaussianBlur(12 * SCALE))
    base.alpha_composite(av_glow, (gx1, gy1))

    if avatar_url:
        try:
            resp = HTTP_SESSION.get(avatar_url, timeout=5)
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

    sep_x = av_x + av_size + 38 * SCALE
    content_left = sep_x + 36 * SCALE
    content_right = W - 46 * SCALE
    bar_w = content_right - content_left

    font_name = load_font(32 * SCALE)
    font_tier = load_font(15 * SCALE)
    font_lvl_label = load_font(16 * SCALE)
    font_lvl_num = load_font(42 * SCALE)
    font_xp = load_font(17 * SCALE)
    font_brand = load_font(13 * SCALE)

    draw_luxury_text(
        base,
        (int(content_left + draw.textlength(clean_name, font=font_name) // 2), 82 * SCALE),
        clean_name,
        font_name,
        top_color=(255, 255, 255),
        bottom_color=(214, 200, 255),
        glow_color=(158, 102, 255, 135),
        glow_radius=4 * SCALE,
    )

    draw = ImageDraw.Draw(base)
    draw.text(
        (content_left + 2 * SCALE, 120 * SCALE),
        f"{tier_name} TIER",
        font=font_tier,
        fill=tier["ring_light"],
        anchor="lm",
    )

    lvl_str = str(level)
    lvl_num_w = int(draw.textlength(lvl_str, font=font_lvl_num))
    lvl_x = content_right - (lvl_num_w // 2)
    draw_luxury_text(
        base,
        (lvl_x, 86 * SCALE),
        lvl_str,
        font_lvl_num,
        top_color=tier["text_top"],
        bottom_color=tier["text_bottom"],
        glow_color=tier["glow"],
        glow_radius=5 * SCALE,
    )
    draw = ImageDraw.Draw(base)
    draw.text(
        (content_right - lvl_num_w - 12 * SCALE, 96 * SCALE),
        "LEVEL",
        font=font_lvl_label,
        fill=(185, 175, 225, 220),
        anchor="rm",
    )

    # شريط تقدّم النقاط مع توهج مقصوص حول الشريط فقط
    bar_h = 22 * SCALE
    bar_y1 = 158 * SCALE
    bar_y2 = bar_y1 + bar_h
    bar_r = bar_h // 2

    draw.rounded_rectangle(
        (content_left, bar_y1, content_right, bar_y2),
        radius=bar_r,
        fill=(28, 22, 50, 220),
        outline=(167, 139, 250, 75),
        width=1 * SCALE,
    )

    fill_w = int(bar_w * progress)
    if fill_w > 0:
        fill_w = max(fill_w, bar_h)
        bpad = 22 * SCALE
        bx1, by1 = max(0, content_left - bpad), max(0, bar_y1 - bpad)
        bx2, by2 = min(W, content_left + fill_w + bpad), min(H, bar_y2 + bpad)
        bar_glow = Image.new("RGBA", (bx2 - bx1, by2 - by1), (0, 0, 0, 0))
        bgd = ImageDraw.Draw(bar_glow)
        bgd.rounded_rectangle(
            (content_left - bx1, bar_y1 - by1, content_left + fill_w - bx1, bar_y2 - by1),
            radius=bar_r,
            fill=tier["ring"],
        )
        bar_glow = bar_glow.filter(ImageFilter.GaussianBlur(7 * SCALE))
        base.alpha_composite(bar_glow, (bx1, by1))

        draw = ImageDraw.Draw(base)
        draw.rounded_rectangle(
            (content_left, bar_y1, content_left + fill_w, bar_y2),
            radius=bar_r,
            fill=tier["ring_light"],
        )

    xp_text = f"{xp:,} / {target_xp:,} XP"
    pct_text = f"{int(progress * 100)}%"
    draw.text((content_left, bar_y2 + 22 * SCALE), xp_text, font=font_xp, fill=(220, 212, 245, 235), anchor="lm")
    draw.text((content_right, bar_y2 + 22 * SCALE), pct_text, font=font_xp, fill=tier["ring_light"], anchor="rm")
    draw.text((content_right, H - 30 * SCALE), "NEBULA", font=font_brand, fill=(167, 139, 250, 110), anchor="rm")

    final = base.resize((W // SCALE, H // SCALE), Image.LANCZOS)
    output = BytesIO()
    final.save(output, format="PNG")
    output.seek(0)
    print(f"[Rank] generated in {time.perf_counter() - t0:.2f}s")
    return send_file(output, mimetype="image/png")


@app.route("/")
def home():
    return "NEBULA Welcome Card API is running."


# --- إعدادات البانر الفلسفي اليومي ---
PHILOSOPHY_WEBHOOK_URL = os.environ.get("PHILOSOPHY_WEBHOOK_URL")

PHILOSOPHY_QUOTES = [
    # الصباح (7:00 صباحاً)
    {"time": "morning", "text": "سعادةُ حياتِك تعتمدُ على جودةِ أفكارِك", "author": "ماركوس أوريليوس"},
    {"time": "morning", "text": "العقبةُ في الطريقِ تصبح هي الطريق", "author": "ماركوس أوريليوس"},
    {"time": "morning", "text": "الصباحُ فرصةٌ جديدة لتكونَ سيدَ نفسك لا عبدَ عاداتِك", "author": "سينيكا"},
    {"time": "morning", "text": "نحن نصبح ما نفكّر فيه معظم الوقت", "author": "إبيكتيتوس"},
    {"time": "morning", "text": "ابدأ من حيث أنت، واستخدم ما تملك، وافعل ما تستطيع", "author": "آرثر آش"},
    {"time": "morning", "text": "الجهلُ يدَّعي المعرفة، والحكمةُ تسأل وتتأمَّل", "author": "سقراط"},

    # المساء (7:00 مساءً)
    {"time": "evening", "text": "الحياة لا تُفهم إلا بالنظر إلى الوراء، لكنها تُعاش بالنظر إلى الأمام", "author": "سورين كيركغور"},
    {"time": "evening", "text": "مَن عرف نفسه، كفاه ذلك عن تتبّع آراء الآخرين", "author": "سقراط"},
    {"time": "evening", "text": "الصمتُ أحياناً هو أبلغُ إجابةٍ أمام صخب العالم", "author": "سينيكا"},
    {"time": "evening", "text": "الحياةُ التي لا تخضع للتأمل والتمحيص، لا تستحق العيش", "author": "سقراط"},
    {"time": "evening", "text": "أن تعيش هو أن تتألم، وأن تنجو هو أن تجد معنى في هذا الألم", "author": "فريدريش نيتشه"},
    {"time": "evening", "text": "الوحدةُ ليست عزلة، بل هي مساحةٌ لاكتشاف الذات", "author": "أرتور شوبنهاور"},
]


def format_arabic_text(text):
    return get_display(arabic_reshaper.reshape(text))


# تحميل أصول البانر الفلسفي مرة واحدة عند الإقلاع
ARABIC_FONT_PATH = "arabic_font.ttf"
try:
    with open("quotes.json", "r", encoding="utf-8") as _f:
        ALL_QUOTES = json.load(_f)
except Exception:
    ALL_QUOTES = []

try:
    PHILOSOPHY_BG = Image.open("philosophy_bg.jpeg").convert("RGBA")
except Exception:
    PHILOSOPHY_BG = None


@lru_cache(maxsize=16)
def load_arabic_font(size):
    return ImageFont.truetype(ARABIC_FONT_PATH, size)


def generate_and_send_quote(period):
    if not PHILOSOPHY_WEBHOOK_URL:
        print("[Error] PHILOSOPHY_WEBHOOK_URL not set!")
        return
    today_str = datetime.now(RIYADH_TZ).strftime("%Y-%m-%d")
    lock_file = f"/tmp/quote_sent_{period}_{today_str}.lock"
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        print(f"[Info] {period} quote for {today_str} already sent, skipping.")
        return
    try:
        quotes_source = ALL_QUOTES
        if not quotes_source:
            with open("quotes.json", "r", encoding="utf-8") as f:
                quotes_source = json.load(f)

        day_of_year = datetime.now(RIYADH_TZ).timetuple().tm_yday
        slot = 0 if period == "morning" else 1
        chosen = quotes_source[(day_of_year * 2 + slot) % len(quotes_source)]

        img = PHILOSOPHY_BG.copy() if PHILOSOPHY_BG is not None else Image.open("philosophy_bg.jpeg").convert("RGBA")
        draw = ImageDraw.Draw(img)

        quote_size = max(46, int(img.width * 0.042))
        author_size = max(38, int(img.width * 0.035))

        quote_font = load_arabic_font(quote_size)
        author_font = load_arabic_font(author_size)

        center_x = img.width // 2
        center_y = int(img.height * 0.42)

        use_raqm = features.check("raqm")
        draw_dir = "rtl" if use_raqm else "ltr"

        # تقسيم المقولة إلى سطرين متناسقين
        wrapped_lines = textwrap.wrap(chosen["text"], width=45)
        line_spacing = int(quote_size * 0.5)

        prepared_lines = []
        line_heights = []
        for line in wrapped_lines:
            display_line = line if use_raqm else format_arabic_text(line)
            bbox = draw.textbbox((0, 0), display_line, font=quote_font, direction=draw_dir)
            prepared_lines.append((display_line, bbox[2] - bbox[0], bbox[3] - bbox[1]))
            line_heights.append(bbox[3] - bbox[1])

        total_height = sum(line_heights) + line_spacing * (len(prepared_lines) - 1)
        current_y = center_y - total_height // 2

        # رسم كل سطر مع ظل خفيف
        for display_line, w, h in prepared_lines:
            x = center_x - w // 2
            draw.text((x + 2, current_y + 2), display_line, fill=(0, 0, 0, 180), font=quote_font, direction=draw_dir)
            draw.text((x, current_y), display_line, fill=(255, 255, 255, 255), font=quote_font, direction=draw_dir)
            current_y += h + line_spacing

        # رسم اسم القائل
        raw_author = f"— {chosen['author']}"
        display_author = raw_author if use_raqm else format_arabic_text(raw_author)
        author_bbox = draw.textbbox((0, 0), display_author, font=author_font, direction=draw_dir)
        author_w = author_bbox[2] - author_bbox[0]
        author_x = center_x - author_w // 2
        author_y = int(img.height * 0.67)

        draw.text((author_x + 3, author_y + 3), display_author, fill=(0, 0, 0, 220), font=author_font, direction=draw_dir)
        draw.text((author_x, author_y), display_author, fill=(242, 214, 140, 255), font=author_font, direction=draw_dir)

        output = BytesIO()
        img.convert("RGB").save(output, format="PNG")
        output.seek(0)

        title_emoji = "✨ **حكمة الصباح**" if period == "morning" else "🌌 **تأملات المساء**"
        files = {"file": ("daily_quote.png", output, "image/png")}
        data = {"content": f"{title_emoji} | من حِكَم الفلاسفة في سيرفر **السدم**:"}
        response = HTTP_SESSION.post(PHILOSOPHY_WEBHOOK_URL, data=data, files=files, timeout=15)

        print(f"[Success] Sent {period} quote (raqm={use_raqm}): {response.status_code}")
    except Exception as e:
        print(f"[Error] Failed to generate/send quote: {e}")

@app.route("/test-philosophy")
def test_philosophy():
    generate_and_send_quote("evening")
    return "تم إرسال مقولة تجريبية إلى قناة الفلسفة!"


@app.route("/send-morning")
def send_morning():
    generate_and_send_quote("morning")
    return "Morning quote sent!"


@app.route("/send-evening")
def send_evening():
    generate_and_send_quote("evening")
    return "Evening quote sent!"


# --- إعدادات صورة اليوم الفلكية (NASA APOD) ---
APOD_WEBHOOK_URL = os.environ.get("APOD_WEBHOOK_URL", "")
NASA_API_KEY = os.environ.get("NASA_API_KEY", "DEMO_KEY")


def fetch_apod_from_webpage():
    headers = {"User-Agent": "Mozilla/5.0"}
    page = requests.get("https://science.nasa.gov/apod/", headers=headers, timeout=20)
    page.raise_for_status()
    text = page.text

    # استخراج المحتوى الرئيسي فقط (تجاهل القائمة العلوية والفوتر)
    main_match = re.search(r"<main[^>]*>(.*?)</main>", text, re.DOTALL | re.IGNORECASE)
    main_html = main_match.group(1) if main_match else text
    clean = re.sub(r"<(script|style|header|nav)[^>]*>.*?</\1>", "", main_html, flags=re.DOTALL | re.IGNORECASE)

    # العنوان: نتجاهل العنوان العام "Astronomy Picture of the Day"
    title_en = "Astronomy Picture of the Day"
    headings = re.findall(r"<h[1-4][^>]*>(.*?)</h[1-4]>", clean, flags=re.DOTALL | re.IGNORECASE)
    for h in headings:
        cleaned_h = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", h)).split())
        if cleaned_h and "astronomy picture of the day" not in cleaned_h.lower():
            title_en = cleaned_h
            break

    # الصورة: أول صورة فعلية داخل المحتوى الرئيسي (مع فك ترميز &amp;)
    media_type = "image"
    media_url = ""
    imgs = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', clean, re.IGNORECASE)
    for src in imgs:
        low = src.lower()
        if any(skip in low for skip in ["svg", "logo", "icon", "badge"]):
            continue
        media_url = html.unescape(src)
        break

    # إذا لم توجد صورة، نبحث عن فيديو يوتيوب أو فيميو فقط
    if not media_url:
        iframes = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', clean, re.IGNORECASE)
        for src in iframes:
            if any(v in src.lower() for v in ["youtube.com", "youtu.be", "vimeo.com"]):
                media_type = "video"
                media_url = html.unescape(src)
                break

    # الشرح: الفقرة التي تبدأ بكلمة Explanation:
    explanation_en = ""
    paras = re.findall(r"<p[^>]*>(.*?)</p>", clean, flags=re.DOTALL | re.IGNORECASE)
    for p in paras:
        cleaned_p = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", p)).split())
        if cleaned_p.lower().startswith("explanation:"):
            explanation_en = re.sub(r"^explanation\s*:\s*", "", cleaned_p, flags=re.IGNORECASE).strip()
            break

    return {
        "title": title_en,
        "explanation": explanation_en,
        "media_type": media_type,
        "url": media_url,
        "date": datetime.now(RIYADH_TZ).strftime("%Y-%m-%d"),
        "copyright": "NASA / APOD"
    }

_last_sent_apod_date = None
def send_nasa_apod():
    if not APOD_WEBHOOK_URL:
        return "APOD_WEBHOOK_URL not set!", 500

    try:
        from deep_translator import GoogleTranslator
        translator = GoogleTranslator(source="en", target="ar")

        # محاولة السحب من API ناسا أولاً، ثم التحويل للصفحة الرسمية عند التعطل
        try:
            resp = requests.get(
                "https://api.nasa.gov/planetary/apod",
                params={"api_key": NASA_API_KEY},
                timeout=12
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as api_err:
            print(f"[Info] NASA API unavailable, using official webpage fallback: {type(api_err).__name__}")
            data = fetch_apod_from_webpage()

        title_en = data.get("title", "Astronomy Picture of the Day")
        explanation_en = data.get("explanation", "")
        media_type = data.get("media_type", "image")
        media_url = data.get("url") or data.get("hdurl", "")
        date_str = data.get("date", "")
        lock_file = f"/tmp/apod_sent_{date_str}.lock"
        if date_str:
            try:
                # حجز التاريخ ذرياً قبل الترجمة لمنع أي طلب متزامن أو آخر worker
                fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            except FileExistsError:
                print(f"[Info] APOD for {date_str} already sent or in progress, skipping.")
                return f"Already sent APOD for {date_str}", 200
        credit = data.get("copyright", "NASA / APOD").strip()

        def translate_en_to_ar_pair(title, explanation):
            gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
            if not gemini_key:
                return "", ""

            headers = {
                "x-goog-api-key": gemini_key,
                "Content-Type": "application/json",
            }
            try:
                models_resp = requests.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers=headers,
                    timeout=10,
                )
                models_resp.raise_for_status()
                models = models_resp.json().get("models", [])

                skip_words = ("tts", "image", "audio", "embedding", "live", "aqa", "imagen", "veo", "robotics", "transcribe")
                candidates = []
                for m in models:
                    if "generateContent" in m.get("supportedGenerationMethods", []):
                        name = m.get("name", "")
                        if not any(w in name.lower() for w in skip_words):
                            candidates.append(name)

                # إعطاء الأولوية لنماذج flash الأحدث
                candidates.sort(key=lambda n: (0 if "flash" in n.lower() else 1, n))

                prompt = (
                    "ترجم العنوان والشرح الفلكي التالي إلى العربية الفصحى بدقة وبدون أي مقدمات.\n"
                    "اجعل العنوان في السطر الأول فقط، ثم سطر فارغ، ثم الشرح:\n\n"
                    f"TITLE: {title}\n\nEXPLANATION: {explanation}"
                )

                for model_name in candidates[:3]:
                    try:
                        r = requests.post(
                            f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent",
                            headers=headers,
                            json={"contents": [{"parts": [{"text": prompt}]}]},
                            timeout=18,
                        )
                        if r.status_code in (429, 503):
                            print(f"[Warn] {model_name} returned {r.status_code}, trying next...")
                            continue
                        r.raise_for_status()
                        full_ar = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                        parts = full_ar.split("\n", 1)
                        t_ar = parts[0].strip()
                        e_ar = parts[1].strip() if len(parts) > 1 else ""
                        return t_ar, e_ar
                    except Exception as m_err:
                        print(f"[Warn] {model_name} failed: {type(m_err).__name__}: {m_err}")
            except Exception as g_err:
                print(f"[Warn] Gemini models fetch failed: {type(g_err).__name__}: {g_err}")

            return "", ""

        title_ar, explanation_ar = translate_en_to_ar_pair(title_en, explanation_en[:3500])
        if not title_ar:
            title_ar = "صورة اليوم الفلكية"
        if not explanation_ar:
            explanation_ar = explanation_en[:1500]
        embed = {
            "title": f"{title_ar}\n{title_en}",
            "description": explanation_ar[:3900],
            "color": 0x4B2E83,
            "footer": {"text": f"NASA APOD • {date_str} • {credit}"}
        }

        payload = {"embeds": [embed]}

        if media_type == "image" and media_url:
            embed["image"] = {"url": media_url}
        elif media_type == "video" and media_url:
            payload["content"] = f"🎬 **فيديو اليوم الفلكي:** {media_url}"

        discord_resp = requests.post(APOD_WEBHOOK_URL, json=payload, timeout=20)
        discord_resp.raise_for_status()
        return f"APOD sent successfully! ({date_str})"
    except Exception as e:
        print(f"[Error] APOD failed: {type(e).__name__}: {e}")
        return f"APOD Error ({type(e).__name__})", 500


@app.route("/send-apod")
def send_apod_route():
    return send_nasa_apod()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
