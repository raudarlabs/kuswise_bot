"""Draft images for BotFather (stream J). Run from the repo root:

    .venv/bin/python assets/botfather/make_assets.py

Writes into assets/botfather/:
    description_picture_640x360.png   — /setdescriptionpic (empty-chat picture)
    main_app_icon_512.png             — square picture for the Main Mini App
    previews/<lang>/0N_<name>.png     — Main Mini App preview media, 1080x1920

These are drafts drawn with Pillow. For the Mini App Store, real
screenshots of the dashboard from the test bot look better: replace the
preview files with them (same sizes) before uploading.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from PIL import Image, ImageDraw  # noqa: E402

from lib.recap import _try_truetype  # noqa: E402

BG_TOP, BG_BOTTOM = (24, 28, 40), (15, 18, 28)
FG, DIM, ACCENT, CARD = (240, 240, 245), (160, 165, 180), (255, 138, 30), (36, 41, 56)

SLIDES = {
    "uk": [
        ("01_photo", "Фото їжі —\nкалорії за секунди", "Сфотографуй тарілку в Telegram,\nKusWise порахує калорії і БЖВ.",
         ["Борщ з пампушкою", "≈ 520 ккал · Б 18 · В 62 · Ж 21"]),
        ("02_diary", "Щоденник\nі серія днів", "Календар, цілі і прогрес —\nв одному дотику з чату.",
         ["Серія: 12 днів поспіль", "Записи в 6 з 7 днів"]),
        ("03_premium", "Premium:\nвся історія", "Нічого не видаляємо. Безкоштовно —\n14 днів, з Premium — усе.",
         ["100 зірок за 30 днів", "Економія 160 від базових 260"]),
        ("04_share", "Ділись тижнем\nз друзями", "Картка без ваги і калорій — у чат або в історію.\nЗа друга обоє отримаєте по 7 днів Premium.",
         ["Мій тиждень з KusWise", "Запросити друга"]),
    ],
    "en": [
        ("01_photo", "Snap your food —\ncalories in seconds", "Send a photo of your plate in Telegram,\nKusWise counts calories and macros.",
         ["Borscht with a garlic bun", "≈ 520 kcal · P 18 · C 62 · F 21"]),
        ("02_diary", "Diary\nand streaks", "Calendar, goals and progress —\none tap away from the chat.",
         ["Streak: 12 days in a row", "Logged 6 of 7 days"]),
        ("03_premium", "Premium:\nyour whole history", "We never delete anything. Free shows\n14 days, Premium shows it all.",
         ["100 Stars for 30 days", "Save 160 off the standard 260"]),
        ("04_share", "Share your week\nwith friends", "A card without weight or calories — to a chat or story.\nInvite a friend: you both get 7 days of Premium.",
         ["My week with KusWise", "Invite a friend"]),
    ],
}


def _canvas(w: int, h: int) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (w, h), BG_BOTTOM)
    d = ImageDraw.Draw(img)
    for y in range(h):
        k = y / max(h - 1, 1)
        d.line([(0, y), (w, y)], fill=tuple(int(BG_TOP[i] * (1 - k) + BG_BOTTOM[i] * k) for i in range(3)))
    return img, d


def _center(d, w, y, text, size, fill, bold=True, spacing=12) -> int:
    font = _try_truetype(size, bold=bold)
    box = d.multiline_textbbox((0, 0), text, font=font, spacing=spacing, align="center")
    d.multiline_text(((w - (box[2] - box[0])) / 2, y), text, font=font, fill=fill,
                     spacing=spacing, align="center")
    return y + (box[3] - box[1])


def _logo(d, cx, cy, r) -> None:
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=ACCENT, width=max(6, r // 8))
    font = _try_truetype(int(r * 0.9), bold=True)
    box = d.textbbox((0, 0), "K", font=font)
    d.text((cx - (box[2] - box[0]) / 2 - box[0], cy - (box[3] - box[1]) / 2 - box[1]), "K", font=font, fill=ACCENT)


def slide(lang: str, name: str, title: str, sub: str, chips: list[str]) -> None:
    w, h = 1080, 1920
    img, d = _canvas(w, h)
    _logo(d, w // 2, 260, 90)
    y = _center(d, w, 430, title, 84, FG)
    y = _center(d, w, y + 50, sub, 40, DIM, bold=False)
    top = max(y + 120, 1000)
    for i, chip in enumerate(chips):
        y0 = top + i * 220
        d.rounded_rectangle([110, y0, w - 110, y0 + 170], radius=36, fill=CARD)
        _center(d, w, y0 + 55, chip, 46 if i == 0 else 40, ACCENT if i == 0 else FG)
    _center(d, w, h - 170, "KusWise", 48, ACCENT)
    out = os.path.join(HERE, "previews", lang)
    os.makedirs(out, exist_ok=True)
    img.save(os.path.join(out, f"{name}.png"), optimize=True)


def description_picture() -> None:
    w, h = 640, 360
    img, d = _canvas(w, h)
    _logo(d, w // 2, 120, 60)
    _center(d, w, 205, "KusWise", 48, FG)
    _center(d, w, 270, "Food diary in Telegram  ·  Щоденник харчування", 22, DIM, bold=False)  # noqa: i18n
    img.save(os.path.join(HERE, "description_picture_640x360.png"), optimize=True)


def icon() -> None:
    img, d = _canvas(512, 512)
    _logo(d, 256, 256, 170)
    img.save(os.path.join(HERE, "main_app_icon_512.png"), optimize=True)


if __name__ == "__main__":
    description_picture()
    icon()
    for lang, slides in SLIDES.items():
        for name, title, sub, chips in slides:
            slide(lang, name, title, sub, chips)
    print("ok")
