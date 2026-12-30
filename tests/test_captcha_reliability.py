"""
"Lucas2_Mesai zamanında yanıt vermedi" şikâyetine yönelik testler.

Logda görülen olay (21 Aralık 19:10): kullanıcı doğru butona bastı, doğrulama veritabanına kaydedildi
ama cevap Discord'a 3 sn'den geç ulaştı; mesaj hiç güncellenmedi ve view durdurulduğu için sonraki
her tıklama sessizce boşa düştü. Bu testler o senaryoların her birini yeniden üretir.
"""
import asyncio
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ui.view import ViewStore

from database import db
from services.captcha_service import generate_captcha_challenge
from views.captcha_view import CaptchaButton, CaptchaVerificationView
from tests.captcha_helpers import (
    FakeInteraction, FakeUser, click, make_button, option_index, send_captcha,
)

GUILD_ID = 6161


class CaptchaReliabilityBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.test_dir = Path("tests/temp_captcha_reliability")
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self._old_db_path, self._old_lock = db.db_path, db._lock
        db.db_path = str(self.test_dir / "test.db")
        db._lock = asyncio.Lock()
        await db.init_db()

        self.panel_patch = patch("views.captcha_view.panel_manager")
        self.panel = self.panel_patch.start()
        self.panel.send_audit_log = AsyncMock()
        self.panel.update_all_panels = AsyncMock()

    async def asyncTearDown(self):
        self.panel_patch.stop()
        db.db_path, db._lock = self._old_db_path, self._old_lock
        shutil.rmtree(self.test_dir, ignore_errors=True)

    async def pending_captcha(self, user_id: int):
        _, shift, _ = await db.start_shift(GUILD_ID, user_id, "Personel",
                                           datetime.now(timezone.utc) - timedelta(hours=1))
        challenge, _ = await send_captcha(GUILD_ID, user_id, shift["id"])
        return shift, challenge

    async def shift_row(self, shift_id: int) -> dict:
        import aiosqlite
        async with aiosqlite.connect(db.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)) as cur:
                return dict(await cur.fetchone())


class TestRespondFirst(CaptchaReliabilityBase):
    """Madde 1: Önce cevap, sonra işlem."""

    async def test_buttons_locked_before_database_work(self):
        """Discord'a ilk cevap (butonları kilitleme) veritabanı işinden ÖNCE gitmeli."""
        user = FakeUser(1)
        shift, challenge = await self.pending_captcha(user.id)
        interaction = FakeInteraction(user)

        real_resolve = db.resolve_captcha

        async def tracking_resolve(*args, **kwargs):
            interaction.calls.append("db")
            return await real_resolve(*args, **kwargs)

        with patch.object(db, "resolve_captcha", side_effect=tracking_resolve):
            await click(challenge, option_index(challenge, True), interaction)

        self.assertEqual(interaction.calls, ["ack", "db", "original_edit"])

    async def test_ack_disables_all_buttons(self):
        user = FakeUser(2)
        _, challenge = await self.pending_captcha(user.id)
        interaction = await click(challenge, 0, FakeInteraction(user))

        locked = interaction.response.edit_kwargs["view"]
        self.assertEqual(len(locked.children), 4)
        self.assertTrue(all(c.item.disabled for c in locked.children))

    async def test_result_highlights_chosen_button(self):
        """Sonuçta seçilen buton yeşil (doğru) gösterilmeli, diğerleri gri ve kilitli kalmalı."""
        user = FakeUser(3)
        _, challenge = await self.pending_captcha(user.id)
        idx = option_index(challenge, True)
        interaction = await click(challenge, idx, FakeInteraction(user))

        buttons = interaction.final_kwargs()["view"].children
        self.assertEqual(buttons[idx].item.style, discord.ButtonStyle.success)
        others = [b for i, b in enumerate(buttons) if i != idx]
        self.assertTrue(all(b.item.style == discord.ButtonStyle.secondary for b in others))
        self.assertTrue(all(b.item.disabled for b in buttons))


