from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            open=True,
        )
    return _pool


@contextmanager
def tx():
    """A pooled connection inside a transaction. Commits on clean exit."""
    with pool().connection() as conn, conn.transaction():
        yield conn


def connect(**kw) -> psycopg.Connection:
    """A dedicated connection, outside the pool.

    Workers hold their advisory locks on one of these so the lock's lifetime is
    exactly the connection's: if the process dies, Postgres drops the lock.
    """
    return psycopg.connect(settings.database_url, row_factory=dict_row, **kw)
