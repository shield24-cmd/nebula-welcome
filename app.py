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


def _xp_draw_levelup_name(base, pos, text, size, max_width):
    clean_name = "".join(ch for ch in (text or "") if ord(ch) < 0x10000 and ch.isprintable()).strip()
    if not clean_name:
        clean_name = "Member"
    clean_name = clean_name[:18]

    is_arabic = any(
        ("\u0600" <= ch <= "\u06ff")
        or ("\u0750" <= ch <= "\u077f")
        or ("\u08a0" <= ch <= "\u08ff")
        for ch in clean_name
    )

    draw = ImageDraw.Draw(base)
    cur_size = size if len(clean_name) <= 12 else (size - 3 if len(clean_name) <= 15 else size - 6)
    cur_size = max(16, cur_size)

    if is_arabic:
        use_raqm = features.check("raqm")
        draw_dir = "rtl" if use_raqm else "ltr"
        display_name = clean_name if use_raqm else format_arabic_text(clean_name)
        while cur_size >= 16:
            try:
                font_name = load_arabic_font(cur_size * _LEVELUP_SCALE)
            except Exception:
                font_name = load_font(cur_size * _LEVELUP_SCALE)
            bbox = draw.textbbox((0, 0), display_name, font=font_name, direction=draw_dir)
            if (bbox[2] - bbox[0]) <= max_width or cur_size == 16:
                break
            cur_size -= 1
        x, y = pos
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = x - tw // 2 - bbox[0]
        ty = y - th // 2 - bbox[1]
        draw.text((tx + 2, ty + 2), display_name, font=font_name, fill=(0, 0, 0, 195), direction=draw_dir)
        draw.text((tx, ty), display_name, font=font_name, fill=(242, 236, 255, 255), direction=draw_dir)
        return

    font_name = load_font(cur_size * _LEVELUP_SCALE)
    while cur_size > 16 and draw.textlength(clean_name, font=font_name) > max_width:
        cur_size -= 1
        font_name = load_font(cur_size * _LEVELUP_SCALE)

    draw_luxury_text(
        base,
        pos,
        clean_name,
        font_name,
        top_color=(255, 255, 255),
        bottom_color=(214, 200, 255),
        glow_color=(158, 102, 255, 130),
        glow_radius=3 * _LEVELUP_SCALE,
    )


def _xp_draw_levelup_name(base, pos, text, size, max_width):
    clean_name = "".join(ch for ch in (text or "") if ord(ch) < 0x10000 and ch.isprintable()).strip()
    if not clean_name:
        clean_name = "Member"
    clean_name = clean_name[:18]

    is_arabic = any(
        ("\u0600" <= ch <= "\u06ff")
        or ("\u0750" <= ch <= "\u077f")
        or ("\u08a0" <= ch <= "\u08ff")
        for ch in clean_name
    )

    draw = ImageDraw.Draw(base)
    cur_size = size if len(clean_name) <= 12 else (size - 3 if len(clean_name) <= 15 else size - 6)
    cur_size = max(16, cur_size)

    if is_arabic:
        use_raqm = features.check("raqm")
        draw_dir = "rtl" if use_raqm else "ltr"
        display_name = clean_name if use_raqm else format_arabic_text(clean_name)
        while cur_size >= 16:
            try:
                font_name = load_arabic_font(cur_size * _LEVELUP_SCALE)
            except Exception:
                font_name = load_font(cur_size * _LEVELUP_SCALE)
            bbox = draw.textbbox((0, 0), display_name, font=font_name, direction=draw_dir)
            if (bbox[2] - bbox[0]) <= max_width or cur_size == 16:
                break
            cur_size -= 1
        x, y = pos
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = x - tw // 2 - bbox[0]
        ty = y - th // 2 - bbox[1]
        draw.text((tx + 2, ty + 2), display_name, font=font_name, fill=(0, 0, 0, 195), direction=draw_dir)
        draw.text((tx, ty), display_name, font=font_name, fill=(242, 236, 255, 255), direction=draw_dir)
        return

    font_name = load_font(cur_size * _LEVELUP_SCALE)
    while cur_size > 16 and draw.textlength(clean_name, font=font_name) > max_width:
        cur_size -= 1
        font_name = load_font(cur_size * _LEVELUP_SCALE)

    draw_luxury_text(
        base,
        pos,
        clean_name,
        font_name,
        top_color=(255, 255, 255),
        bottom_color=(214, 200, 255),
        glow_color=(158, 102, 255, 130),
        glow_radius=3 * _LEVELUP_SCALE,
    )


