"""
Race condition (yarış durumu) testleri.

Bu testler, asenkron işlemlerin araya girmesi (interleaving) sonucu oluşabilecek
tutarsızlıkları deterministik olarak yeniden üretir. Gerçek hayatta bu durumlar
zamanlamaya bağlı ve nadirdir; testlerde araya girme noktası mock'lar ile
zorlanarak her seferinde aynı sonuç elde edilir.
"""
import asyncio
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from config import config
from database import db
from services.captcha_service import generate_captcha_challenge
from views.captcha_view import CaptchaVerificationView
from cogs.tracker_cog import TrackerCog


GUILD_ID = 4242


class MockUser:
    def __init__(self, user_id, display_name="RaceUser"):
        self.id = user_id
        self.display_name = display_name
        self.name = display_name.lower()
        self.mention = f"<@{user_id}>"
        self.send = AsyncMock()


class MockInteractionResponse:
    def __init__(self):
        self.last_embed = None

    async def edit_message(self, embed=None, view=None):
        self.last_embed = embed

    async def send_message(self, content=None, embed=None, ephemeral=False):
        self.last_embed = embed


class MockInteraction:
    def __init__(self, user, guild_id=GUILD_ID):
        self.user = user
        self.guild_id = guild_id
        self.guild = None
        self.response = MockInteractionResponse()
        self.message = discord.Object(id=1)


def make_tracker(guild):
    """TrackerCog'u arka plan döngüsünü başlatmadan oluşturur."""
    bot = MagicMock()
    bot.get_guild.return_value = guild
    bot.guilds = []  # Periyodik panel güncellemelerini devre dışı bırak
    bot.fetch_user = AsyncMock(side_effect=lambda uid: MockUser(uid))
    cog = TrackerCog.__new__(TrackerCog)
    cog.bot = bot
    cog._loop_counter = 0
    return cog


def make_guild(on_fetch_member):
    """
    get_member() None döner, böylece tracker fetch_member()'ı await eder.
    on_fetch_member, tam bu await anında araya giren kullanıcı aksiyonunu simüle eder.
    """
    guild = MagicMock()
    guild.id = GUILD_ID
    guild.get_member.return_value = None

    async def fetch_member(user_id):
        await on_fetch_member(user_id)
        raise discord.NotFound(MagicMock(status=404), "not found")

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    return guild


async def get_shift(shift_id):
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


