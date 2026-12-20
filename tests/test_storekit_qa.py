"""Exercise the actual verifier adapter in the optional QA environment."""
import os
from unittest.mock import Mock

import pytest

from lib import storekit


def test_disabled_before_any_database_use(monkeypatch):
    db = Mock()
    monkeypatch.delenv("KUSWISE_APPLE_SANDBOX", raising=False)
    assert not storekit.enabled(db)
    monkeypatch.setenv("KUSWISE_APPLE_SANDBOX", "1")
    monkeypatch.setenv("VERCEL_ENV", "production")
    assert not storekit.enabled(db)
    assert not db.execute.called
    monkeypatch.setenv("VERCEL_ENV", "preview")
    db.execute.return_value.fetchone.return_value = ("main",)
    assert not storekit.enabled(db)


@pytest.mark.skipif(not os.getenv("APPLE_ROOT_G3_DER"), reason="isolated Apple QA dependencies required")
@pytest.mark.parametrize("notification", [False, True])
def test_real_decoder_rejects_invalid_data(notification):
    try:
        with pytest.raises(storekit.InvalidReceipt):
            storekit._decode("invalid", notification=notification)
    finally:
        storekit.verifier.cache_clear()
