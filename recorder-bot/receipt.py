"""Membentuk 'struk' transaksi untuk ditampilkan di Discord."""

from decimal import Decimal

import discord

NAME_W = 25     # lebar kolom judul
AMT_W = 13      # lebar kolom nominal
WIDTH = NAME_W + AMT_W + 4
MAX_ROWS = 10   # sisanya diringkas jadi satu baris

STYLE = {
    "draft":   ("🧾 Draft Catatan", discord.Color.blurple()),
    "saved":   ("✅ Tersimpan",      discord.Color.green()),
    "expired": ("⌛ Kedaluwarsa",    discord.Color.light_grey()),
}


def rupiah(nilai) -> str:
    """25000 -> 'Rp25.000'"""
    return f"Rp{Decimal(nilai):,.0f}".replace(",", ".")


def _potong(teks: str, lebar: int) -> str:
    teks = " ".join(teks.split())
    return teks if len(teks) <= lebar else teks[: lebar - 1] + "…"


def build_lines(transactions) -> list[str]:
    """Isi struk sebagai list baris teks (tanpa dependensi Discord)."""
    baris = []
    total = Decimal(0)

    for i, t in enumerate(transactions, 1):
        income = t["transaction_type"] == "income"
        total += t["value"] if income else -t["value"]

        if i > MAX_ROWS:
            continue

        nama = _potong(t["title"], NAME_W)
        nominal = ("+" if income else "-") + rupiah(t["value"])
        baris.append(f"{i:>2}. {nama:<{NAME_W}} {nominal:>{AMT_W}}")
        if t.get("category"):
            baris.append(f"    {t['category']}")

    sisa = len(transactions) - MAX_ROWS
    if sisa > 0:
        baris.append(f"    … dan {sisa} transaksi lain")

    baris.append("-" * WIDTH)
    tanda = "+" if total >= 0 else "-"
    baris.append(f"{'TOTAL':<{NAME_W + 4}}{tanda + rupiah(abs(total)):>{AMT_W}}")
    return baris


def build_embed(draft, state: str = "draft") -> discord.Embed:
    judul, warna = STYLE[state]
    isi = "\n".join(build_lines(draft.transactions))

    embed = discord.Embed(
        title=judul,
        description=f"```\n{isi}\n```",
        color=warna,
    )

    if state == "draft":
        embed.set_footer(text=f"Tafsiran ke-{draft.attempt} · belum disimpan")
    elif state == "saved":
        embed.set_footer(text=f"{len(draft.transactions)} transaksi masuk database")
    else:
        embed.set_footer(text="Tidak jadi disimpan · kirim ulang pesannya kalau masih perlu")

    return embed


TX_STYLE = {
    "saved":   ("📩 Transaksi Gmail Tersimpan", discord.Color.green()),
    "edited":  ("✏️ Transaksi Diperbarui",      discord.Color.blurple()),
    "deleted": ("🗑️ Transaksi Dihapus",         discord.Color.light_grey()),
}


def build_saved_tx_embed(tx: dict, state: str = "saved") -> discord.Embed:
    """Embed untuk satu transaksi yang sudah otomatis masuk DB (bisa di-edit/hapus)."""
    judul, warna = TX_STYLE[state]
    income = tx["transaction_type"] == "income"
    nominal = ("+" if income else "-") + rupiah(tx["value"])

    embed = discord.Embed(title=judul, color=warna)
    embed.add_field(name="Judul", value=tx["title"], inline=True)
    embed.add_field(name="Nominal", value=f"`{nominal}`", inline=True)
    embed.add_field(name="Tipe", value=tx["transaction_type"], inline=True)
    embed.add_field(name="Kategori", value=tx.get("category") or "-", inline=True)

    waktu = tx.get("created_time")
    if waktu:
        embed.add_field(name="Waktu", value=waktu.strftime("%d %b %Y %H:%M"), inline=True)

    if tx.get("counterparty"):
        embed.add_field(name="Penerima / Lawan", value=tx["counterparty"][:120], inline=True)

    if tx.get("description"):
        embed.add_field(name="Catatan", value=tx["description"][:256], inline=False)

    rec = tx.get("recommendation")
    if rec and state != "deleted":
        if rec["mode"] == "consistent":
            embed.add_field(
                name="💡 Rekomendasi",
                value=(
                    f"Riwayat sebelumnya ({rec['count']}/{rec['total']}x): "
                    f"**{rec['title']}** (`{rec['category']}`)\n"
                    f"Klik **⚡ Pakai Rekomendasi** untuk langsung menerapkan."
                ),
                inline=False,
            )
        elif rec["mode"] == "varied":
            cats = ", ".join(f"`{c}`" for c in rec["categories"][:6])
            embed.add_field(
                name="💡 Riwayat Penerima",
                value=(
                    f"Transfer ke **{tx.get('counterparty', 'orang ini')}** sebelumnya "
                    f"punya kategori berbeda ({cats}).\n"
                    f"Klik **✏️ Edit** atau **🔀 Split** untuk isi rincian belanjanya."
                ),
                inline=False,
            )

    if tx.get("self_transfer") and state != "deleted":
        embed.add_field(
            name="Info",
            value="⚠️ Terdeteksi transfer ke rekening sendiri — klik **Hapus** jika tidak perlu dicatat.",
            inline=False,
        )

    if state == "deleted":
        embed.set_footer(text="Sudah dihapus dari database")
    else:
        embed.set_footer(
            text=f"source: {tx.get('source', 'gmail')} · Edit / Split / Skip / Hapus"
        )

    return embed
