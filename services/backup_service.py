import asyncio
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import discord

from config import config
from database import db
from services.panel_manager import panel_manager
from utils.formatters import create_backup_embed

logger = logging.getLogger("Lucas2MesaiBot.BackupService")

BACKUP_CHANNEL_NAME = "veritabani-yedek"
BACKUP_CHANNEL_SETTING_KEY = "panel_backup_channel_id"
BACKUP_CATEGORY_NAME = "⏱️ MESAİ SİSTEMİ"
BACKUP_FILE_PREFIX = "mesai-yedek-"
# Discord'un bot dosya yükleme sınırı 10 MB; güvenli tarafta kalmak için biraz altı
DISCORD_UPLOAD_LIMIT_BYTES = int(9.5 * 1024 * 1024)
LOCAL_BACKUP_KEEP = 7


def _sqlite_backup(src_path: str, dest_path: str) -> None:
    """
    SQLite'ın online backup API'si ile tutarlı bir kopya alır.
    Bot o sırada yazma yapıyor olsa bile yarım kalmış bir dosya oluşmaz (düz dosya kopyalamanın aksine).
    """
    src = sqlite3.connect(src_path)
    try:
        dest = sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def _read_status_counts(path: str) -> Dict[str, int]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT status, COUNT(*) FROM shifts GROUP BY status").fetchall()
        return {status: count for status, count in rows}
    finally:
        conn.close()


class BackupService:
    """Veritabanı yedeği alma, yerel saklama ve Discord kanalına gönderme servisi."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        backup_dir: Optional[str] = None,
        keep: int = LOCAL_BACKUP_KEEP,
    ):
        self._db_path = db_path
        self._backup_dir = backup_dir
        self.keep = keep

    @property
    def db_path(self) -> str:
        return self._db_path or db.db_path

    @property
    def backup_dir(self) -> Path:
        if self._backup_dir:
            return Path(self._backup_dir)
        return Path(self.db_path).parent / "backups"

    # ------------------------------------------------------------------
    # Yedek dosyası
    # ------------------------------------------------------------------

    async def create_backup(self, now: Optional[datetime] = None) -> Path:
        """Veritabanının zaman damgalı bir kopyasını oluşturur ve eski yerel yedekleri temizler."""
        now = now or datetime.now(ZoneInfo(config.TIMEZONE))
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        dest = self.backup_dir / f"{BACKUP_FILE_PREFIX}{now:%Y-%m-%d_%H%M}.db"
        if dest.exists():
            dest = self.backup_dir / f"{BACKUP_FILE_PREFIX}{now:%Y-%m-%d_%H%M%S}.db"

        await asyncio.to_thread(_sqlite_backup, self.db_path, str(dest))
        self._prune_old_backups()
        logger.info(f"Veritabanı yedeği oluşturuldu: {dest} ({dest.stat().st_size} bayt)")
        return dest

    def _prune_old_backups(self) -> None:
        """Yalnızca en yeni `keep` adet yerel yedeği tutar."""
        backups = sorted(self.backup_dir.glob(f"{BACKUP_FILE_PREFIX}*.db"))
        for old in backups[:-self.keep] if self.keep > 0 else backups:
            try:
                old.unlink()
            except OSError as e:
                logger.warning(f"Eski yedek silinemedi ({old}): {e}")

    async def get_status_counts(self, backup_path: Path) -> Dict[str, int]:
        return await asyncio.to_thread(_read_status_counts, str(backup_path))

    # ------------------------------------------------------------------
    # Discord kanalı
    # ------------------------------------------------------------------

    @staticmethod
    def target_guilds(bot: discord.Client) -> List[discord.Guild]:
        """
        Yedeğin gönderileceği sunucular.
        Veritabanı tüm sunucuların verisini içerdiği için, birden fazla sunucuda
        GUILD_ID tanımlı değilse hiçbir sunucuya gönderilmez (veri sızıntısını önlemek için).
        """
        if config.GUILD_ID:
            guild = bot.get_guild(config.GUILD_ID)
            return [guild] if guild else []
        if len(bot.guilds) == 1:
            return list(bot.guilds)
        if bot.guilds:
            logger.warning("Bot birden fazla sunucuda ve GUILD_ID tanımlı değil; yedek hiçbir kanala gönderilmedi.")
        return []

    @staticmethod
    def is_channel_public(channel: discord.TextChannel) -> bool:
        """@everyone rolünün kanalı görüp göremediğini kontrol eder."""
        return bool(channel.permissions_for(channel.guild.default_role).view_channel)

    async def ensure_backup_channel(self, guild: discord.Guild) -> Optional[discord.TextChannel]:
        """
        Yedek kanalını bulur; yoksa yalnızca yöneticilerin görebileceği gizli bir kanal olarak oluşturur.
        """
        channel = await panel_manager.get_target_channel(
            guild=guild,
            setting_key=BACKUP_CHANNEL_SETTING_KEY,
            config_id=config.BACKUP_CHANNEL_ID,
            fallback_name=BACKUP_CHANNEL_NAME,
        )
        if channel:
            await db.set_setting(guild.id, BACKUP_CHANNEL_SETTING_KEY, str(channel.id))
            return channel

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                attach_files=True,
                embed_links=True,
                read_message_history=True,
            ),
        }
        if config.ADMIN_ROLE_ID:
            admin_role = guild.get_role(config.ADMIN_ROLE_ID)
            if admin_role:
                overwrites[admin_role] = discord.PermissionOverwrite(
                    view_channel=True, read_message_history=True, send_messages=False
                )

        category = discord.utils.get(guild.categories, name=BACKUP_CATEGORY_NAME)
        try:
            channel = await guild.create_text_channel(
                name=BACKUP_CHANNEL_NAME,
                category=category,
                overwrites=overwrites,
                topic="Her gece 23:59'da otomatik veritabanı yedeği. Yalnızca yöneticiler görebilir.",
                reason="Lucas2 Mesai: veritabanı yedek kanalı",
            )
        except discord.HTTPException as e:
            logger.error(f"Yedek kanalı oluşturulamadı ({guild.name}): {e}")
            return None

        await db.set_setting(guild.id, BACKUP_CHANNEL_SETTING_KEY, str(channel.id))
        logger.info(f"Gizli yedek kanalı oluşturuldu: #{channel.name} ({guild.name})")
        return channel

    async def send_backup(
        self,
        guild: discord.Guild,
        backup_path: Path,
        status_counts: Dict[str, int],
        created_at: datetime,
        triggered_by: Optional[str] = None,
    ) -> Optional[discord.TextChannel]:
        """
        Yedek dosyasını sunucunun yedek kanalına gönderir.
        Dosya başarıyla eklendiyse kanalı, aksi halde None döner.
        """
        channel = await self.ensure_backup_channel(guild)
        if not channel:
            return None

        size = backup_path.stat().st_size
        fits = size <= DISCORD_UPLOAD_LIMIT_BYTES
        embed = create_backup_embed(
            file_name=backup_path.name,
            size_bytes=size,
            status_counts=status_counts,
            created_at=created_at,
            triggered_by=triggered_by,
            file_attached=fits,
        )
        try:
            if fits:
                await channel.send(embed=embed, file=discord.File(backup_path, filename=backup_path.name))
            else:
                logger.warning(f"Yedek dosyası Discord sınırını aşıyor ({size} bayt); yalnızca bilgi mesajı gönderildi.")
                await channel.send(embed=embed)
            return channel if fits else None
        except discord.HTTPException as e:
            logger.error(f"Yedek kanala gönderilemedi ({guild.name}): {e}")
            return None


backup_service = BackupService()
