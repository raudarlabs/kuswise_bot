"""One temporary QA permission per profile and assistant. No raw secrets."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS mcp_grants (
            user_id bigint NOT NULL REFERENCES user_profiles(user_id) ON DELETE CASCADE,
            client_id text NOT NULL,
            phase text NOT NULL CHECK(phase IN ('pair','code','access')),
            secret_hash text UNIQUE NOT NULL,
            challenge text,
            expires_at timestamptz NOT NULL,
            PRIMARY KEY (user_id,client_id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_mcp_expiry ON mcp_grants(expires_at)")
