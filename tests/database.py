"""Disposable schemas on a throwaway PostgreSQL server. Never point this at real data."""

import os
from uuid import uuid4

import psycopg

from astra import store

DSN = os.getenv("ASTRA_TEST_DSN", "host=127.0.0.1 port=55432 user=astra password=test dbname=astra")


def schema(case):
    """Create an empty schema for one test, dropped afterwards; return its connection string."""
    name = "test_" + uuid4().hex

    def admin(statement):
        with psycopg.connect(DSN, autocommit=True) as db:
            db.execute(statement)

    admin(f"CREATE SCHEMA {name}")
    case.addCleanup(admin, f"DROP SCHEMA {name} CASCADE")
    return f"{DSN} options=-csearch_path={name}"


def connect(case):
    db = store.connect(schema(case))
    case.addCleanup(db.close)
    return db