class TestRaceConditions(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.test_dir = Path("tests/temp_race_test")
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self._old_db_path = db.db_path
        db.db_path = str(self.test_dir / "race.db")
        # Her test kendi event loop'unda çalışır; singleton'un Lock'u önceki loop'a bağlı kalmasın
        self._old_lock = db._lock
        db._lock = asyncio.Lock()
        await db.init_db()

        # Paneller/log kanalı Discord'a gitmesin
        self.panel_patch = patch("cogs.tracker_cog.panel_manager")
        mock_panel = self.panel_patch.start()
        mock_panel.send_audit_log = AsyncMock()
        mock_panel.update_all_panels = AsyncMock()
        mock_panel.update_active_shifts_panel = AsyncMock()
        mock_panel.update_leaderboard_panel = AsyncMock()

        self.view_panel_patch = patch("views.captcha_view.panel_manager")
        vp = self.view_panel_patch.start()
        vp.send_audit_log = AsyncMock()
        vp.update_all_panels = AsyncMock()

    async def asyncTearDown(self):
        self.panel_patch.stop()
        self.view_panel_patch.stop()
        db.db_path = self._old_db_path
        db._lock = self._old_lock
        shutil.rmtree(self.test_dir, ignore_errors=True)

    async def _start_shift_with_expired_captcha(self, user_id):
        """45 dk dolmuş, CAPTCHA gönderilmiş ve 15 dk bekleme süresi aşılmış bir mesai hazırlar."""
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=config.AFK_CHECK_INTERVAL_MINUTES + config.AFK_TIMEOUT_MINUTES + 5)
        ok, shift, _ = await db.start_shift(GUILD_ID, user_id, "RaceUser", start)
        self.assertTrue(ok)
        sent_at = now - timedelta(minutes=config.AFK_TIMEOUT_MINUTES, seconds=1)
        await db.set_verification_sent(GUILD_ID, user_id, sent_at)
        return shift

    # ------------------------------------------------------------------
    # GÜVENLİ OLMASI BEKLENEN DURUMLAR (Lock doğru çalışıyor mu?)
    # ------------------------------------------------------------------

    async def test_concurrent_start_shift_creates_single_shift(self):
        """Mesai Başlat butonuna aynı anda 10 kez basılırsa yalnızca 1 mesai açılmalı."""
        user_id = 1001
        results = await asyncio.gather(
            *[db.start_shift(GUILD_ID, user_id, "DoubleClick") for _ in range(10)]
        )
        successes = [r for r in results if r[0]]
        self.assertEqual(len(successes), 1)
        active = await db.get_all_active_shifts(GUILD_ID)
        self.assertEqual(len(active), 1)

    async def test_concurrent_end_and_afk_close_only_one_wins(self):
        """Kullanıcı 'Mesai Bitir'e basarken tracker da AFK kapatırsa yalnızca biri uygulanmalı."""
        user_id = 1002
        await db.start_shift(GUILD_ID, user_id, "EndVsAfk",
                             datetime.now(timezone.utc) - timedelta(hours=2))
        r_end, r_afk = await asyncio.gather(
            db.end_shift(GUILD_ID, user_id),
            db.end_shift_afk(GUILD_ID, user_id),
        )
        self.assertEqual([r_end[0], r_afk[0]].count(True), 1)

    async def test_tracker_still_closes_unanswered_captcha(self):
        """Regresyon: araya hiçbir şey girmezse cevaplanmayan CAPTCHA yine AFK cezasıyla kapanmalı."""
        user_id = 1003

        async def nothing_happens(_uid):
            pass

        shift = await self._start_shift_with_expired_captcha(user_id)
        cog = make_tracker(make_guild(nothing_happens))
        await cog.tracker_loop.coro(cog)

        row = await get_shift(shift["id"])
        self.assertEqual(row["status"], "AFK_CLOSED")
        self.assertGreater(row["duration_seconds"], 0)

    # ------------------------------------------------------------------
    # RACE CONDITION 1: Tracker eski snapshot ile karar veriyor
    # ------------------------------------------------------------------

    async def test_tracker_does_not_close_shift_verified_after_snapshot(self):
        """
        Tracker aktif mesaileri okuduktan SONRA kullanıcı CAPTCHA'yı doğru çözerse,
        tracker eski veriye bakarak mesaiyi AFK ile kapatmamalı.

        Akış:
          1. tracker_loop  -> get_all_active_shifts_global()  (verification_sent_at dolu)
          2. tracker_loop  -> await guild.fetch_member(...)    <-- burada araya girilir
          3. kullanıcı     -> CAPTCHA doğru buton (update_last_verified, verification_sent_at=NULL)
          4. tracker_loop  -> eski snapshot'a göre süre aşıldı -> end_shift_afk()
        """
        user = MockUser(2001)
        shift = await self._start_shift_with_expired_captcha(user.id)

        challenge = generate_captcha_challenge(user_id=user.id, guild_id=GUILD_ID, shift_id=shift["id"])
        view = CaptchaVerificationView(challenge=challenge)
        correct = next(o for o in challenge.options if o.is_correct)

        async def user_solves_captcha(_uid):
            await view._handle_selection(MockInteraction(user), correct)

        cog = make_tracker(make_guild(user_solves_captcha))
        await cog.tracker_loop.coro(cog)

        self.assertTrue(challenge.solved, "Ön koşul: CAPTCHA doğru çözülmüş olmalı")
        row = await get_shift(shift["id"])
        self.assertEqual(
            row["status"], "ACTIVE",
            f"CAPTCHA'yı doğru çözen kullanıcının mesaisi '{row['status']}' olarak kapatıldı "
            f"ve {config.AFK_PENALTY_MINUTES} dk ceza yedi."
        )

    # ------------------------------------------------------------------
    # RACE CONDITION 2: Tracker yanlış (yeni) mesaiyi kapatıyor
    # ------------------------------------------------------------------

    async def test_tracker_does_not_close_newly_started_shift(self):
        """
        Tracker snapshot aldıktan sonra kullanıcı eski mesaisini bitirip yenisini başlatırsa,
        tracker'ın AFK kapatması YENİ mesaiye uygulanmamalı.
        (end_shift_afk mesaiyi shift_id ile değil user_id ile buluyor.)
        """
        user_id = 3001
        old_shift = await self._start_shift_with_expired_captcha(user_id)
        new_shift_holder = {}

        async def user_restarts_shift(_uid):
            await db.end_shift(GUILD_ID, user_id)
            ok, new_shift, _ = await db.start_shift(GUILD_ID, user_id, "RaceUser")
            new_shift_holder["shift"] = new_shift

        cog = make_tracker(make_guild(user_restarts_shift))
        await cog.tracker_loop.coro(cog)

        self.assertEqual((await get_shift(old_shift["id"]))["status"], "COMPLETED")
        new_row = await get_shift(new_shift_holder["shift"]["id"])
        self.assertEqual(
            new_row["status"], "ACTIVE",
            f"Az önce başlatılan yeni mesai '{new_row['status']}' olarak kapatıldı "
            f"(süre: {new_row['duration_seconds']} sn)."
        )

    # ------------------------------------------------------------------
    # RACE CONDITION 3: Eski CAPTCHA mesajı yeni mesaiyi kapatıyor
    # ------------------------------------------------------------------

    async def test_stale_captcha_does_not_close_new_shift(self):
        """
        Kullanıcı CAPTCHA'yı cevaplamadan mesaisini bitirip yenisini başlatır,
        sonra DM'deki ESKİ CAPTCHA'da yanlış butona basarsa yeni mesai kapanmamalı.
        (CAPTCHA view'i 15 dk boyunca aktif kalıyor ve hangi mesaiye ait olduğunu bilmiyor.)
        """
        user = MockUser(4001)
        _, old_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser",
                                               datetime.now(timezone.utc) - timedelta(minutes=50))

        challenge = generate_captcha_challenge(user_id=user.id, guild_id=GUILD_ID, shift_id=old_shift["id"])
        old_view = CaptchaVerificationView(challenge=challenge)

        await db.end_shift(GUILD_ID, user.id)
        _, new_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser")

        wrong = next(o for o in challenge.options if not o.is_correct)
        interaction = MockInteraction(user)
        await old_view._handle_selection(interaction, wrong)

        new_row = await get_shift(new_shift["id"])
        self.assertEqual(
            new_row["status"], "ACTIVE",
            f"Eski mesaiye ait CAPTCHA, yeni mesaiyi '{new_row['status']}' olarak kapattı."
        )
        self.assertIn("Geçerli Değil", interaction.response.last_embed.title)
        self.assertEqual((await get_shift(old_shift["id"]))["status"], "COMPLETED")

    async def test_stale_captcha_correct_click_does_not_verify_new_shift(self):
        """Eski CAPTCHA'da doğru butona basmak, yeni mesainin doğrulama zamanını değiştirmemeli."""
        user = MockUser(4002)
        _, old_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser")
        challenge = generate_captcha_challenge(user_id=user.id, guild_id=GUILD_ID, shift_id=old_shift["id"])
        old_view = CaptchaVerificationView(challenge=challenge)

        await db.end_shift(GUILD_ID, user.id)
        _, new_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser")
        sent_at = datetime.now(timezone.utc)
        await db.set_verification_sent(GUILD_ID, user.id, sent_at, shift_id=new_shift["id"])

        correct = next(o for o in challenge.options if o.is_correct)
        interaction = MockInteraction(user)
        await old_view._handle_selection(interaction, correct)

        new_row = await get_shift(new_shift["id"])
        self.assertEqual(new_row["verification_sent_at"], sent_at.isoformat(),
                         "Yeni mesaiye gönderilen CAPTCHA, eski CAPTCHA ile çözülmüş sayılmamalı")
        self.assertIn("Geçerli Değil", interaction.response.last_embed.title)

    async def test_correct_click_after_afk_close_is_not_reported_as_success(self):
        """Tracker mesaiyi AFK ile kapattıktan sonra CAPTCHA'ya basılırsa 'başarılı' denmemeli."""
        user = MockUser(4003)
        shift = await self._start_shift_with_expired_captcha(user.id)
        challenge = generate_captcha_challenge(user_id=user.id, guild_id=GUILD_ID, shift_id=shift["id"])
        view = CaptchaVerificationView(challenge=challenge)

        await db.end_shift_afk(GUILD_ID, user.id, shift_id=shift["id"])

        interaction = MockInteraction(user)
        await view._handle_selection(interaction, next(o for o in challenge.options if o.is_correct))

        self.assertIn("Geçerli Değil", interaction.response.last_embed.title)
        self.assertEqual((await get_shift(shift["id"]))["status"], "AFK_CLOSED")

    # ------------------------------------------------------------------
    # CAPTCHA gönderimi ve yeniden başlatma
    # ------------------------------------------------------------------

    async def test_tracker_sends_captcha_bound_to_shift(self):
        """45 dk dolunca gönderilen CAPTCHA, ilgili mesainin ID'sini taşımalı."""
        user = MockUser(5001)
        start = datetime.now(timezone.utc) - timedelta(minutes=config.AFK_CHECK_INTERVAL_MINUTES + 1)
        _, shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser", start)

        guild = MagicMock()
        guild.id = GUILD_ID
        guild.get_member.return_value = user
        cog = make_tracker(guild)
        await cog.tracker_loop.coro(cog)

        user.send.assert_awaited_once()
        view = user.send.await_args.kwargs["view"]
        self.assertEqual(view.challenge.shift_id, shift["id"])
        self.assertIsNotNone((await get_shift(shift["id"]))["verification_sent_at"])

    async def test_tracker_skips_captcha_when_shift_changed_after_snapshot(self):
        """Snapshot'tan sonra mesai yenilendiyse, eski mesai için CAPTCHA gönderilmemeli."""
        user = MockUser(5002)
        start = datetime.now(timezone.utc) - timedelta(minutes=config.AFK_CHECK_INTERVAL_MINUTES + 1)
        _, old_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser", start)
        holder = {}

        async def user_restarts_shift(_uid):
            await db.end_shift(GUILD_ID, user.id)
            holder["new"] = (await db.start_shift(GUILD_ID, user.id, "RaceUser"))[1]

        cog = make_tracker(make_guild(user_restarts_shift))
        cog.bot.fetch_user = AsyncMock(return_value=user)
        await cog.tracker_loop.coro(cog)

        user.send.assert_not_awaited()
        self.assertIsNone((await get_shift(holder["new"]["id"]))["verification_sent_at"])

    async def test_restart_clears_pending_captchas(self):
        """Yeniden başlatmada bekleyen CAPTCHA'lar sıfırlanmalı; doğrulanmamış diğer alanlar korunmalı."""
        pending = await self._start_shift_with_expired_captcha(6001)
        _, normal, _ = await db.start_shift(GUILD_ID, 6002, "Normal")
        _, closed, _ = await db.start_shift(GUILD_ID, 6003, "Closed")
        await db.set_verification_sent(GUILD_ID, 6003)
        await db.end_shift(GUILD_ID, 6003)

        cleared = await db.clear_pending_verifications()

        self.assertEqual(cleared, 1)
        row = await get_shift(pending["id"])
        self.assertIsNone(row["verification_sent_at"])
        self.assertEqual(row["status"], "ACTIVE")
        self.assertEqual(row["last_verified_at"], pending["last_verified_at"])
        self.assertIsNotNone((await get_shift(closed["id"]))["verification_sent_at"],
                             "Kapanmış mesailerin geçmiş kaydı değiştirilmemeli")


if __name__ == "__main__":
    unittest.main()
