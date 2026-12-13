"""Tombol konfirmasi di bawah struk: simpan, tafsiran ulang, atau edit transaksi tersimpan."""

import logging
import re
from decimal import Decimal, InvalidOperation

import discord

from deepseek_client import parse_message
from handler import commit, regenerate
from receipt import build_embed, rupiah
from transaction_repository import delete_transaction, replace_with_split, update_transaction
from validator import VALID_CATEGORIES, VALID_TYPES

log = logging.getLogger(__name__)

MAX_ATTEMPT = 4     # batas 'catat ulang' supaya tidak boros token
SPLIT_TOLERANCE = Decimal("2000")


class ConfirmView(discord.ui.View):
    def __init__(self, draft, author_id: int, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.draft = draft
        self.author_id = author_id
        self.message = None     # diisi bot.py, dipakai saat on_timeout

    # --- util -------------------------------------------------------------
    def _lock(self, value: bool):
        for item in self.children:
            item.disabled = value

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Ini catatan punya orang lain 🙂", ephemeral=True
            )
            return False
        return True

    # --- tombol -----------------------------------------------------------
    @discord.ui.button(label="Oke, simpan", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Interaksi wajib dijawab dalam 3 detik; simpan ke DB bisa lebih lama.
        await interaction.response.defer()
        try:
            await commit(self.draft)
        except Exception:
            log.exception("gagal menyimpan transaksi")
            await interaction.followup.send(
                "Gagal disimpan, coba tekan Oke sekali lagi.", ephemeral=True
            )
            return

        self._lock(True)
        await interaction.edit_original_response(
            content=self.draft.reply[:1900],
            embed=build_embed(self.draft, "saved"),
            view=self,
        )
        self.stop()

    @discord.ui.button(label="Catat ulang", style=discord.ButtonStyle.secondary, emoji="🔁")
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.draft.attempt >= MAX_ATTEMPT:
            await interaction.response.send_message(
                "Sudah beberapa kali dicoba dan masih meleset. "
                "Coba kirim ulang pesannya dengan lebih detail ya.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        # Kunci tombol selama AI bekerja supaya klik dobel tidak jalan dua kali.
        self._lock(True)
        await interaction.edit_original_response(
            content="🔁 Sebentar, saya tafsirkan ulang…", view=self
        )

        try:
            self.draft = await regenerate(self.draft)
        except Exception:
            log.exception("gagal generate ulang")
            self._lock(False)
            await interaction.edit_original_response(
                content="Baik, saya buatkan dulu catatan transaksinya 👇", view=self
            )
            await interaction.followup.send(
                "AI-nya lagi ngadat, draft yang lama saya biarkan dulu.", ephemeral=True
            )
            return

        self._lock(False)

        if not self.draft.transactions:
            # Tafsiran baru ternyata bukan transaksi sama sekali.
            self._lock(True)
            await interaction.edit_original_response(
                content=self.draft.reply[:1900], embed=None, view=self
            )
            self.stop()
            return

        await interaction.edit_original_response(
            content="Baik, ini versi barunya 👇",
            embed=build_embed(self.draft, "draft"),
            view=self,
        )

    # --- kedaluwarsa ------------------------------------------------------
    async def on_timeout(self):
        self._lock(True)
        if self.message is None or self.draft.saved:
            return
        try:
            await self.message.edit(
                content=None, embed=build_embed(self.draft, "expired"), view=self
            )
        except discord.HTTPException:
            log.warning("pesan draft sudah hilang saat timeout")


def _parse_modal_amount(raw: str) -> Decimal:
    cleaned = re.sub(r"(?i)rp\.?|\s", "", raw or "")
    if not cleaned or not re.fullmatch(r"[\d.,]+", cleaned):
        raise InvalidOperation("format tidak valid")
    # Tangani format 25.000 / 25,000 / 25000.00
    last_sep = max(cleaned.rfind("."), cleaned.rfind(","))
    if last_sep != -1 and len(cleaned) - last_sep - 1 == 2:
        whole = re.sub(r"[.,]", "", cleaned[:last_sep])
        val = Decimal(f"{whole or 0}.{cleaned[last_sep + 1:]}")
    else:
        val = Decimal(re.sub(r"[.,]", "", cleaned))
    if val < 0:
        raise InvalidOperation("negatif")
    return val.quantize(Decimal("0.01"))


def _format_modal_amount(value) -> str:
    val = Decimal(value)
    return f"{val:.0f}" if val == val.to_integral_value() else f"{val:.2f}"


class EditTransactionModal(discord.ui.Modal, title="Edit Transaksi"):
    def __init__(self, tx: dict, parent_view: "SavedTransactionView"):
        super().__init__()
        self.tx = tx
        self.parent_view = parent_view

        self.title_input = discord.ui.TextInput(
            label="Judul",
            default=str(tx.get("title") or "")[:120],
            max_length=120,
        )
        self.category_input = discord.ui.TextInput(
            label="Kategori",
            default=str(tx.get("category") or "lainnya"),
            placeholder=", ".join(sorted(VALID_CATEGORIES))[:100],
            max_length=40,
        )
        self.type_input = discord.ui.TextInput(
            label="Tipe (income / expense)",
            default=str(tx.get("transaction_type") or "expense"),
            max_length=10,
        )
        self.value_input = discord.ui.TextInput(
            label="Nominal",
            default=_format_modal_amount(tx["value"]),
            max_length=30,
        )
        self.description_input = discord.ui.TextInput(
            label="Catatan (opsional)",
            default=str(tx.get("description") or "")[:300],
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=300,
        )

        for field in (
            self.title_input,
            self.category_input,
            self.type_input,
            self.value_input,
            self.description_input,
        ):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        new_title = self.title_input.value.strip()
        new_category = self.category_input.value.strip().lower()
        new_type = self.type_input.value.strip().lower()
        new_desc = self.description_input.value.strip() or None

        if not new_title:
            await interaction.response.send_message("Judul tidak boleh kosong.", ephemeral=True)
            return

        if new_type not in VALID_TYPES:
            await interaction.response.send_message(
                "Tipe harus `income` atau `expense`.", ephemeral=True
            )
            return

        if new_category not in VALID_CATEGORIES:
            daftar = ", ".join(sorted(VALID_CATEGORIES))
            await interaction.response.send_message(
                f"Kategori `{new_category}` tidak valid. Pilih salah satu:\n`{daftar}`",
                ephemeral=True,
            )
            return

        try:
            new_value = _parse_modal_amount(self.value_input.value)
        except InvalidOperation:
            await interaction.response.send_message(
                "Nominal tidak valid. Masukkan angka positif, contoh: `25000`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            updated = await update_transaction(
                self.tx["id"],
                title=new_title,
                description=new_desc,
                category=new_category,
                transaction_type=new_type,
                value=new_value,
            )
        except Exception:
            log.exception("gagal update transaksi %s", self.tx.get("id"))
            await interaction.followup.send("Gagal update ke database, coba lagi.", ephemeral=True)
            return

        if not updated:
            await interaction.followup.send("Transaksi sudah tidak ada di database.", ephemeral=True)
            return

        self.tx.update({
            "title": new_title,
            "description": new_desc,
            "category": new_category,
            "transaction_type": new_type,
            "value": new_value,
        })
        await self.parent_view.dismiss(interaction)
        await interaction.followup.send(
            f"✅ Diperbarui: **{new_title}** (`{new_category}`, {rupiah(new_value)})",
            ephemeral=True,
        )


class SplitTransactionModal(discord.ui.Modal, title="Split Transaksi"):
    def __init__(self, tx: dict, parent_view: "SavedTransactionView"):
        super().__init__()
        self.tx = tx
        self.parent_view = parent_view

        target = rupiah(tx["value"])
        self.items_input = discord.ui.TextInput(
            label=f"Rincian item (total {target}, toleransi ±2rb)",
            placeholder="kopi 25rb\nbioskop 50rb\nsnack 20rb",
            style=discord.TextStyle.paragraph,
            max_length=1000,
        )
        self.add_item(self.items_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw_text = self.items_input.value.strip()
        if not raw_text:
            await interaction.response.send_message("Rincian tidak boleh kosong.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            parsed = await parse_message(raw_text)
        except Exception:
            log.exception("AI gagal parse rincian split")
            await interaction.followup.send(
                "Gagal membaca rinciannya. Coba format lebih jelas, contoh:\n`kopi 25rb`\n`bioskop 50rb`",
                ephemeral=True,
            )
            return

        items = parsed.get("transactions") or []
        if not items:
            await interaction.followup.send(
                "Tidak ada item transaksi yang terbaca. Pastikan tiap baris ada nominalnya.",
                ephemeral=True,
            )
            return

        original_value = Decimal(self.tx["value"])
        total_split = sum((Decimal(i["value"]) for i in items), Decimal(0))
        diff = total_split - original_value

        if abs(diff) > SPLIT_TOLERANCE:
            await interaction.followup.send(
                f"Total item **{rupiah(total_split)}** terlalu jauh dari nominal transfer "
                f"**{rupiah(original_value)}** (selisih {rupiah(abs(diff))}, batas ±{rupiah(SPLIT_TOLERANCE)}).\n"
                f"Klik **🔀 Split** lagi untuk perbaiki.",
                ephemeral=True,
            )
            return

        # Tempelkan info transfer penerima di setiap baris hasil split
        counterparty = self.tx.get("counterparty") or ""
        tx_type = self.tx.get("transaction_type", "expense")
        if counterparty:
            prefix = f"Transfer {'dari' if tx_type == 'income' else 'ke'} {counterparty}"
            for item in items:
                item["transaction_type"] = tx_type
                desc = (item.get("description") or "").strip()
                if counterparty.lower() not in desc.lower():
                    item["description"] = f"{prefix} - {desc}" if desc else prefix

        try:
            await replace_with_split(self.tx, items)
        except Exception:
            log.exception("gagal menyimpan hasil split untuk %s", self.tx.get("id"))
            await interaction.followup.send("Gagal menyimpan split ke database, coba lagi.", ephemeral=True)
            return

        await self.parent_view.dismiss(interaction)
        ringkasan = "\n".join(
            f"- **{i['title']}** (`{i['category']}`) · {rupiah(i['value'])}"
            for i in items
        )
        catatan_selisih = ""
        if diff != 0:
            tanda = "+" if diff > 0 else "-"
            catatan_selisih = f"\n_(selisih {tanda}{rupiah(abs(diff))}, masih dalam toleransi ±Rp2.000)_"
        await interaction.followup.send(
            f"✅ Di-split menjadi **{len(items)} transaksi**:\n{ringkasan}{catatan_selisih}",
            ephemeral=True,
        )


class SavedTransactionView(discord.ui.View):
    """Tombol review transaksi Gmail: Pakai Rekomendasi / Edit / Split / Skip / Hapus."""

    def __init__(self, tx: dict):
        super().__init__(timeout=None)
        self.tx = tx
        self.message: discord.Message | None = None

        rec = tx.get("recommendation")
        if rec and rec.get("mode") == "consistent":
            btn = discord.ui.Button(
                label="Pakai Rekomendasi",
                style=discord.ButtonStyle.success,
                emoji="⚡",
                row=0,
            )
            btn.callback = self._apply_recommendation
            self.add_item(btn)

    async def dismiss(self, interaction: discord.Interaction):
        """Hapus pesan review dari channel Discord supaya antrean tetap bersih."""
        self.stop()
        msg = self.message or interaction.message
        if msg is not None:
            try:
                await msg.delete()
            except discord.HTTPException:
                log.warning("pesan review sudah terhapus atau tidak bisa dihapus")

    async def _apply_recommendation(self, interaction: discord.Interaction):
        rec = self.tx.get("recommendation") or {}
        await interaction.response.defer(ephemeral=True)
        try:
            await update_transaction(
                self.tx["id"],
                title=rec["title"],
                description=rec.get("description") or self.tx.get("description"),
                category=rec["category"],
                transaction_type=self.tx["transaction_type"],
                value=Decimal(self.tx["value"]),
            )
        except Exception:
            log.exception("gagal menerapkan rekomendasi untuk %s", self.tx.get("id"))
            await interaction.followup.send("Gagal update ke database, coba lagi.", ephemeral=True)
            return

        await self.dismiss(interaction)
        await interaction.followup.send(
            f"⚡ Rekomendasi diterapkan: **{rec['title']}** (`{rec['category']}`)",
            ephemeral=True,
        )

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, emoji="✏️", row=0)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EditTransactionModal(self.tx, self))

    @discord.ui.button(label="Split", style=discord.ButtonStyle.secondary, emoji="🔀", row=0)
    async def split(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SplitTransactionModal(self.tx, self))

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.secondary, emoji="✅", row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        await self.dismiss(interaction)
        await interaction.followup.send("✅ Disimpan apa adanya.", ephemeral=True)

    @discord.ui.button(label="Hapus", style=discord.ButtonStyle.danger, emoji="🗑️", row=0)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            await delete_transaction(self.tx["id"])
        except Exception:
            log.exception("gagal hapus transaksi %s", self.tx.get("id"))
            await interaction.followup.send("Gagal menghapus dari database, coba lagi.", ephemeral=True)
            return

        await self.dismiss(interaction)
        await interaction.followup.send("🗑️ Transaksi dihapus dari database.", ephemeral=True)