@app.route("/levelup")
def levelup_card():
    t0 = time.perf_counter()
    avatar_url = request.args.get("avatar", "")
    username = request.args.get("name", "Member")
    raw_level = request.args.get("level", "1")
    raw_old_level = request.args.get("old_level", "")

    try:
        level = int(raw_level)
    except (ValueError, TypeError):
        level = 1

    old_level = None
    if raw_old_level != "":
        try:
            old_level = int(raw_old_level)
        except (ValueError, TypeError):
            old_level = None

    tier_name, _ = get_tier_info(level)
    tier = get_tier_colors(level)
    is_tier_up = (old_level is not None) and (
        (old_level < 10 <= level) or (old_level < 20 <= level)
    )

    SCALE = _LEVELUP_SCALE
    W, H = _LEVELUP_W, _LEVELUP_H
    base = LEVELUP_BASE.copy()

    # Avatar with clipped glow ring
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
    text_cx = sep_x + (W - pad - sep_x) // 2
    max_text_w = (W - pad - sep_x) - 56 * SCALE

    # 1. Header title
    header_text = "TIER PROMOTION!" if is_tier_up else "LEVEL UP!"
    font_title = load_font(34 * SCALE)
    draw_luxury_text(
        base,
        (text_cx, 50 * SCALE),
        header_text,
        font_title,
        top_color=(255, 255, 255),
        bottom_color=tier["ring_light"][:3] if is_tier_up else (200, 168, 255),
        glow_color=tier["glow"] if is_tier_up else (158, 102, 255, 165),
        glow_radius=4 * SCALE,
    )

    # 2. Username (supports English and Arabic)
    _xp_draw_levelup_name(base, (text_cx, 94 * SCALE), username, 26, max_text_w)

    # 3. Tier badge pill
    draw = ImageDraw.Draw(base)
    font_tier = load_font(14 * SCALE)
    tier_label = f"{tier_name} TIER"
    tl_w = int(draw.textlength(tier_label, font=font_tier))
    pill_w = tl_w + 34 * SCALE
    pill_h = 26 * SCALE
    pill_x1 = text_cx - pill_w // 2
    pill_y1 = 122 * SCALE
    pill_y2 = pill_y1 + pill_h
    pill_fill = (tier["ring"][0] // 5, tier["ring"][1] // 5, tier["ring"][2] // 5, 215)
    draw.rounded_rectangle(
        (pill_x1, pill_y1, pill_x1 + pill_w, pill_y2),
        radius=pill_h // 2,
        fill=pill_fill,
        outline=tier["ring"],
        width=2 * SCALE,
    )
    draw.text(
        (text_cx, (pill_y1 + pill_y2) // 2),
        tier_label,
        font=font_tier,
        fill=tier["ring_light"],
        anchor="mm",
    )

    # 4. Level transition row (LVL old -> new, or LEVEL new)
    lvl_y = 192 * SCALE
    font_lvl = load_font(58 * SCALE)
    font_old = load_font(22 * SCALE)
    new_str = str(level)
    new_w = int(draw.textlength(new_str, font=font_lvl))

    if old_level is not None and old_level != level:
        old_str = f"LVL {old_level}"
        old_w = int(draw.textlength(old_str, font=font_old))
        arrow_w = 34 * SCALE
        gap = 16 * SCALE
        total_w = old_w + gap + arrow_w + gap + new_w
        start_x = text_cx - total_w // 2
        draw.text(
            (start_x, lvl_y + 4 * SCALE),
            old_str,
            font=font_old,
            fill=(195, 185, 232, 220),
            anchor="lm",
        )
        ax1 = start_x + old_w + gap
        ax2 = ax1 + arrow_w
        ay = lvl_y + 4 * SCALE
        draw.line([(ax1, ay), (ax2 - 8 * SCALE, ay)], fill=tier["ring_light"], width=3 * SCALE)
        draw.polygon(
            [(ax2, ay), (ax2 - 11 * SCALE, ay - 7 * SCALE), (ax2 - 11 * SCALE, ay + 7 * SCALE)],
            fill=tier["ring_light"],
        )
        new_cx = ax2 + gap + new_w // 2
    else:
        lbl_str = "LEVEL"
        lbl_w = int(draw.textlength(lbl_str, font=font_old))
        gap = 18 * SCALE
        total_w = lbl_w + gap + new_w
        start_x = text_cx - total_w // 2
        draw.text(
            (start_x, lvl_y + 4 * SCALE),
            lbl_str,
            font=font_old,
            fill=(195, 185, 232, 220),
            anchor="lm",
        )
        new_cx = start_x + lbl_w + gap + new_w // 2

    draw_luxury_text(
        base,
        (new_cx, lvl_y),
        new_str,
        font_lvl,
        top_color=tier["text_top"],
        bottom_color=tier["text_bottom"],
        glow_color=tier["glow"],
        glow_radius=5 * SCALE,
    )

    draw = ImageDraw.Draw(base)
    font_brand = load_font(12 * SCALE)
    draw.text(
        (W - 36 * SCALE, H - 30 * SCALE),
        "NEBULA",
        font=font_brand,
        fill=(167, 139, 250, 120),
        anchor="rm",
    )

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

                skip_words = ("tts", "image", "audio", "embedding", "live", "aqa", "imagen", "veo", "robotics", "transcribe", "omni")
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
                    "عند الكتابة بالعربية على ديسكورد: لا تستخدم الفاصل '---' أبداً، ولا تخلط كلمات أو رموز إنجليزية داخل الجملة العربية إلا للضرورة القصوى وضعها في آخر الجملة أو في سطر مستقل، واستخدم فقرات قصيرة ومرتبة.\n"
                    "اجعل العنوان في السطر الأول فقط، ثم سطر فارغ، ثم الشرح:\n\n"
                    f"TITLE: {title}\n\nEXPLANATION: {explanation}"
                )

                for model_name in candidates[:12]:
                    try:
                        r = requests.post(
                            f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent",
                            headers=headers,
                            json={"contents": [{"parts": [{"text": prompt}]}]},
                            timeout=15,
                        )
                        if r.status_code in (404, 429, 503):
                            print(f"[Warn] {model_name} returned {r.status_code}, trying next...")
                            continue
                        r.raise_for_status()
                        full_ar = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                        parts = full_ar.split("\n", 1)
                        t_ar = parts[0].strip()
                        e_ar = parts[1].strip() if len(parts) > 1 else ""
                        if t_ar or e_ar:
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
    """توليد سؤال حسابي بسيط بإجابة عددية صحيحة"""
    q_type = rng.choice(["add", "sub", "mul"])

    if q_type == "add":
        a = rng.randint(5, 25)
        b = rng.randint(3, 15)
        return q_type, "احسب ناتج الجمع", f"{a} + {b} = ?", str(a + b)

    if q_type == "sub":
        a = rng.randint(12, 35)
        b = rng.randint(3, a - 2)
        return q_type, "احسب ناتج الطرح", f"{a} - {b} = ?", str(a - b)

    a = rng.randint(2, 9)
    b = rng.randint(2, 9)
    return q_type, "احسب ناتج الضرب", f"{a} x {b} = ?", str(a * b)


def _build_question_text(q_type: str, q_label: str, q_expr: str) -> str:
    """إرجاع السؤال برموز رياضية عالمية ثابتة الاتجاه (من اليسار لليمين)"""
    nums = re.findall(r"\d+", q_expr)
    if q_type == "add" and len(nums) == 2:
        return f"Solve: {nums[0]} + {nums[1]} = ?\u200e"
    if q_type == "sub" and len(nums) == 2:
        return f"Solve: {nums[0]} - {nums[1]} = ?\u200e"
    if q_type == "mul" and len(nums) == 2:
        return f"Solve: {nums[0]} × {nums[1]} = ?\u200e"
    if q_expr.startswith("SEQ:"):
        seq = q_expr[4:].replace(",", " , ")
        return f"Next number: {seq}\u200e"
    return f"Solve: {q_expr}\u200e"


def _draw_right_arrow(draw, x1: int, x2: int, y: int, color):
    draw.line([(x1, y), (x2 - 8, y)], fill=color, width=3)
    draw.polygon([(x2, y), (x2 - 11, y - 6), (x2 - 11, y + 6)], fill=color)


def _render_captcha_png(code: str, question_label: str, question_expr: str, render_seed: int) -> BytesIO:
    """رسم بطاقة السؤال الحسابي فقط بدون رمز الـ 4 أحرف"""
    rng = random.Random(render_seed)
    W, H = 760, 260
    base = Image.new("RGBA", (W, H), (10, 8, 26, 255))

    # هالات لونية هادئة متناسقة مع هوية NEBULA
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-80, -60, 340, 220), fill=(124, 58, 237, 65))
    gd.ellipse((460, 60, 860, 340), fill=(37, 99, 235, 55))
    glow = glow.filter(ImageFilter.GaussianBlur(50))
    base = Image.alpha_composite(base, glow)

    draw = ImageDraw.Draw(base)

    # نجوم خفيفة جداً في الخلفية
    for _ in range(30):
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
        (W // 2, 29),
        "NEBULA  •  VERIFICATION",
        font=font_header,
        fill=(186, 164, 255, 225),
        anchor="mm",
    )

    # لوحة السؤال الحسابي
    panel = (36, 52, 724, 218)
    draw.rounded_rectangle(
        panel,
        radius=16,
        fill=(16, 20, 48, 240),
        outline=(96, 165, 250, 110),
        width=1,
    )

    for _ in range(32):
        dx = rng.randint(44, 716)
        dy = rng.randint(60, 210)
        draw.ellipse((dx, dy, dx + 2, dy + 2), fill=(160, 185, 255, 55))

    use_raqm = features.check("raqm")
    draw_dir = "rtl" if use_raqm else "ltr"
    try:
        font_ar = load_arabic_font(28)
    except Exception:
        font_ar = load_font(24)

    display_label = question_label if use_raqm else format_arabic_text(question_label)
    ar_bbox = draw.textbbox((0, 0), display_label, font=font_ar, direction=draw_dir)
    tw = ar_bbox[2] - ar_bbox[0]
    lx = (W - tw) // 2 - ar_bbox[0]
    ly = 98 - (ar_bbox[1] + ar_bbox[3]) // 2
    draw.text((lx + 1, ly + 1), display_label, font=font_ar, fill=(0, 0, 0, 185), direction=draw_dir)
    draw.text((lx, ly), display_label, font=font_ar, fill=(215, 228, 255, 255), direction=draw_dir)

    if question_expr.startswith("SEQ:"):
        parts = question_expr[4:].split(",")
        centers = [170, 310, 450, 590]
        font_seq = load_font(44)
        for idx, item in enumerate(parts):
            cx = centers[idx]
            is_q = item == "?"
            color = (255, 215, 110, 255) if is_q else (245, 248, 255, 255)
            draw.text((cx + 2, 168), item, font=font_seq, fill=(0, 0, 0, 190), anchor="mm")
            draw.text((cx, 166), item, font=font_seq, fill=color, anchor="mm")
            if idx < len(parts) - 1:
                _draw_right_arrow(draw, cx + 44, centers[idx + 1] - 44, 166, (167, 139, 250, 235))
    else:
        expr_size = 42 if len(question_expr) > 16 else 54
        font_expr = load_font(expr_size)
        draw.text((W // 2 + 2, 168), question_expr, font=font_expr, fill=(0, 0, 0, 195), anchor="mm")
        draw.text((W // 2, 166), question_expr, font=font_expr, fill=(255, 228, 140, 255), anchor="mm")

    # تذييل
    font_footer = load_font(12)
    draw.text(
        (W // 2, 238),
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
                "attempts_left": 0,
                "retry_after": retry_after,
                "message": f"تم إيقاف المحاولات مؤقتاً. انتظر {retry_after} ثانية ثم أعد المحاولة.\nAttempts are temporarily paused. Please wait {retry_after} seconds and try again.",
            })

        existing = conn.execute(
            "SELECT * FROM captcha_challenges WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        if existing and now < existing["expires_at"]:
            if not is_refresh:
                conn.commit()
                cid = existing["challenge_id"]
                q_text = _build_question_text(
                    existing["question_type"],
                    existing["question_label"],
                    existing["question_expr"],
                )
                return jsonify({
                    "ok": True,
                    "status": "reused",
                    "reused": True,
                    "challenge_id": cid,
                    "image_url": f"{CAPTCHA_BASE_URL}/captcha/image/{cid}.png",
                    "expires_at": int(existing["expires_at"]),
                    "expires_in": max(1, int(existing["expires_at"] - now)),
                    "attempts_left": int(existing["attempts_left"]),
                    "question_type": existing["question_type"],
                    "question_expr": existing["question_expr"],
                    "question": q_text,
                    "message": "لديك تحدٍّ نشط بالفعل، أجب على السؤال الحسابي قبل انتهاء الوقت.\nYou already have an active challenge. Solve the math question before time runs out.",
                })
            if cd and now < cd["refresh_after"]:
                retry_after = max(1, int(cd["refresh_after"] - now + 0.999))
                conn.commit()
                return jsonify({
                    "ok": False,
                    "status": "refresh_cooldown",
                    "retry_after": retry_after,
                    "message": f"يمكنك تحديث السؤال بعد {retry_after} ثانية.\nYou can refresh the question in {retry_after} seconds.",
                })

        rng = random.SystemRandom()
        challenge_id = secrets.token_urlsafe(20)
        q_type, q_label, q_expr, q_ans = _generate_math_question(rng)
        q_text = _build_question_text(q_type, q_label, q_expr)
        render_seed = secrets.randbelow(2 ** 31)
        expires_at = now + CAPTCHA_TTL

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
                user_id, challenge_id, "", answer_hash, "",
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
            "question_expr": q_expr,
            "question": q_text,
            "message": "أجب على السؤال الحسابي قبل انتهاء الوقت.\nSolve the math question before time runs out.",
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
                "attempts_left": 0,
                "retry_after": retry_after,
                "message": f"تم إيقاف المحاولات مؤقتاً. انتظر {retry_after} ثانية.\nAttempts are temporarily paused. Please wait {retry_after} seconds.",
            })

        row = conn.execute(
            "SELECT * FROM captcha_challenges WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return jsonify({
                "ok": False,
                "status": "no_session",
                "attempts_left": 0,
                "message": "لا توجد جلسة تحقق نشطة. اضغط «بدء التحقق» للحصول على سؤال جديد.\nNo active verification session. Press 'Start Verification' to get a new question.",
            })

        if now > row["expires_at"]:
            conn.execute("DELETE FROM captcha_challenges WHERE user_id = ?", (user_id,))
            conn.commit()
            return jsonify({
                "ok": False,
                "status": "expired",
                "attempts_left": 0,
                "message": "انتهت صلاحية السؤال. اضغط «بدء التحقق» لإنشاء سؤال جديد.\nThis question has expired. Press 'Start Verification' to get a new question.",
            })

        cid = row["challenge_id"]
        if req_cid and req_cid != cid:
            return jsonify({
                "ok": False,
                "status": "challenge_mismatch",
                "message": "هذه الجلسة لم تعد الحالية. استخدم آخر سؤال ظهر لك.\nThis session is no longer active. Please use the latest question shown.",
            })

        ans_ok = bool(user_answer) and hmac.compare_digest(
            _captcha_hash(cid, f"ans:{user_answer}"), row["answer_hash"]
        )

        attempts_used = int(row["attempts_used"]) + 1
        duration = max(0, int(now - row["created_at"]))

        if ans_ok:
            conn.execute("DELETE FROM captcha_challenges WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM captcha_cooldowns WHERE user_id = ?", (user_id,))
            conn.commit()
            _welcome_trigger_after_verify(user_id, payload.get("guild_id"))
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
                "attempts_left": 0,
                "attempts_used": attempts_used,
                "max_attempts": CAPTCHA_MAX_ATTEMPTS,
                "duration_seconds": duration,
                "retry_after": CAPTCHA_FAIL_COOLDOWN,
                "message": f"استنفدت المحاولات الثلاث. انتظر {CAPTCHA_FAIL_COOLDOWN} ثانية ثم أعد البدء.\nYou have used all 3 attempts. Please wait {CAPTCHA_FAIL_COOLDOWN} seconds and start again.",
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

        return jsonify({
            "ok": False,
            "status": "wrong_answer",
            "code_ok": True,
            "answer_ok": False,
            "attempts_used": attempts_used,
            "attempts_left": attempts_left,
            "max_attempts": CAPTCHA_MAX_ATTEMPTS,
            "message": f"إجابة السؤال الحسابي غير صحيحة. تبقّت لك {attempts_left} محاولة/محاولات.\nIncorrect answer. You have {attempts_left} attempt(s) left.",
        })
    finally:
        conn.close()
        # --- محرّك سجلّات NEBULA الموحّد (SECURITY-LOGS / SERVER-LOGS) ---
import ast

SECURITY_LOG_WEBHOOK_URL = os.environ.get("SECURITY_LOG_WEBHOOK_URL", "").strip()
SERVER_LOG_WEBHOOK_URL = os.environ.get("SERVER_LOG_WEBHOOK_URL", "").strip()

_LOG_COLORS = {
    "green": 0x1F9D6B,
    "slate": 0x64748B,
    "red": 0xC0392B,
    "blue": 0x3B82F6,
    "purple": 0x8B5CF6,
    "amber": 0xD4A349,
}

_DISCORD_PERMS = {
    1 << 0: "Create Invite",
    1 << 1: "Kick Members",
    1 << 2: "Ban Members",
    1 << 3: "Administrator",
    1 << 4: "Manage Channels",
    1 << 5: "Manage Server",
    1 << 6: "Add Reactions",
    1 << 7: "View Audit Log",
    1 << 8: "Priority Speaker",
    1 << 9: "Stream",
    1 << 10: "View Channel",
    1 << 11: "Send Messages",
    1 << 12: "Send TTS",
    1 << 13: "Manage Messages",
    1 << 14: "Embed Links",
    1 << 15: "Attach Files",
    1 << 16: "Read History",
    1 << 17: "Mention Everyone",
    1 << 18: "External Emojis",
    1 << 20: "Connect",
    1 << 21: "Speak",
    1 << 22: "Mute Members",
    1 << 23: "Deafen Members",
    1 << 24: "Move Members",
    1 << 25: "Use VAD",
    1 << 26: "Change Nickname",
    1 << 27: "Manage Nicknames",
    1 << 28: "Manage Roles",
    1 << 29: "Manage Webhooks",
    1 << 30: "Manage Expressions",
    1 << 31: "Slash Commands",
    1 << 34: "Manage Threads",
    1 << 35: "Public Threads",
    1 << 36: "Private Threads",
    1 << 37: "External Stickers",
    1 << 38: "Send in Threads",
    1 << 40: "Moderate Members",
    1 << 46: "Send Voice Messages",
}

_NOISY_ZERO_KEYS = {
    "flags",
    "user_limit",
    "rate_limit_per_user",
    "default_thread_rate_limit_per_user",
    "default_auto_archive_duration",
    "default_sort_order",
    "default_forum_layout",
    "video_quality_mode",
}

_AUDIT_FIELD_LABELS = {
    "name": "Name",
    "topic": "Topic",
    "nick": "Nickname",
    "parent_id": "Category",
    "nsfw": "NSFW",
    "bitrate": "Bitrate",
    "user_limit": "User Limit",
    "rate_limit_per_user": "Slowmode",
    "color": "Color",
    "hoist": "Display Separately",
    "mentionable": "Mentionable",
    "position": "Position",
    "channel_id": "Channel",
    "afk_channel_id": "AFK Channel",
    "afk_timeout": "AFK Timeout",
    "system_channel_id": "System Channel",
    "rules_channel_id": "Rules Channel",
    "default_message_notifications": "Default Notifications",
    "verification_level": "Verification Level",
    "explicit_content_filter": "Content Filter",
    "communication_disabled_until": "Timeout Ends",
    "mute": "Server Mute",
    "deaf": "Server Deafen",
    "type": "Type",
    "rtc_region": "Voice Region",
    "max_uses": "Max Uses",
    "max_age": "Max Age",
    "temporary": "Temporary",
    "code": "Code",
    "deaf_members": "Deafen",
    "archived": "Archived",
    "locked": "Locked",
}

_CHANNEL_TYPES = {
    0: "Text",
    2: "Voice",
    4: "Category",
    5: "Announcement",
    13: "Stage",
    15: "Forum",
}

_AUDIT_ACTION_META = {
    # Security & Moderation -> SECURITY-LOGS
    "member_kick": ("security", "🚷 Member Kicked", "red"),
    "member_prune": ("security", "🧹 Member Prune", "red"),
    "member_ban_add": ("security", "🔨 Member Banned", "red"),
    "member_ban_remove": ("security", "🔓 Member Unbanned", "blue"),
    "member_disconnect": ("security", "🔌 Voice Disconnect", "red"),
    "member_move": ("security", "↪️ Member Moved", "purple"),
    "bot_add": ("security", "🤖 Bot Added", "amber"),
    "auto_moderation_block_message": ("security", "🛡️ AutoMod Block", "amber"),
    "auto_moderation_user_communication_disabled": ("security", "⛔ AutoMod Timeout", "red"),
    # Server & Config -> SERVER-LOGS
    "guild_update": ("server", "🏛️ Server Updated", "purple"),
    "channel_create": ("server", "➕ Channel Created", "green"),
    "channel_update": ("server", "⚙️ Channel Updated", "purple"),
    "channel_delete": ("server", "🗑️ Channel Deleted", "red"),
    "channel_overwrite_create": ("server", "🔐 Overwrite Created", "purple"),
    "channel_overwrite_update": ("server", "🔑 Overwrite Updated", "purple"),
    "channel_overwrite_delete": ("server", "🚫 Overwrite Deleted", "red"),
    "role_create": ("server", "🏷️ Role Created", "green"),
    "role_update": ("server", "🎨 Role Updated", "purple"),
    "role_delete": ("server", "🗑️ Role Deleted", "red"),
    "member_role_update": ("server", "🎭 Member Roles Updated", "purple"),
    "member_update": ("server", "👤 Member Updated", "purple"),
    "invite_create": ("server", "🔗 Invite Created", "blue"),
    "invite_delete": ("server", "✂️ Invite Deleted", "slate"),
    "webhook_create": ("server", "🪝 Webhook Created", "amber"),
    "webhook_update": ("server", "🔧 Webhook Updated", "amber"),
    "webhook_delete": ("server", "🗑️ Webhook Deleted", "red"),
    "emoji_create": ("server", "✨ Emoji Created", "green"),
    "emoji_update": ("server", "✏️ Emoji Updated", "purple"),
    "emoji_delete": ("server", "🗑️ Emoji Deleted", "red"),
    "sticker_create": ("server", "🧩 Sticker Created", "green"),
    "sticker_update": ("server", "✏️ Sticker Updated", "purple"),
    "sticker_delete": ("server", "🗑️ Sticker Deleted", "red"),
    "thread_create": ("server", "🧵 Thread Created", "green"),
    "thread_update": ("server", "✏️ Thread Updated", "purple"),
    "thread_delete": ("server", "🗑️ Thread Deleted", "red"),
    "message_pin": ("server", "📌 Message Pinned", "blue"),
    "message_unpin": ("server", "📍 Message Unpinned", "slate"),
    "message_delete": ("server", "🗑️ Message Deleted", "red"),
    "message_bulk_delete": ("server", "🧹 Bulk Delete", "red"),
}

def _log_clean_str(val) -> str:
    s = str(val or "").strip()
    if s.lower() in ("none", "null", "undefined", "unknown", ""):
        return ""
    return s


def _log_clean_int(val, fallback="0") -> str:
    s = str(val or "").strip()
    m = re.search(r"\d+", s)
    return m.group(0) if m else fallback


def _log_to_unix(val):
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        ts = float(val)
        return int(ts / 1000) if ts > 1e12 else int(ts)
    s = str(val).strip()
    if not s or s.lower() in ("none", "null", "undefined"):
        return None
    if re.fullmatch(r"\d+(\.\d+)?", s):
        ts = float(s)
        return int(ts / 1000) if ts > 1e12 else int(ts)
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def _log_is_duplicate(key: str, ttl_seconds: float) -> bool:
    if not key:
        return False
    now = time.time()
    conn = _get_captcha_db()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS log_dedup (
                dedup_key TEXT PRIMARY KEY,
                expires_at REAL NOT NULL
            )
            """
        )
        conn.execute("DELETE FROM log_dedup WHERE expires_at < ?", (now,))
        cur = conn.execute(
            "INSERT OR IGNORE INTO log_dedup (dedup_key, expires_at) VALUES (?, ?)",
            (key, now + ttl_seconds),
        )
        conn.commit()
        return cur.rowcount == 0
    except Exception:
        return False
    finally:
        conn.close()


def _log_parse_raw(raw):
    if isinstance(raw, (list, dict)):
        return raw
    s = _log_clean_str(raw)
    if not s:
        return []
    try:
        return json.loads(s)
    except Exception:
        pass
    try:
        return ast.literal_eval(s)
    except Exception:
        return s


def _log_decode_bits(bits_val) -> list:
    try:
        bits = int(bits_val or 0)
    except (ValueError, TypeError):
        return []
    return [name for mask, name in _DISCORD_PERMS.items() if bits & mask]


def _log_fmt_perm_diff(old_bits_val, new_bits_val) -> str:
    try:
        old_b = int(old_bits_val or 0)
        new_b = int(new_bits_val or 0)
    except (ValueError, TypeError):
        return ""
    added = [name for mask, name in _DISCORD_PERMS.items() if (new_b & mask) and not (old_b & mask)]
    removed = [name for mask, name in _DISCORD_PERMS.items() if (old_b & mask) and not (new_b & mask)]
    parts = []
    if added:
        extra = f" (+{len(added) - 5})" if len(added) > 5 else ""
        parts.append(f"+ {', '.join(added[:5])}{extra}")
    if removed:
        extra = f" (+{len(removed) - 5})" if len(removed) > 5 else ""
        parts.append(f"- {', '.join(removed[:5])}{extra}")
    return " | ".join(parts)


def _log_fmt_overwrites(old_val, new_val) -> list:
    def _to_map(v):
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list):
            return {}
        out = {}
        for item in v:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("id", "")).strip()
            otype = int(item.get("type", 0) or 0)
            if not oid:
                continue
            out[(otype, oid)] = (
                int(item.get("allow", 0) or 0),
                int(item.get("deny", 0) or 0),
            )
        return out

    old_m = _to_map(old_val)
    new_m = _to_map(new_val)
    lines = []
    for k in sorted(set(old_m.keys()) | set(new_m.keys())):
        otype, oid = k
        mention = f"<@&{oid}>" if otype == 0 else f"<@{oid}>"
        if k not in old_m:
            na, nd = new_m[k]
            bits = []
            if na:
                a_names = _log_decode_bits(na)
                bits.append("Allow: " + ", ".join(a_names[:4]) + (f" (+{len(a_names)-4})" if len(a_names) > 4 else ""))
            if nd:
                d_names = _log_decode_bits(nd)
                bits.append("Deny: " + ", ".join(d_names[:4]) + (f" (+{len(d_names)-4})" if len(d_names) > 4 else ""))
            summary = " | ".join(bits) if bits else "Default settings"
            lines.append(f"• Permissions ({mention}): Added — {summary}")
        elif k not in new_m:
            lines.append(f"• Permissions ({mention}): Override removed")
        elif old_m[k] != new_m[k]:
            oa, od = old_m[k]
            na, nd = new_m[k]
            parts = []
            a_diff = _log_fmt_perm_diff(oa, na)
            d_diff = _log_fmt_perm_diff(od, nd)
            if a_diff:
                parts.append(f"Allow [{a_diff}]")
            if d_diff:
                parts.append(f"Deny [{d_diff}]")
            if parts:
                lines.append(f"• Permissions ({mention}): " + " • ".join(parts))
    return lines


def _log_is_empty_or_zero(v) -> bool:
    if v is None:
        return True
    if isinstance(v, (int, float)):
        return v == 0
    s = str(v).strip().lower()
    return s in ("", "0", "none", "null", "false", "[]", "{}")


def _log_fmt_val(key: str, val) -> str:
    if val is None or val == "":
        return "Empty"
    if isinstance(val, bool):
        return "Enabled" if val else "Disabled"
    if key == "color":
        try:
            return f"#{int(val):06X}"
        except Exception:
            return str(val)
    if key == "type":
        try:
            return _CHANNEL_TYPES.get(int(val), str(val))
        except Exception:
            return str(val)
    if key in ("parent_id", "channel_id", "afk_channel_id", "system_channel_id", "rules_channel_id"):
        cid = _log_clean_int(val, "")
        return f"<#{cid}>" if cid else "None"
    if key == "bitrate":
        try:
            return f"{int(val) // 1000} kbps"
        except Exception:
            return str(val)
    if key == "rate_limit_per_user":
        try:
            n = int(val)
            return "Disabled" if n == 0 else f"{n}s"
        except Exception:
            return str(val)
    if key == "user_limit":
        try:
            n = int(val)
            return "Unlimited" if n == 0 else ("1 member" if n == 1 else f"{n} members")
        except Exception:
            return str(val)
    if key == "communication_disabled_until":
        ts = _log_to_unix(val)
        return f"<t:{ts}:F> (<t:{ts}:R>)" if ts else "Removed"
    s = str(val).strip()
    return (s[:110] + "...") if len(s) > 110 else s


_LOG_CHANNEL_TYPES = {
    "0": "Text Channel",
    "2": "Voice Channel",
    "4": "Category",
    "5": "Announcement Channel",
    "13": "Stage Channel",
    "15": "Forum",
    "16": "Media",
}

_LOG_PERM_NAMES = {
    1 << 0: "Create Invite",
    1 << 1: "Kick Members",
    1 << 2: "Ban Members",
    1 << 3: "Administrator",
    1 << 4: "Manage Channels",
    1 << 5: "Manage Server",
    1 << 6: "Add Reactions",
    1 << 7: "View Audit Log",
    1 << 8: "Priority Speaker",
    1 << 9: "Stream / Video",
    1 << 10: "View Channel",
    1 << 11: "Send Messages",
    1 << 12: "Send TTS",
    1 << 13: "Manage Messages",
    1 << 14: "Embed Links",
    1 << 15: "Attach Files",
    1 << 16: "Read History",
    1 << 17: "Mention @everyone",
    1 << 18: "External Emojis",
    1 << 20: "Connect",
    1 << 21: "Speak",
    1 << 22: "Mute Members",
    1 << 23: "Deafen Members",
    1 << 24: "Move Members",
    1 << 25: "Use VAD",
    1 << 26: "Change Nickname",
    1 << 27: "Manage Nicknames",
    1 << 28: "Manage Roles",
    1 << 29: "Manage Webhooks",
    1 << 30: "Manage Expressions",
    1 << 31: "Slash Commands",
    1 << 34: "Manage Threads",
    1 << 35: "Public Threads",
    1 << 36: "Private Threads",
    1 << 37: "External Stickers",
    1 << 38: "Send in Threads",
    1 << 40: "Moderate Members",
}

_LOG_KEY_LABELS = {
    "name": "Name",
    "topic": "Topic",
    "description": "Description",
    "type": "Type",
    "parent_id": "Category",
    "position": "Position",
    "nsfw": "NSFW",
    "rate_limit_per_user": "Slowmode",
    "bitrate": "Bitrate",
    "user_limit": "User Limit",
    "nick": "Nickname",
    "mute": "Server Mute",
    "deaf": "Server Deafen",
    "color": "Color",
    "hoist": "Display Separately",
    "mentionable": "Mentionable",
    "permissions": "Permissions",
    "permission_overwrites": "Permissions",
    "allow": "Allow",
    "deny": "Deny",
    "communication_disabled_until": "Timeout",
    "roles added": "Roles Added",
    "roles removed": "Roles Removed",
    "$add": "Roles Added",
    "$remove": "Roles Removed",
    "default_auto_archive_duration": "Auto-Archive Duration",
    "rtc_region": "Voice Region",
    "flags": "Flags",
    "channel_id": "Channel",
    "code": "Code",
    "max_uses": "Max Uses",
    "max_age": "Max Age",
    "temporary": "Temporary",
    "uses": "Uses",
    "inviter_id": "Inviter",
    "verification_level": "Verification Level",
    "afk_channel_id": "AFK Channel",
    "afk_timeout": "AFK Timeout",
    "system_channel_id": "System Channel",
    "rules_channel_id": "Rules Channel",
    "vanity_url_code": "Vanity URL",
    "prune_delete_days": "Prune Days",
    "members_removed": "Members Removed",
    "icon_hash": "Icon",
    "banner_hash": "Banner",
    "avatar_hash": "Avatar",
}


def _log_is_empty(val):
    if val is None:
        return True
    return str(val).strip().lower() in ("", "none", "null", "nil", "undefined", "[]", "{}")


def _log_decode_perms(bitmask):
    try:
        mask = int(str(bitmask).strip())
    except Exception:
        return []
    return [label for bit, label in _LOG_PERM_NAMES.items() if mask & bit]


def _log_fmt_val(key, val, action=""):
    s = str(val).strip()
    if _log_is_empty(s):
        return "None"
    if key == "type" and action.startswith("channel_"):
        return _LOG_CHANNEL_TYPES.get(s, f"`{s}`")
    if key in ("parent_id", "channel_id", "afk_channel_id", "system_channel_id", "rules_channel_id") and s.isdigit():
        return f"<#{s}>"
    if key == "inviter_id" and s.isdigit():
        return f"<@{s}>"
    if key == "color" and s.isdigit():
        return f"`#{int(s):06X}`"
    if key in ("nsfw", "hoist", "mentionable", "mute", "deaf", "temporary"):
        return "Yes" if s.lower() == "true" else "No" if s.lower() == "false" else f"`{s}`"
    if key == "rate_limit_per_user" and s.isdigit():
        return "Disabled" if s == "0" else f"{s}s"
    if key == "bitrate" and s.isdigit():
        return f"{int(s) // 1000} kbps" if int(s) >= 1000 else f"{s} bps"
    if key == "user_limit" and s.isdigit():
        return "Unlimited" if s == "0" else ("1 member" if s == "1" else f"{s} members")
    if key in ("allow", "deny", "permissions") and s.isdigit():
        names = _log_decode_perms(s)
        if not names:
            return "None"
        return ", ".join(names[:8]) + (" ..." if len(names) > 8 else "")
    if key == "communication_disabled_until":
        return f"`{s[:19].replace('T', ' ')}`"
    if len(s) > 120:
        s = s[:117] + "..."
    return f"`{s}`"


def _log_parse_overwrites_list(val):
    import json
    if isinstance(val, list):
        return val
    s = str(val).strip()
    if _log_is_empty(s) or not s.startswith("["):
        return None
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, list) else None
    except Exception:
        return None


def _log_summarize_overwrites(old_val, new_val):
    old_list = _log_parse_overwrites_list(old_val)
    new_list = _log_parse_overwrites_list(new_val)
    if old_list is None and new_list is None:
        return ["• **Permissions:** Channel permissions updated"]
    if old_list and not new_list:
        return [f"• **Permissions:** Removed ({len(old_list)} rule(s))"]
    if new_list and not old_list:
        return [f"• **Permissions:** Added ({len(new_list)} rule(s))"]

    old_map = {(int(o.get("type") or 0), str(o.get("id", ""))): o for o in (old_list or []) if isinstance(o, dict)}
    new_map = {(int(o.get("type") or 0), str(o.get("id", ""))): o for o in (new_list or []) if isinstance(o, dict)}
    out = []
    for otype, oid in sorted(set(old_map) | set(new_map)):
        target = f"<@&{oid}>" if otype == 0 else f"<@{oid}>"
        o_item, n_item = old_map.get((otype, oid)), new_map.get((otype, oid))
        if o_item is None and n_item is not None:
            out.append(f"• **Permissions ({target}):** Rule added")
        elif n_item is None and o_item is not None:
            out.append(f"• **Permissions ({target}):** Rule removed")
        else:
            oa, od = int(o_item.get("allow") or 0), int(o_item.get("deny") or 0)
            na, nd = int(n_item.get("allow") or 0), int(n_item.get("deny") or 0)
            if oa == na and od == nd:
                continue
            parts = []
            allowed = _log_decode_perms(na & ~oa)
            denied = _log_decode_perms(nd & ~od)
            reset = _log_decode_perms((oa & ~na & ~nd) | (od & ~nd & ~na))
            if allowed:
                parts.append("Allow: " + ", ".join(allowed[:4]) + (" ..." if len(allowed) > 4 else ""))
            if denied:
                parts.append("Deny: " + ", ".join(denied[:4]) + (" ..." if len(denied) > 4 else ""))
            if reset:
                parts.append("Reset: " + ", ".join(reset[:4]) + (" ..." if len(reset) > 4 else ""))
            if parts:
                out.append(f"• **Permissions ({target}):** " + " | ".join(parts))
    return out[:10] if out else ["• **Permissions:** Channel permissions updated"]


def _log_extract_deleted_name(raw_changes):
    import re
    if not isinstance(raw_changes, str):
        return ""
    text = raw_changes.replace("\\n", "\n") if "\n" not in raw_changes and "\\n" in raw_changes else raw_changes
    m = re.search(r"(?im)^name:\s*(.+?)\s*(?:→|->)\s*none\s*$", text)
    return m.group(1).strip() if m else ""


def _log_is_raw_mention(text):
    import re
    return isinstance(text, str) and bool(re.fullmatch(r"<[@#]&?\d+>", text.strip()))


def _log_format_audit_changes(raw_changes, action=""):
    import ast
    import json
    import re

    lines = []
    is_timeout = False
    timeout_active = False
    voice_mod = {"mute": None, "deaf": None}

    if raw_changes is None:
        return lines, is_timeout, timeout_active, voice_mod

    def _parse_toggle(val):
        s = "" if val is None else str(val).strip().lower()
        if s in ("true", "1", "yes", "on", "enabled"):
            return True
        if s in ("false", "0", "no", "off", "disabled"):
            return False
        return None

    def _handle_pair(key_raw, old_val, new_val, has_arrow=True):
        nonlocal is_timeout, timeout_active
        key = str(key_raw).strip().lower()
        if not key:
            return
        if key == "communication_disabled_until":
            is_timeout = True
            timeout_active = not _log_is_empty(new_val)
            if timeout_active:
                lines.append(f"• **Timeout:** Until {_log_fmt_val(key, new_val, action)}")
            else:
                lines.append("• **Timeout:** Removed")
            return
        if key in (
            "mute", "server_mute", "server mute", "is_muted", "muted",
            "deaf", "server_deaf", "server deaf", "is_deafened", "deafened",
        ):
            new_state = _parse_toggle(new_val)
            if new_state is None and has_arrow and _log_is_empty(new_val):
                old_state = _parse_toggle(old_val)
                if old_state is not None:
                    new_state = not old_state
            if new_state is not None:
                is_mute = key in ("mute", "server_mute", "server mute", "is_muted", "muted")
                if is_mute:
                    voice_mod["mute"] = new_state
                    lines.append(f"• **Server Mute:** {'Enabled' if new_state else 'Disabled'}")
                else:
                    voice_mod["deaf"] = new_state
                    lines.append(f"• **Server Deafen:** {'Enabled' if new_state else 'Disabled'}")
                return
        if key == "permission_overwrites":
            lines.extend(_log_summarize_overwrites(old_val, new_val))
            return
        if key in ("flags", "rate_limit_per_user", "user_limit"):
            o_s = "" if _log_is_empty(old_val) else str(old_val).strip()
            n_s = "" if _log_is_empty(new_val) else str(new_val).strip()
            if o_s in ("", "0") and n_s in ("", "0"):
                return
        if key == "nsfw":
            o_s = "" if _log_is_empty(old_val) else str(old_val).strip().lower()
            n_s = "" if _log_is_empty(new_val) else str(new_val).strip().lower()
            if o_s in ("", "false") and n_s in ("", "false"):
                return
        label = _LOG_KEY_LABELS.get(key, str(key_raw).strip())
        if not has_arrow:
            if not _log_is_empty(new_val):
                lines.append(f"• **{label}:** {_log_fmt_val(key, new_val, action)}")
            return
        o_empty, n_empty = _log_is_empty(old_val), _log_is_empty(new_val)
        if o_empty and n_empty:
            return
        if o_empty:
            lines.append(f"• **{label}:** {_log_fmt_val(key, new_val, action)}")
        elif n_empty:
            lines.append(f"• **{label}:** {_log_fmt_val(key, old_val, action)} (removed)")
        elif str(old_val).strip() != str(new_val).strip():
            lines.append(
                f"• **{label}:** From {_log_fmt_val(key, old_val, action)} to {_log_fmt_val(key, new_val, action)}"
            )

    # 1) Parsed JSON / list input
    parsed_list = raw_changes if isinstance(raw_changes, list) else None
    if parsed_list is None and isinstance(raw_changes, str):
        stripped = raw_changes.strip()
        if _log_is_empty(stripped):
            return lines, is_timeout, timeout_active, voice_mod
        if stripped.startswith("["):
            try:
                p = json.loads(stripped)
                if isinstance(p, list):
                    parsed_list = p
            except Exception:
                try:
                    p = ast.literal_eval(stripped)
                    if isinstance(p, list):
                        parsed_list = p
                except Exception:
                    parsed_list = None

    if parsed_list is not None:
        for item in parsed_list:
            if isinstance(item, dict) and "key" in item:
                k = item.get("key", "")
                old_v = item.get("old_value") if "old_value" in item else item.get("old", item.get("before"))
                new_v = item.get("new_value") if "new_value" in item else item.get("new", item.get("after"))
                if k in ("$add", "$remove") and isinstance(new_v, list):
                    names = [str(r.get("name", r.get("id", ""))) for r in new_v if isinstance(r, dict)]
                    if names:
                        _handle_pair(k, None, ", ".join(names), has_arrow=False)
                else:
                    _handle_pair(k, old_v, new_v, has_arrow=True)
        return lines[:12], is_timeout, timeout_active, voice_mod

    # 2) Raw text format from Kite (lines separated by \n)
    text = str(raw_changes)
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        k_raw, rest = line.split(":", 1)
        rest = rest.strip()
        if "→" in rest or "->" in rest:
            parts = re.split(r"\s*(?:→|->)\s*", rest, maxsplit=1)
            _handle_pair(k_raw, parts[0], parts[1] if len(parts) > 1 else "", has_arrow=True)
        else:
            _handle_pair(k_raw, None, rest, has_arrow=False)

    return lines[:12], is_timeout, timeout_active, voice_mod


def _log_fmt_mention(val, kind="user") -> str:
    s = _log_clean_str(val)
    if not s:
        return "Unknown"
    if s.startswith("<"):
        return s
    if s.isdigit():
        if kind == "role":
            return f"<@&{s}>"
        if kind == "channel":
            return f"<#{s}>"
        return f"<@{s}>"
    return s


def _log_send_webhook(channel_kind: str, embed: dict):
    url = SECURITY_LOG_WEBHOOK_URL if channel_kind == "security" else SERVER_LOG_WEBHOOK_URL
    if not url:
        return False, f"{channel_kind.upper()}_LOG_WEBHOOK_URL is not set", 500

    author_name = "NEBULA • SECURITY LOG" if channel_kind == "security" else "NEBULA • SERVER LOG"
    footer_text = "Nebula • Security System" if channel_kind == "security" else "Nebula • Server Operations"

    embed.setdefault("author", {"name": author_name})
    embed.setdefault("footer", {"text": footer_text})
    embed.setdefault("timestamp", datetime.now(timezone.utc).isoformat())

    payload = {
        "username": "AHMOSE LOGS",
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }
    resp = HTTP_SESSION.post(url, json=payload, timeout=10)
    if 200 <= resp.status_code < 300:
        return True, "sent", resp.status_code
    return False, f"discord_http_{resp.status_code}", 502


def _log_apply_thumb(embed: dict, avatar_url):
    url = _log_clean_str(avatar_url)
    if url.startswith("http"):
        embed["thumbnail"] = {"url": url}


@app.route("/logs/event", methods=["POST"])
def logs_event():
    ok, err_resp = _check_captcha_auth()
    if not ok:
        return err_resp

    data = _get_req_payload()
    event = _log_clean_str(data.get("event") or "audit_log").lower()
    if event in ("audit", "audit_log_entry", "audit_log_create"):
        event = "audit_log"

    # 1. Quick test to verify both channels
    if event == "test":
        target_ch = _log_clean_str(data.get("channel") or "all").lower()
        sent = []
        for ch in (["security", "server"] if target_ch == "all" else [target_ch]):
            if ch not in ("security", "server"):
                continue
            emb = {
                "title": "🧪 Logs Ready" if ch == "security" else "🧪 Server Logs Ready",
                "description": "**Status:** Connected successfully via `app.py`\n**Theme:** Unified NEBULA template is active",
                "color": _LOG_COLORS["purple"],
            }
            s_ok, msg, code = _log_send_webhook(ch, emb)
            sent.append({"channel": ch, "ok": s_ok, "status": msg, "code": code})
        all_ok = bool(sent) and all(x["ok"] for x in sent)
        return jsonify({"ok": all_ok, "results": sent}), (200 if all_ok else 500)

    # 2. Member join -> SECURITY-LOGS
    if event in ("member_join", "member_joined", "guild_member_add"):
        user_id = _log_clean_int(data.get("user_id"), "")
        mention = _log_fmt_mention(data.get("mention") or user_id or data.get("username"))
        count = _log_clean_int(data.get("member_count"), "?")
        is_bot = str(data.get("is_bot", "")).lower() in ("true", "1", "yes")
        created_ts = _log_to_unix(data.get("created_at"))
        created_str = f"<t:{created_ts}:R>" if created_ts else "N/A"

        if user_id and _log_is_duplicate(f"join:{user_id}", 10):
            return jsonify({"ok": True, "status": "skipped", "reason": "duplicate"})

        emb = {
            "title": "🤖 Bot Joined" if is_bot else "📥 Member Joined",
            "description": (
                f"**Member:** {mention}" + (f" (`{user_id}`)" if user_id else "") + "\n"
                f"**Status:** {'Bot added to the server' if is_bot else 'Pending verification'}"
            ),
            "color": _LOG_COLORS["amber"] if is_bot else _LOG_COLORS["green"],
            "fields": [
                {"name": "Account Age", "value": created_str, "inline": True},
                {"name": "Total Members", "value": count, "inline": True},
            ],
        }
        _log_apply_thumb(emb, data.get("avatar_url"))
        s_ok, msg, code = _log_send_webhook("security", emb)
        return jsonify({"ok": s_ok, "status": msg, "channel": "security"}), (200 if s_ok else code)

    # 3. Member leave -> SECURITY-LOGS
    if event in ("member_leave", "member_left", "guild_member_remove"):
        user_id = _log_clean_int(data.get("user_id"), "")
        username = _log_clean_str(data.get("username")) or (f"<@{user_id}>" if user_id else "Member")
        count = _log_clean_int(data.get("member_count"), "?")
        joined_ts = _log_to_unix(data.get("joined_at"))
        joined_str = f"<t:{joined_ts}:R>" if joined_ts else "N/A"

        if user_id and _log_is_duplicate(f"leave:{user_id}", 10):
            return jsonify({"ok": True, "status": "skipped", "reason": "duplicate"})

        emb = {
            "title": "📤 Member Left",
            "description": (
                f"**Member:** {username}" + (f" (`{user_id}`)" if user_id else "") + "\n"
                "**Action:** Left the server"
            ),
            "color": _LOG_COLORS["slate"],
            "fields": [
                {"name": "Joined", "value": joined_str, "inline": True},
                {"name": "Total Members", "value": count, "inline": True},
            ],
        }
        _log_apply_thumb(emb, data.get("avatar_url"))
        s_ok, msg, code = _log_send_webhook("security", emb)
        return jsonify({"ok": s_ok, "status": msg, "channel": "security"}), (200 if s_ok else code)

    # 4. Member verified -> SECURITY-LOGS (dedup for 30s)
    if event in ("member_verified", "verified"):
        user_id = _log_clean_int(data.get("user_id"), "")
        mention = _log_fmt_mention(data.get("mention") or user_id or data.get("username"))
        attempts = _log_clean_int(data.get("attempts_used"), "1")
        max_att = _log_clean_int(data.get("max_attempts"), "3")
        duration = _log_clean_int(data.get("duration_seconds"), "0")

        if user_id and _log_is_duplicate(f"verified:{user_id}", 30):
            return jsonify({"ok": True, "status": "skipped", "reason": "duplicate_verified"})

        emb = {
            "title": "✅ Member Verified",
            "description": (
                f"**Member:** {mention}" + (f" (`{user_id}`)" if user_id else "") + "\n"
                "**Status:** Passed math verification"
            ),
            "color": _LOG_COLORS["green"],
            "fields": [
                {"name": "Attempts", "value": f"{attempts} / {max_att}", "inline": True},
                {"name": "Duration", "value": f"{duration}s", "inline": True},
            ],
        }
        _log_apply_thumb(emb, data.get("avatar_url"))
        s_ok, msg, code = _log_send_webhook("security", emb)
        return jsonify({"ok": s_ok, "status": msg, "channel": "security"}), (200 if s_ok else code)

    # 5. Auto-kick & security actions -> SECURITY-LOGS
    if event in ("auto_kick", "security_action"):
        user_id = _log_clean_int(data.get("user_id") or data.get("target_id"), "")
        mention = _log_fmt_mention(data.get("mention") or user_id or data.get("username"))
        executor = _log_clean_str(data.get("executor")) or "Automated System (Ahmose Bot)"
        reason = _log_clean_str(data.get("reason")) or "No reason provided"
        raw_title = _log_clean_str(data.get("title")) or "Auto-Kick"
        title = f"🚨 {raw_title}" if raw_title[0].isalnum() else raw_title
        duration = _log_clean_str(data.get("duration"))

        if user_id and _log_is_duplicate(f"sec:{title}:{user_id}", 10):
            return jsonify({"ok": True, "status": "skipped", "reason": "duplicate"})

        emb = {
            "title": title,
            "description": (
                f"**Member:** {mention}" + (f" (`{user_id}`)" if user_id else "") + "\n"
                f"**By:** {executor}\n"
                f"**Reason:** {reason}"
            ),
            "color": _LOG_COLORS["red"],
        }
        if duration:
            emb["fields"] = [{"name": "Duration", "value": duration, "inline": True}]
        _log_apply_thumb(emb, data.get("avatar_url"))
        s_ok, msg, code = _log_send_webhook("security", emb)
        return jsonify({"ok": s_ok, "status": msg, "channel": "security"}), (200 if s_ok else code)
    # 6. Voice channel activity -> SERVER-LOGS (ignore self mute/deafen)
    if event in ("voice_update", "voice_state_update"):
        def _clean_count(val):
            if val is None or isinstance(val, bool):
                return None
            if isinstance(val, (int, float)):
                return max(0, int(val))
            s = str(val).strip()
            m = re.search(r"-?\d+", s)
            return max(0, int(m.group(0))) if m else None

        action = _log_clean_str(data.get("action")).lower()
        user_id = _log_clean_int(data.get("user_id"), "")
        mention = _log_fmt_mention(data.get("mention") or user_id or data.get("username"))
        b_ch = _log_clean_int(data.get("before_channel_id"), "")
        a_ch = _log_clean_int(data.get("after_channel_id"), "")
        b_ch_disp = f"<#{b_ch}>" if b_ch else (_log_clean_str(data.get("before_channel_name")) or "Voice Channel")
        a_ch_disp = f"<#{a_ch}>" if a_ch else (_log_clean_str(data.get("after_channel_name")) or "Voice Channel")

        old_count = _clean_count(data.get("old_count"))
        new_count = _clean_count(data.get("new_count"))
        single_count = _clean_count(data.get("count") if "count" in data else data.get("voice_count"))

        b_mute = str(data.get("before_mute", "")).lower() in ("true", "1", "yes")
        a_mute = str(data.get("after_mute", "")).lower() in ("true", "1", "yes")
        b_deaf = str(data.get("before_deaf", "")).lower() in ("true", "1", "yes")
        a_deaf = str(data.get("after_deaf", "")).lower() in ("true", "1", "yes")

        if not action:
            if not b_ch and a_ch:
                action = "join"
            elif b_ch and not a_ch:
                action = "leave"
            elif b_ch and a_ch and b_ch != a_ch:
                action = "move"

        if action in ("join", "leave", "move") and user_id:
            if _log_is_duplicate(f"voice:{action}:{user_id}:{b_ch}:{a_ch}", 3):
                return jsonify({"ok": True, "status": "skipped", "reason": "duplicate_voice"})

        _act = str(action_name or action_clean or "").lower().replace(" ", "_")
        _rsn = str(reason or "").lower()
        print(f"[Audit/Debug] act={action_name!r} clean={action_clean!r} reason={reason!r} target={target_disp!r}", flush=True)
        _act = str(action_name or action_clean or "").lower().replace(" ", "_")
        _rsn = str(reason or "").lower()
        _tgt = str(target_disp or "").lower()
        if ("channel_create" in _act or "channel_delete" in _act) and (
            any(k in _rsn for k in ("ticket opened by", "ticket closed by", "auto-created for nebula tickets"))
            or "ticket-" in _tgt
        ):
            return
        desc_lines = [f"**Member:** {mention}"]
        username = _log_clean_str(data.get("username"))
        if username:
            desc_lines.append(f"**Username:** `{username}`")
        fields = []

        if action == "join":
            title, color = "🔊 Voice Joined", _LOG_COLORS["green"]
            desc_lines.append(f"**Channel:** {a_ch_disp}")
            joined_cnt = new_count if new_count is not None else single_count
            if joined_cnt is not None:
                fields.append({"name": "Members in Channel", "value": f"`{joined_cnt}`", "inline": True})
        elif action == "leave":
            title, color = "🚪 Voice Left", _LOG_COLORS["slate"]
            desc_lines.append(f"**Channel:** {b_ch_disp}")
            left_cnt = old_count if old_count is not None else single_count
            if left_cnt is not None:
                fields.append({"name": "Remaining Members", "value": f"`{left_cnt}`", "inline": True})
        elif action == "move":
            title, color = "🔀 Voice Switched", _LOG_COLORS["purple"]
            desc_lines.append(f"**From:** {b_ch_disp}")
            desc_lines.append(f"**To:** {a_ch_disp}")
            if old_count is not None:
                fields.append({"name": "Previous Channel", "value": f"`{old_count}`", "inline": True})
            if new_count is not None:
                fields.append({"name": "New Channel", "value": f"`{new_count}`", "inline": True})
        elif "before_mute" in data and b_mute != a_mute:
            title = "🔇 Server Mute" if a_mute else "🎙️ Server Unmute"
            color = _LOG_COLORS["red"] if a_mute else _LOG_COLORS["blue"]
            desc_lines.append(f"**Channel:** {a_ch_disp if a_ch else 'Voice Channel'}")
        elif "before_deaf" in data and b_deaf != a_deaf:
            title = "🔕 Server Deafen" if a_deaf else "🎧 Server Undeafen"
            color = _LOG_COLORS["red"] if a_deaf else _LOG_COLORS["blue"]
            desc_lines.append(f"**Channel:** {a_ch_disp if a_ch else 'Voice Channel'}")
        else:
            return jsonify({"ok": True, "status": "skipped", "reason": "self_voice_state_ignored"})

        emb = {"title": title, "description": "\n".join(desc_lines), "color": color}
        if fields:
            emb["fields"] = fields
        _log_apply_thumb(emb, data.get("avatar_url"))
        s_ok, msg, code = _log_send_webhook("server", emb)
        return jsonify({"ok": s_ok, "status": msg, "channel": "server"}), (200 if s_ok else code)
    # 7. Message edits -> SERVER-LOGS
    if event in ("message_edit", "message_update"):
        is_bot = str(data.get("is_bot", "")).lower() in ("true", "1", "yes")
        if is_bot:
            return jsonify({"ok": True, "status": "skipped", "reason": "bot_message"})

        before_txt = str(data.get("before_content") or "").strip()
        after_txt = str(data.get("after_content") or "").strip()
        if before_txt == after_txt:
            return jsonify({"ok": True, "status": "skipped", "reason": "content_unchanged"})

        user_id = _log_clean_int(data.get("user_id"), "")
        mention = _log_fmt_mention(data.get("mention") or user_id or data.get("username"))
        channel_id = _log_clean_int(data.get("channel_id"), "")
        jump_url = _log_clean_str(data.get("jump_url"))

        ch_part = f"<#{channel_id}>" if channel_id else "Text Channel"
        link_part = f" • [Jump to Message]({jump_url})" if jump_url.startswith("http") else ""

        emb = {
            "title": "✏️ Message Edited",
            "description": f"**Member:** {mention}\n**Channel:** {ch_part}{link_part}",
            "color": _LOG_COLORS["amber"],
            "fields": [
                {"name": "Before", "value": (before_txt[:1000] if before_txt else "Empty"), "inline": False},
                {"name": "After", "value": (after_txt[:1000] if after_txt else "Empty"), "inline": False},
            ],
        }
        _log_apply_thumb(emb, data.get("avatar_url"))
        s_ok, msg, code = _log_send_webhook("server", emb)
        return jsonify({"ok": s_ok, "status": msg, "channel": "server"}), (200 if s_ok else code)

    # 8. Audit Log events from Kite -> smart routing between both channels
    action = re.sub(r"[\s\-]+", "_", _log_clean_str(data.get("action") or "unknown").lower())
    target_raw = _log_clean_str(data.get("target"))
    target_id = _log_clean_int(data.get("target_id"), "")
    executor_raw = _log_clean_str(data.get("executor") or data.get("executor_mention"))
    reason = _log_clean_str(data.get("reason"))

    if action in ("channel_create", "channel_delete") and any(
        k in (reason or "").lower() for k in (
            "ticket opened by",
            "ticket closed by",
            "auto-created for nebula tickets",
        )
    ):
        return jsonify({"ok": True, "status": "ignored_ticket_audit", "channel": "server"}), 200
    channel_kind, title, color_key = _AUDIT_ACTION_META.get(
        action,
        ("server", f"📋 {action.replace('_', ' ').title()}", "purple"),
    )

    raw_changes = data.get("changes")
    change_lines, is_timeout, timeout_active, voice_mod = _log_format_audit_changes(raw_changes, action)

    if is_timeout:
        channel_kind = "security"
        if timeout_active:
            title, color_key = "⏳ Member Timeout", "red"
        else:
            title, color_key = "✔️ Timeout Removed", "blue"
    elif voice_mod.get("mute") is not None or voice_mod.get("deaf") is not None:
        channel_kind = "server"
        m_val = voice_mod.get("mute")
        d_val = voice_mod.get("deaf")
        if m_val is not None and d_val is not None:
            title = "🔇 Server Mute & Deafen"
            color_key = "red" if (m_val or d_val) else "blue"
        elif m_val is not None:
            title = "🔇 Server Mute" if m_val else "🎙️ Server Unmute"
            color_key = "red" if m_val else "blue"
        else:
            title = "🔕 Server Deafen" if d_val else "🎧 Server Undeafen"
            color_key = "red" if d_val else "blue"

    # Ignore silent updates containing only default zero values
    is_update_action = action.endswith("_update") or action == "guild_update"
    if is_update_action and not change_lines and not reason:
        return jsonify({"ok": True, "status": "skipped", "reason": "noise_filtered"})
    # Deduplicate rapid Audit Log entries
    dedup_sig = hashlib.sha256(
        f"{action}:{target_id}:{executor_raw}:{json.dumps(change_lines, ensure_ascii=False)}".encode("utf-8")
    ).hexdigest()[:20]
    if _log_is_duplicate(f"audit:{dedup_sig}", 5):
        return jsonify({"ok": True, "status": "skipped", "reason": "duplicate_audit"})

    # Format target entity (extract deleted name and prevent flipped raw mentions)
    deleted_name = _log_extract_deleted_name(raw_changes)
    if target_id and action.startswith("member_"):
        target_disp = f"<@{target_id}>"
    elif target_id and action.startswith("role_") and not action.endswith("_delete"):
        target_disp = f"<@&{target_id}>"
    elif target_id and action.startswith("channel_") and not action.endswith("_delete"):
        target_disp = f"<#{target_id}>"
    elif deleted_name:
        target_disp = f"`{deleted_name}`"
    elif target_raw and not _log_is_raw_mention(target_raw):
        target_disp = f"`{target_raw}`"
    elif target_id:
        target_disp = f"`{target_id}`"
    else:
        target_disp = "Server"
    executor_disp = _log_fmt_mention(executor_raw) if executor_raw else "Unknown"
    if action.startswith("channel_"):
        target_label = "Channel"
    elif action.startswith("role_"):
        target_label = "Role"
    elif action.startswith("member_"):
        target_label = "Member"
    else:
        target_label = "Target"

    target_username = _log_clean_str(data.get("username") or data.get("target_username"))
    if (
        not target_username
        and action.startswith("member_")
        and target_raw
        and not _log_is_raw_mention(target_raw)
        and not target_raw.isdigit()
    ):
        target_username = target_raw

    desc_lines = [
        f"**{target_label}:** {target_disp}",
    ]
    if target_username and action.startswith("member_") and target_disp != f"`{target_username}`":
        desc_lines.append(f"**Username:** `{target_username}`")
    if target_id and target_disp != f"`{target_id}`":
        desc_lines.append(f"**{target_label} ID:** `{target_id}`")
    desc_lines.append(f"**By:** {executor_disp}")
    if reason:
        desc_lines.append(f"**Reason:** {reason}")

    emb = {
        "title": title,
        "description": "\n".join(desc_lines),
        "color": _LOG_COLORS[color_key],
    }

    is_delete_action = action.endswith("_delete")
    if is_delete_action and change_lines:
        cleaned_lines = []
        for line in change_lines:
            c_line = re.sub(r"\s*\(removed\)$", "", line)
            c_line = re.sub(r"^• \*\*Permissions:\*\* Removed \((.+)\)$", r"• **Permissions:** \1", c_line)
            if c_line == f"• **Name:** {target_disp}":
                continue
            cleaned_lines.append(c_line)
        change_lines = cleaned_lines

    if change_lines:
        changes_text = "\n".join(change_lines)
        if len(changes_text) > 1000:
            changes_text = changes_text[:985] + "\n..."
        field_name = "Details" if is_delete_action else "Changes"
        emb["fields"] = [{"name": field_name, "value": changes_text, "inline": False}]
    _log_apply_thumb(emb, data.get("icon_url") or data.get("avatar_url"))
    s_ok, msg, code = _log_send_webhook(channel_kind, emb)
    return jsonify({"ok": s_ok, "status": msg, "channel": channel_kind}), (200 if s_ok else code)
# --- نهاية محرّك السجلّات ---
# --- نظام الألوان الفلكية (Nebula Celestial Colors) ---
import threading
from urllib.parse import quote as _url_quote
from nacl.signing import VerifyKey
from nacl.exceptions import BadSignatureError

COLORS_CHANNEL_ID = "1582107860995940452"
COLORS_CUSTOM_ID = "nebula_color_select"
COLORS_DISCORD_API = "https://discord.com/api/v10"

_CELESTIAL_COLORS = [
    ("antares", "1587201577507233822", "Antares", "قلب العقرب", "🔴", "قلب العقرب • نجم أحمر قرمزي"),
    ("jupiter", "1587202009310822582", "Jupiter", "المشتري", "🟠", "المشتري • كوكب برتقالي كهرماني"),
    ("saturn",  "1587203596410421381", "Saturn",  "زحل", "🪐", "زحل • كوكب ذهبي شاحب"),
    ("canopus", "1587204329541206198", "Canopus", "سهيل", "✨", "سهيل • نجم عاجي دافئ"),
    ("sirius",  "1587204640540205180", "Sirius",  "الشعرى اليمانية", "❄️", "الشعرى اليمانية • نجم أبيض جليدي مزرقّ"),
    ("uranus",  "1587204954144251944", "Uranus",  "أورانوس", "🩵", "أورانوس • كوكب تركواز جليدي"),
    ("rigel",   "1587205202476277840", "Rigel",   "رجل الجبار", "🔵", "رجل الجبار • نجم أزرق ياقوتي"),
    ("neptune", "1587205347490140241", "Neptune", "نبتون", "🟣", "نبتون • كوكب أزرق نيلي"),
]

_CELESTIAL_MAP = {
    key: {"role_id": rid, "label": label, "ar": ar, "emoji": emoji, "desc": desc}
    for key, rid, label, ar, emoji, desc in _CELESTIAL_COLORS
}
_CELESTIAL_ROLE_IDS = [rid for _, rid, _, _, _, _ in _CELESTIAL_COLORS]


def _colors_discord_req(method: str, url: str, headers: dict, json_body=None):
    for attempt in range(2):
        resp = requests.request(method, url, headers=headers, json=json_body, timeout=10)
        if resp.status_code == 429 and attempt == 0:
            try:
                wait = float(resp.json().get("retry_after", 1.0))
            except Exception:
                wait = 1.0
            time.sleep(min(max(wait, 0.2), 2.5))
            continue
        return resp
    return resp


def _colors_edit_reply(app_id: str, token: str, content: str):
    if not app_id or not token:
        return
    url = f"{COLORS_DISCORD_API}/webhooks/{app_id}/{token}/messages/@original"
    try:
        requests.patch(
            url,
            json={"content": content, "allowed_mentions": {"parse": []}},
            timeout=10,
        )
    except Exception as e:
        print(f"[Colors] edit reply failed: {type(e).__name__}: {e}")


def _colors_apply_role_async(app_id: str, token: str, guild_id: str, user_id: str, current_roles: set, selected_key: str):
    bot_token = os.environ.get("COLORS_BOT_TOKEN", "").strip()
    if not bot_token:
        _colors_edit_reply(app_id, token, "⚠️ المتغيّر `COLORS_BOT_TOKEN` غير مضبوط على الخادم.")
        return

    headers = {
        "Authorization": f"Bot {bot_token}",
        "X-Audit-Log-Reason": _url_quote("Nebula Celestial Color Selector"),
    }

    if selected_key == "remove":
        to_remove = [rid for rid in _CELESTIAL_ROLE_IDS if rid in current_roles]
        if not to_remove:
            _colors_edit_reply(app_id, token, "ℹ️ لا يوجد لديك لون فلكي مُفعَّل حالياً.")
            return
        for rid in to_remove:
            url = f"{COLORS_DISCORD_API}/guilds/{guild_id}/members/{user_id}/roles/{rid}"
            resp = _colors_discord_req("DELETE", url, headers)
            if resp.status_code not in (200, 204):
                _colors_edit_reply(
                    app_id,
                    token,
                    f"⚠️ تعذّرت إزالة اللون (HTTP `{resp.status_code}`). تأكّد من صلاحية `Manage Roles` وترتيب رتبة البوت.",
                )
                return
        _colors_edit_reply(app_id, token, "✅ تمت إزالة لونك الفلكي والعودة للون الأساسي.")
        return

    choice = _CELESTIAL_MAP.get(selected_key)
    if not choice:
        _colors_edit_reply(app_id, token, "⚠️ خيار اللون غير معروف.")
        return

    target_rid = choice["role_id"]
    to_remove = [rid for rid in _CELESTIAL_ROLE_IDS if rid in current_roles and rid != target_rid]
    need_add = target_rid not in current_roles

    if not to_remove and not need_add:
        _colors_edit_reply(
            app_id,
            token,
            f"ℹ️ لونك الحالي هو {choice['emoji']} **{choice['label']}** ({choice['ar']}) بالفعل.",
        )
        return

    try:
        for rid in to_remove:
            url = f"{COLORS_DISCORD_API}/guilds/{guild_id}/members/{user_id}/roles/{rid}"
            resp = _colors_discord_req("DELETE", url, headers)
            if resp.status_code not in (200, 204):
                _colors_edit_reply(
                    app_id,
                    token,
                    f"⚠️ تعذّر تبديل اللون السابق (HTTP `{resp.status_code}`). تأكّد من صلاحية `Manage Roles` وترتيب رتبة البوت.",
                )
                return

        if need_add:
            url = f"{COLORS_DISCORD_API}/guilds/{guild_id}/members/{user_id}/roles/{target_rid}"
            resp = _colors_discord_req("PUT", url, headers)
            if resp.status_code not in (200, 204):
                _colors_edit_reply(
                    app_id,
                    token,
                    f"⚠️ تعذّر تفعيل اللون الجديد (HTTP `{resp.status_code}`). تأكّد أن رتبة البوت أعلى من `Antares`.",
                )
                return

        _colors_edit_reply(
            app_id,
            token,
            f"✅ تم تفعيل {choice['emoji']} **{choice['label']}** ({choice['ar']}) بنجاح.",
        )
    except Exception as e:
        print(f"[Colors] role update error: {type(e).__name__}: {e}")
        _colors_edit_reply(app_id, token, "⚠️ حدث خطأ مؤقت أثناء تحديث اللون، أعد المحاولة.")


def _colors_build_message_payload():
    options = [
        {
            "label": label,
            "value": key,
            "description": desc,
            "emoji": {"name": emoji},
        }
        for key, _, label, _, emoji, desc in _CELESTIAL_COLORS
    ]
    options.append({
        "label": "Remove Color",
        "value": "remove",
        "description": "إزالة اللون الفلكي الحالي والعودة للون الأساسي",
        "emoji": {"name": "🚫"},
    })

    return {
        "embeds": [
            {
                "title": "✨ Celestial Colors • ألوان السدم",
                "description": (
                    "Choose your celestial aura from the menu below.\n"
                    "Selecting a new star or planet automatically replaces your previous color.\n\n"
                    "اختر لونك الفلكي من القائمة بالأسفل؛ عند اختيار نجم أو كوكب جديد يُستبدل اللون السابق تلقائياً."
                ),
                "color": 0xA78BFA,
                "footer": {"text": "Nebula • Celestial Color System"},
            }
        ],
        "components": [
            {
                "type": 1,
                "components": [
                    {
                        "type": 3,
                        "custom_id": COLORS_CUSTOM_ID,
                        "placeholder": "Select a star or planet...",
                        "min_values": 1,
                        "max_values": 1,
                        "options": options,
                    }
                ],
            }
        ],
    }


@app.route("/colors/interactions", methods=["POST"])
def colors_interactions():
    public_key = os.environ.get("COLORS_PUBLIC_KEY", "").strip()
    if not public_key:
        return jsonify({"error": "COLORS_PUBLIC_KEY not set"}), 500

    signature = request.headers.get("X-Signature-Ed25519", "").strip()
    timestamp = request.headers.get("X-Signature-Timestamp", "").strip()
    if not signature or not timestamp:
        return "", 401

    raw_body = request.get_data(cache=True, as_text=False)
    try:
        verify_key = VerifyKey(bytes.fromhex(public_key))
        verify_key.verify(timestamp.encode("utf-8") + raw_body, bytes.fromhex(signature))
    except (BadSignatureError, ValueError, TypeError):
        return "", 401

    payload = json.loads(raw_body.decode("utf-8") or "{}")
    itype = payload.get("type")

    if itype == 1:
        return jsonify({"type": 1})

    if itype == 3:
        data = payload.get("data") or {}
        if data.get("custom_id") == COLORS_CUSTOM_ID:
            values = data.get("values") or []
            selected_key = str(values[0]).strip().lower() if values else ""
            guild_id = str(payload.get("guild_id") or "")
            member = payload.get("member") or {}
            user_id = str((member.get("user") or {}).get("id") or "")
            current_roles = {str(r) for r in (member.get("roles") or [])}
            app_id = str(payload.get("application_id") or "")
            token = str(payload.get("token") or "")

            if not guild_id or not user_id:
                return jsonify({
                    "type": 4,
                    "data": {"content": "⚠️ استخدم القائمة داخل السيرفر فقط.", "flags": 64},
                })

            threading.Thread(
                target=_colors_apply_role_async,
                args=(app_id, token, guild_id, user_id, current_roles, selected_key),
                daemon=True,
            ).start()
            return jsonify({"type": 5, "data": {"flags": 64}})

    return jsonify({"type": 4, "data": {"content": "تفاعل غير مدعوم.", "flags": 64}})


@app.route("/colors/deploy", methods=["POST"])
def colors_deploy():
    ok, err_resp = _check_captcha_auth()
    if not ok:
        return err_resp

    bot_token = os.environ.get("COLORS_BOT_TOKEN", "").strip()
    if not bot_token:
        return jsonify({"ok": False, "error": "COLORS_BOT_TOKEN not set"}), 500

    req_data = _get_req_payload()
    channel_id = str(req_data.get("channel_id") or COLORS_CHANNEL_ID).strip()
    message_id = str(req_data.get("message_id") or "").strip()

    headers = {
        "Authorization": f"Bot {bot_token}",
        "Content-Type": "application/json",
    }
    body = _colors_build_message_payload()

    if message_id.isdigit():
        url = f"{COLORS_DISCORD_API}/channels/{channel_id}/messages/{message_id}"
        resp = _colors_discord_req("PATCH", url, headers, body)
    else:
        url = f"{COLORS_DISCORD_API}/channels/{channel_id}/messages"
        resp = _colors_discord_req("POST", url, headers, body)

    if 200 <= resp.status_code < 300:
        msg = resp.json()
        return jsonify({
            "ok": True,
            "channel_id": channel_id,
            "message_id": msg.get("id"),
        })
    return jsonify({
        "ok": False,
        "status": resp.status_code,
        "error": resp.text[:400],
    }), 502
# --- نهاية نظام الألوان الفلكية ---
# --- نظام XP والمستويات (Neon PostgreSQL + AHMOSE BOT) ---
import asyncio
import psycopg2
import discord

XP_PER_MESSAGE = 10
XP_COOLDOWN_SECONDS = 60
XP_MIN_CHARS = 5
XP_RANK_COOLDOWN_SECONDS = 5
XP_TOP_COOLDOWN_SECONDS = 10
XP_TOP_LIMIT = 10

XP_EXCLUDED_CHANNEL_KEYWORDS = (
    "security-logs", "security_logs", "security logs",
    "server-logs", "server_logs", "server logs",
    "manager-chat", "manager_chat", "manager chat",
    "verify", "welcome", "rules", "announcements",
    "colours", "colors",
)

_xp_db_lock = threading.Lock()
_xp_render_lock = threading.Lock()
_xp_db_conn = None
_xp_cooldowns = {}
_xp_rank_cooldowns = {}
_xp_top_cooldowns = {}
_XP_LOCK_FD = None
_XP_BOT_STARTED = False
_XP_START_GUARD = threading.Lock()


def _xp_clean_env(name: str) -> str:
    return os.environ.get(name, "").strip().strip('"').strip("'")


def _xp_get_excluded_ids() -> set:
    raw = _xp_clean_env("XP_EXCLUDED_CHANNEL_IDS")
    return {x.strip() for x in raw.split(",") if x.strip().isdigit()}


def _xp_db_connect():
    dsn = _xp_clean_env("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set")
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://"):]
    kwargs = {"connect_timeout": 10}
    if "sslmode=" not in dsn.lower():
        kwargs["sslmode"] = "require"
    return psycopg2.connect(dsn, **kwargs)


def _xp_db_run(fn):
    global _xp_db_conn
    with _xp_db_lock:
        last_err = None
        for attempt in range(2):
            try:
                if _xp_db_conn is None or _xp_db_conn.closed != 0:
                    _xp_db_conn = _xp_db_connect()
                return fn(_xp_db_conn)
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                last_err = e
                try:
                    if _xp_db_conn is not None:
                        _xp_db_conn.close()
                except Exception:
                    pass
                _xp_db_conn = None
                if attempt == 0:
                    time.sleep(0.3)
                    continue
                raise
            except Exception:
                try:
                    if _xp_db_conn is not None and _xp_db_conn.closed == 0:
                        _xp_db_conn.rollback()
                except Exception:
                    pass
                raise
        raise last_err


def _xp_init_db():
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_xp (
                    guild_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    xp INTEGER NOT NULL DEFAULT 0,
                    level INTEGER NOT NULL DEFAULT 0,
                    total_xp INTEGER NOT NULL DEFAULT 0,
                    messages INTEGER NOT NULL DEFAULT 0,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (guild_id, user_id)
                )
                """
            )
        conn.commit()

    _xp_db_run(_op)


def _xp_award_message(guild_id: int, user_id: int, gain: int = XP_PER_MESSAGE):
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_xp (guild_id, user_id, xp, level, total_xp, messages, updated_at)
                VALUES (%s, %s, 0, 0, 0, 0, NOW())
                ON CONFLICT (guild_id, user_id) DO NOTHING
                """,
                (guild_id, user_id),
            )
            cur.execute(
                "SELECT xp, level, total_xp, messages FROM user_xp "
                "WHERE guild_id = %s AND user_id = %s FOR UPDATE",
                (guild_id, user_id),
            )
            old_xp, old_level, old_total, old_msgs = cur.fetchone()
            new_xp = old_xp + gain
            new_level = old_level
            new_total = old_total + gain
            new_msgs = old_msgs + 1

            _, threshold = get_tier_info(new_level)
            leveled_up = False
            while new_xp >= threshold:
                new_xp -= threshold
                new_level += 1
                _, threshold = get_tier_info(new_level)
                leveled_up = True

            cur.execute(
                """
                UPDATE user_xp
                SET xp = %s, level = %s, total_xp = %s, messages = %s, updated_at = NOW()
                WHERE guild_id = %s AND user_id = %s
                """,
                (new_xp, new_level, new_total, new_msgs, guild_id, user_id),
            )
        conn.commit()
        return new_xp, new_level, old_level, leveled_up

    return _xp_db_run(_op)


def _xp_get_user(guild_id: int, user_id: int):
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT xp, level, total_xp, messages FROM user_xp "
                "WHERE guild_id = %s AND user_id = %s",
                (guild_id, user_id),
            )
            row = cur.fetchone()
        conn.commit()
        return row if row else (0, 0, 0, 0)

    return _xp_db_run(_op)

def _xp_get_leaderboard(guild_id: int, caller_id: int, limit: int = XP_TOP_LIMIT):
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH ranked AS (
                    SELECT
                        user_id,
                        xp,
                        level,
                        total_xp,
                        messages,
                        ROW_NUMBER() OVER (
                            ORDER BY level DESC, xp DESC, total_xp DESC, updated_at ASC
                        ) AS rank_pos,
                        COUNT(*) OVER () AS total_users
                    FROM user_xp
                    WHERE guild_id = %s
                )
                SELECT user_id, xp, level, total_xp, messages, rank_pos, total_users
                FROM ranked
                WHERE rank_pos <= %s OR user_id = %s
                ORDER BY rank_pos ASC
                """,
                (guild_id, limit, caller_id),
            )
            rows = cur.fetchall()
        conn.commit()
        return rows

    return _xp_db_run(_op)


