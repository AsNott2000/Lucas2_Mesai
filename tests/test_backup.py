import asyncio
import shutil
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from database import db
from services.backup_service import (
    BACKUP_CHANNEL_NAME,
    BACKUP_CHANNEL_SETTING_KEY,
    BackupService,
)
from utils.formatters import create_backup_embed, format_file_size

GUILD_ID = 5555


def make_guild(existing_channels=None, admin_role=None):
    guild = MagicMock()
    guild.id = GUILD_ID
    guild.name = "Test Sunucu"
    guild.default_role = MagicMock(name="everyone")
    guild.me = MagicMock(name="bot_member")
    guild.categories = []
    guild.text_channels = existing_channels or []
    guild.get_channel.return_value = None
    guild.get_role.return_value = admin_role

    created = MagicMock(spec=discord.TextChannel)
    created.id = 777
    created.name = BACKUP_CHANNEL_NAME
    created.mention = "<#777>"
    created.send = AsyncMock()
    guild.create_text_channel = AsyncMock(return_value=created)
    return guild, created


class BackupTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.test_dir = Path("tests/temp_backup_test")
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self._old_db_path = db.db_path
        self._old_lock = db._lock
        db.db_path = str(self.test_dir / "mesai.db")
        db._lock = asyncio.Lock()
        await db.init_db()
        self.service = BackupService(backup_dir=str(self.test_dir / "backups"), keep=3)

    async def asyncTearDown(self):
        db.db_path = self._old_db_path
        db._lock = self._old_lock
        shutil.rmtree(self.test_dir, ignore_errors=True)


class TestBackupFile(BackupTestBase):

    async def test_backup_is_consistent_copy(self):
        """Yedek, kaynak veritabanındaki tüm kayıtları içermeli ve açılabilir olmalı."""
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        await db.start_shift(GUILD_ID, 1, "A", t0)
        await db.end_shift(GUILD_ID, 1, t0 + timedelta(hours=2))
        await db.start_shift(GUILD_ID, 2, "B", t0)

        path = await self.service.create_backup(datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc))

        self.assertEqual(path.name, "mesai-yedek-2026-12-01_2359.db")
        conn = sqlite3.connect(path)
        rows = conn.execute("SELECT user_id, status FROM shifts ORDER BY user_id").fetchall()
        conn.close()
        self.assertEqual(rows, [(1, "COMPLETED"), (2, "ACTIVE")])

        counts = await self.service.get_status_counts(path)
        self.assertEqual(counts, {"COMPLETED": 1, "ACTIVE": 1})

    async def test_backup_does_not_modify_source(self):
        await db.start_shift(GUILD_ID, 1, "A")
        before = Path(db.db_path).read_bytes()
        await self.service.create_backup()
        self.assertEqual(Path(db.db_path).read_bytes(), before)

    async def test_old_local_backups_are_pruned(self):
        """Yalnızca en yeni `keep` (3) adet yerel yedek kalmalı."""
        base = datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc)
        for day in range(5):
            await self.service.create_backup(base + timedelta(days=day))

        names = sorted(p.name for p in (self.test_dir / "backups").glob("*.db"))
        self.assertEqual(names, [
            "mesai-yedek-2026-12-03_2359.db",
            "mesai-yedek-2026-12-04_2359.db",
            "mesai-yedek-2026-12-05_2359.db",
        ])

    async def test_same_minute_backup_does_not_overwrite(self):
        now = datetime(2026, 12, 1, 23, 59, 10, tzinfo=timezone.utc)
        p1 = await self.service.create_backup(now)
        p2 = await self.service.create_backup(now)
        self.assertNotEqual(p1, p2)
        self.assertTrue(p1.exists() and p2.exists())


