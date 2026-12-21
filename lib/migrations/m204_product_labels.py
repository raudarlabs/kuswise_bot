"""Private overrides and opt-in votes are deleted/exported with the account."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS product_labels (
            user_id bigint NOT NULL, ean text NOT NULL, card jsonb NOT NULL,
            submitted boolean NOT NULL DEFAULT false, evidence text, revision bigint NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id, ean)
        )""")
    cur.execute("""CREATE INDEX IF NOT EXISTS product_labels_votes ON product_labels(ean, revision)
            WHERE submitted AND evidence IS NOT NULL""")
    cur.execute("""CREATE TABLE IF NOT EXISTS agreed_products (
            ean text PRIMARY KEY, card jsonb NOT NULL, revision bigint NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS product_gaps (
            day date NOT NULL, ean text NOT NULL, reason text NOT NULL, hits int NOT NULL DEFAULT 1,
            PRIMARY KEY(day,ean,reason)
        )""")