def _xp_build_leaderboard_embed(rows: list, caller_id: int, limit: int = XP_TOP_LIMIT):
    if not rows:
        emb = discord.Embed(
            title="🏆 Top Members",
            description="No XP data has been recorded yet.",
            color=0xA78BFA,
            timestamp=datetime.now(timezone.utc),
        )
        emb.set_author(name="NEBULA • LEADERBOARD")
        emb.set_footer(text="Nebula • Ranked Members: 0")
        return emb

    total_users = int(rows[0][6])
    top_rows = [r for r in rows if int(r[5]) <= limit]
    caller_row = next((r for r in rows if int(r[0]) == caller_id), None)

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []
    for user_id, xp, level, total_xp, messages, rank_pos, _ in top_rows:
        pos = int(rank_pos)
        lvl = int(level)
        tot = int(total_xp)
        tier_name, _ = get_tier_info(lvl)
        prefix = medals.get(pos, f"`#{pos}`")
        lines.append(
            f"{prefix} <@{user_id}> — **LVL {lvl}** • `{tot:,} XP` • `{tier_name}`"
        )

    emb = discord.Embed(
        title="🏆 Top Members",
        description="\n".join(lines),
        color=0xA78BFA,
        timestamp=datetime.now(timezone.utc),
    )
    emb.set_author(name="NEBULA • LEADERBOARD")
    if caller_row is not None:
        c_pos = int(caller_row[5])
        c_lvl = int(caller_row[2])
        c_tot = int(caller_row[3])
        emb.set_footer(
            text=f"Your Rank: #{c_pos} / {total_users} • LVL {c_lvl} • {c_tot:,} Total XP"
        )
    else:
        emb.set_footer(text=f"Nebula • Ranked Members: {total_users}")
    return emb


