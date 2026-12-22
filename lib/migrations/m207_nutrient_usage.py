"""Aggregate demand for public catalogue entries only. No identities or meal references."""


def up(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS nutrient_usage (
        month date NOT NULL, source text NOT NULL CHECK (source IN ('base','usda','off')),
        code text NOT NULL, hits bigint NOT NULL DEFAULT 1,
        PRIMARY KEY (month,source,code))""")
