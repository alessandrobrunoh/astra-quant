"""PostgreSQL persistence shared by the paper worker, the live executor and the dashboard."""

import psycopg

SCHEMA = """
    CREATE TABLE IF NOT EXISTS candles(asset TEXT, ts BIGINT, row TEXT, PRIMARY KEY(asset,ts));
    CREATE TABLE IF NOT EXISTS signals(day BIGINT PRIMARY KEY, payload TEXT);
    CREATE TABLE IF NOT EXISTS decisions(day BIGINT, capital TEXT, asset TEXT,
        ts BIGINT, payload TEXT, PRIMARY KEY(day,capital,asset));
    CREATE TABLE IF NOT EXISTS samples(ts BIGINT PRIMARY KEY, payload TEXT);
    CREATE TABLE IF NOT EXISTS closes(day BIGINT PRIMARY KEY, ts BIGINT, payload TEXT);
    CREATE TABLE IF NOT EXISTS errors(id BIGSERIAL PRIMARY KEY, ts BIGINT, message TEXT);
    CREATE TABLE IF NOT EXISTS intents(day BIGINT, asset TEXT, client TEXT UNIQUE, plan TEXT,
        status TEXT, exchange_id TEXT, PRIMARY KEY(day,asset));
    CREATE TABLE IF NOT EXISTS events(ts BIGINT PRIMARY KEY, kind TEXT, message TEXT);
    CREATE TABLE IF NOT EXISTS stops(client TEXT PRIMARY KEY, asset TEXT, side TEXT, size TEXT,
        price TEXT, created TEXT, exchange_id TEXT, status TEXT, day BIGINT, intent TEXT, filled TEXT);
    CREATE TABLE IF NOT EXISTS pauses(scope TEXT PRIMARY KEY);
"""


def connect(dsn="", create=True):
    """Autocommit connection: group writes explicitly with `with db.transaction()`.

    Without a dsn, libpq reads PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE.
    """
    db = psycopg.connect(dsn, autocommit=True, connect_timeout=10, keepalives_idle=30,
                         keepalives_interval=10, keepalives_count=3, tcp_user_timeout=30000)
    try:
        if create:
            with db.transaction():
                # Services start together; concurrent CREATE TABLE IF NOT EXISTS can collide.
                db.execute("SELECT pg_advisory_xact_lock(hashtext('astra-schema'))")
                db.execute(SCHEMA)
    except BaseException:
        db.close()
        raise
    return db


def lock(db, name):
    """Single-instance lock. It lives and dies with this connection, like its writes."""
    return db.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (name,)).fetchone()[0]


def paused(db, *scopes):
    return db.execute("SELECT 1 FROM pauses WHERE scope=ANY(%s)", (list(scopes),)).fetchone() is not None


def pause(db, scope, on):
    db.execute("INSERT INTO pauses VALUES(%s) ON CONFLICT DO NOTHING" if on
               else "DELETE FROM pauses WHERE scope=%s", (scope,))
