import logging
from datetime import datetime, time
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import config
from services.backup_service import backup_service
from services.panel_manager import panel_manager
from utils.formatters import create_backup_failed_embed, create_error_embed
from utils.permissions import has_admin_permission

logger = logging.getLogger("Lucas2MesaiBot.BackupCog")

# Her gece 23:59 (TIMEZONE, varsayılan Europe/Istanbul)
NIGHTLY_BACKUP_TIME = time(hour=23, minute=59, tzinfo=ZoneInfo(config.TIMEZONE))


class BackupCog(commands.Cog):
    """Gece otomatik veritabanı yedeği ve yedek komutları."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.nightly_backup.start()

    def cog_unload(self):
        self.nightly_backup.cancel()

    @tasks.loop(time=NIGHTLY_BACKUP_TIME)
    async def nightly_backup(self):
        await self.run_backup()

    @nightly_backup.before_loop
    async def before_nightly_backup(self):
        await self.bot.wait_until_ready()
        logger.info(f"Gece yedeği zamanlandı: her gün {NIGHTLY_BACKUP_TIME.strftime('%H:%M')} ({config.TIMEZONE}).")

    async def run_backup(self, triggered_by: Optional[str] = None) -> Tuple[bool, List[str]]:
        """
        Yedeği alır ve hedef sunucuların yedek kanalına gönderir.
        Dönüş: (yedek dosyası oluştu mu, gönderilen kanalların mention listesi)
        """
        created_at = datetime.now(ZoneInfo(config.TIMEZONE))
        guilds = backup_service.target_guilds(self.bot)

        try:
            backup_path = await backup_service.create_backup(created_at)
            status_counts = await backup_service.get_status_counts(backup_path)
        except Exception as e:
            logger.error(f"Veritabanı yedeği alınamadı: {e}", exc_info=True)
            for guild in guilds:
                await panel_manager.send_audit_log(guild, create_backup_failed_embed(str(e)))
            return False, []

        sent_to: List[str] = []
        for guild in guilds:
            channel = await backup_service.send_backup(guild, backup_path, status_counts, created_at, triggered_by)
            if channel:
                sent_to.append(channel.mention)
        return True, sent_to

    # ==========================================
    # KOMUTLAR
    # ==========================================

    @app_commands.command(
        name="kurulum-yedek",
        description="Veritabanı yedeklerinin gönderileceği gizli kanalı oluşturur (yalnızca yöneticiler görür)."
    )
    async def setup_backup_channel(self, interaction: discord.Interaction):
        if not has_admin_permission(interaction.user):
            await interaction.response.send_message(
                embed=create_error_embed("Yetkisiz Erişim", "Bu komutu yalnızca yöneticiler kullanabilir."),
                ephemeral=True
            )
            return
        if not interaction.guild:
            await interaction.response.send_message("Bu komut yalnızca sunucularda çalıştırılabilir.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        channel = await backup_service.ensure_backup_channel(interaction.guild)
        if not channel:
            await interaction.followup.send(
                "❌ Yedek kanalı oluşturulamadı. Botun **Kanalları Yönet** yetkisi olduğundan emin olun.",
                ephemeral=True
            )
            return

        text = (
            f"💾 Yedek kanalı hazır: {channel.mention}\n"
            f"Her gece **{NIGHTLY_BACKUP_TIME.strftime('%H:%M')}**'da veritabanı yedeği bu kanala gönderilecek."
        )
        if backup_service.is_channel_public(channel):
            text += (
                "\n\n⚠️ **Dikkat:** Bu kanal herkese açık görünüyor! Yedekler tüm personelin mesai kayıtlarını içerir. "
                "Kanal ayarlarından @everyone için **Kanalı Görüntüle** iznini kapatın."
            )
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(
        name="yedek-al",
        description="Veritabanının anında yedeğini alır ve yedek kanalına gönderir."
    )
    async def backup_now(self, interaction: discord.Interaction):
        if not has_admin_permission(interaction.user):
            await interaction.response.send_message(
                embed=create_error_embed("Yetkisiz Erişim", "Bu komutu yalnızca yöneticiler kullanabilir."),
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        ok, sent_to = await self.run_backup(triggered_by=interaction.user.display_name)
        if not ok:
            await interaction.followup.send("❌ Yedek alınamadı. Ayrıntılar log kanalında.", ephemeral=True)
        elif sent_to:
            await interaction.followup.send(f"✅ Yedek alındı ve gönderildi: {', '.join(sent_to)}", ephemeral=True)
        else:
            await interaction.followup.send(
                "⚠️ Yedek sunucuda alındı (`data/backups/`) ama Discord kanalına gönderilemedi.",
                ephemeral=True
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(BackupCog(bot))
