"""Sandbox purchases only. A verified transaction, never a client claim, grants access."""
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

from lib import billing, flags

BUNDLE = "app.kuswise.ios"
PRODUCTS = ("app.kuswise.premium.month", "app.kuswise.premium.year")
ROOT_G3 = "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179"


class InvalidReceipt(ValueError):
    pass


def enabled(conn):
    if os.getenv("KUSWISE_APPLE_SANDBOX") != "1" or os.getenv("VERCEL_ENV") == "production":
        return False
    name = conn.execute("SELECT current_database()").fetchone()[0]
    return name.startswith(("qa_", "e2e_"))


@lru_cache(maxsize=1)
def verifier():
    from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier
    from appstoreserverlibrary.models.Environment import Environment
    root = Path(os.environ["APPLE_ROOT_G3_DER"]).read_bytes()
    if hashlib.sha256(root).hexdigest() != ROOT_G3:
        raise RuntimeError("Unexpected Apple trust anchor")
    return SignedDataVerifier([root], True, Environment.SANDBOX, BUNDLE)


def _decode(payload, notification=False):
    from appstoreserverlibrary.signed_data_verifier import VerificationException, VerificationStatus
    if not isinstance(payload, str) or not 0 < len(payload) <= 65536:
        raise InvalidReceipt()
    v = verifier()
    try:
        if notification:
            msg = v.verify_and_decode_notification(payload)
            if not msg.data or not msg.data.signedTransactionInfo:
                return None
            tx = v.verify_and_decode_transaction(msg.data.signedTransactionInfo)
            renewal = (v.verify_and_decode_renewal_info(msg.data.signedRenewalInfo)
                       if msg.data.signedRenewalInfo else None)
            if renewal and (renewal.originalTransactionId != tx.originalTransactionId
                            or renewal.environment != "Sandbox"):
                raise InvalidReceipt()
            return tx, renewal
        return v.verify_and_decode_transaction(payload)
    except VerificationException as exc:
        if exc.status == VerificationStatus.RETRYABLE_VERIFICATION_FAILURE:
            raise RuntimeError("Apple verification temporarily unavailable") from exc
        raise InvalidReceipt() from exc
    except (ValueError, TypeError) as exc:
        raise InvalidReceipt() from exc


def _account(conn, uid):
    conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (uid,))
    row = conn.execute("SELECT token FROM apple_purchase_accounts WHERE user_id=%s "
                       "ORDER BY created_at, token LIMIT 1", (uid,)).fetchone()
    if row:
        return str(row[0])
    token = str(uuid4())
    conn.execute("INSERT INTO apple_purchase_accounts(token,user_id) VALUES (%s,%s)", (token, uid))
    return token


