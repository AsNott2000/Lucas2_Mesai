import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands

from config import config
from services.connection_monitor import ConnectionMonitor
from services.panel_manager import panel_manager
from utils.formatters import create_connection_outage_embed

logger = logging.getLogger("Lucas2MesaiBot.ConnectionCog")

# Etkileşim bu süreden geç ulaşırsa uyarı loglanır (Discord'un cevap sınırı 3 sn)
INTERACTION_DELAY_WARN_SECONDS = 1.5


class ConnectionCog(commands.Cog):
    """Discord bağlantı kesintilerini tespit edip log kanalına bildiren modül."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.monitor = ConnectionMonitor()

    @commands.Cog.listener()
    async def on_disconnect(self):
        if not self.monitor.is_disconnected:
            logger.warning("Discord gateway bağlantısı koptu.")
        self.monitor.mark_disconnected()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """
        Her etkileşimin (buton, komut) bota ne kadar gecikmeyle ulaştığını ölçer.
        Discord 3 saniye içinde cevap bekler; gecikme buna yaklaşırsa uyarı loglanır.
        Böylece "zamanında yanıt vermedi" hatalarının sebebinin Discord/ağ tarafındaki gecikme mi
        yoksa botun kendi işlem süresi mi olduğu ayırt edilebilir.
        """
        delay = (datetime.now(timezone.utc) - interaction.created_at).total_seconds()
        if delay < INTERACTION_DELAY_WARN_SECONDS:
            logger.debug(f"Etkileşim {delay:.2f} sn gecikmeyle ulaştı.")
            return

        data = interaction.data or {}
        target = data.get("custom_id") or data.get("name") or "?"
        logger.warning(
            f"Etkileşim bota {delay:.1f} sn gecikmeyle ulaştı (Discord sınırı 3 sn) - "
            f"tür: {interaction.type.name}, hedef: {target}, kullanıcı ID: {interaction.user.id}"
        )

    @commands.Cog.listener()
    async def on_resumed(self):
        await self._handle_reconnect(resumed=True)

    @commands.Cog.listener()
    async def on_ready(self):
        await self._handle_reconnect(resumed=False)

    async def _handle_reconnect(self, resumed: bool) -> None:
        result = self.monitor.mark_connected()
        if result is None:
            return  # İlk açılış veya kayıtlı kopma yok

        disconnected_at, duration = result
        logger.info(
            f"Discord bağlantısı geri geldi ({'RESUMED' if resumed else 'yeni oturum'}); "
            f"kesinti süresi: {duration:.1f} sn."
        )
        if duration < config.CONNECTION_ALERT_THRESHOLD_SECONDS:
            return

        embed = create_connection_outage_embed(
            disconnected_at=disconnected_at,
            reconnected_at=datetime.now(timezone.utc),
            duration_seconds=duration,
            resumed=resumed,
        )
        for guild in self.bot.guilds:
            await panel_manager.send_audit_log(guild, embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(ConnectionCog(bot))
