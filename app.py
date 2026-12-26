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
import hmac
import hashlib
import secrets
import sqlite3

import requests
import arabic_reshaper
from bidi.algorithm import get_display
from apscheduler.schedulers.background import BackgroundScheduler
from pytz import timezone as pytz_timezone
from flask import Flask, request, send_file, jsonify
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

# --- إعدادات نظام التحقق (CAPTCHA + سؤال رياضي/منطقي) ---
CAPTCHA_SECRET = os.environ.get("CAPTCHA_SECRET", "").strip()
CAPTCHA_BASE_URL = os.environ.get(
    "RENDER_EXTERNAL_URL", "https://nebula-welcome.onrender.com"
).rstrip("/")
CAPTCHA_DB_PATH = "/tmp/nebula_captcha.db"

CAPTCHA_ALPHABET = "ABCDEFGHJKMNPRSTUVWXYZ23456789"
CAPTCHA_CODE_LEN = 4
CAPTCHA_TTL = 120                 # صلاحية التحدّي: دقيقتان
CAPTCHA_MAX_ATTEMPTS = 3          # 3 محاولات لكل جلسة
CAPTCHA_REFRESH_COOLDOWN = 15     # مهلة تحديث الصورة: 15 ثانية
CAPTCHA_FAIL_COOLDOWN = 60        # مهلة الحظر بعد استنفاد المحاولات: 60 ثانية

_ARABIC_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_CHALLENGE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{16,64}$")