def _xp_is_channel_excluded(channel) -> bool:
    excluded_ids = _xp_get_excluded_ids()
    ch_id = str(getattr(channel, "id", ""))
    if ch_id in excluded_ids:
        return True
    parent = getattr(channel, "parent", None)
    if parent is not None and str(getattr(parent, "id", "")) in excluded_ids:
        return True

    names = [str(getattr(channel, "name", "")).lower()]
    if parent is not None:
        names.append(str(getattr(parent, "name", "")).lower())

    for n in names:
        if any(k in n for k in XP_EXCLUDED_CHANNEL_KEYWORDS):
            return True
    return False


def _xp_count_meaningful_chars(content: str) -> int:
    text = re.sub(r"https?://\S+", "", content or "")
    text = re.sub(r"<a?:\w+:\d+>", "", text)
    return sum(1 for ch in text if ch.isalnum())


def _xp_get_avatar_url(user) -> str:
    try:
        return str(user.display_avatar.with_format("png").with_size(256).url)
    except Exception:
        try:
            return str(user.display_avatar.url)
        except Exception:
            return ""


def _xp_render_levelup_bytes(avatar_url: str, name: str, old_level: int, level: int) -> bytes:
    with _xp_render_lock:
        with app.test_request_context(
            "/levelup",
            query_string={
                "avatar": avatar_url,
                "name": name,
                "old_level": str(old_level),
                "level": str(level),
            },
        ):
            resp = levelup_card()
            try:
                resp.direct_passthrough = False
                return resp.get_data()
            finally:
                resp.close()


