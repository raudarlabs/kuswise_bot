"""An ordinary food photo may show a package. Then its label beats an estimate.

The app sends every photo to ``meal_add``. While the meal is being analysed, a
second thread asks the photo router's cheap classifier what is in the picture
and, for a package, reads the label. A plate costs one small extra call and no
extra waiting. The chat's photos are sorted by ``lib.image_router`` anyway.
"""
from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

KINDS = ("label", "package")
SMALL_SIDE = 640


def enabled(uid) -> bool:
    from lib import flags, image_router
    return image_router.is_enabled(uid) and flags.is_enabled("package_photo", uid)


def _small(image: bytes) -> bytes:
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(image)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((SMALL_SIDE, SMALL_SIDE))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=80)
        return out.getvalue()


def look(image: bytes, note: str = "") -> dict | None:
    """The reader's answer for a package, None for anything else. No database here."""
    from lib import image_router, product_labels
    try:
        seen = image_router.classify_image(_small(image), caption=note)
        if seen["kind"] not in KINDS or seen["confidence"] < image_router.MIN_CONFIDENCE:
            return None
        return product_labels.readable(image)
    except Exception as exc:
        from lib.log import error
        error("package_look_failed", exc=exc)
        return None


class Look:
    """``look`` beside the meal analysis; ``result()`` waits for it."""

    def __init__(self, image: bytes, note: str = ""):
        self._pool = ThreadPoolExecutor(1)
        self._job = self._pool.submit(copy_context().run, look, image, note)

    def result(self) -> dict | None:
        try:
            return self._job.result(timeout=50)
        except Exception as exc:
            from lib.log import error
            error("package_look_failed", exc=exc)
            return None
        finally:
            self._pool.shutdown(wait=False)


def start(ctx, image: bytes, note: str = "") -> Look | None:
    """None when this account has no photo router, is under 18 or is over its daily limit."""
    from lib import age_policy, image_router, quotas
    if not enabled(ctx.user_id) or age_policy.restricted(ctx.profile, ctx.user_id):
        return None
    spent = quotas.consume(ctx.conn, ctx.user_id, image_router.ROUTE_QUOTA_ACTION)
    return Look(image, note) if spent.allowed and spent.reason != "error" else None


def answer(ctx, image: bytes, obj: dict | None) -> dict | None:
    """``meal_add``'s ``package``: a label read from this photo, or a product we already know."""
    if not obj:
        return None
    from lib import product_labels as labels
    out = labels.reading(ctx.conn, ctx.user_id, image, obj)
    if out["receipt"]:
        return out
    if out["ean"]:
        from lib.app_api_more import _last_grams, _product_json
        try:
            known = labels.localized(labels.find(ctx, out["ean"]), ctx.lang)
        except Exception:
            known = None
        if known:
            return {"ean": out["ean"], "product": {**_product_json(known), "last_g": _last_grams(ctx, out["ean"])}}
    return out if out["guess"] else None
