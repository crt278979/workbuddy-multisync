"""Generate custom icons for the manager and two clones from official WorkBuddy logo."""
import os
import sys
from PIL import Image, ImageDraw, ImageFont, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")
os.makedirs(ASSETS, exist_ok=True)

SRC_ICON = r"D:\workbuddy\resources\app.asar.unpacked\resources\icon.png"
FONT_CN = r"C:\Windows\Fonts\msyhbd.ttc"
if not os.path.exists(FONT_CN):
    FONT_CN = r"C:\Windows\Fonts\msyh.ttc"


def load_base(size=512):
    im = Image.open(SRC_ICON).convert("RGBA")
    return im.resize((size, size), Image.LANCZOS)


def rounded_rect(draw, box, radius, fill):
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def add_border_ring(img: Image.Image, color: tuple, width_ratio=0.055) -> Image.Image:
    size = img.width
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    w = max(6, int(size * width_ratio))
    # ring just inside canvas edge with soft dark outline for contrast
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=int(size * 0.22), outline=(0, 0, 0, 120), width=w + 6)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=int(size * 0.22), outline=color, width=w)
    return Image.alpha_composite(img, overlay)


def paste_badge(img: Image.Image, badge_color: tuple, text: str, sub: str = "", font_size: int = 92) -> Image.Image:
    size = img.width
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    # Badge occupies bottom-right corner; large enough to read at 32px taskbar size
    bw = int(size * 0.72)
    bh = int(size * 0.40)
    bx1 = size - int(size * 0.02)
    by1 = size - int(size * 0.02)
    bx0 = bx1 - bw
    by0 = by1 - bh
    radius = int(size * 0.10)
    # shadow
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle((bx0 - 6, by0 - 2, bx1 + 4, by1 + 6), radius=radius, fill=(0, 0, 0, 150))
    shadow = shadow.filter(ImageFilter.GaussianBlur(10))
    img = Image.alpha_composite(img, shadow)
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    # white rim + colored fill
    d.rounded_rectangle((bx0 - 5, by0 - 5, bx1 + 5, by1 + 5), radius=radius + 5, fill=(255, 255, 255, 255))
    d.rounded_rectangle((bx0, by0, bx1, by1), radius=radius, fill=badge_color + (255,))
    # top glossy highlight
    gloss = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(gloss)
    gd.rounded_rectangle((bx0 + 6, by0 + 5, bx1 - 6, by0 + bh // 2), radius=radius, fill=(255, 255, 255, 38))
    overlay = Image.alpha_composite(overlay, gloss)
    d = ImageDraw.Draw(overlay)

    font = ImageFont.truetype(FONT_CN, font_size)
    # auto-fit main text inside badge width
    while font_size > 24 and d.textlength(text, font=font) > bw - 30:
        font_size -= 4
        font = ImageFont.truetype(FONT_CN, font_size)
    # main text centered
    if sub:
        f_sub = ImageFont.truetype(FONT_CN, int(font_size * 0.56))
        bbox = d.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        bbox2 = d.textbbox((0, 0), sub, font=f_sub)
        tw2, th2 = bbox2[2] - bbox2[0], bbox2[3] - bbox2[1]
        total_h = th + th2 + 10
        ty = by0 + (bh - total_h) // 2 - 6
        d.text(((bx0 + bx1 - tw) // 2 - bbox[0], ty - bbox[1]), text, font=font, fill=(255, 255, 255, 255))
        d.text(((bx0 + bx1 - tw2) // 2 - bbox2[0], ty + th + 12 - bbox2[1]), sub, font=f_sub, fill=(255, 255, 255, 235))
    else:
        bbox = d.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = bx0 + (bw - tw) // 2 - bbox[0]
        ty = by0 + (bh - th) // 2 - bbox[1] - 4
        d.text((tx, ty), text, font=font, fill=(255, 255, 255, 255))
    return Image.alpha_composite(img, overlay)


def make_manager():
    img = load_base(512)
    # 4-node sync ring emblem in bottom-right
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    cx, cy = 392, 392
    r = 104
    # dark circular badge backing
    d.ellipse((cx - r - 8, cy - r - 8, cx + r + 8, cy + r + 8), fill=(255, 255, 255, 255))
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(20, 24, 33, 255))
    # ring connecting 4 nodes
    import math
    pts = []
    colors = [(56, 189, 248), (59, 130, 246), (168, 85, 247), (52, 211, 153)]
    for i in range(4):
        ang = -math.pi / 2 + i * math.pi / 2
        px, py = cx + int(math.cos(ang) * 56), cy + int(math.sin(ang) * 56)
        pts.append((px, py))
    for i in range(4):
        d.line([pts[i], pts[(i + 1) % 4]], fill=(148, 163, 184, 255), width=14)
        for j in range(4):
            pass
    for i, (px, py) in enumerate(pts):
        d.ellipse((px - 22, py - 22, px + 22, py + 22), fill=colors[i] + (255,), outline=(255, 255, 255, 255), width=5)
    # center arrow glyph
    d.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), fill=(255, 255, 255, 255))
    d.polygon([(cx - 8, cy - 4), (cx + 4, cy - 12), (cx + 4, cy - 6), (cx + 14, cy - 6), (cx + 14, cy - 2), (cx + 4, cy - 2), (cx + 4, cy + 4)], fill=(20, 24, 33, 255))
    d.polygon([(cx + 8, cy + 4), (cx - 4, cy + 12), (cx - 4, cy + 6), (cx - 14, cy + 6), (cx - 14, cy + 2), (cx - 4, cy + 2), (cx - 4, cy - 4)], fill=(20, 24, 33, 255))
    img = Image.alpha_composite(img, overlay)
    save_set(img, "manager")


def make_clone(kind: str):
    if kind == "cn":
        color = (37, 99, 235)  # blue
        text, sub = "国内分身", "CN · 2"
    else:
        color = (124, 58, 237)  # violet
        text, sub = "国际分身", "AI · 2"
    img = load_base(512)
    img = add_border_ring(img, color)
    img = paste_badge(img, color, text, sub, font_size=88)
    save_set(img, f"clone_{kind}")


def save_set(img: Image.Image, name: str):
    png = os.path.join(ASSETS, f"{name}.png")
    ico = os.path.join(ASSETS, f"{name}.ico")
    img.save(png, "PNG")
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    img.save(ico, format="ICO", sizes=sizes)
    print("saved", png, ico)


if __name__ == "__main__":
    make_manager()
    make_clone("cn")
    make_clone("ai")