def _xp_build_levelup_payload(member, old_level: int, new_level: int):
    tier_name, next_threshold = get_tier_info(new_level)
    tier_hex = {
        "BRONZE": 0xCD7F32,
        "SILVER": 0x94B2DA,
        "GOLD": 0xF5B942,
    }.get(tier_name, 0xA78BFA)

    if old_level < 20 <= new_level:
        content = f"🥇🌟 قمة المدار في السُّدم! مبروك {member.mention}!\nThe zenith of NEBULA awaits you!"
        emb = discord.Embed(
            title="🥇 Gold Tier Unlocked",
            description=(
                f"بلغتَ ذروة المدار في **السُّدم**! بتألّق حضورك وثراء مساهماتك، تخطّيتَ الفئة الفضية "
                f"ودخلتَ **الفئة الذهبية** عند المستوى **{new_level}** لتكون من أبرز نجوم هذا الفضاء.\n\n"
                f"You have reached the zenith of **NEBULA**! Through lasting presence and meaningful "
                f"contributions, you have ascended from Silver into the **Gold Tier** at **Level {new_level}**, "
                f"standing among the brightest stars of our cosmos."
            ),
            color=tier_hex,
            timestamp=datetime.now(timezone.utc),
        )
        emb.set_author(name="NEBULA • TIER PROMOTION")
        emb.add_field(name="Tier", value=f"`{tier_name}`", inline=True)
        emb.add_field(name="Progress", value=f"`LVL {old_level} → {new_level}`", inline=True)
        emb.add_field(name="Next Goal", value=f"`{next_threshold:,} XP`", inline=True)
        emb.set_footer(text=f"Nebula • Leveling System • {tier_name} TIER")
    elif old_level < 10 <= new_level:
        content = f"🥈✨ إنجاز جديد في سماء السُّدم! مبروك {member.mention}!\nA new milestone across NEBULA!"
        emb = discord.Embed(
            title="🥈 Silver Tier Unlocked",
            description=(
                f"أضأتَ فضاء **السُّدم** بحضورك وتفاعلك، وتجاوزتَ مرحلة البداية لترتقي بجدارة "
                f"من البرونزية إلى **الفئة الفضية** عند المستوى **{new_level}**.\n\n"
                f"Your curiosity and steady presence shine brighter across **NEBULA** — "
                f"you have risen from Bronze and earned your place in the **Silver Tier** at **Level {new_level}**."
            ),
            color=tier_hex,
            timestamp=datetime.now(timezone.utc),
        )
        emb.set_author(name="NEBULA • TIER PROMOTION")
        emb.add_field(name="Tier", value=f"`{tier_name}`", inline=True)
        emb.add_field(name="Progress", value=f"`LVL {old_level} → {new_level}`", inline=True)
        emb.add_field(name="Next Goal", value=f"`{next_threshold:,} XP`", inline=True)
        emb.set_footer(text=f"Nebula • Leveling System • {tier_name} TIER")
    else:
        content = (
            f"🎉 تهانينا {member.mention}!\n"
            f"Congratulations on reaching Level {new_level}!"
        )
        emb = discord.Embed(color=tier_hex)
        emb.set_author(name="NEBULA • LEVEL UP")
        emb.set_footer(text=f"Next Goal: {next_threshold:,} XP")

    emb.set_image(url="attachment://levelup.png")
    return content, emb
