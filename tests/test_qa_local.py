import pytest

from scripts.qa_local import isolated_target


@pytest.mark.parametrize("bad", [
    "postgresql://localhost/qa_db", "postgresql:///production?host=/tmp/db",
    "postgresql:///qa_db?host=/tmp/db&hostaddr=192.0.2.1",
    "host=/tmp/test,example.org dbname=qa_db", "postgresql:///qa_db?service=other",
    "postgresql:///qa_db", "not a dsn",
])
def test_unsafe_qa_target_refused(bad):
    with pytest.raises(ValueError):
        isolated_target(bad)


def test_no_inherited_hostaddr(monkeypatch):
    url = "postgresql:///qa_db?host=/tmp/test&port=55111"
    for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(key, raising=False)
    assert isolated_target(url) == url
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
    with pytest.raises(ValueError):
        isolated_target(url)
