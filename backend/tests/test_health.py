from fastapi.testclient import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app


def test_health_reports_a_working_database(tmp_path):
    database_file = tmp_path / "test.db"
    app = create_app(Settings(database_url=f"sqlite:///{database_file}"))

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
    assert database_file.is_file()


def test_health_returns_503_when_database_is_unavailable(tmp_path):
    database_file = tmp_path / "missing-directory" / "test.db"
    app = create_app(Settings(database_url=f"sqlite:///{database_file}"))

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable"}
