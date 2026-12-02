from __future__ import annotations

import os
from pathlib import Path

from flask import Flask

from . import db as db_module
from .web import bp


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("NIGHTBUS_SECRET_KEY", "nightbus-local-dev"),
        DATABASE=os.environ.get(
            "NIGHTBUS_DB",
            str(Path(app.root_path).parent / "data" / "nightbus.sqlite3"),
        ),
        SAMPLES_DIR=os.environ.get(
            "NIGHTBUS_SAMPLES",
            str(Path(app.root_path).parent / "samples"),
        ),
        MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)

    db_module.init_db(app.config["DATABASE"])
    app.register_blueprint(bp)

    @app.context_processor
    def inject_globals():
        return {"app_name": "夜班公交接驳核对台"}

    return app