def _xp_render_rank_bytes(avatar_url: str, name: str, level: int, xp: int) -> bytes:
    with _xp_render_lock:
        with app.test_request_context(
            "/rank",
            query_string={
                "avatar": avatar_url,
                "name": name,
                "level": str(level),
                "xp": str(xp),
            },
        ):
            resp = rank_card()
            try:
                resp.direct_passthrough = False
                return resp.get_data()
            finally:
                resp.close()

# --- Welcome After Verify & Member Join Log (AHMOSE BOT) ---
WELCOME_CHANNEL_NAME = "welcome"
WELCOME_DISCORD_API = "https://discord.com/api/v10"
_welcome_state_lock = threading.Lock()
_welcome_state = {
    "guild_id": None,
    "guild_member_counts": {},
    "channel_cache": {},
}


def _welcome_update_guild_cache(guild_id, member_count):
    if not guild_id:
        return
    gid = str(guild_id)
    with _welcome_state_lock:
        if _welcome_state["guild_id"] is None:
            _welcome_state["guild_id"] = gid
        if member_count is not None:
            try:
                _welcome_state["guild_member_counts"][gid] = int(member_count)
            except (ValueError, TypeError):
                pass


def _welcome_get_cached_member_count(guild_id: str):
    with _welcome_state_lock:
        return _welcome_state["guild_member_counts"].get(str(guild_id))


def _welcome_discord_req(method: str, url: str, headers: dict, **kwargs):
    kwargs.setdefault("timeout", 15)
    resp = None
    for attempt in range(2):
        resp = requests.request(method, url, headers=headers, **kwargs)
        if resp.status_code == 429 and attempt == 0:
            try:
                wait = float(resp.json().get("retry_after", 1.0))
            except Exception:
                wait = 1.0
            time.sleep(min(max(wait, 0.2), 2.5))
            continue
        return resp
    return resp


def _welcome_resolve_guild_id(token: str, req_guild_id=None) -> str:
    candidate = str(req_guild_id or "").strip()
    if candidate.isdigit():
        return candidate

    for env_key in ("WELCOME_GUILD_ID", "GUILD_ID"):
        env_gid = _xp_clean_env(env_key)
        if env_gid.isdigit():
            return env_gid

    with _welcome_state_lock:
        cached = _welcome_state["guild_id"]
    if cached and str(cached).isdigit():
        return str(cached)

    headers = {"Authorization": f"Bot {token}"}
    resp = _welcome_discord_req("GET", f"{WELCOME_DISCORD_API}/users/@me/guilds", headers)
    if resp.status_code == 200:
        guilds = resp.json() or []
        if guilds:
            gid = str(guilds[0].get("id") or "")
            if gid.isdigit():
                with _welcome_state_lock:
                    _welcome_state["guild_id"] = gid
                return gid
    else:
        print(f"[Welcome] Failed to resolve guild ID (HTTP {resp.status_code}): {resp.text[:200]}", flush=True)
    return ""


def _welcome_resolve_channel_id(token: str, guild_id: str) -> str:
    env_cid = _xp_clean_env("WELCOME_CHANNEL_ID")
    if env_cid.isdigit():
        return env_cid

    now = time.time()
    with _welcome_state_lock:
        entry = _welcome_state["channel_cache"].get(guild_id)
        if entry and now < entry[1]:
            return entry[0]

    headers = {"Authorization": f"Bot {token}"}
    resp = _welcome_discord_req("GET", f"{WELCOME_DISCORD_API}/guilds/{guild_id}/channels", headers)
    if resp.status_code != 200:
        print(f"[Welcome] Failed to list channels (HTTP {resp.status_code}): {resp.text[:200]}", flush=True)
        return ""

    channels = resp.json() or []
    target_name = WELCOME_CHANNEL_NAME.lower()
    exact_text = None
    partial_text = None
    fallback_ann = None

    for ch in channels:
        if not isinstance(ch, dict):
            continue
        ch_type = ch.get("type")
        ch_id = str(ch.get("id") or "")
        ch_name = str(ch.get("name") or "").strip().lower()
        if not ch_id.isdigit() or not ch_name:
            continue
        if ch_type == 0:
            if ch_name == target_name:
                exact_text = ch_id
                break
            if target_name in ch_name and partial_text is None:
                partial_text = ch_id
        elif ch_type == 5 and target_name in ch_name and fallback_ann is None:
            fallback_ann = ch_id

    chosen = exact_text or partial_text or fallback_ann or ""
    if chosen:
        with _welcome_state_lock:
            _welcome_state["channel_cache"][guild_id] = (chosen, now + 300)
    else:
        print(
            f"[Welcome] No '{WELCOME_CHANNEL_NAME}' channel found in guild {guild_id}. "
            "Set WELCOME_CHANNEL_ID in Render if renamed.",
            flush=True,
        )
    return chosen


def _welcome_build_avatar_url(guild_id: str, user_id: str, member_data: dict, user_obj: dict) -> str:
    guild_av = member_data.get("avatar")
    if guild_av:
        return f"https://cdn.discordapp.com/guilds/{guild_id}/users/{user_id}/avatars/{guild_av}.png?size=256"
    global_av = user_obj.get("avatar")
    if global_av:
        return f"https://cdn.discordapp.com/avatars/{user_id}/{global_av}.png?size=256"
    try:
        idx = (int(user_id) >> 22) % 6
    except (ValueError, TypeError):
        idx = 0
    return f"https://cdn.discordapp.com/embed/avatars/{idx}.png"


def _welcome_render_bytes(avatar_url: str, name: str, count, joined_ts) -> bytes:
    with _xp_render_lock:
        with app.test_request_context(
            "/welcome",
            query_string={
                "avatar": avatar_url,
                "name": name,
                "count": str(count),
                "joined": "" if joined_ts is None else str(joined_ts),
            },
        ):
            resp = welcome_card()
            try:
                resp.direct_passthrough = False
                return resp.get_data()
            finally:
                resp.close()


def _welcome_send_after_verify(user_id: str, req_guild_id=None):
    try:
        uid = str(user_id or "").strip()
        if not uid.isdigit():
            return
        if _log_is_duplicate(f"welcome_verified:{uid}", 60):
            print(f"[Welcome] Skipped duplicate welcome for {uid}.", flush=True)
            return

        token = _xp_clean_env("AHMOSE_BOT_TOKEN")
        if not token:
            print("[Welcome] AHMOSE_BOT_TOKEN is not set, cannot send welcome.", flush=True)
            return

        guild_id = _welcome_resolve_guild_id(token, req_guild_id)
        if not guild_id:
            print(f"[Welcome] Could not determine guild_id for user {uid}.", flush=True)
            return

        channel_id = _welcome_resolve_channel_id(token, guild_id)
        if not channel_id:
            return

        headers = {"Authorization": f"Bot {token}"}
        mem_resp = _welcome_discord_req(
            "GET",
            f"{WELCOME_DISCORD_API}/guilds/{guild_id}/members/{uid}",
            headers,
        )
        if mem_resp.status_code != 200:
            print(
                f"[Welcome] Member fetch failed for {uid} (HTTP {mem_resp.status_code}): {mem_resp.text[:200]}",
                flush=True,
            )
            return

        member_data = mem_resp.json() or {}
        user_obj = member_data.get("user") or {}
        if user_obj.get("bot"):
            return

        raw_name = (
            member_data.get("nick")
            or user_obj.get("global_name")
            or user_obj.get("username")
            or "Member"
        )
        display_name = "".join(ch for ch in str(raw_name) if ord(ch) < 0x10000 and ch.isprintable()).strip()
        if not display_name:
            display_name = str(user_obj.get("username") or "Member").strip() or "Member"

        avatar_url = _welcome_build_avatar_url(guild_id, uid, member_data, user_obj)
        joined_ts = _log_to_unix(member_data.get("joined_at")) or int(time.time())

        member_count = _welcome_get_cached_member_count(guild_id)
        if member_count is None:
            g_resp = _welcome_discord_req(
                "GET",
                f"{WELCOME_DISCORD_API}/guilds/{guild_id}?with_counts=true",
                headers,
            )
            if g_resp.status_code == 200:
                g_data = g_resp.json() or {}
                approx = g_data.get("approximate_member_count")
                if approx is not None:
                    member_count = approx
        if member_count is None:
            member_count = "?"

        jpeg_bytes = _welcome_render_bytes(avatar_url, display_name, member_count, joined_ts)

        payload_json = {
            "content": f"هلا بك <@{uid}> 👋",
            "allowed_mentions": {"parse": [], "users": [uid]},
            "attachments": [{"id": 0, "filename": "welcome.jpg"}],
        }
        send_resp = _welcome_discord_req(
            "POST",
            f"{WELCOME_DISCORD_API}/channels/{channel_id}/messages",
            headers,
            data={"payload_json": json.dumps(payload_json, ensure_ascii=False)},
            files={"files[0]": ("welcome.jpg", BytesIO(jpeg_bytes), "image/jpeg")},
        )
        if 200 <= send_resp.status_code < 300:
            print(
                f"[Welcome] Sent welcome card for {uid} ({display_name}) to channel {channel_id} (#{member_count}).",
                flush=True,
            )
        else:
            print(
                f"[Welcome] Send failed for {uid} to {channel_id} (HTTP {send_resp.status_code}): {send_resp.text[:250]}",
                flush=True,
            )
    except Exception as e:
        print(f"[Welcome] Error for {user_id}: {type(e).__name__}: {e}", flush=True)


def _welcome_trigger_after_verify(user_id: str, req_guild_id=None):
    threading.Thread(
        target=_welcome_send_after_verify,
        args=(str(user_id), req_guild_id),
        name=f"nebula-welcome-{user_id}",
        daemon=True,
    ).start()