class TestLateClick(CaptchaReliabilityBase):
    """Madde 2: Cevap gecikse bile mesaj güncellenmeli."""

    async def test_late_click_still_verifies_and_updates_message(self):
        """
        21 Aralık senaryosu: tıklama bota 5 sn gecikmeyle ulaşır, Discord ilk cevabı reddeder.
        Doğrulama yine kaydedilmeli ve mesaj doğrudan düzenlenerek 'Başarıyla Doğrulandı' gösterilmeli.
        """
        user = FakeUser(10)
        shift, challenge = await self.pending_captcha(user.id)
        interaction = FakeInteraction(user, fail_ack=True, delay_seconds=5)

        with self.assertLogs("Lucas2MesaiBot.CaptchaView", level="WARNING") as logs:
            await click(challenge, option_index(challenge, True), interaction)

        self.assertEqual(interaction.calls, ["ack_failed", "message_edit"])
        self.assertIn("Başarıyla Doğrulandı", interaction.final_title())
        row = await self.shift_row(shift["id"])
        self.assertEqual(row["status"], "ACTIVE")
        self.assertIsNone(row["verification_sent_at"])
        self.assertTrue(any("ulaşma gecikmesi 5.0 sn" in m for m in logs.output), logs.output)

    async def test_late_wrong_click_still_applies_and_updates_message(self):
        user = FakeUser(11)
        shift, challenge = await self.pending_captcha(user.id)
        interaction = FakeInteraction(user, fail_ack=True, delay_seconds=4)

        await click(challenge, option_index(challenge, False), interaction)

        self.assertIn("Başarısız", interaction.final_title())
        self.assertEqual((await self.shift_row(shift["id"]))["status"], "AFK_CLOSED")

    async def test_falls_back_to_message_edit_when_followup_fails(self):
        """İlk cevap kabul edilir ama sonuç etkileşim üzerinden gösterilemezse mesaj doğrudan düzenlenmeli."""
        user = FakeUser(12)
        _, challenge = await self.pending_captcha(user.id)
        interaction = FakeInteraction(user, fail_original_edit=True)

        await click(challenge, option_index(challenge, True), interaction)

        self.assertEqual(interaction.calls, ["ack", "original_edit_failed", "message_edit"])
        self.assertIn("Başarıyla Doğrulandı", interaction.message.edit.await_args.kwargs["embed"].title)