def _apply(conn, tx, uid=None):
    if (tx.bundleId != BUNDLE or tx.environment != "Sandbox" or tx.productId not in PRODUCTS
            or tx.type != "Auto-Renewable Subscription" or tx.inAppOwnershipType != "PURCHASED"
            or not all(isinstance(x, str) and x.isascii() and x.isdigit()
                       for x in (tx.transactionId, tx.originalTransactionId))
            or not all(type(x) is int and 0 < x < 253402300799000
                       for x in (tx.purchaseDate, tx.expiresDate, tx.signedDate))
            or tx.purchaseDate >= tx.expiresDate):
        raise InvalidReceipt()
    try:
        token = UUID(str(tx.appAccountToken))
    except ValueError as exc:
        raise InvalidReceipt() from exc
    row = conn.execute("SELECT user_id FROM apple_purchase_accounts WHERE token=%s", (token,)).fetchone()
    if not row or (uid is not None and uid != row[0]):
        raise InvalidReceipt()
    owner = row[0]
    conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (owner,))
    row = conn.execute("SELECT user_id FROM apple_purchase_accounts WHERE token=%s FOR UPDATE",
                       (token,)).fetchone()
    if not row or row[0] != owner or not flags.is_enabled("billing", owner):
        raise InvalidReceipt()
    original = tx.originalTransactionId
    conn.execute("SELECT pg_advisory_xact_lock(162, hashtext(%s))", (original,))
    if conn.execute("SELECT 1 FROM apple_transactions WHERE original_id=%s AND user_id<>%s LIMIT 1",
                    (original, owner)).fetchone():
        raise InvalidReceipt()
    tid = tx.transactionId
    prior = conn.execute("SELECT user_id,original_id,product_id,signed_ms,revoked FROM "
                         "apple_transactions WHERE transaction_id=%s FOR UPDATE", (tid,)).fetchone()
    revoked = tx.revocationDate is not None or tx.isUpgraded is True
    if prior:
        if tuple(prior[:3]) != (owner, original, tx.productId):
            raise InvalidReceipt()
        if prior[4] or prior[3] > tx.signedDate or (prior[3] == tx.signedDate and not revoked):
            return tid
    start = datetime.fromtimestamp(tx.purchaseDate / 1000, timezone.utc)
    end = datetime.fromtimestamp(tx.expiresDate / 1000, timezone.utc)
    if prior:
        conn.execute("UPDATE apple_transactions SET revoked=%s, expires_at=%s, signed_ms=%s "
                     "WHERE transaction_id=%s", (revoked, end, tx.signedDate, tid))
    else:
        conn.execute("INSERT INTO apple_transactions(transaction_id,original_id,user_id,"
                     "product_id,signed_ms,expires_at,revoked) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                     (tid, original, owner, tx.productId, tx.signedDate, end, revoked))
    key = "sandbox:apple:" + tid
    if not prior:
        conn.execute("INSERT INTO billing_grants(user_id,source,starts_at,ends_at,charge_id,revoked_at) "
                     "VALUES (%s,'apple',%s,%s,%s,%s)", (owner, start, end, key, start if revoked else None))
    else:
        conn.execute("UPDATE billing_grants SET ends_at=%s,revoked_at=%s WHERE user_id=%s "
                     "AND source='apple' AND charge_id=%s", (end, start if revoked else None, owner, key))
    return tid


def notification(conn, payload):
    if not enabled(conn):
        return 404
    event = _decode(payload, notification=True)
    if event is not None:
        tx, renewal = event
        _apply(conn, tx)
        if renewal and renewal.autoRenewStatus is not None:
            if type(renewal.signedDate) is not int or renewal.signedDate <= 0:
                raise InvalidReceipt()
            conn.execute("UPDATE apple_transactions SET auto_renew=%s,renewal_ms=%s "
                         "WHERE original_id=%s AND (renewal_ms IS NULL OR renewal_ms<%s)",
                         (renewal.autoRenewStatus == 1, renewal.signedDate,
                          tx.originalTransactionId, renewal.signedDate))
        conn.commit()
    return 200


def renewal_state(conn, uid):
    """Follow the latest verified renewal notice for each active original ID."""
    rows = conn.execute("""
        SELECT DISTINCT ON (original_id) original_id, auto_renew
        FROM apple_transactions a WHERE user_id=%s AND EXISTS (
          SELECT 1 FROM apple_transactions b WHERE b.original_id=a.original_id
          AND b.user_id=a.user_id AND NOT b.revoked AND b.expires_at>now()
        ) ORDER BY original_id, renewal_ms DESC NULLS LAST
    """, (uid,)).fetchall()
    return rows[0][1] if len(rows) == 1 else None


def action(ctx, body):
    from lib.app_api import err
    from lib.age_policy import valid
    conn, uid = ctx.conn, ctx.user_id
    if ctx.via != "bearer" or not flags.is_enabled("billing", uid) or not enabled(conn):
        return err(403, "unavailable")
    try:
        if body.get("action") == "iap_prepare":
            age = ctx.profile.get("age")
            if not valid(age) or age < 18:
                return err(403, "unavailable")
            verifier()  # no sale if validation is unavailable
            token = _account(conn, uid)
            active = billing.premium_status(conn, uid)
            if active["active"] or active["paid"]:
                conn.rollback()
                return err(409, "conflict")
            conn.commit()
            return 200, {"account_token": token, "products": list(PRODUCTS)}
        tid = _apply(conn, _decode(body.get("jws")), uid)
        conn.commit()
        return 200, {"transaction_id": tid}
    except InvalidReceipt:
        conn.rollback()
        return err(400, "bad_request")
    except Exception:
        conn.rollback()
        return err(503, "unavailable")
