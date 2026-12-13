from __future__ import annotations
import os
import asyncpg
from datetime import datetime,timezone

_pool: asyncpg.Pool | None = None

def _pool_kwargs() -> dict:
    port = int(os.getenv("PGPORT") or "5432")
    sslmode = (os.getenv("PGSSLMODE") or "").strip().lower()
    kwargs: dict = {
        "host": os.getenv("PGHOST"),
        "port": port,
        "user": os.getenv("PGUSER"),
        "password": os.getenv("PGPASSWORD"),
        "database": os.getenv("PGDATABASE"),
        "min_size": 1,
        "max_size": 5,
    }
    if sslmode in ("require", "verify-ca", "verify-full"):
        kwargs["ssl"] = "require"
    # Supabase Transaction Pooler (port 6543) tidak mendukung prepared statement.
    if port == 6543:
        kwargs["statement_cache_size"] = 0
    return kwargs


async def connect() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(**_pool_kwargs())
    return _pool

async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None

def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("db.connect() belum dipanggil karena pool masih None")

    return _pool


if __name__ == "__main__" :
    import asyncio
    from dotenv import load_dotenv

    async def _main():
        load_dotenv()
        pool = await connect()
        print(await pool.fetchval("SELECT 1"))
        await close()

    asyncio.run(_main())
