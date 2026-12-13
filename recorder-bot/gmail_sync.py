"""Sinkronisasi otomatis email transaksi dari Gmail -> BCA parser -> AI -> Postgres."""

from __future__ import annotations

import asyncio
import logging
import os

import bca_parser
import gmail_client
from deepseek_client import parse_message
from transaction_repository import (
    counterparty_recommendation,
    existing_source_refs,
    save_transactions,
)

log = logging.getLogger(__name__)

DEFAULT_QUERY = 'from:bca@bca.co.id subject:"Internet Transaction Journal" newer_than:7d'
INVESTMENT_KEYWORDS = ("investment", "investasi", "reksadana", "saham", "bibit", "stockbit")

def _is_investment(tx: bca_parser.BankTx) -> bool :
    haystack = f"{tx.note} {tx.counterparty}".lower()
    return any(k in haystack for k in INVESTMENT_KEYWORDS)

def _needs_review(tx: bca_parser.BankTx) -> bool:
    """True jika transaksi ambigu (mis. transfer tanpa keterangan/purpose)."""
    if _is_investment(tx):
        return False

    # Transfer (termasuk ke rekening sendiri / bank lain) tanpa purpose & remarks
    if tx.kind == "transfer" and not tx.note.strip():
        return True

    # Jenis lain yang tidak dikenal dan tanpa catatan
    if tx.kind == "lainnya" and not tx.note.strip():
        return True

    return False


def _build_record(tx: bca_parser.BankTx, ai_item: dict | None) -> dict:
    """Gabungkan judul & kategori dari AI dengan nominal/arah asli dari parser bank."""
    nominal = tx.amount.quantize(tx.amount.__class__("0.01"))
    tx_type = "income" if tx.direction == "in" else "expense"

    if ai_item:
        title = ai_item["title"]
        category = ai_item["category"]
        description = ai_item.get("description") or tx.note or tx.counterparty
    else:
        title = tx.counterparty[:120]
        category = "lainnya"
        description = tx.note or tx.kind

    # Kalau email mengandung kata kunci investment, paksa kategori = "investment"
    if _is_investment(tx):
        category = "investment"

    # Pastikan transfer selalu mencatat nama penerima/pengirim di description
    if tx.kind == "transfer" and tx.counterparty:
        prefix = f"Transfer {'dari' if tx.direction == 'in' else 'ke'} {tx.counterparty}"
        if tx.counterparty.lower() not in (description or "").lower():
            description = f"{prefix} - {description}" if description else prefix

    return {
        "title": title,
        "description": description,
        "category": category,
        "transaction_type": tx_type,
        "value": nominal,
        "source": "gmail",
        "source_ref": tx.gmail_id,
        "counterparty": tx.counterparty,
        "created_time": tx.at,
        # Metadata tambahan untuk tampilan/filter Discord (tidak masuk SQL)
        "self_transfer": tx.self_transfer,
        "kind": tx.kind,
        "needs_review": _needs_review(tx),
    }


def is_configured() -> bool:
    """Cek apakah Gmail sync diaktifkan dan file kredensial/token tersedia."""
    flag = (os.getenv("GMAIL_ENABLED") or "true").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return os.path.exists(gmail_client.TOKEN) or os.path.exists(gmail_client.CREDENTIALS)


async def _enrich_with_ai(txs: list[bca_parser.BankTx]) -> list[dict]:
    """Minta AI memberi judul & kategori; nominal dan arah tetap dikunci dari parser."""
    prompt_text = bca_parser.to_message(txs)
    ai_items: list[dict] | None = None
    try:
        result = await parse_message(prompt_text)
        candidates = result.get("transactions") or []
        if len(candidates) == len(txs):
            ai_items = candidates
        else:
            log.warning(
                "AI mengembalikan %d item untuk %d transaksi bank, pakai fallback",
                len(candidates),
                len(txs),
            )
    except Exception:
        log.exception("AI gagal menamai transaksi Gmail, pakai fallback deterministik")

    return [
        _build_record(tx, ai_items[i] if ai_items else None)
        for i, tx in enumerate(txs)
    ]


async def sync_once(query: str | None = None, on_saved=None) -> list[dict]:
    """Ambil email baru, parse, simpan langsung ke DB, kembalikan daftar yang baru masuk."""
    q = (query or os.getenv("GMAIL_QUERY") or DEFAULT_QUERY).strip()

    # 1. Daftar ID pesan (blocking Google API -> jalankan di thread pool).
    msg_ids = await asyncio.to_thread(gmail_client.list_message_ids, q)
    if not msg_ids:
        return []

    # 2. Saring email yang sudah pernah masuk DB sebelum fetch isi email.
    already_saved = await existing_source_refs(msg_ids)
    new_ids = [mid for mid in msg_ids if mid not in already_saved]
    if not new_ids:
        return []

    log.info("Gmail sync: %d email baru dari %d total hasil query", len(new_ids), len(msg_ids))

    # 3. Fetch isi email baru (urutan lama -> baru supaya kronologis di Discord).
    emails = await asyncio.to_thread(gmail_client.fetch_many, list(reversed(new_ids)))

    saved_items: list[dict] = []
    total = len(emails)
    for idx, email in enumerate(emails, 1):
        txs = bca_parser.parse(email)
        if not txs:
            continue

        # Cek ulang termasuk ':fee' kalau-kalau sebagian sudah pernah tersimpan.
        refs = [t.gmail_id for t in txs]
        existing = await existing_source_refs(refs)
        txs = [t for t in txs if t.gmail_id not in existing]
        if not txs:
            continue

        records = await _enrich_with_ai(txs)
        inserted_ids = await save_transactions(records, source="gmail")
        newly_saved = [r for r in records if r.get("id") is not None]
        if inserted_ids and newly_saved:
            log.info("Gmail sync [%d/%d]: simpan %d transaksi", idx, total, len(newly_saved))
            for tx in newly_saved:
                if tx.get("needs_review") and tx.get("counterparty"):
                    tx["recommendation"] = await counterparty_recommendation(
                        tx["counterparty"], exclude_id=tx["id"]
                    )
            saved_items.extend(newly_saved)
            if on_saved is not None:
                for tx in newly_saved:
                    await on_saved(tx)

    return saved_items



