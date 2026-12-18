from importlib.resources import files

import psycopg

from .config import settings


def migrate(url: str | None = None) -> None:
    sql = files("leadpipe").joinpath("schema.sql").read_text()
    with psycopg.connect(url or settings.database_url, autocommit=True) as conn:
        # two migrators starting at once (api + worker containers) would race on
        # `create type`, so serialize them
        conn.execute("select pg_advisory_lock(4242)")
        try:
            conn.execute(sql)
        finally:
            conn.execute("select pg_advisory_unlock(4242)")


if __name__ == "__main__":
    migrate()
    print("schema ok")