def _get_captcha_db():
    """فتح قاعدة SQLite في /tmp بأمان مع تعدد عمّال gunicorn"""
    last_err = None
    for _ in range(3):
        try:
            conn = sqlite3.connect(CAPTCHA_DB_PATH, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS captcha_challenges (
                    user_id TEXT PRIMARY KEY,
                    challenge_id TEXT UNIQUE NOT NULL,
                    code_hash TEXT NOT NULL,
                    answer_hash TEXT NOT NULL,
                    code_plain TEXT NOT NULL,
                    question_type TEXT NOT NULL,
                    question_label TEXT NOT NULL,
                    question_expr TEXT NOT NULL,
                    render_seed INTEGER NOT NULL,
                    attempts_left INTEGER NOT NULL,
                    attempts_used INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS captcha_cooldowns (
                    user_id TEXT PRIMARY KEY,
                    refresh_after REAL NOT NULL DEFAULT 0,
                    fail_until REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.commit()
            return conn
        except sqlite3.OperationalError as e:
            last_err = e
            if "locked" in str(e).lower():
                time.sleep(0.1)
                continue
            raise
    raise last_err


def _captcha_hash(challenge_id: str, value: str) -> str:
    return hmac.new(
        CAPTCHA_SECRET.encode("utf-8"),
        f"{challenge_id}:{value}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _check_captcha_auth():
    """التحقق من مفتاح X-Captcha-Key أو Authorization: Bearer"""
    if not CAPTCHA_SECRET:
        return False, (
            jsonify({
                "ok": False,
                "status": "server_misconfigured",
                "message": "CAPTCHA_SECRET is not set on server.",
            }),
            500,
        )

    provided = request.headers.get("X-Captcha-Key", "").strip()
    if not provided:
        auth_header = request.headers.get("Authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()

    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), CAPTCHA_SECRET.encode("utf-8")
    ):
        return False, (
            jsonify({"ok": False, "status": "unauthorized", "message": "Invalid key."}),
            401,
        )
    return True, None


def _get_req_payload():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict() if request.form else {}


def _normalize_code(raw) -> str:
    text = str(raw or "").translate(_ARABIC_DIGITS_MAP)
    return re.sub(r"[\s\-]+", "", text).upper()


def _normalize_answer(raw) -> str:
    text = str(raw or "").translate(_ARABIC_DIGITS_MAP)
    return re.sub(r"[\s,،]+", "", text).strip()


def _parse_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes")


def _cleanup_captcha_db(conn, now: float):
    conn.execute("DELETE FROM captcha_challenges WHERE expires_at < ?", (now - 3600,))
    conn.execute(
        "DELETE FROM captcha_cooldowns WHERE refresh_after < ? AND fail_until < ?",
        (now, now),
    )


def _generate_math_question(rng: random.Random):
    """توليد سؤال رياضي/منطقي عشوائي بإجابة عددية صحيحة غير ملتبسة"""
    q_type = rng.choice([
        "add", "sub", "mul", "two_step",
        "seq_add", "seq_sub", "seq_mul",
        "max_num", "min_num",
    ])

    if q_type == "add":
        a = rng.randint(6, 29)
        b = rng.randint(4, 19)
        return q_type, "احسب ناتج الجمع", f"{a} + {b} = ?", str(a + b)

    if q_type == "sub":
        a = rng.randint(15, 39)
        b = rng.randint(4, a - 3)
        return q_type, "احسب ناتج الطرح", f"{a} - {b} = ?", str(a - b)

    if q_type == "mul":
        a = rng.randint(3, 9)
        b = rng.randint(2, 9)
        return q_type, "احسب ناتج الضرب", f"{a} x {b} = ?", str(a * b)

    if q_type == "two_step":
        a = rng.randint(2, 7)
        b = rng.randint(2, 6)
        c = rng.randint(2, 4)
        return q_type, "احسب الناتج (الأقواس أولاً)", f"({a} + {b}) x {c} = ?", str((a + b) * c)

    if q_type == "seq_add":
        start = rng.randint(2, 15)
        step = rng.randint(2, 8)
        terms = [start, start + step, start + 2 * step]
        expr = "SEQ:" + ",".join(str(t) for t in terms) + ",?"
        return q_type, "ما العدد التالي؟ (من اليسار لليمين)", expr, str(start + 3 * step)

    if q_type == "seq_sub":
        step = rng.randint(2, 6)
        ans = rng.randint(2, 12)
        terms = [ans + 3 * step, ans + 2 * step, ans + step]
        expr = "SEQ:" + ",".join(str(t) for t in terms) + ",?"
        return q_type, "ما العدد التالي؟ (من اليسار لليمين)", expr, str(ans)

    if q_type == "seq_mul":
        start = rng.choice([2, 3, 4])
        terms = [start, start * 2, start * 4]
        expr = "SEQ:" + ",".join(str(t) for t in terms) + ",?"
        return q_type, "ما العدد التالي؟ (من اليسار لليمين)", expr, str(start * 8)

    if q_type == "max_num":
        nums = rng.sample(range(5, 50), 4)
        return q_type, "ما هو أكبر عدد؟", "  |  ".join(str(n) for n in nums), str(max(nums))

    nums = rng.sample(range(5, 50), 4)
    return "min_num", "ما هو أصغر عدد؟", "  |  ".join(str(n) for n in nums), str(min(nums))


def _draw_right_arrow(draw, x1: int, x2: int, y: int, color):
    draw.line([(x1, y), (x2 - 8, y)], fill=color, width=3)
    draw.polygon([(x2, y), (x2 - 11, y - 6), (x2 - 11, y + 6)], fill=color)


def _render_captcha_png(code: str, question_label: str, question_expr: str, render_seed: int) -> BytesIO:
    rng = random.Random(render_seed)
    W, H = 760, 420
    base = Image.new("RGBA", (W, H), (10, 8, 26, 255))

    # هالات لونية هادئة متناسقة مع هوية NEBULA
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-80, -60, 340, 300), fill=(124, 58, 237, 65))
    gd.ellipse((460, 120, 860, 480), fill=(37, 99, 235, 55))
    glow = glow.filter(ImageFilter.GaussianBlur(50))
    base = Image.alpha_composite(base, glow)

    draw = ImageDraw.Draw(base)

    # نجوم خفيفة جداً في الخلفية
    for _ in range(45):
        sx = rng.randint(12, W - 12)
        sy = rng.randint(12, H - 12)
        sr = rng.choice([1, 1, 2])
        sa = rng.randint(50, 130)
        draw.ellipse((sx, sy, sx + sr, sy + sr), fill=(220, 230, 255, sa))

    # إطار خارجي
    draw.rounded_rectangle(
        (10, 10, W - 10, H - 10),
        radius=20,
        outline=(124, 58, 237, 165),
        width=2,
    )

    # عنوان علوي
    font_header = load_font(14)
    draw.text(
        (W // 2, 26),
        "NEBULA  •  VERIFICATION",
        font=font_header,
        fill=(186, 164, 255, 225),
        anchor="mm",
    )

    # --- اللوحة العلوية: رمز الـ CAPTCHA ---
    panel_top = (36, 48, 724, 214)
    draw.rounded_rectangle(
        panel_top,
        radius=16,
        fill=(18, 15, 42, 235),
        outline=(167, 139, 250, 95),
        width=1,
    )

    # نقاط وخطوط تشويش خفيفة خلف الحروف
    for _ in range(55):
        dx = rng.randint(44, 716)
        dy = rng.randint(56, 206)
        dr = rng.choice([1, 2])
        draw.ellipse(
            (dx, dy, dx + dr, dy + dr),
            fill=(rng.randint(130, 220), rng.randint(120, 210), rng.randint(200, 255), 85),
        )

    line_palette = [(124, 58, 237, 110), (96, 165, 250, 95), (245, 185, 66, 85)]
    for _ in range(3):
        pts = [(rng.randint(44, 160), rng.randint(60, 202))]
        for seg in range(1, 5):
            pts.append((44 + seg * 168 + rng.randint(-20, 20), rng.randint(60, 202)))
        draw.line(pts, fill=rng.choice(line_palette), width=2)

    char_palette = [
        (240, 248, 255, 255),
        (216, 196, 255, 255),
        (165, 216, 255, 255),
        (255, 230, 155, 255),
        (185, 250, 225, 255),
    ]
    font_code = load_font(58)
    for i, ch in enumerate(code):
        tile = Image.new("RGBA", (108, 108), (0, 0, 0, 0))
        td = ImageDraw.Draw(tile)
        color = rng.choice(char_palette)
        td.text((56, 56), ch, font=font_code, fill=(0, 0, 0, 190), anchor="mm")
        td.text((54, 54), ch, font=font_code, fill=color, anchor="mm")
        rotated = tile.rotate(rng.randint(-18, 18), resample=Image.BICUBIC, expand=True)
        spacing = 130 if len(code) <= 4 else 106
        start_x = (W - (len(code) - 1) * spacing) // 2
        cx = start_x + i * spacing + rng.randint(-5, 5)
        cy = 131 + rng.randint(-8, 8)
        px = cx - rotated.width // 2
        py = cy - rotated.height // 2
        base.alpha_composite(rotated, (px, py))

    # خطان خفيفان فوق الحروف لإعاقة القراءة الآلية فقط
    draw = ImageDraw.Draw(base)
    for _ in range(2):
        y1 = rng.randint(78, 185)
        y2 = rng.randint(78, 185)
        draw.line([(46, y1), (714, y2)], fill=(196, 181, 253, 85), width=2)

    # --- اللوحة السفلية: السؤال الرياضي/المنطقي ---
    panel_bot = (36, 232, 724, 386)
    draw.rounded_rectangle(
        panel_bot,
        radius=16,
        fill=(16, 20, 48, 240),
        outline=(96, 165, 250, 110),
        width=1,
    )

    for _ in range(32):
        dx = rng.randint(44, 716)
        dy = rng.randint(240, 378)
        draw.ellipse((dx, dy, dx + 2, dy + 2), fill=(160, 185, 255, 55))

    use_raqm = features.check("raqm")
    draw_dir = "rtl" if use_raqm else "ltr"
    try:
        font_ar = load_arabic_font(26)
    except Exception:
        font_ar = load_font(22)

    display_label = question_label if use_raqm else format_arabic_text(question_label)
    ar_bbox = draw.textbbox((0, 0), display_label, font=font_ar, direction=draw_dir)
    tw = ar_bbox[2] - ar_bbox[0]
    lx = (W - tw) // 2 - ar_bbox[0]
    ly = 270 - (ar_bbox[1] + ar_bbox[3]) // 2
    draw.text((lx + 1, ly + 1), display_label, font=font_ar, fill=(0, 0, 0, 185), direction=draw_dir)
    draw.text((lx, ly), display_label, font=font_ar, fill=(215, 228, 255, 255), direction=draw_dir)

    # رسم التعبير الرياضي بأرقام إنجليزية مستقلة LTR لتجنّب انقلاب الإشارات
    if question_expr.startswith("SEQ:"):
        parts = question_expr[4:].split(",")
        centers = [170, 310, 450, 590]
        font_seq = load_font(42)
        for idx, item in enumerate(parts):
            cx = centers[idx]
            is_q = item == "?"
            color = (255, 215, 110, 255) if is_q else (245, 248, 255, 255)
            draw.text((cx + 2, 338), item, font=font_seq, fill=(0, 0, 0, 190), anchor="mm")
            draw.text((cx, 336), item, font=font_seq, fill=color, anchor="mm")
            if idx < len(parts) - 1:
                _draw_right_arrow(draw, cx + 44, centers[idx + 1] - 44, 336, (167, 139, 250, 235))
    else:
        expr_size = 36 if len(question_expr) > 16 else 44
        font_expr = load_font(expr_size)
        draw.text((W // 2 + 2, 338), question_expr, font=font_expr, fill=(0, 0, 0, 195), anchor="mm")
        draw.text((W // 2, 336), question_expr, font=font_expr, fill=(255, 228, 140, 255), anchor="mm")

    # تذييل
    font_footer = load_font(12)
    draw.text(
        (W // 2, 403),
        "AHMOSE BOT  •  VALID FOR 2 MINUTES",
        font=font_footer,
        fill=(167, 139, 250, 155),
        anchor="mm",
    )

    output = BytesIO()
    base.convert("RGB").save(output, format="PNG")
    output.seek(0)
    return output


@app.route("/captcha/create", methods=["POST"])
def captcha_create():
    ok, err_resp = _check_captcha_auth()
    if not ok:
        return err_resp

    payload = _get_req_payload()
    user_id = str(payload.get("user_id", "")).strip()
    is_refresh = _parse_bool(payload.get("refresh", False))

    if not user_id.isdigit():
        return jsonify({
            "ok": False,
            "status": "bad_request",
            "message": "معرّف المستخدم (user_id) غير صالح.",
        }), 400

    now = time.time()
    conn = _get_captcha_db()
    try:
        _cleanup_captcha_db(conn, now)

        cd = conn.execute(
            "SELECT refresh_after, fail_until FROM captcha_cooldowns WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if cd and now < cd["fail_until"]:
            retry_after = max(1, int(cd["fail_until"] - now + 0.999))
            conn.commit()
            return jsonify({
                "ok": False,
                "status": "cooldown",
                "retry_after": retry_after,
                "message": f"تم إيقاف المحاولات مؤقتاً. انتظر {retry_after} ثانية ثم أعد المحاولة.",
            })

        existing = conn.execute(
            "SELECT * FROM captcha_challenges WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        if existing and now < existing["expires_at"]:
            if not is_refresh:
                conn.commit()
                cid = existing["challenge_id"]
                return jsonify({
                    "ok": True,
                    "status": "reused",
                    "reused": True,
                    "challenge_id": cid,
                    "image_url": f"{CAPTCHA_BASE_URL}/captcha/image/{cid}.png",
                    "expires_at": int(existing["expires_at"]),
                    "expires_in": max(1, int(existing["expires_at"] - now)),
                    "attempts_left": int(existing["attempts_left"]),
                    "message": "لديك تحدٍّ نشط بالفعل، اقرأ الرمز والسؤال من الصورة وأدخلهما.",
                })
            if cd and now < cd["refresh_after"]:
                retry_after = max(1, int(cd["refresh_after"] - now + 0.999))
                conn.commit()
                return jsonify({
                    "ok": False,
                    "status": "refresh_cooldown",
                    "retry_after": retry_after,
                    "message": f"يمكنك تحديث الصورة بعد {retry_after} ثانية.",
                })

        rng = random.SystemRandom()
        challenge_id = secrets.token_urlsafe(20)
        code = "".join(rng.choice(CAPTCHA_ALPHABET) for _ in range(CAPTCHA_CODE_LEN))
        q_type, q_label, q_expr, q_ans = _generate_math_question(rng)
        render_seed = secrets.randbelow(2 ** 31)
        expires_at = now + CAPTCHA_TTL

        code_hash = _captcha_hash(challenge_id, f"code:{code}")
        answer_hash = _captcha_hash(challenge_id, f"ans:{q_ans}")

        conn.execute("DELETE FROM captcha_challenges WHERE user_id = ?", (user_id,))
        conn.execute(
            """
            INSERT INTO captcha_challenges (
                user_id, challenge_id, code_hash, answer_hash, code_plain,
                question_type, question_label, question_expr, render_seed,
                attempts_left, attempts_used, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                user_id, challenge_id, code_hash, answer_hash, code,
                q_type, q_label, q_expr, render_seed,
                CAPTCHA_MAX_ATTEMPTS, now, expires_at,
            ),
        )
        conn.execute(
            """
            INSERT INTO captcha_cooldowns (user_id, refresh_after, fail_until)
            VALUES (?, ?, COALESCE((SELECT fail_until FROM captcha_cooldowns WHERE user_id = ?), 0))
            ON CONFLICT(user_id) DO UPDATE SET refresh_after = excluded.refresh_after
            """,
            (user_id, now + CAPTCHA_REFRESH_COOLDOWN, user_id),
        )
        conn.commit()

        return jsonify({
            "ok": True,
            "status": "created",
            "reused": False,
            "challenge_id": challenge_id,
            "image_url": f"{CAPTCHA_BASE_URL}/captcha/image/{challenge_id}.png",
            "expires_at": int(expires_at),
            "expires_in": CAPTCHA_TTL,
            "attempts_left": CAPTCHA_MAX_ATTEMPTS,
            "question_type": q_type,
            "message": "اقرأ رمز التحقق والسؤال من الصورة وأدخلهما قبل انتهاء الوقت.",
        })
    finally:
        conn.close()


@app.route("/captcha/image/<challenge_id>.png", methods=["GET"])
def captcha_image(challenge_id: str):
    if not _CHALLENGE_ID_RE.match(challenge_id):
        return "Not found", 404

    now = time.time()
    conn = _get_captcha_db()
    try:
        row = conn.execute(
            """
            SELECT code_plain, question_label, question_expr, render_seed, expires_at
            FROM captcha_challenges WHERE challenge_id = ?
            """,
            (challenge_id,),
        ).fetchone()
    finally:
        conn.close()

    if not row or now > row["expires_at"]:
        return "Expired or not found", 404

    png_io = _render_captcha_png(
        row["code_plain"],
        row["question_label"],
        row["question_expr"],
        int(row["render_seed"]),
    )
    resp = send_file(png_io, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/captcha/verify", methods=["POST"])
def captcha_verify():
    ok, err_resp = _check_captcha_auth()
    if not ok:
        return err_resp

    payload = _get_req_payload()
    user_id = str(payload.get("user_id", "")).strip()
    user_code = _normalize_code(payload.get("code", ""))
    user_answer = _normalize_answer(payload.get("answer", ""))
    req_cid = str(payload.get("challenge_id", "")).strip()

    if not user_id.isdigit():
        return jsonify({
            "ok": False,
            "status": "bad_request",
            "message": "معرّف المستخدم (user_id) غير صالح.",
        }), 400

    now = time.time()
    conn = _get_captcha_db()
    try:
        cd = conn.execute(
            "SELECT fail_until FROM captcha_cooldowns WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if cd and now < cd["fail_until"]:
            retry_after = max(1, int(cd["fail_until"] - now + 0.999))
            return jsonify({
                "ok": False,
                "status": "cooldown",
                "retry_after": retry_after,
                "message": f"تم إيقاف المحاولات مؤقتاً. انتظر {retry_after} ثانية.",
            })

        row = conn.execute(
            "SELECT * FROM captcha_challenges WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return jsonify({
                "ok": False,
                "status": "no_session",
                "message": "لا توجد جلسة تحقق نشطة. اضغط «بدء التحقق» للحصول على صورة جديدة.",
            })

        if now > row["expires_at"]:
            conn.execute("DELETE FROM captcha_challenges WHERE user_id = ?", (user_id,))
            conn.commit()
            return jsonify({
                "ok": False,
                "status": "expired",
                "message": "انتهت صلاحية الصورة. اضغط «بدء التحقق» لإنشاء صورة جديدة.",
            })

        cid = row["challenge_id"]
        if req_cid and req_cid != cid:
            return jsonify({
                "ok": False,
                "status": "challenge_mismatch",
                "message": "هذه الجلسة لم تعد الحالية. استخدم آخر صورة ظهرت لك.",
            })

        code_ok = hmac.compare_digest(
            _captcha_hash(cid, f"code:{user_code}"), row["code_hash"]
        )
        ans_ok = hmac.compare_digest(
            _captcha_hash(cid, f"ans:{user_answer}"), row["answer_hash"]
        )

        attempts_used = int(row["attempts_used"]) + 1
        duration = max(0, int(now - row["created_at"]))

        if code_ok and ans_ok:
            conn.execute("DELETE FROM captcha_challenges WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM captcha_cooldowns WHERE user_id = ?", (user_id,))
            conn.commit()
            return jsonify({
                "ok": True,
                "status": "verified",
                "attempts_used": attempts_used,
                "max_attempts": CAPTCHA_MAX_ATTEMPTS,
                "duration_seconds": duration,
                "question_type": row["question_type"],
                "message": "تم التحقق بنجاح! أهلاً بك في سيرفر NEBULA.",
            })

        attempts_left = max(0, int(row["attempts_left"]) - 1)
        if attempts_left <= 0:
            conn.execute("DELETE FROM captcha_challenges WHERE user_id = ?", (user_id,))
            conn.execute(
                """
                INSERT INTO captcha_cooldowns (user_id, refresh_after, fail_until)
                VALUES (?, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET fail_until = excluded.fail_until
                """,
                (user_id, now + CAPTCHA_FAIL_COOLDOWN),
            )
            conn.commit()
            return jsonify({
                "ok": False,
                "status": "exhausted",
                "attempts_used": attempts_used,
                "max_attempts": CAPTCHA_MAX_ATTEMPTS,
                "duration_seconds": duration,
                "retry_after": CAPTCHA_FAIL_COOLDOWN,
                "message": f"استنفدت المحاولات الثلاث. انتظر {CAPTCHA_FAIL_COOLDOWN} ثانية ثم أعد البدء.",
            })

        conn.execute(
            """
            UPDATE captcha_challenges
            SET attempts_left = ?, attempts_used = ?
            WHERE user_id = ?
            """,
            (attempts_left, attempts_used, user_id),
        )
        conn.commit()

        if not code_ok and not ans_ok:
            hint = "الرمز وإجابة السؤال غير صحيحين"
        elif not code_ok:
            hint = "رمز الصورة غير مطابق"
        else:
            hint = "إجابة السؤال الرياضي/المنطقي غير صحيحة"

        return jsonify({
            "ok": False,
            "status": "wrong_answer",
            "code_ok": code_ok,
            "answer_ok": ans_ok,
            "attempts_used": attempts_used,
            "attempts_left": attempts_left,
            "max_attempts": CAPTCHA_MAX_ATTEMPTS,
            "message": f"{hint}. تبقّت لك {attempts_left} محاولة/محاولات.",
        })
    finally:
        conn.close()
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
