from db import pool

INSERT_SQL = """
    INSERT INTO transactions (
        title, description, transaction_type, category, value,
        source, source_ref, counterparty, created_time, updated_time
    )
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9)
    ON CONFLICT (source_ref) DO NOTHING
    RETURNING id
"""


async def existing_source_refs(refs: list[str]) -> set[str]:
    """Cek source_ref mana yang sudah tersimpan di DB (untuk hindari duplikat Gmail)."""
    if not refs:
        return set()

    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT source_ref FROM transactions WHERE source_ref = ANY($1::text[])",
            refs,
        )
        return {r["source_ref"] for r in rows}


async def save_transactions(items, created_time=None, source: str = "discord"):
    """Simpan satu atau banyak transaksi. Duplikat source_ref dilewati."""
    if not items:
        return []

    inserted = []
    async with pool().acquire() as conn:
        async with conn.transaction():
            for trx in items:
                row_id = await conn.fetchval(
                    INSERT_SQL,
                    trx["title"],
                    trx.get("description"),
                    trx["transaction_type"],
                    trx.get("category"),
                    trx["value"],
                    trx.get("source", source),
                    trx.get("source_ref"),
                    trx.get("counterparty"),
                    trx.get("created_time") or created_time,
                )
                if row_id is not None:
                    trx["id"] = row_id
                    inserted.append(row_id)
    return inserted


UPDATE_SQL = """
    UPDATE transactions
    SET title = $2,
        description = $3,
        category = $4,
        transaction_type = $5,
        value = $6,
        updated_time = now()
    WHERE id = $1
    RETURNING id
"""


async def update_transaction(
    tx_id,
    *,
    title: str,
    description: str | None,
    category: str | None,
    transaction_type: str,
    value,
) -> bool:
    """Edit transaksi yang sudah tersimpan di database."""
    async with pool().acquire() as conn:
        row_id = await conn.fetchval(
            UPDATE_SQL,
            tx_id,
            title,
            description,
            category,
            transaction_type,
            value,
        )
        return row_id is not None


async def delete_transaction(tx_id) -> bool:
    """Hapus transaksi berdasarkan id."""
    async with pool().acquire() as conn:
        res = await conn.execute("DELETE FROM transactions WHERE id = $1", tx_id)
        return res.endswith("1")


async def counterparty_recommendation(
    counterparty: str,
    exclude_id=None,
) -> dict | None:
    """Cari pola transaksi sebelumnya ke counterparty yang sama.

    Mengembalikan dict:
      - {"mode": "consistent", "title": ..., "category": ..., "description": ..., "count": N, "total": T}
        kalau >= 2 transaksi sebelumnya dan >= 75% punya kategori yang sama (mis. laundry).
      - {"mode": "varied", "total": T, "categories": [...]}
        kalau pernah transfer ke orang ini tapi kategorinya beda-beda (mis. teman).
      - None kalau belum ada riwayat.
    """
    if not counterparty:
        return None

    async with pool().acquire() as conn:
        if exclude_id is not None:
            rows = await conn.fetch(
                """
                SELECT title, category, description
                FROM transactions
                WHERE counterparty = $1 AND id <> $2
                ORDER BY created_time DESC
                LIMIT 30
                """,
                counterparty,
                exclude_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT title, category, description
                FROM transactions
                WHERE counterparty = $1
                ORDER BY created_time DESC
                LIMIT 30
                """,
                counterparty,
            )

    total = len(rows)
    if total == 0:
        return None

    # Hitung frekuensi per kategori
    cat_counts: dict[str, int] = {}
    for r in rows:
        cat = r["category"] or "lainnya"
        cat_counts[cat] = cat_counts.get(cat, 0) + 1

    top_cat, top_count = max(cat_counts.items(), key=lambda kv: kv[1])
    if total >= 2 and (top_count / total) >= 0.75:
        # Ambil title & description terbaru dari kategori dominan
        sample = next(r for r in rows if (r["category"] or "lainnya") == top_cat)
        return {
            "mode": "consistent",
            "title": sample["title"],
            "category": top_cat,
            "description": sample["description"],
            "count": top_count,
            "total": total,
        }

    return {
        "mode": "varied",
        "total": total,
        "categories": sorted(cat_counts.keys()),
    }


async def replace_with_split(original_tx: dict, split_items: list[dict]) -> list:
    """Ganti 1 transaksi transfer dengan beberapa baris hasil split dalam 1 DB transaction.

    Baris pertama mempertahankan source_ref asli (supaya Gmail sync tetap skip email ini),
    baris berikutnya memakai '<source_ref>:2', '<source_ref>:3', dst.
    """
    base_ref = original_tx.get("source_ref")
    counterparty = original_tx.get("counterparty")
    created_time = original_tx.get("created_time")
    source = original_tx.get("source", "gmail")

    inserted = []
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM transactions WHERE id = $1", original_tx["id"])
            for idx, item in enumerate(split_items, 1):
                if base_ref:
                    ref = base_ref if idx == 1 else f"{base_ref}:{idx}"
                else:
                    ref = None
                row_id = await conn.fetchval(
                    INSERT_SQL,
                    item["title"],
                    item.get("description"),
                    item["transaction_type"],
                    item.get("category"),
                    item["value"],
                    source,
                    ref,
                    counterparty,
                    created_time,
                )
                if row_id is not None:
                    item["id"] = row_id
                    inserted.append(row_id)
    return inserted