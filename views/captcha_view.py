import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

import discord

from config import config
from database import db
from services.captcha_service import CaptchaChallenge, build_captcha_custom_id, find_item_emoji
from services.panel_manager import panel_manager
from utils.formatters import (
    create_captcha_success_embed,
    create_captcha_failed_embed,
    create_captcha_stale_embed,
    create_error_embed,
    create_log_embed,
    format_duration,
)

logger = logging.getLogger("Lucas2MesaiBot.CaptchaView")

CAPTCHA_CUSTOM_ID_TEMPLATE = (
    r"cpt:(?P<shift_id>\d+):(?P<user_id>\d+):(?P<session>[0-9a-f]+):(?P<idx>\d+)"
)


class CaptchaButton(discord.ui.DynamicItem[discord.ui.Button], template=CAPTCHA_CUSTOM_ID_TEMPLATE):
    """
    Kalıcı CAPTCHA butonu.

    Gereken her şey custom_id'de (mesai, kullanıcı, oturum, sıra) ve veritabanında (doğru cevap)
    tutulur; bellekte durum yoktur. Bu sayede bot yeniden başlasa, CAPTCHA tamamlanmış ya da
    süresi dolmuş olsa bile her tıklama bu sınıfa ulaşır ve kullanıcıya anlamlı bir cevap verilir.
    """

    def __init__(
        self,
        shift_id: int,
        user_id: int,
        session_id: str,
        idx: int,
        *,
        label: Optional[str] = None,
        emoji=None,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ):
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                disabled=disabled,
                custom_id=build_captcha_custom_id(shift_id, user_id, session_id, idx),
            )
        )
        self.shift_id = shift_id
        self.user_id = user_id
        self.session_id = session_id
        self.idx = idx

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(
            int(match["shift_id"]),
            int(match["user_id"]),
            match["session"],
            int(match["idx"]),
            label=item.label,
            emoji=item.emoji,
            style=item.style,
            disabled=item.disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_captcha_click(interaction, self)


class CaptchaVerificationView(discord.ui.View):
    """
    Bir CAPTCHA mesajının butonları.
    Yalnızca CaptchaButton (DynamicItem) içerdiği için discord.py bu view'i mesaja bağlı olarak
    bellekte saklamaz; tıklamalar custom_id kalıbı üzerinden CaptchaButton'a yönlendirilir.
    """

    def __init__(self, challenge: CaptchaChallenge):
        super().__init__(timeout=None)
        self.challenge = challenge
        for idx, opt in enumerate(challenge.options):
            self.add_item(
                CaptchaButton(
                    challenge.shift_id or 0,
                    challenge.user_id,
                    challenge.session_id,
                    idx,
                    label=opt.name,
                    emoji=opt.emoji,
                )
            )


def build_locked_view(
    clicked: CaptchaButton,
    chosen_style: Optional[discord.ButtonStyle] = None,
) -> discord.ui.View:
    """
    Mesajdaki tüm CAPTCHA butonlarını devre dışı bırakılmış olarak yeniden oluşturur.
    chosen_style verilirse tıklanan buton o renkte (yeşil/kırmızı) gösterilir.
    """
    source = clicked.view.children if clicked.view is not None else [clicked]
    pattern = CaptchaButton.__discord_ui_compiled_template__
    view = discord.ui.View(timeout=None)
    for child in source:
        btn = child.item if isinstance(child, discord.ui.DynamicItem) else child
        if not isinstance(btn, discord.ui.Button) or not btn.custom_id:
            continue
        match = pattern.fullmatch(btn.custom_id)
        if not match:
            continue
        is_clicked = btn.custom_id == clicked.custom_id
        view.add_item(
            CaptchaButton(
                int(match["shift_id"]),
                int(match["user_id"]),
                match["session"],
                int(match["idx"]),
                label=btn.label,
                emoji=btn.emoji,
                style=chosen_style if (chosen_style and is_clicked) else discord.ButtonStyle.secondary,
                disabled=True,
            )
        )
    return view


async def _acknowledge(interaction: discord.Interaction, locked_view: discord.ui.View) -> bool:
    """
    Discord'a 3 saniye içinde cevap verir: veritabanı işinden ÖNCE butonları kilitler.
    Tıklama bota zaten geç ulaştıysa Discord reddeder; o durumda False döner.
    """
    try:
        if interaction.message is not None:
            await interaction.response.edit_message(view=locked_view)
        else:
            await interaction.response.defer()
        return True
    except discord.HTTPException:
        return False


async def _show_result(
    interaction: discord.Interaction, acked: bool, embed: discord.Embed, view: discord.ui.View
) -> None:
    """
    Sonucu gösterir. Etkileşim üzerinden düzenleme mümkün değilse mesajı doğrudan düzenler;
    böylece ekranda asla cevaplanmamış görünen bir CAPTCHA kalmaz.
    """
    if acked:
        try:
            await interaction.edit_original_response(embed=embed, view=view)
            return
        except discord.HTTPException as e:
            logger.warning(f"CAPTCHA sonucu etkileşim üzerinden gösterilemedi ({e}); mesaj doğrudan düzenleniyor.")

    if interaction.message is not None:
        try:
            await interaction.message.edit(embed=embed, view=view)
        except discord.HTTPException as e:
            logger.warning(f"CAPTCHA mesajı düzenlenemedi: {e}")


async def handle_captcha_click(interaction: discord.Interaction, button: CaptchaButton) -> None:
    """Bir CAPTCHA butonuna tıklanmasını işler."""
    user = interaction.user
    arrival_delay = (datetime.now(timezone.utc) - interaction.created_at).total_seconds()

    # 1. Yetki: yalnızca CAPTCHA'nın sahibi (kanal yedeğinde başkaları da görebilir)
    if user.id != button.user_id:
        try:
            await interaction.response.send_message(
                embed=create_error_embed(
                    "Yetkisiz İşlem",
                    "Bu CAPTCHA doğrulaması başka bir personele aittir. Yalnızca ilgili personel yanıt verebilir."
                ),
                ephemeral=True
            )
        except discord.HTTPException:
            pass
        return

    chosen_name = button.item.label or ""
    chosen_emoji = str(button.item.emoji) if button.item.emoji else ""

    # 2. Önce cevap ver (butonları kilitle), sonra işlem yap
    ack_started = time.monotonic()
    acked = await _acknowledge(interaction, build_locked_view(button))
    if not acked:
        logger.warning(
            f"CAPTCHA tıklaması Discord'a zamanında onaylanamadı (kullanıcı ID {user.id}, "
            f"bota ulaşma gecikmesi {arrival_delay:.1f} sn, onay denemesi {time.monotonic() - ack_started:.1f} sn). "
            f"İşlem yine de yapılıyor, mesaj doğrudan güncellenecek."
        )

    # 3. Veritabanında atomik olarak sonuçlandır
    now = datetime.now(timezone.utc)
    outcome, data = await db.resolve_captcha(
        shift_id=button.shift_id,
        user_id=user.id,
        session_id=button.session_id,
        chosen_name=chosen_name,
        now=now,
        note=f"CAPTCHA Başarısız / Hatalı Seçim ({config.AFK_PENALTY_MINUTES} dk kesildi)",
    )

    # 4. Sonucu göster
    if outcome == "verified":
        logger.info(
            f"Kullanıcı {user.display_name} (ID: {user.id}) CAPTCHA'yı başarıyla tamamladı "
            f"(Sunucu: {data['guild_id']}, ulaşma gecikmesi {arrival_delay:.1f} sn)."
        )
        target = SimpleNamespace(target_name=data["target"], target_emoji=find_item_emoji(data["target"]))
        await _show_result(
            interaction, acked,
            create_captcha_success_embed(user, target),
            build_locked_view(button, discord.ButtonStyle.success),
        )
        return

    if outcome == "failed":
        duration_sec = data["duration_seconds"]
        raw_duration_sec = data.get("raw_duration_seconds", duration_sec)
        deducted_sec = data.get("deducted_seconds", 0)
        logger.warning(
            f"Kullanıcı {user.display_name} (ID: {user.id}) CAPTCHA'da yanlış butona bastı ({chosen_name}). "
            f"Mesai sonlandırıldı (Ceza: {deducted_sec} sn)."
        )
        await _show_result(
            interaction, acked,
            create_captcha_failed_embed(
                user=user,
                target_name=data["target"],
                target_emoji=find_item_emoji(data["target"]),
                chosen_name=chosen_name,
                chosen_emoji=chosen_emoji,
                duration_seconds=duration_sec,
                raw_duration_seconds=raw_duration_sec,
                deducted_seconds=deducted_sec,
                penalty_minutes=config.AFK_PENALTY_MINUTES
            ),
            build_locked_view(button, discord.ButtonStyle.danger),
        )

        guild = interaction.client.get_guild(data["guild_id"]) if interaction.client else None
        if guild:
            log_embed = create_log_embed(
                action_type="AFK_TIMEOUT",
                user=user,
                details={
                    "⏱️ Ham Oturum Süresi": format_duration(raw_duration_sec),
                    "⚠️ Uygulanan Ceza": f"-{format_duration(deducted_sec)} ({config.AFK_PENALTY_MINUTES} dk silindi)",
                    "⌛ Kaydedilen Net Süre": format_duration(duration_sec),
                    "📌 Kapatma Nedeni": f"CAPTCHA Hatalı Seçim ({chosen_name}) - {config.AFK_PENALTY_MINUTES} dk ceza",
                    "🕒 Kapatılma Zamanı": f"<t:{int(now.timestamp())}:F>"
                }
            )
            await panel_manager.send_audit_log(guild, log_embed)
            await panel_manager.update_all_panels(guild)
        return

    # outcome == "stale": tamamlanmış / süresi dolmuş / yerine yenisi gelmiş CAPTCHA
    logger.info(
        f"Kullanıcı ID {user.id} geçersiz bir CAPTCHA'yı yanıtladı "
        f"(mesai #{button.shift_id}, neden: {data.get('reason')}, durum: {data.get('status')}); işlem yapılmadı."
    )
    await _show_result(
        interaction, acked,
        create_captcha_stale_embed(data.get("reason", "closed"), data.get("status")),
        build_locked_view(button),
    )
