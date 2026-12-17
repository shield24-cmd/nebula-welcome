import os
from flask import Flask, request, send_file
from PIL import Image, ImageDraw, ImageFont
import requests
from io import BytesIO
from datetime import datetime, timezone

app = Flask(__name__)

TEMPLATE_PATH = "template.jpeg"  # عدّل الامتداد إلى .jpg إذا حفظت الصورة كـ jpg
FONT_PATH = "font.ttf"

@app.route("/welcome")
def welcome_card():
    avatar_url = request.args.get("avatar", "")
    username = request.args.get("name", "Member")
    member_count = request.args.get("count", "1")
    joined_ts = request.args.get("joined", "")

    try:
        dt = datetime.fromtimestamp(int(joined_ts), tz=timezone.utc)
        joined_text = dt.strftime("%d/%m/%Y\n%I:%M %p")
    except Exception:
        joined_text = "Just now"

    base = Image.open(TEMPLATE_PATH).convert("RGBA")
    w, h = base.size

    # 1. تركيب صورة العضو الدائرية في المنتصف العلوي
    if avatar_url:
        try:
            resp = requests.get(avatar_url, timeout=5)
            avatar = Image.open(BytesIO(resp.content)).convert("RGBA")
            size = int(h * 0.285)
            avatar = avatar.resize((size, size), Image.LANCZOS)

            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)

            avatar_x = int(w * 0.50) - size // 2
            avatar_y = int(h * 0.31) - size // 2
            base.paste(avatar, (avatar_x, avatar_y), mask)
        except Exception:
            pass

    # 2. كتابة النصوص داخل الخانات الجديدة
    draw = ImageDraw.Draw(base)
    font_name = ImageFont.truetype(FONT_PATH, int(h * 0.048))
    font_val = ImageFont.truetype(FONT_PATH, int(h * 0.036))
    font_date = ImageFont.truetype(FONT_PATH, int(h * 0.024))

    # اسم العضو في الشريط الأوسط أسفل TO NEBULA
    draw.text((int(w * 0.50), int(h * 0.678)), f"@{username}", fill="#FFFFFF", font=font_name, anchor="mm")

    # الخانات الثلاث السفلية
    draw.text((int(w * 0.235), int(h * 0.822)), username[:14], fill="#FFFFFF", font=font_val, anchor="mm")
    draw.text((int(w * 0.525), int(h * 0.822)), f"#{member_count}", fill="#FFFFFF", font=font_val, anchor="mm")
    draw.multiline_text((int(w * 0.810), int(h * 0.840)), joined_text, fill="#FFFFFF", font=font_date, anchor="mm", align="center")

    base = base.convert("RGB")
    base.thumbnail((1280, 1280))
    output = BytesIO()
    base.save(output, format="JPEG", quality=88, optimize=True)
    output.seek(0)
    return send_file(output, mimetype="image/jpeg")

@app.route("/")
def home():
    return "NEBULA Welcome Card API is running."

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
