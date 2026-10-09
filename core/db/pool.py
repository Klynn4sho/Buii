"""PostgreSQL connection-pool lifecycle and health helpers."""

import logging
import time

import psycopg2
from psycopg2 import pool

from core.config import DB_CONNECTION_STRING, DB_POOL_MIN, DB_POOL_MAX

logger = logging.getLogger(__name__)
db_pool = None


def init_db_pool():
    global db_pool
    if db_pool:
        return
    if not DB_CONNECTION_STRING:
        raise RuntimeError("DB_URL environment variable is not set.")
    try:
        db_pool = pool.ThreadedConnectionPool(DB_POOL_MIN, DB_POOL_MAX, DB_CONNECTION_STRING)
    except psycopg2.Error as exc:
        raise RuntimeError("Could not connect to PostgreSQL. Check DB_URL and database availability.") from exc


def get_db_conn():
    if db_pool is None:
        init_db_pool()
    # ThreadedConnectionPool raises immediately when all connections are busy.
    # Short-lived contention is normal during member snapshots, so wait briefly
    # instead of turning a transient spike into a failed Discord event.
    started = time.monotonic()
    deadline = started + 5.0
    while True:
        try:
            conn = db_pool.getconn()
            waited = time.monotonic() - started
            if waited >= 0.25:
                logger.warning("Database pool acquisition waited %.3fs", waited)
            return conn
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                logger.error("Database pool exhausted after %.3fs", time.monotonic() - started)
                raise
            time.sleep(0.05)


def release_db_conn(conn):
    if db_pool is None or conn is None:
        return
    close = bool(conn.closed)
    if not close:
        try:
            # A read-only query can still leave an open transaction. Reset it
            # before another request receives this pooled connection.
            conn.rollback()
        except psycopg2.Error:
            logger.exception("Discarding a broken PostgreSQL connection")
            close = True
    db_pool.putconn(conn, close=close)


def close_db_pool():
    global db_pool
    if db_pool is not None:
        db_pool.closeall()
        db_pool = None


def check_db_health():
    conn = get_db_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1;")
            cursor.fetchone()
        return True
    except Exception:
        logger.exception("PostgreSQL health check failed")
        try:
            conn.rollback()
        except Exception:
            logger.debug("Unable to rollback after database health-check failure", exc_info=True)
        return False
    finally:
        release_db_conn(conn)
