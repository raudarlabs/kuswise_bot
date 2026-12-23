"""One reading is enough: a shared product carries how sure it is.

agreed_products.state: ``label`` one person's label photo, ``manual`` typed or
corrected by one person, ``verified`` two people agree (every older row).
product_labels.published: the card its owner gave to the shared base, kept when they edit
their own later: withdrawing and correcting need it.
diary_prefs.share_products: NULL not told yet (on), TRUE told, FALSE off."""


def up(cur):
    cur.execute("ALTER TABLE agreed_products ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT 'verified'")
    cur.execute("ALTER TABLE product_labels ADD COLUMN IF NOT EXISTS published JSONB")
    cur.execute("ALTER TABLE diary_prefs ADD COLUMN IF NOT EXISTS share_products BOOLEAN")