class TestStaleClicks(CaptchaReliabilityBase):
    """Madde 3: Bitmiş / süresi dolmuş CAPTCHA'ya tıklama anlamlı bir cevap almalı."""

    async def test_second_click_after_success(self):
        """Ekran görüntüsündeki durum: doğrulandıktan sonra tekrar tıklanınca hata yerine bilgi gösterilmeli."""
        user = FakeUser(20)
        shift, challenge = await self.pending_captcha(user.id)
        await click(challenge, option_index(challenge, True), FakeInteraction(user))
        verified_at = (await self.shift_row(shift["id"]))["last_verified_at"]

        # İkinci tıklama, YANLIŞ butona bile olsa mesaiyi etkilememeli
        second = await click(challenge, option_index(challenge, False), FakeInteraction(user))

        self.assertIn("Zaten Tamamlandı", second.final_title())
        row = await self.shift_row(shift["id"])
        self.assertEqual(row["status"], "ACTIVE")
        self.assertEqual(row["last_verified_at"], verified_at)

    async def test_click_after_afk_timeout(self):
        user = FakeUser(21)
        shift, challenge = await self.pending_captcha(user.id)
        await db.end_shift_afk(GUILD_ID, user.id, shift_id=shift["id"])

        interaction = await click(challenge, option_index(challenge, True), FakeInteraction(user))

        self.assertIn("Süresi Doldu", interaction.final_title())
        self.assertEqual(self.panel.send_audit_log.await_count, 0, "Geçersiz tıklama loglanmamalı")

    async def test_click_on_superseded_captcha(self):
        """Eski CAPTCHA mesajı, yerine yenisi gönderildikten sonra tıklanırsa yeni CAPTCHA bozulmamalı."""
        user = FakeUser(22)
        shift, old_challenge = await self.pending_captcha(user.id)
        # Kullanıcı eskisini doğrular, 45 dk sonra yenisi gelir
        await click(old_challenge, option_index(old_challenge, True), FakeInteraction(user))
        new_challenge, _ = await send_captcha(GUILD_ID, user.id, shift["id"])

        interaction = await click(old_challenge, option_index(old_challenge, False), FakeInteraction(user))

        self.assertIn("Yerine Yenisi", interaction.final_title())
        row = await self.shift_row(shift["id"])
        self.assertEqual(row["status"], "ACTIVE")
        self.assertEqual(row["captcha_session"], new_challenge.session_id)

    async def test_concurrent_double_click_resolves_once(self):
        """Aynı anda iki tıklama (çift tıklama) yalnızca bir kez işlenmeli."""
        user = FakeUser(23)
        shift, challenge = await self.pending_captcha(user.id)
        i1, i2 = FakeInteraction(user), FakeInteraction(user)

        await asyncio.gather(
            click(challenge, option_index(challenge, True), i1),
            click(challenge, option_index(challenge, False), i2),
        )

        titles = sorted([i1.final_title(), i2.final_title()])
        outcomes = ["Başarıyla" in t or "Başarısız" in t for t in titles]
        self.assertEqual(outcomes.count(True), 1, titles)

    async def test_works_without_any_in_memory_state(self):
        """
        Bot yeniden başlamış gibi: CAPTCHA'yı gönderen nesneler yok, buton yalnızca mesajdaki
        custom_id'den yeniden oluşturuluyor. Tıklama yine doğru sonuçlanmalı.
        """
        user = FakeUser(24)
        shift, challenge = await self.pending_captcha(user.id)
        opt_idx = option_index(challenge, True)
        opt = challenge.options[opt_idx]
        custom_id = opt.custom_id
        del challenge  # bellekteki CAPTCHA nesnesi artık yok

        message_button = discord.ui.Button(label=opt.name, emoji=opt.emoji, custom_id=custom_id)
        match = CaptchaButton.__discord_ui_compiled_template__.fullmatch(custom_id)
        button = await CaptchaButton.from_custom_id(None, message_button, match)

        from views.captcha_view import handle_captcha_click
        interaction = FakeInteraction(user)
        await handle_captcha_click(interaction, button)

        self.assertIn("Başarıyla Doğrulandı", interaction.final_title())
        self.assertIsNone((await self.shift_row(shift["id"]))["verification_sent_at"])

    async def test_wrong_click_is_audited(self):
        guild = MagicMock()
        user = FakeUser(25)
        _, challenge = await self.pending_captcha(user.id)

        await click(challenge, option_index(challenge, False), FakeInteraction(user, guild=guild))

        self.panel.send_audit_log.assert_awaited_once()
        self.assertIs(self.panel.send_audit_log.await_args.args[0], guild)
        self.panel.update_all_panels.assert_awaited_once_with(guild)


class TestViewIsNotKeptInMemory(unittest.TestCase):

    def test_captcha_view_is_dispatched_by_pattern_not_by_message(self):
        """
        discord.py, yalnızca DynamicItem içeren view'i mesaja bağlı olarak saklamamalı; tıklamalar
        custom_id kalıbıyla yönlendirilmeli. (Eski view'ler bellekte birikmez, yeniden başlatmada kaybolmaz.)
        """
        store = ViewStore(MagicMock())
        challenge = generate_captcha_challenge(user_id=1, guild_id=1, shift_id=5)

        store.add_view(CaptchaVerificationView(challenge), message_id=123)

        self.assertNotIn(123, store._views)
        self.assertIn(CaptchaButton.__discord_ui_compiled_template__, store._dynamic_items)


if __name__ == "__main__":
    unittest.main()
