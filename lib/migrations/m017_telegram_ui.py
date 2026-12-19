"""Version stamps only. Old profiles update lazily, without a broadcast."""


def up(cur):
    cur.execute("""
        ALTER TABLE user_profiles
            ADD COLUMN IF NOT EXISTS tg_menu_rev TEXT,
            ADD COLUMN IF NOT EXISTS tg_keyboard_rev TEXT
    """)
