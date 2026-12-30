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
from tests.captcha_helpers import FakeInteraction, FakeUser, click, option_index, send_captcha
from cogs.tracker_cog import TrackerCog


GUILD_ID = 4242


class MockUser:
    def __init__(self, user_id, display_name="RaceUser"):
        self.id = user_id
        self.display_name = display_name
        self.name = display_name.lower()
        self.mention = f"<@{user_id}>"
        self.send = AsyncMock()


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
        self.challenge, _ = await send_captcha(GUILD_ID, user_id, shift["id"], sent_at)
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
        user = FakeUser(2001)
        shift = await self._start_shift_with_expired_captcha(user.id)
        challenge = self.challenge
        holder = {}

        async def user_solves_captcha(_uid):
            holder["i"] = await click(challenge, option_index(challenge, True), FakeInteraction(user))

        cog = make_tracker(make_guild(user_solves_captcha))
        await cog.tracker_loop.coro(cog)

        self.assertIn("Başarıyla Doğrulandı", holder["i"].final_title(), "Ön koşul: CAPTCHA doğru çözülmüş olmalı")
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
        user = FakeUser(4001)
        _, old_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser",
                                               datetime.now(timezone.utc) - timedelta(minutes=50))
        challenge, _ = await send_captcha(GUILD_ID, user.id, old_shift["id"])

        await db.end_shift(GUILD_ID, user.id)
        _, new_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser")

        interaction = await click(challenge, option_index(challenge, False), FakeInteraction(user))

        new_row = await get_shift(new_shift["id"])
        self.assertEqual(
            new_row["status"], "ACTIVE",
            f"Eski mesaiye ait CAPTCHA, yeni mesaiyi '{new_row['status']}' olarak kapattı."
        )
        self.assertIn("Geçerli Değil", interaction.final_title())
        self.assertEqual((await get_shift(old_shift["id"]))["status"], "COMPLETED")

    async def test_stale_captcha_correct_click_does_not_verify_new_shift(self):
        """Eski CAPTCHA'da doğru butona basmak, yeni mesainin doğrulama zamanını değiştirmemeli."""
        user = FakeUser(4002)
        _, old_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser")
        challenge, _ = await send_captcha(GUILD_ID, user.id, old_shift["id"])

        await db.end_shift(GUILD_ID, user.id)
        _, new_shift, _ = await db.start_shift(GUILD_ID, user.id, "RaceUser")
        sent_at = datetime.now(timezone.utc)
        await send_captcha(GUILD_ID, user.id, new_shift["id"], sent_at)

        interaction = await click(challenge, option_index(challenge, True), FakeInteraction(user))

        new_row = await get_shift(new_shift["id"])
        self.assertEqual(new_row["verification_sent_at"], sent_at.isoformat(),
                         "Yeni mesaiye gönderilen CAPTCHA, eski CAPTCHA ile çözülmüş sayılmamalı")
        self.assertIn("Geçerli Değil", interaction.final_title())

    async def test_correct_click_after_afk_close_is_not_reported_as_success(self):
        """Tracker mesaiyi AFK ile kapattıktan sonra CAPTCHA'ya basılırsa 'başarılı' denmemeli."""
        user = FakeUser(4003)
        shift = await self._start_shift_with_expired_captcha(user.id)
        challenge = self.challenge

        await db.end_shift_afk(GUILD_ID, user.id, shift_id=shift["id"])

        interaction = await click(challenge, option_index(challenge, True), FakeInteraction(user))

        self.assertIn("Süresi Doldu", interaction.final_title())
        self.assertNotIn("Başarıyla", interaction.final_title())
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
        row = await get_shift(shift["id"])
        self.assertIsNotNone(row["verification_sent_at"])
        self.assertEqual(row["captcha_session"], view.challenge.session_id)
        self.assertEqual(row["captcha_target"], view.challenge.target_name)
        self.assertTrue(all(c.custom_id.startswith(f"cpt:{shift['id']}:") for c in view.children))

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

    async def test_restart_refreshes_pending_captchas(self):
        """
        Yeniden başlatmada: oturumu kayıtlı bekleyen CAPTCHA tıklanabilir kalır ve yanıt süresi yenilenir;
        eski sürümden kalan (oturumsuz, tıklanamaz) CAPTCHA sıfırlanır; kapanmış mesailere dokunulmaz.
        """
        pending = await self._start_shift_with_expired_captcha(6001)
        session_before = (await get_shift(pending["id"]))["captcha_session"]

        _, legacy, _ = await db.start_shift(GUILD_ID, 6002, "Legacy")
        await db.set_verification_sent(GUILD_ID, 6002)   # eski sürüm: oturum bilgisi yok

        _, closed, _ = await db.start_shift(GUILD_ID, 6003, "Closed")
        await db.set_verification_sent(GUILD_ID, 6003)
        await db.end_shift(GUILD_ID, 6003)

        restart_at = datetime.now(timezone.utc)
        refreshed, cleared = await db.refresh_pending_verifications(restart_at)

        self.assertEqual((refreshed, cleared), (1, 1))
        row = await get_shift(pending["id"])
        self.assertEqual(row["verification_sent_at"], restart_at.isoformat())
        self.assertEqual(row["captcha_session"], session_before, "Bekleyen CAPTCHA geçerli kalmalı")
        self.assertIsNone((await get_shift(legacy["id"]))["verification_sent_at"])
        self.assertIsNotNone((await get_shift(closed["id"]))["verification_sent_at"],
                             "Kapanmış mesailerin geçmiş kaydı değiştirilmemeli")

    async def test_refreshed_captcha_is_not_closed_by_tracker(self):
        """Yeniden başlatmadan sonra tracker, süresi yenilenen CAPTCHA'yı hemen AFK ile kapatmamalı."""
        shift = await self._start_shift_with_expired_captcha(6004)
        await db.refresh_pending_verifications()

        async def nothing_happens(_uid):
            pass

        cog = make_tracker(make_guild(nothing_happens))
        await cog.tracker_loop.coro(cog)
        self.assertEqual((await get_shift(shift["id"]))["status"], "ACTIVE")

if __name__ == "__main__":
    unittest.main()
