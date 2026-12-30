import logging
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from services.connection_monitor import ConnectionMonitor
from cogs.connection_cog import ConnectionCog
from utils.formatters import create_connection_outage_embed


class TestConnectionMonitor(unittest.TestCase):

    def test_no_disconnect_returns_none(self):
        self.assertIsNone(ConnectionMonitor().mark_connected())

    def test_measures_outage_from_first_disconnect(self):
        """Yeniden bağlanma denemelerinde on_disconnect birden fazla kez gelir; ilk an esas alınmalı."""
        m = ConnectionMonitor()
        t0 = datetime(2026, 12, 4, 9, 37, tzinfo=timezone.utc)
        m.mark_disconnected(t0)
        m.mark_disconnected(t0 + timedelta(seconds=20))
        m.mark_disconnected(t0 + timedelta(minutes=5))

        started, duration = m.mark_connected(t0 + timedelta(minutes=22))
        self.assertEqual(started, t0)
        self.assertEqual(duration, 22 * 60)
        self.assertIsNone(m.mark_connected(), "Kesinti bir kez raporlanmalı")


class TestConnectionCog(unittest.IsolatedAsyncioTestCase):

    def make_cog(self):
        bot = MagicMock()
        bot.guilds = [MagicMock(), MagicMock()]
        return ConnectionCog(bot), bot

    async def test_short_outage_is_not_reported(self):
        cog, _ = self.make_cog()
        with patch("cogs.connection_cog.panel_manager") as pm, patch("cogs.connection_cog.config") as cfg:
            pm.send_audit_log = AsyncMock()
            cfg.CONNECTION_ALERT_THRESHOLD_SECONDS = 30
            cog.monitor.mark_disconnected(datetime.now(timezone.utc) - timedelta(seconds=5))
            await cog.on_resumed()
            pm.send_audit_log.assert_not_called()

    async def test_long_outage_is_reported_to_every_guild(self):
        cog, bot = self.make_cog()
        with patch("cogs.connection_cog.panel_manager") as pm, patch("cogs.connection_cog.config") as cfg:
            pm.send_audit_log = AsyncMock()
            cfg.CONNECTION_ALERT_THRESHOLD_SECONDS = 30
            cog.monitor.mark_disconnected(datetime.now(timezone.utc) - timedelta(minutes=22))
            await cog.on_ready()

            self.assertEqual(pm.send_audit_log.await_count, 2)
            sent_guilds = [c.args[0] for c in pm.send_audit_log.await_args_list]
            self.assertEqual(sent_guilds, bot.guilds)
            embed = pm.send_audit_log.await_args.args[1]
            self.assertIn("Bağlantı Kesintisi", embed.title)

    async def test_first_ready_without_disconnect_is_silent(self):
        cog, _ = self.make_cog()
        with patch("cogs.connection_cog.panel_manager") as pm:
            pm.send_audit_log = AsyncMock()
            await cog.on_ready()
            pm.send_audit_log.assert_not_called()


class TestOutageEmbedAndLogging(unittest.TestCase):

    def test_outage_embed(self):
        now = datetime.now(timezone.utc)
        embed = create_connection_outage_embed(now - timedelta(minutes=22), now, 22 * 60, resumed=False)
        self.assertIn("22 dk", str(embed.to_dict()))

    def test_bot_run_disables_discord_default_log_handler(self):
        """discord.py'nin kendi handler'ı eklenirse her log satırı iki kez yazılır."""
        import bot as bot_module
        with patch.object(bot_module, "config") as cfg, patch.object(bot_module, "Lucas2MesaiBot") as bot_cls:
            cfg.DISCORD_TOKEN = "token"
            bot_module.main()
            bot_cls.return_value.run.assert_called_once_with("token", log_handler=None)


class TestInteractionDelayLogging(unittest.IsolatedAsyncioTestCase):
    """Madde 4: Tıklamanın bota ne kadar geç ulaştığı loglanmalı."""

    def make_interaction(self, delay: float):
        interaction = MagicMock()
        interaction.created_at = datetime.now(timezone.utc) - timedelta(seconds=delay)
        interaction.data = {"custom_id": "cpt:1:2:abc:0"}
        interaction.type = discord.InteractionType.component
        interaction.user.id = 42
        return interaction

    async def test_slow_interaction_is_logged(self):
        cog = ConnectionCog(MagicMock())
        with self.assertLogs("Lucas2MesaiBot.ConnectionCog", level="WARNING") as logs:
            await cog.on_interaction(self.make_interaction(2.6))
        self.assertIn("2.6 sn gecikmeyle", logs.output[0])
        self.assertIn("cpt:1:2:abc:0", logs.output[0])

    async def test_fast_interaction_is_not_warned(self):
        cog = ConnectionCog(MagicMock())
        logger = logging.getLogger("Lucas2MesaiBot.ConnectionCog")
        with patch.object(logger, "warning") as warn:
            await cog.on_interaction(self.make_interaction(0.2))
        warn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
