"""Initialize a dedicated Fulcrum database through a local Railway SSH tunnel."""

import argparse
from getpass import getpass
from os import environ
from pathlib import Path
import shutil
from subprocess import run
from uuid import uuid4

import psycopg
from sqlalchemy import select
from sqlalchemy.engine import URL

from fulcrum.storage.database import make_engine
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID
from fulcrum.workspaces.migration import migrate
from fulcrum.workspaces.store import AccessStore, users


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=15432, help="Local PostgreSQL tunnel port")
    parser.add_argument("--pg-user", default="postgres", help="Railway PostgreSQL administrator")
    parser.add_argument("--pg-db", default="railway", help="Existing Railway PostgreSQL database")
    parser.add_argument("--username", default="admin", help="First Fulcrum dashboard owner")
    args = parser.parse_args()

    psql = shutil.which("psql")
    if psql is None:
        parser.error("Install the PostgreSQL command-line client (psql).")
    postgres_password = getpass("Railway PostgreSQL administrator password: ")
    runtime_password = getpass("New Fulcrum database runtime password (also set in Railway Variables): ")
    if len(runtime_password) < 20:
        parser.error("Use a runtime password of at least 20 characters.")
    password = getpass("Fulcrum dashboard password: ")
    if len(password) < 16 or password != getpass("Confirm dashboard password: "):
        parser.error("Use a matching dashboard password of at least 16 characters.")

    admin = dict(host="127.0.0.1", port=args.port, user=args.pg_user, password=postgres_password, dbname=args.pg_db)
    with psycopg.connect(**admin, autocommit=True) as connection:
        if connection.execute("SELECT 1 FROM pg_database WHERE datname = 'fulcrum'").fetchone() is None:
            connection.execute("CREATE DATABASE fulcrum")
        connection.execute("REVOKE CONNECT ON DATABASE fulcrum FROM PUBLIC")

    # Only the migration process holds this password. The service receives the runtime password.
    migration_password = uuid4().hex + uuid4().hex
    env = {**environ, "PGHOST": "127.0.0.1", "PGPORT": str(args.port), "PGUSER": args.pg_user,
           "PGDATABASE": "fulcrum", "PGPASSWORD": postgres_password, "FULCRUM_DB_PASSWORD": runtime_password,
           "FULCRUM_MIGRATION_PASSWORD": migration_password}
    run([psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(Path(__file__).with_name("postgres-init.sql"))],
        env=env, check=True)
    migration_url = URL.create("postgresql+psycopg", username="fulcrum_migrate", password=migration_password,
                               host="127.0.0.1", port=args.port, database="fulcrum")
    engine = make_engine(migration_url.render_as_string(hide_password=False))
    try:
        migrate(engine)
        with engine.connect() as connection:
            exists = connection.scalar(select(users.c.id).where(users.c.username == args.username.strip().lower()))
        if exists is None:
            AccessStore(engine).create_user(args.username, password, own_workspace=LEGACY_WORKSPACE_ID)
            print("Dashboard owner created.")
        else:
            print("Dashboard owner already exists. Existing password retained.")
    finally:
        engine.dispose()
        with psycopg.connect(**{**admin, "dbname": "fulcrum"}) as connection:
            connection.execute("ALTER ROLE fulcrum_migrate NOLOGIN")
            if connection.execute("SELECT to_regclass('public.fulcrum_schema_revisions')").fetchone()[0] is not None:
                connection.execute("REVOKE INSERT, UPDATE, DELETE ON fulcrum_schema_revisions FROM fulcrum")
    print("Fulcrum database initialized. Set the chosen runtime password in Railway Variables.")


if __name__ == "__main__":
    main()
