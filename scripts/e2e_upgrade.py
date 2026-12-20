"""Add the new tables to the preceding schema, verify rollback compatibility."""
from unittest.mock import patch

import e2e_smoke as e
from lib import database as db, billing, migrations


def main():
    conn = db.get_conn()
    uid = e.UID
    previous = [item for item in migrations.discover() if item[0] not in (142, 161, 162, 182, 183)]
    with patch.object(migrations, "discover", return_value=previous):
        before = db._BASE_SCHEMA_VERSION + migrations.version_suffix()
        with patch.object(db, "SCHEMA_VERSION", before):
            db.init_db(conn)
    assert before != db.SCHEMA_VERSION
    assert not conn.execute("SELECT to_regclass('quota_operations')").fetchone()[0]
    assert not conn.execute("SELECT 1 FROM information_schema.columns WHERE table_name='billing_subscriptions' "
                            "AND column_name='cancel_pending'").fetchone()
    assert not conn.execute("SELECT to_regclass('trial_markers')").fetchone()[0]
    assert not conn.execute("SELECT to_regclass('apple_transactions')").fetchone()[0]
    assert not conn.execute("SELECT 1 FROM information_schema.columns WHERE table_name='user_profiles' "
                            "AND column_name='activity_level'").fetchone()
    old_fields = [name for name in db.PROFILE_COLUMNS if name != "activity_level"]
    with patch.object(db, "PROFILE_COLUMNS", old_fields):
        db.upsert_user(conn, uid, None, "QA", "test")
        db.ensure_profile_row(conn, uid)
        db.update_profile(conn, uid, age=27)
        db.save_meal(conn, uid, "lunch", {"description": "fixture", "nutrition": {"calories": 210}}, "", "")
    billing.grant_gift(conn, uid, 2)
    until = billing.premium_until(conn, uid)

    def old_reader():
        return conn.execute("SELECT id,date,calories,description FROM meals WHERE user_id=%s ORDER BY id",
                            (uid,)).fetchall()

    diary = old_reader()
    assert diary and until
    print("ok preceding schema", before)
    db._SCHEMA_INITIALISED = False
    db.init_db(conn)
    assert conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == db.SCHEMA_VERSION
    assert conn.execute("SELECT to_regclass('quota_operations')").fetchone()[0]
    assert old_reader() == diary and billing.premium_until(conn, uid) == until
    assert db.get_profile(conn, uid)["age"] == 27
    assert db.get_profile(conn, uid)["activity_level"] is None
    for table in ("trial_markers", "trial_marker_config", "apple_transactions", "apple_purchase_accounts"):
        assert conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0]
    print("ok updated schema preserves diary and premium")
    db.init_db(conn, force=True)
    assert old_reader() == diary and billing.premium_until(conn, uid) == until
    print("ok repeat migrations and legacy read")
    # A rollback of code must not roll back the database over new writes.
    db.update_profile(conn, uid, activity_level="active")
    db.save_meal(conn, uid, "dinner", {"description": "post-upgrade", "nutrition": {"calories": 380}}, "", "")
    after = old_reader()
    assert len(after) == len(diary) + 1
    with patch.object(db, "PROFILE_COLUMNS", old_fields):
        assert db.get_profile(conn, uid)["age"] == 27
        db.update_profile(conn, uid, lang="uk")
    assert db.get_profile(conn, uid)["activity_level"] == "active"
    assert db.get_profile(conn, uid)["lang"] == "uk"
    assert old_reader() == after and billing.premium_until(conn, uid) == until
    print("ok mixed-version profile writes and new diary data preserved")
    with db.get_checkout_conn() as reader:
        assert reader.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        assert reader.execute("SHOW statement_timeout").fetchone()[0] == "450ms"
        assert billing.premium_status(reader, uid)["active"]
        import psycopg
        try:
            reader.execute("UPDATE user_profiles SET age=18 WHERE false")
        except psycopg.errors.ReadOnlySqlTransaction:
            reader.rollback()
        else:
            raise AssertionError("checkout permitted a write")
    print("ok checkout connection read only")
    conn.close()


if __name__ == "__main__":
    main()
