"""Meal photos shown on the app's meal card.

``thumb`` turns any photo into a small JPEG (about 40-90 KB), so the table
stays small and the app gets the picture in one short JSON reply.
``photo_for`` returns the stored JPEG, or fetches a chat photo from
Telegram once and stores it. Failures return None: a missing picture must
never break the card.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone

THUMB_SIDE = 720
THUMB_QUALITY = 78
MAX_SOURCE_BYTES = 10 * 1024 * 1024


def thumb(image: bytes) -> bytes | None:
    """A JPEG no larger than THUMB_SIDE on its long side, EXIF rotation
    applied and metadata (GPS included) dropped."""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(image)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((THUMB_SIDE, THUMB_SIDE))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=THUMB_QUALITY, optimize=True)
            return out.getvalue()
    except Exception as exc:
        from lib.log import error
        error("meal_photo_thumb_failed", exc=exc)
        return None


def save(conn, user_id: int, meal_id: int, image: bytes, *, commit: bool = True) -> bool:
    jpeg = thumb(image)
    if not jpeg:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO meal_photos (meal_id, user_id, jpeg, created_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (meal_id) DO UPDATE SET jpeg = EXCLUDED.jpeg",
                (meal_id, user_id, jpeg, datetime.now(timezone.utc).isoformat()),
            )
        if commit:
            conn.commit()
        return True
    except Exception as exc:
        if not commit:
            raise
        from lib.log import error
        error("meal_photo_save_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def stored_ids(conn, user_id: int, meal_ids: list[int]) -> set[int]:
    if not meal_ids:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT meal_id FROM meal_photos WHERE user_id = %s AND meal_id = ANY(%s)",
                        (user_id, list(meal_ids)))
            return {int(r[0]) for r in cur.fetchall()}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return set()


def _stored(conn, user_id: int, meal_id: int) -> bytes | None:
    with conn.cursor() as cur:
        cur.execute("SELECT jpeg FROM meal_photos WHERE meal_id = %s AND user_id = %s",
                    (meal_id, user_id))
        row = cur.fetchone()
    return bytes(row[0]) if row and row[0] else None


def copy(conn, user_id: int, src_meal_id: int, dst_meal_id: int) -> None:
    """"Eat it again" keeps the picture."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO meal_photos (meal_id, user_id, jpeg, created_at) "
                "SELECT %s, user_id, jpeg, %s FROM meal_photos WHERE meal_id = %s AND user_id = %s "
                "ON CONFLICT (meal_id) DO NOTHING",
                (dst_meal_id, datetime.now(timezone.utc).isoformat(), src_meal_id, user_id),
            )
        conn.commit()
    except Exception as exc:
        from lib.log import error
        error("meal_photo_copy_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass


def photo_for(conn, user_id: int, meal: dict) -> bytes | None:
    """The meal's JPEG: stored, or fetched once from Telegram for a chat
    photo. ``meal`` must already be checked to belong to ``user_id``."""
    meal_id = int(meal.get("id") or 0)
    try:
        jpeg = _stored(conn, user_id, meal_id)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        jpeg = None
    if jpeg:
        return jpeg
    file_id = meal.get("photo_file_id") or ""
    if not file_id:
        return None
    try:
        from lib.telegram_helpers import get_file_bytes
        raw = get_file_bytes(file_id, max_bytes=MAX_SOURCE_BYTES)
    except Exception as exc:
        from lib.log import error
        error("meal_photo_fetch_failed", exc=exc, user_id=user_id)
        return None
    if save(conn, user_id, meal_id, raw):
        try:
            return _stored(conn, user_id, meal_id)
        except Exception:
            pass
    return thumb(raw)
