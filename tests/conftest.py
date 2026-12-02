import os

import pytest

from nightbus import create_app
from nightbus.db import connect

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "samples")


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "CSRF_ENABLED": False,
            "DATABASE": str(tmp_path / "test.sqlite3"),
            "SAMPLES_DIR": SAMPLES,
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def conn(app):
    connection = connect(app.config["DATABASE"])
    yield connection
    connection.close()


@pytest.fixture()
def imported(app, client):
    response = client.post("/import/sample")
    assert response.status_code == 302
    return app
