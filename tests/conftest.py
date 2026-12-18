import pytest

from workdiary import config, db


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    """Every test gets a fresh, empty database."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setenv("WORKDIARY_NO_SCHEDULER", "1")
    db.init_db()
    yield


@pytest.fixture
def conn():
    with db.get_db() as c:
        yield c
