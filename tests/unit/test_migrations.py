"""The migrations must build exactly the schema the models describe, and upgrade step by step."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

from clustertriage.config import ROOT
from clustertriage.db.models import Base


def alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "src" / "clustertriage" / "db" / "migrations"))
    return config


def test_migrations_match_the_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "m.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    config = alembic_config(str(path))
    command.upgrade(config, "0001")  # an install of the first release...
    command.upgrade(config, "head")  # ...then every later migration
    with create_engine(f"sqlite:///{path}").connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert differences == [], "the models changed without a migration, or a migration is wrong"
    command.downgrade(config, "base")