class TestBackupChannel(BackupTestBase):

    async def test_creates_private_channel_when_missing(self):
        """Kanal yoksa @everyone'a kapalı, bota ve admin rolüne açık oluşturulmalı."""
        admin_role = MagicMock(name="admin_role")
        guild, created = make_guild(admin_role=admin_role)

        with patch("services.backup_service.config") as cfg:
            cfg.BACKUP_CHANNEL_ID = None
            cfg.ADMIN_ROLE_ID = 999
            channel = await self.service.ensure_backup_channel(guild)

        self.assertIs(channel, created)
        kwargs = guild.create_text_channel.call_args.kwargs
        self.assertEqual(kwargs["name"], BACKUP_CHANNEL_NAME)
        overwrites = kwargs["overwrites"]
        self.assertFalse(overwrites[guild.default_role].view_channel)
        self.assertTrue(overwrites[guild.me].view_channel)
        self.assertTrue(overwrites[guild.me].attach_files)
        self.assertTrue(overwrites[admin_role].view_channel)
        self.assertFalse(overwrites[admin_role].send_messages)
        self.assertEqual(await db.get_setting(GUILD_ID, BACKUP_CHANNEL_SETTING_KEY), "777")

    async def test_reuses_saved_channel(self):
        guild, _ = make_guild()
        existing = MagicMock(spec=discord.TextChannel)
        existing.id = 1234
        guild.get_channel.side_effect = lambda cid: existing if cid == 1234 else None
        await db.set_setting(GUILD_ID, BACKUP_CHANNEL_SETTING_KEY, "1234")

        channel = await self.service.ensure_backup_channel(guild)

        self.assertIs(channel, existing)
        guild.create_text_channel.assert_not_called()

    async def test_send_backup_attaches_file(self):
        guild, created = make_guild()
        await db.start_shift(GUILD_ID, 1, "A")
        path = await self.service.create_backup()

        result = await self.service.send_backup(guild, path, {"ACTIVE": 1}, datetime.now(timezone.utc))

        self.assertIs(result, created)
        kwargs = created.send.call_args.kwargs
        self.assertIsInstance(kwargs["file"], discord.File)
        self.assertEqual(kwargs["file"].filename, path.name)

    async def test_send_backup_too_large_sends_only_info(self):
        guild, created = make_guild()
        path = await self.service.create_backup()

        with patch("services.backup_service.DISCORD_UPLOAD_LIMIT_BYTES", 10):
            result = await self.service.send_backup(guild, path, {}, datetime.now(timezone.utc))

        self.assertIsNone(result)
        kwargs = created.send.call_args.kwargs
        self.assertNotIn("file", kwargs)
        self.assertIn("Yüklenemedi", kwargs["embed"].title)


class TestBackupTargetGuilds(unittest.TestCase):

    def test_uses_configured_guild(self):
        g = MagicMock()
        bot = MagicMock()
        bot.get_guild.return_value = g
        with patch("services.backup_service.config") as cfg:
            cfg.GUILD_ID = 42
            self.assertEqual(BackupService.target_guilds(bot), [g])

    def test_single_guild_without_config(self):
        g = MagicMock()
        bot = MagicMock(guilds=[g])
        with patch("services.backup_service.config") as cfg:
            cfg.GUILD_ID = None
            self.assertEqual(BackupService.target_guilds(bot), [g])

    def test_multiple_guilds_without_config_sends_nowhere(self):
        """Veritabanı tüm sunucuların verisini içerir; hangi sunucu olduğu belirsizse gönderilmemeli."""
        bot = MagicMock(guilds=[MagicMock(), MagicMock()])
        with patch("services.backup_service.config") as cfg:
            cfg.GUILD_ID = None
            self.assertEqual(BackupService.target_guilds(bot), [])


class TestBackupEmbed(unittest.TestCase):

    def test_backup_embed(self):
        embed = create_backup_embed(
            "mesai-yedek-2026-12-09_2359.db", 90112,
            {"ACTIVE": 8, "COMPLETED": 68}, datetime.now(timezone.utc), triggered_by="Admin"
        )
        text = str(embed.to_dict())
        self.assertIn("88.0 KB", text)
        self.assertIn("Toplam: **76**", text)
        self.assertIn("Manuel", text)

    def test_file_size_format(self):
        self.assertEqual(format_file_size(500), "500 B")
        self.assertEqual(format_file_size(2 * 1024 * 1024), "2.0 MB")


if __name__ == "__main__":
    unittest.main()
