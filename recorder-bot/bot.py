"""Bot Discord: baca pesan & Gmail -> AI menafsirkan -> simpan ke Postgres."""

import asyncio
import logging
import os

import discord
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()  # baca .env

import db
import gmail_sync
from handler import analyze, ParseFailed
from receipt import build_embed, build_saved_tx_embed
from view import ConfirmView, SavedTransactionView

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("bot")

ALLOWED_LIST = [c.strip() for c in os.getenv("CHANNEL_IDS", "").split(",") if c.strip()]
ALLOWED = set(ALLOWED_LIST)
GMAIL_CHANNEL_ID = (os.getenv("GMAIL_CHANNEL_ID") or "").strip() or (ALLOWED_LIST[0] if ALLOWED_LIST else "")
GMAIL_POLL_MINUTES = max(1, int(os.getenv("GMAIL_POLL_MINUTES") or "5"))

_sync_lock = asyncio.Lock()


def _wajib(nama: str) -> str:
    """Ambil env var yang wajib ada. Kosong = berhenti dengan pesan jelas.

    os.environ tidak melempar error untuk 'KUNCI=' yang kosong, dan nilai
    kosong itu baru ketahuan jauh di dalam library sebagai 401.
    """
    nilai = (os.getenv(nama) or "").strip()
    if not nilai:
        raise SystemExit(
            f"{nama} belum diisi di file .env "
            f"({os.path.abspath('.env')}). Isi dulu, lalu jalankan lagi."
        )
    return nilai


TOKEN = _wajib("DISCORD_TOKEN")
_wajib("DEEPSEEK_API")   # dipakai deepseek_client, dicek di awal biar tidak gagal di tengah jalan

intents = discord.Intents.default()
intents.message_content = True


class Bot(discord.Client):
    async def setup_hook(self):
        await db.connect()
        log.info("database sudah siap")

    async def close(self):
        if gmail_poll_loop.is_running():
            gmail_poll_loop.cancel()
        await super().close()
        await db.close()


client = Bot(intents=intents)


async def _get_gmail_channel() -> discord.abc.Messageable | None:
    if not GMAIL_CHANNEL_ID:
        return None
    channel_id = int(GMAIL_CHANNEL_ID)
    ch = client.get_channel(channel_id)
    if ch is None:
        try:
            ch = await client.fetch_channel(channel_id)
        except discord.HTTPException:
            log.warning("GMAIL_CHANNEL_ID=%s tidak bisa diakses", GMAIL_CHANNEL_ID)
            return None
    return ch


async def _run_gmail_sync(target_channel: discord.abc.Messageable | None = None) -> list[dict]:
    async with _sync_lock:
        ch = target_channel or await _get_gmail_channel()

        async def _notify(tx: dict):
            # Transaksi yang sudah jelas -> simpan diam-diam tanpa spam Discord.
            if not tx.get("needs_review"):
                return
            if ch is not None:
                view = SavedTransactionView(tx)
                view.message = await ch.send(
                    content="ℹ️ Transaksi ini sudah disimpan, tapi butuh info lebih detail — pilih aksi di bawah:",
                    embed=build_saved_tx_embed(tx, "saved"),
                    view=view,
                )

        saved = await gmail_sync.sync_once(on_saved=_notify)
        if saved and ch is None:
            log.info("Gmail sync menyimpan %d transaksi (belum ada channel notifikasi)", len(saved))
        return saved


@tasks.loop(minutes=GMAIL_POLL_MINUTES)
async def gmail_poll_loop():
    try:
        saved = await _run_gmail_sync()
        if saved:
            log.info("Gmail sync selesai: %d transaksi baru disimpan", len(saved))
    except Exception:
        log.exception("Gmail sync gagal pada siklus ini")


@gmail_poll_loop.before_loop
async def _wait_ready():
    await client.wait_until_ready()


@client.event
async def on_ready():
    log.info("login sebagai %s", client.user)
    if gmail_sync.is_configured():
        if not gmail_poll_loop.is_running():
            gmail_poll_loop.start()
            log.info("Gmail auto-sync aktif (tiap %d menit)", GMAIL_POLL_MINUTES)
    else:
        log.info("Gmail auto-sync nonaktif (credentials.json / token.json belum ada atau GMAIL_ENABLED=false)")


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    if ALLOWED and str(message.channel.id) not in ALLOWED:
        return

    content = message.content.strip()
    if not content:
        return

    if content.lower() == "!sync":
        if not gmail_sync.is_configured():
            await message.reply("Gmail belum dikonfigurasi (`credentials.json` / `token.json` belum ada).")
            return
        async with message.channel.typing():
            try:
                saved = await _run_gmail_sync(target_channel=message.channel)
            except Exception:
                log.exception("gagal menjalankan !sync")
                await message.reply("Gagal membaca Gmail, cek log bot.")
                return
        if not saved:
            await message.reply("Tidak ada transaksi Gmail baru.")
        else:
            butuh_review = sum(1 for tx in saved if tx.get("needs_review"))
            await message.reply(
                f"✅ Selesai sync: **{len(saved)}** transaksi baru disimpan "
                f"({butuh_review} butuh info tambahan)."
            )
        return

    log.info("%s : %r", message.author, content)

    async with message.channel.typing():
        try:
            draft = await analyze(content, message.created_at)
        except ParseFailed:
            await message.reply(
                "Maaf, saya belum bisa membaca pesan itu. "
                "Coba tulis lebih terstruktur, contoh: `makan siang 25rb`"
            )
            return
        except Exception:
            log.exception("gagal memanggil AI")
            await message.reply("Sedang ada gangguan, coba lagi sebentar lagi.")
            return

    # Ngobrol, tanya data, atau minta saran keuangan -> jawab langsung,
    # tidak ada yang perlu dicatat dan tidak perlu tombol.
    if not draft.transactions:
        await message.reply(draft.reply[:1900])
        return

    view = ConfirmView(draft, message.author.id)
    view.message = await message.reply(
        content="Baik, saya buatkan dulu catatan transaksinya 👇",
        embed=build_embed(draft, "draft"),
        view=view,
    )
    
async def _run_gmail_sync(target_channel: discord.abc.Messageable | None = None) -> list[dict]:
    async with _sync_lock:
        ch = target_channel or await _get_gmail_channel()

        async def _notify(tx: dict):
            # Transaksi yang sudah jelas (QRIS, investment, dll.) -> simpan diam-diam
            if not tx.get("needs_review"):
                return
            if ch is not None:
                await ch.send(
                    content="⚠️ Transfer ini belum ada keterangannya — silakan cek/edit atau hapus:",
                    embed=build_saved_tx_embed(tx, "saved"),
                    view=SavedTransactionView(tx),
                )

        saved = await gmail_sync.sync_once(on_saved=_notify)
        if saved and ch is None:
            log.info("Gmail sync menyimpan %d transaksi (belum ada channel notifikasi)", len(saved))
        return saved
    
    
client.run(TOKEN)