def _log_member_join_sync(member):
    try:
        user_id = str(getattr(member, "id", "") or "")
        if not user_id or _log_is_duplicate(f"join:{user_id}", 10):
            return

        is_bot = bool(getattr(member, "bot", False))
        created_at = getattr(member, "created_at", None)
        created_str = f"<t:{int(created_at.timestamp())}:R>" if created_at else "N/A"
        guild = getattr(member, "guild", None)
        total_members = getattr(guild, "member_count", None) if guild is not None else None
        count_str = str(total_members) if total_members is not None else "?"

        emb = {
            "title": "🤖 Bot Joined" if is_bot else "📥 Member Joined",
            "description": (
                f"**Member:** {member.mention} (`{user_id}`)\n"
                f"**Status:** {'Bot added to the server' if is_bot else 'Pending verification'}"
            ),
            "color": _LOG_COLORS["amber"] if is_bot else _LOG_COLORS["green"],
            "fields": [
                {"name": "Account Age", "value": created_str, "inline": True},
                {"name": "Total Members", "value": count_str, "inline": True},
            ],
        }
        _log_apply_thumb(emb, _xp_get_avatar_url(member))
        s_ok, msg, code = _log_send_webhook("security", emb)
        print(f"[Welcome/Log] Member join log for {user_id}: ok={s_ok} status={msg} code={code}", flush=True)
    except Exception as e:
        print(f"[Welcome/Log] Member join log error: {type(e).__name__}: {e}", flush=True)

def _log_member_leave_sync(member):
    try:
        user_id = str(getattr(member, "id", "") or "")
        if not user_id or _log_is_duplicate(f"leave:{user_id}", 10):
            return

        is_bot = bool(getattr(member, "bot", False))
        display_name = getattr(member, "display_name", None) or getattr(member, "name", None)
        member_label = str(display_name).strip() if display_name else f"<@{user_id}>"
        joined_at = getattr(member, "joined_at", None)
        joined_str = f"<t:{int(joined_at.timestamp())}:R>" if joined_at else "N/A"
        guild = getattr(member, "guild", None)
        total_members = getattr(guild, "member_count", None) if guild is not None else None
        count_str = str(total_members) if total_members is not None else "?"

        emb = {
            "title": "🤖 Bot Left" if is_bot else "📤 Member Left",
            "description": (
                f"**Member:** {member_label} (`{user_id}`)\n"
                f"**Action:** {'Bot removed from the server' if is_bot else 'Left the server'}"
            ),
            "color": _LOG_COLORS["slate"],
            "fields": [
                {"name": "Joined", "value": joined_str, "inline": True},
                {"name": "Total Members", "value": count_str, "inline": True},
            ],
        }
        _log_apply_thumb(emb, _xp_get_avatar_url(member))
        s_ok, msg, code = _log_send_webhook("security", emb)
        print(f"[Welcome/Log] Member leave log for {user_id}: ok={s_ok} status={msg} code={code}", flush=True)
    except Exception as e:
        print(f"[Welcome/Log] Member leave log error: {type(e).__name__}: {e}", flush=True)
       
def _log_voice_state_sync(
    user_id: str,
    mention: str,
    username: str,
    avatar_url: str,
    b_ch_id: str,
    b_ch_name: str,
    a_ch_id: str,
    a_ch_name: str,
    old_count,
    new_count,
    b_mute: bool,
    a_mute: bool,
    b_deaf: bool,
    a_deaf: bool,
):
    try:
        if not user_id:
            return

        if not b_ch_id and a_ch_id:
            action = "join"
        elif b_ch_id and not a_ch_id:
            action = "leave"
        elif b_ch_id and a_ch_id and b_ch_id != a_ch_id:
            action = "move"
        else:
            action = ""

        if action in ("join", "leave", "move"):
            if _log_is_duplicate(f"voice:{action}:{user_id}:{b_ch_id}:{a_ch_id}", 3):
                return

        b_ch_disp = f"<#{b_ch_id}>" if b_ch_id else (b_ch_name or "Voice Channel")
        a_ch_disp = f"<#{a_ch_id}>" if a_ch_id else (a_ch_name or "Voice Channel")

        desc_lines = [f"**Member:** {mention}"]
        if username:
            desc_lines.append(f"**Username:** `{username}`")
        fields = []

        if action == "join":
            title, color = "🔊 Voice Joined", _LOG_COLORS["green"]
            desc_lines.append(f"**Channel:** {a_ch_disp}")
            if new_count is not None:
                fields.append({"name": "Members in Channel", "value": f"`{new_count}`", "inline": True})
        elif action == "leave":
            title, color = "🚪 Voice Left", _LOG_COLORS["slate"]
            desc_lines.append(f"**Channel:** {b_ch_disp}")
            if old_count is not None:
                fields.append({"name": "Remaining Members", "value": f"`{old_count}`", "inline": True})
        elif action == "move":
            title, color = "🔀 Voice Switched", _LOG_COLORS["purple"]
            desc_lines.append(f"**From:** {b_ch_disp}")
            desc_lines.append(f"**To:** {a_ch_disp}")
            if old_count is not None:
                fields.append({"name": "Previous Channel", "value": f"`{old_count}`", "inline": True})
            if new_count is not None:
                fields.append({"name": "New Channel", "value": f"`{new_count}`", "inline": True})
        elif b_mute != a_mute:
            if _log_is_duplicate(f"voice:mute:{user_id}:{int(a_mute)}", 3):
                return
            title = "🔇 Server Mute" if a_mute else "🎙️ Server Unmute"
            color = _LOG_COLORS["red"] if a_mute else _LOG_COLORS["blue"]
            desc_lines.append(f"**Channel:** {a_ch_disp if a_ch_id else 'Voice Channel'}")
        elif b_deaf != a_deaf:
            if _log_is_duplicate(f"voice:deaf:{user_id}:{int(a_deaf)}", 3):
                return
            title = "🔕 Server Deafen" if a_deaf else "🎧 Server Undeafen"
            color = _LOG_COLORS["red"] if a_deaf else _LOG_COLORS["blue"]
            desc_lines.append(f"**Channel:** {a_ch_disp if a_ch_id else 'Voice Channel'}")
        else:
            return

        emb = {"title": title, "description": "\n".join(desc_lines), "color": color}
        if fields:
            emb["fields"] = fields
        _log_apply_thumb(emb, avatar_url)
        s_ok, msg, code = _log_send_webhook("server", emb)
        print(f"[Voice/Log] {action or 'state'} for {user_id}: ok={s_ok} status={msg} code={code}", flush=True)
    except Exception as e:
        print(f"[Voice/Log] Error: {type(e).__name__}: {e}", flush=True)


def _log_audit_entry_sync(entry):
    try:
        entry_id = str(getattr(entry, "id", "") or "")
        if not entry_id or _log_is_duplicate(f"audit:{entry_id}", 15):
            return

        action_obj = getattr(entry, "action", None)
        action_name = getattr(action_obj, "name", "") if action_obj is not None else ""
        action_clean = str(action_name or "").replace("_", " ").title() or "Unknown Action"

        user = getattr(entry, "user", None)
        target = getattr(entry, "target", None)
        reason = str(getattr(entry, "reason", None) or "").strip()

        actor_id = str(getattr(user, "id", "") or "") if user is not None else ""
        actor_disp = user.mention if hasattr(user, "mention") else (actor_id or "Unknown")
        actor_name = str(getattr(user, "name", "") or "") if user is not None else ""

        target_id = str(getattr(target, "id", "") or "") if target is not None else ""
        if hasattr(target, "mention"):
            target_disp = target.mention
        elif hasattr(target, "name") and target.name:
            target_disp = f"**{target.name}**" + (f" (`{target_id}`)" if target_id else "")
        elif target_id:
            target_disp = f"`{target_id}`"
        else:
            target_disp = "N/A"

        security_keywords = ("ban", "kick", "unban", "prune", "bot_add", "member_role_update", "overwrite")
        is_security = any(k in action_name.lower() for k in security_keywords)
        channel_kind = "security" if is_security else "server"

        if "delete" in action_name.lower() or "ban" in action_name.lower() or "kick" in action_name.lower():
            color = _LOG_COLORS["red"]
        elif "create" in action_name.lower() or "unban" in action_name.lower():
            color = _LOG_COLORS["green"]
        else:
            color = _LOG_COLORS["blue"]

        _act = str(action_name or action_clean or "").lower().replace(" ", "_")
        _rsn = str(reason or "").lower()
        _tgt = str(target_disp or "").lower()
        if ("channel_create" in _act or "channel_delete" in _act) and (
            any(k in _rsn for k in ("ticket opened by", "ticket closed by", "auto-created for nebula tickets"))
            or "ticket-" in _tgt
        ):
            return
        desc_lines = [
            f"**Action:** `{action_clean}`",
            f"**By:** {actor_disp}" + (f" (`{actor_name}`)" if actor_name else ""),
            f"**Target:** {target_disp}",
        ]
        if reason:
            desc_lines.append(f"**Reason:** {reason}")

        emb = {
            "title": "🛡️ Audit Log" if is_security else "📋 Server Audit Log",
            "description": "\n".join(desc_lines),
            "color": color,
        }
        if user is not None:
            _log_apply_thumb(emb, _xp_get_avatar_url(user))

        s_ok, msg, code = _log_send_webhook(channel_kind, emb)
        print(f"[Audit/Log] {action_name} ({entry_id}): ok={s_ok} status={msg} code={code}", flush=True)
    except Exception as e:
        print(f"[Audit/Log] Error: {type(e).__name__}: {e}", flush=True)
        
def _run_xp_bot(token: str, enable_members: bool = True):
    intents = discord.Intents.default()
    
    intents.guilds = True
    intents.messages = True
    intents.message_content = True
    intents.members = enable_members
    intents.voice_states = True
    intents.moderation = True

    client = discord.Client(intents=intents)
    db_ready = {"ok": False}

    _AUTO_KICK_ROLE_ID = 1582126594947022971
    _AUTO_KICK_LOG_CH_ID = 1582174106961580043
    _AUTO_KICK_AFTER_SEC = 86400
    _auto_kick_started = {"ok": False}

    async def _auto_kick_loop():
        await client.wait_until_ready()
        while not client.is_closed():
            try:
                now = discord.utils.utcnow()
                for guild in client.guilds:
                    for member in list(guild.members):
                        if member.bot or not member.joined_at:
                            continue
                        if any(r.id == _AUTO_KICK_ROLE_ID for r in member.roles):
                            continue
                        age_sec = (now - member.joined_at).total_seconds()
                        if age_sec < _AUTO_KICK_AFTER_SEC:
                            continue
                        try:
                            await member.kick(reason="Unverified after 24 hours")
                            print(f"[AutoKick] Kicked {member} ({member.id})", flush=True)
                            ch = guild.get_channel(_AUTO_KICK_LOG_CH_ID) or client.get_channel(_AUTO_KICK_LOG_CH_ID)
                            if ch is not None:
                                emb = discord.Embed(
                                    title="⏰ Auto-Kick (Unverified)",
                                    color=0xE74C3C,
                                    timestamp=now,
                                )
                                emb.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=False)
                                emb.add_field(name="Reason", value="Unverified after 24 hours", inline=False)
                                await ch.send(embed=emb)
                        except Exception as ke:
                            print(f"[AutoKick] Failed {member.id}: {type(ke).__name__}: {ke}", flush=True)
            except Exception as e:
                print(f"[AutoKick] Loop error: {type(e).__name__}: {e}", flush=True)
            await asyncio.sleep(900)
    @client.event
    async def on_ready():
        print(
            f"[XP][Bot] Connected as {client.user} (ID: {client.user.id}) | Guilds: {len(client.guilds)}",
            flush=True,
        )
        await client.change_presence(status=discord.Status.online, activity=discord.CustomActivity(name="Nebula Server"))
        if not _auto_kick_started["ok"]:
         _auto_kick_started["ok"] = True
         client.loop.create_task(_auto_kick_loop())
         client.add_view(_TicketOpenView())
         client.add_view(_TicketCloseView())
        for g in client.guilds:
            _welcome_update_guild_cache(g.id, g.member_count)
        print(
            f"[Welcome/Log] Join logging active: {enable_members} (intents.members={enable_members})",
            flush=True,
        )
        if not db_ready["ok"]:
            try:
                await asyncio.to_thread(_xp_init_db)
                db_ready["ok"] = True
                print("[XP][DB] Neon user_xp table is ready.", flush=True)
            except Exception as e:
                print(f"[XP][DB] Init error: {type(e).__name__}: {e}", flush=True)

    @client.event
    async def on_member_join(member: discord.Member):
        if member.guild is None:
            return
        _welcome_update_guild_cache(member.guild.id, member.guild.member_count)
        await asyncio.to_thread(_log_member_join_sync, member)

    @client.event
    async def on_member_remove(member: discord.Member):
        await asyncio.to_thread(_log_member_leave_sync, member)
        if member.guild is None:
            return
        _welcome_update_guild_cache(member.guild.id, member.guild.member_count)

    @client.event
    async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.guild is None:
            return
        b_ch = before.channel
        a_ch = after.channel
        b_ch_id = str(b_ch.id) if b_ch is not None else ""
        a_ch_id = str(a_ch.id) if a_ch is not None else ""
        b_ch_name = str(getattr(b_ch, "name", "") or "") if b_ch is not None else ""
        a_ch_name = str(getattr(a_ch, "name", "") or "") if a_ch is not None else ""
        old_count = len(b_ch.members) if b_ch is not None else None
        new_count = len(a_ch.members) if a_ch is not None else None
        username = str(getattr(member, "name", "") or "")
        avatar_url = _xp_get_avatar_url(member)
        await asyncio.to_thread(
            _log_voice_state_sync,
            str(member.id),
            member.mention,
            username,
            avatar_url,
            b_ch_id,
            b_ch_name,
            a_ch_id,
            a_ch_name,
            old_count,
            new_count,
            bool(before.mute),
            bool(after.mute),
            bool(before.deaf),
            bool(after.deaf),
        )

    @client.event
    async def on_audit_log_entry_create(entry: discord.AuditLogEntry):
        await asyncio.to_thread(_log_audit_entry_sync, entry)

    import json
    import urllib.request

    _AI_SYSTEM_PROMPT = (
        "أنت مساعد سيرفر Nebula على ديسكورد، مجتمع يهتم بالفضاء، الفيزياء، الفلسفة، والنقاشات الهادفة. "
        "أسلوبك: هادئ، متزن، مباشر وواضح. "
        "ابدأ دائماً بإجابة مختصرة وواضحة تفي بالغرض. "
        "وإذا كان السؤال علمياً أو فلسفياً أو مفتوحاً أو طلب العضو تفصيلاً، قدّم تحليلاً عميقاً ومرتباً دون حشو أو إطالة مملة. "
        "أجب بنفس لغة السائل. "
        "عند الإجابة بالعربية على ديسكورد: التزم بقواعد التنسيق التالية بدقة لتفادي تشوّه اتجاه النص (RTL/LTR): "
        "لا تستخدم الفاصل '---' أبداً، ولا تخلط كلمات أو أسماء أو رموز إنجليزية داخل الجملة العربية إلا للضرورة القصوى وضعها في سطر مستقل أو آخر الجملة، "
        "استخدم فقرات قصيرة ومرتبة أو نقاطاً بسيطة بدون تكرار النقطتين داخل نفس السطر."
    )

    _CACHED_MODELS = []
    _LAST_GOOD_MODEL = None

    def _ask_gemini_sync(question: str) -> str:
        nonlocal _CACHED_MODELS, _LAST_GOOD_MODEL
        api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            return "❌ مفتاح `GEMINI_API_KEY` غير مضاف في إعدادات Render بعد."

        if not _CACHED_MODELS:
            models_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
            with urllib.request.urlopen(models_url, timeout=10) as m_resp:
                models_data = json.loads(m_resp.read().decode("utf-8")).get("models", [])
            skip_words = ("tts", "image", "audio", "embedding", "live", "aqa", "imagen", "veo", "robotics", "transcribe", "omni")
            for m in models_data:
                if "generateContent" in m.get("supportedGenerationMethods", []):
                    name = m.get("name", "")
                    if not any(w in name.lower() for w in skip_words):
                        if "flash" in name.lower():
                            _CACHED_MODELS.insert(0, name)
                        else:
                            _CACHED_MODELS.append(name)

        if not _CACHED_MODELS:
            return "❌ لم يتم العثور على موديل نصي متاح على هذا المفتاح."

        try_order = list(_CACHED_MODELS[:12])
        if _LAST_GOOD_MODEL in try_order:
            try_order.remove(_LAST_GOOD_MODEL)
            try_order.insert(0, _LAST_GOOD_MODEL)

        payload = {
            "system_instruction": {"parts": [{"text": _AI_SYSTEM_PROMPT}]},
            "contents": [{"parts": [{"text": question}]}],
            "generationConfig": {"temperature": 0.7, "maxOutputTokens": 900},
        }
        data = json.dumps(payload).encode("utf-8")

        last_err = None
        for model_name in try_order:
            url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={api_key}"
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                candidates = body.get("candidates") or []
                if not candidates:
                    continue
                parts = candidates[0].get("content", {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts).strip()
                if text:
                    _LAST_GOOD_MODEL = model_name
                    return text
            except Exception as e:
                last_err = e
                print(f"[AI] Model {model_name} failed: {type(e).__name__}: {e}", flush=True)
                continue

        raise last_err if last_err else RuntimeError("No response from available models.")
    _TICKET_CATEGORY_NAME = "ACTIVE TICKETS"

    class _TicketCloseView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(
            label="إغلاق التذكرة",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            custom_id="nebula_ticket_close",
        )
        async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = interaction.channel
            if not isinstance(ch, discord.TextChannel) or not ch.name.startswith("ticket-"):
                await interaction.response.send_message("هذا الزر يعمل داخل قنوات التذاكر فقط.", ephemeral=True)
                return

            await interaction.response.send_message("🔒 جاري إغلاق التذكرة وحذف القناة خلال 5 ثوانٍ...")
            emb = {
                "title": "🔒 Ticket Closed",
                "description": f"**Channel:** `{ch.name}`\n**Closed by:** {interaction.user.mention} (`{interaction.user.id}`)",
                "color": _LOG_COLORS["slate"],
            }
            await asyncio.to_thread(_log_send_webhook, "server", emb)
            await asyncio.sleep(5)
            try:
                await ch.delete(reason=f"Ticket closed by {interaction.user}")
            except Exception as e:
                print(f"[Ticket] Delete failed: {type(e).__name__}: {e}", flush=True)

    class _TicketOpenView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(
            label="فتح تذكرة",
            style=discord.ButtonStyle.primary,
            emoji="📩",
            custom_id="nebula_ticket_open",
        )
        async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
            print(f"[Ticket] Button clicked by {interaction.user} ({interaction.user.id})", flush=True)
            try:
                guild = interaction.guild
                user = interaction.user
                if guild is None:
                    await interaction.response.send_message("استخدم هذا الزر داخل السيرفر فقط.", ephemeral=True)
                    return

                safe_name = re.sub(r"[^a-z0-9\-]", "", user.name.lower())[:18] or str(user.id)
                ch_name = f"ticket-{safe_name}"

                existing = discord.utils.get(guild.text_channels, name=ch_name)
                if existing is not None:
                    await interaction.response.send_message(
                        f"لديك تذكرة مفتوحة بالفعل: {existing.mention}",
                        ephemeral=True,
                    )
                    return

                await interaction.response.defer(ephemeral=True)

                category = discord.utils.get(guild.categories, name=_TICKET_CATEGORY_NAME)
                if category is None:
                    overwrites_cat = {
                        guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        guild.me: discord.PermissionOverwrite(
                            view_channel=True,
                            send_messages=True,
                            manage_channels=True,
                            read_message_history=True,
                        ),
                    }
                    category = await guild.create_category(
                        name=_TICKET_CATEGORY_NAME,
                        overwrites=overwrites_cat,
                        reason="Auto-created for Nebula tickets",
                    )

                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    user: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                    ),
                    guild.me: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        manage_channels=True,
                        read_message_history=True,
                    ),
                }
                for role in guild.roles:
                    if role.permissions.manage_channels or role.permissions.administrator:
                        overwrites[role] = discord.PermissionOverwrite(
                            view_channel=True,
                            send_messages=True,
                            read_message_history=True,
                        )

                ticket_ch = await guild.create_text_channel(
                    name=ch_name,
                    category=category,
                    overwrites=overwrites,
                    topic=f"Ticket opened by {user} ({user.id})",
                    reason=f"Ticket opened by {user}",
                )

                welcome_emb = discord.Embed(
                    title="📩 تذكرة جديدة • Nebula Support",
                    description=(
                        f"أهلاً {user.mention}!\n"
                        "اكتب رسالتك أو طلبك بالتفصيل هنا، وسيتواصل معك أحد المشرفين في أقرب وقت.\n\n"
                        "عند الانتهاء، يمكنك إغلاق التذكرة من الزر بالأسفل."
                    ),
                    color=0xA78BFA,
                )
                await ticket_ch.send(content=user.mention, embed=welcome_emb, view=_TicketCloseView())
                await interaction.followup.send(f"✅ تم فتح تذكرتك بنجاح: {ticket_ch.mention}", ephemeral=True)

                log_emb = {
                    "title": "📩 Ticket Opened",
                    "description": f"**Member:** {user.mention} (`{user.id}`)\n**Channel:** {ticket_ch.mention}",
                    "color": _LOG_COLORS["green"],
                }
                await asyncio.to_thread(_log_send_webhook, "server", log_emb)
            except Exception as e:
                print(f"[Ticket] ERROR: {type(e).__name__}: {e}", flush=True)
                try:
                    if not interaction.response.is_done():
                        await interaction.response.send_message(f"❌ خطأ: `{type(e).__name__}`", ephemeral=True)
                    else:
                        await interaction.followup.send(f"❌ خطأ: `{type(e).__name__}`", ephemeral=True)
                except Exception:
                    pass
    _HELP_TEXT = """📜 **قائمة أوامر بوت Nebula**

* **`!help`** — عرض هذه القائمة.
* **`!link`** — عرض دليل قنوات ومحتوى السيرفر.
* **`!rank`** — عرض بطاقة المستوى والـ XP الخاصة بك.
* **`!clean`** — تنظيف آخر 100 رسالة في القناة *(للمشرفين فقط — صلاحية إدارة الرسائل)*.
* **`!ask [سؤالك]`** — سؤال مساعد Nebula الذكي في أي موضوع أو نقاش."""
    
    _LINK_GUIDE_TEXT = """🌌 **مرحباً بك في دليل قنوات Nebula!**

🏠 **البداية والمعلومات (`START HERE`)**
* 👋 **WELCOME:** استقبال الأعضاء الجدد.
* 📜 **RULES:** قوانين وأنظمة السيرفر.
* 📢 **ANNOUNCEMENTS:** آخر التحديثات والإعلانات المهمة.
* 🎨 **COLOURS:** اختيار لون الاسم الخاص بك.

🔭 **المرصد والمعرفة (`OBSERVATORY`)**
* 🪐 **SPACE:** الفضاء، الفيزياء، والاكتشافات العلمية.
* 🧠 **PHILOSOPHY:** نقاشات، تأملات، واقتباسات فلسفية.

👥 **المجتمع والترفيه (`COMMUNITY`)**
* 💭 **CHAT:** الدردشة العامة والتعارف.
* 🎵 **MUSIC:** أوامر وتشغيل الموسيقى.
* 😂 **MEDIA:** مشاركة الصور، المقاطع، والميمز.
* 👾 **GAMING:** نقاشات الألعاب واللعب المشترك.
* 🔊 **LOUNGE:** غرفة صوتية عامة للاستراحة والسوالف.

🎤 **القنوات الصوتية (`VOICE CHAT`)**
* 🔊 **VOICE ALPHA:** غرفة صوتية عامة.
* 🔊 **VOICE BETA:** غرفة صوتية عامة.
* 🎧 **MUSIC ROOM:** غرفة صوتية مخصّصة للاستماع للموسيقى."""
    
    @client.event
    async def on_message(message: discord.Message):
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return

        content = (message.content or "").strip()
        low = content.lower()
        if low in ("!help", "!commands"):
            await message.channel.send(_HELP_TEXT)
            return
        if low == "!ask" or low.startswith("!ask "):
            question = content[4:].strip()
            if not question:
                await message.channel.send("اكتب سؤالك بعد الأمر، مثال: `!ask لماذا نرى وجهاً واحداً للقمر؟`")
                return
            async with message.channel.typing():
                try:
                    answer = await asyncio.to_thread(_ask_gemini_sync, question)
                except Exception as e:
                    print(f"[AI] Error: {type(e).__name__}: {e}", flush=True)
                    await message.channel.send("❌ حدث خطأ أثناء التواصل مع المساعد، حاول مرة أخرى بعد لحظة.")
                    return
            for i in range(0, len(answer), 1900):
                chunk = answer[i:i + 1900]
                if i == 0:
                    await message.reply(chunk, mention_author=False)
                else:
                    await message.channel.send(chunk)
            return
        if low == "!ticketpanel":
            if not message.author.guild_permissions.manage_channels:
                await message.channel.send("❌ هذا الأمر للمشرفين فقط.", delete_after=5)
                return
            panel_emb = discord.Embed(
                title="📩 الدعم الفني • Nebula Support",
                description=(
                    "هل لديك استفسار، اقتراح، أو تحتاج مساعدة من الإدارة؟\n"
                    "اضغط على الزر بالأسفل لفتح تذكرة خاصة بك وسيتواصل معك فريق الإدارة."
                ),
                color=0xA78BFA,
            )
            panel_emb.set_footer(text="Nebula • Ticket System")
            await message.channel.send(embed=panel_emb, view=_TicketOpenView())
            try:
                await message.delete()
            except Exception:
                pass
            return
        if low == "!link":
            await message.channel.send(_LINK_GUIDE_TEXT)
            return
        if low == "!clean":
            if not message.author.guild_permissions.manage_messages:
                await message.channel.send("❌ ليس لديك صلاحية تنظيف الرسائل.", delete_after=5)
                return
            try:
                await message.channel.purge(limit=100)
                await message.channel.send("🧹 تم تنظيف الدردشة", delete_after=5)
            except Exception as e:
                print(f"[Clean] Error: {type(e).__name__}: {e}", flush=True)
            return
        # أمر عرض بطاقة المستوى مباشرة بدون استهلاك رصيد Kite
        if low == "!rank" or low.startswith("!rank "):
            now_m = time.monotonic()
            rk_key = (message.guild.id, message.author.id)
            if now_m - _xp_rank_cooldowns.get(rk_key, -999.0) < XP_RANK_COOLDOWN_SECONDS:
                return
            _xp_rank_cooldowns[rk_key] = now_m
            if len(_xp_rank_cooldowns) > 1000:
                cutoff = now_m - XP_RANK_COOLDOWN_SECONDS
                for k in [k for k, v in _xp_rank_cooldowns.items() if v < cutoff]:
                    _xp_rank_cooldowns.pop(k, None)

            target = message.author
            if message.mentions and not message.mentions[0].bot:
                target = message.mentions[0]

            try:
                if not db_ready["ok"]:
                    await asyncio.to_thread(_xp_init_db)
                    db_ready["ok"] = True
                xp, level, _, _ = await asyncio.to_thread(
                    _xp_get_user, message.guild.id, target.id
                )
                avatar_url = _xp_get_avatar_url(target)
                display_name = getattr(target, "display_name", target.name)
                png_bytes = await asyncio.to_thread(
                    _xp_render_rank_bytes, avatar_url, display_name, level, xp
                )
                await message.channel.send(
                    file=discord.File(BytesIO(png_bytes), filename="rank.png"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"[XP][Rank] Send failed: {type(e).__name__}: {e}", flush=True)
            except Exception as e:
                print(f"[XP][Rank] Error: {type(e).__name__}: {e}", flush=True)
            return
        # أمر عرض لوحة الصدارة مباشرة بدون استهلاك رصيد Kite
        if low == "!top" or low.startswith("!top "):
            now_m = time.monotonic()
            tp_key = (message.guild.id, message.author.id)
            if now_m - _xp_top_cooldowns.get(tp_key, -999.0) < XP_TOP_COOLDOWN_SECONDS:
                return
            _xp_top_cooldowns[tp_key] = now_m
            if len(_xp_top_cooldowns) > 1000:
                cutoff = now_m - XP_TOP_COOLDOWN_SECONDS
                for k in [k for k, v in _xp_top_cooldowns.items() if v < cutoff]:
                    _xp_top_cooldowns.pop(k, None)

            limit = XP_TOP_LIMIT
            parts = content.split()
            if len(parts) >= 2 and parts[1].isdigit():
                limit = max(1, min(20, int(parts[1])))

            try:
                if not db_ready["ok"]:
                    await asyncio.to_thread(_xp_init_db)
                    db_ready["ok"] = True
                rows = await asyncio.to_thread(
                    _xp_get_leaderboard, message.guild.id, message.author.id, limit
                )
                embed = _xp_build_leaderboard_embed(rows, message.author.id, limit)
                await message.channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"[XP][Top] Send failed: {type(e).__name__}: {e}", flush=True)
            except Exception as e:
                print(f"[XP][Top] Error: {type(e).__name__}: {e}", flush=True)
            return
        # تجاهل بقية الأوامر النصية والقنوات المستثناة والرسائل القصيرة
        if content.startswith("!"):
            return
        if _xp_is_channel_excluded(message.channel):
            return
        if _xp_count_meaningful_chars(content) < XP_MIN_CHARS:
            return

        now_m = time.monotonic()
        cd_key = (message.guild.id, message.author.id)
        prev_ts = _xp_cooldowns.get(cd_key, -999.0)
        if now_m - prev_ts < XP_COOLDOWN_SECONDS:
            return
        _xp_cooldowns[cd_key] = now_m
        if len(_xp_cooldowns) > 2000:
            cutoff = now_m - XP_COOLDOWN_SECONDS
            for k in [k for k, v in _xp_cooldowns.items() if v < cutoff]:
                _xp_cooldowns.pop(k, None)

        try:
            if not db_ready["ok"]:
                await asyncio.to_thread(_xp_init_db)
                db_ready["ok"] = True
            new_xp, new_level, old_level, leveled_up = await asyncio.to_thread(
                _xp_award_message, message.guild.id, message.author.id, XP_PER_MESSAGE
            )
        except Exception as e:
            _xp_cooldowns[cd_key] = prev_ts
            print(f"[XP][DB] Award error: {type(e).__name__}: {e}", flush=True)
            return

        if leveled_up:
            try:
                avatar_url = _xp_get_avatar_url(message.author)
                display_name = getattr(message.author, "display_name", message.author.name)
                png_bytes = await asyncio.to_thread(
                    _xp_render_levelup_bytes,
                    avatar_url,
                    display_name,
                    old_level,
                    new_level,
                )
                content, embed = _xp_build_levelup_payload(
                    message.author, old_level, new_level
                )
                await message.channel.send(
                    content=content,
                    embed=embed,
                    file=discord.File(BytesIO(png_bytes), filename="levelup.png"),
                    allowed_mentions=discord.AllowedMentions(
                        users=True, roles=False, everyone=False
                    ),
                )
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"[XP][LevelUp] Send failed: {type(e).__name__}: {e}", flush=True)
            except Exception as e:
                print(f"[XP][LevelUp] Render error: {type(e).__name__}: {e}", flush=True)

    retry_without_members = False
    try:
        client.run(token, log_handler=None)
    except discord.LoginFailure:
        print("[XP][Bot] Login failed: check AHMOSE_BOT_TOKEN in Render.", flush=True)
    except discord.PrivilegedIntentsRequired:
        if enable_members:
            print(
                "[Welcome/Log] Server Members Intent is disabled in Discord Developer Portal. "
                "Retrying without members intent so XP/!rank/!top stay online.",
                flush=True,
            )
            retry_without_members = True
        else:
            print("[XP][Bot] Missing Privileged Intent: enable Message Content Intent.", flush=True)
    except Exception as e:
        print(f"[XP][Bot] Stopped with error: {type(e).__name__}: {e}", flush=True)

    if retry_without_members:
        _run_xp_bot(token, enable_members=False)


def _start_xp_bot_once():
    global _XP_LOCK_FD, _XP_BOT_STARTED
    token = _xp_clean_env("AHMOSE_BOT_TOKEN")
    dsn = _xp_clean_env("DATABASE_URL")
    if not token or not dsn:
        missing = []
        if not token:
            missing.append("AHMOSE_BOT_TOKEN")
        if not dsn:
            missing.append("DATABASE_URL")
        print(f"[XP][Bot] Skipped startup, missing env: {', '.join(missing)}", flush=True)
        return

    with _XP_START_GUARD:
        if _XP_BOT_STARTED:
            return
        try:
            import fcntl
            fd = open("/tmp/nebula_xp_bot.lock", "w")
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _XP_LOCK_FD = fd
        except ImportError:
            pass
        except BlockingIOError:
            print("[XP][Bot] Another worker already owns the Gateway lock.", flush=True)
            return

        _XP_BOT_STARTED = True
        t = threading.Thread(
            target=_run_xp_bot,
            args=(token,),
            name="nebula-xp-bot",
            daemon=True,
        )
        t.start()
        print("[XP][Bot] Starting AHMOSE XP Gateway thread...", flush=True)


_start_xp_bot_once()
# --- نهاية نظام XP والمستويات ---
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
