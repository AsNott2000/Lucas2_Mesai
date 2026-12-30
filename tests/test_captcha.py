import asyncio
import unittest
from datetime import datetime, timezone
import discord
from services.captcha_service import (
    generate_captcha_challenge,
    CaptchaChallenge,
    CaptchaOption,
    CAPTCHA_ITEMS_POOL,
)
from views.captcha_view import CaptchaButton, CaptchaVerificationView
from tests.captcha_helpers import FakeInteraction, FakeUser, click, option_index, send_captcha
from utils.formatters import (
    create_captcha_prompt_embed,
    create_captcha_success_embed,
    create_captcha_failed_embed,
)
from database import db
import os
import shutil
from pathlib import Path

class MockUser:
    def __init__(self, user_id=12345, display_name="TestPersonel"):
        self.id = user_id
        self.display_name = display_name
        self.name = display_name.lower()
        self.mention = f"<@{user_id}>"

class TestCaptchaServiceAndViews(unittest.IsolatedAsyncioTestCase):
    """CAPTCHA doğrulama servisi ve View etkileşim testleri."""

    async def asyncSetUp(self):
        self.test_dir = Path("tests/temp_captcha_test")
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self.test_db = str(self.test_dir / "test_captcha.db")
        self._old_db_path, self._old_lock = db.db_path, db._lock
        db.db_path = self.test_db
        db._lock = asyncio.Lock()
        await db.init_db()

    async def asyncTearDown(self):
        db.db_path, db._lock = self._old_db_path, self._old_lock
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_challenge_generation_structure(self):
        """Dinamik CAPTCHA challenge üretiminin yapısını ve benzersizliğini test et."""
        challenge = generate_captcha_challenge(user_id=101, guild_id=9999, option_count=4, timeout_seconds=60)
        
        self.assertIsInstance(challenge, CaptchaChallenge)
        self.assertEqual(challenge.user_id, 101)
        self.assertEqual(challenge.guild_id, 9999)
        self.assertEqual(challenge.timeout_seconds, 60)
        self.assertEqual(len(challenge.options), 4)

        # Doğru seçenek kontrolü (Tam 1 adet olmalı)
        correct_opts = [opt for opt in challenge.options if opt.is_correct]
        self.assertEqual(len(correct_opts), 1)
        self.assertEqual(correct_opts[0].name, challenge.target_name)
        self.assertEqual(correct_opts[0].emoji, challenge.target_emoji)

        # Yanıltıcı seçenekler kontrolü (3 adet olmalı)
        wrong_opts = [opt for opt in challenge.options if not opt.is_correct]
        self.assertEqual(len(wrong_opts), 3)

        # Şıkların isimlerinin benzersiz olduğunu doğrula
        option_names = [opt.name for opt in challenge.options]
        self.assertEqual(len(set(option_names)), 4)

        # Custom ID'lerin benzersizliğini doğrula
        custom_ids = [opt.custom_id for opt in challenge.options]
        self.assertEqual(len(set(custom_ids)), 4)

    def test_captcha_embeds_creation(self):
        """CAPTCHA embed fonksiyonlarının doğru içerikle oluştuğunu test et."""
        user = MockUser(101, "LucasDev")
        challenge = generate_captcha_challenge(user_id=101, guild_id=9999)

        # 1. Prompt Embed
        prompt_embed = create_captcha_prompt_embed(
            user=user,
            target_name=challenge.target_name,
            target_emoji=challenge.target_emoji,
            minutes_active=45,
            timeout_seconds=900,
            penalty_minutes=45
        )
        self.assertIn("GÜVENLİK", prompt_embed.title)
        self.assertIn(challenge.target_name, prompt_embed.description)
        self.assertIn("15 dakika", prompt_embed.description)
        self.assertNotIn("1 Dakika", prompt_embed.description)
        self.assertNotIn("900 saniye", prompt_embed.description)
        self.assertIn("45 dakika", prompt_embed.description)

        # 2. Success Embed
        success_embed = create_captcha_success_embed(user=user, challenge=challenge)
        self.assertIn("Başarıyla Doğrulandı", success_embed.title)
        self.assertIn(challenge.target_name, success_embed.description)

        # 3. Failed Embed
        failed_embed = create_captcha_failed_embed(
            user=user,
            target_name=challenge.target_name,
            target_emoji=challenge.target_emoji,
            chosen_name="Yanlış Şık",
            chosen_emoji="❌",
            duration_seconds=1800,
            raw_duration_seconds=4500,
            deducted_seconds=2700,
            penalty_minutes=45
        )
        self.assertIn("Başarısız", failed_embed.title)
        self.assertIn("Yanlış Şık", failed_embed.description)
        self.assertIn("Uygulanan Ceza", failed_embed.description)

    def test_custom_id_does_not_reveal_answer(self):
        """custom_id kullanıcının istemcisine gider; doğru cevabı ele vermemeli."""
        challenge = generate_captcha_challenge(user_id=101, guild_id=9999, shift_id=55)
        pattern = CaptchaButton.__discord_ui_compiled_template__
        for idx, opt in enumerate(challenge.options):
            match = pattern.fullmatch(opt.custom_id)
            self.assertIsNotNone(match, opt.custom_id)
            self.assertEqual(match["shift_id"], "55")
            self.assertEqual(match["user_id"], "101")
            self.assertEqual(match["session"], challenge.session_id)
            self.assertEqual(match["idx"], str(idx))
            self.assertNotIn(opt.name, opt.custom_id)
        # Doğru ve yanlış seçeneklerin custom_id'leri yalnızca sıra numarasıyla farklılaşır
        stripped = {opt.custom_id.rsplit(":", 1)[0] for opt in challenge.options}
        self.assertEqual(len(stripped), 1)

    def test_captcha_view_buttons(self):
        """CaptchaVerificationView butonları challenge seçeneklerinden ve kalıcı CaptchaButton'lardan oluşmalı."""
        challenge = generate_captcha_challenge(user_id=202, guild_id=8888, option_count=4, shift_id=7)
        view = CaptchaVerificationView(challenge=challenge)

        self.assertEqual(len(view.children), 4)
        self.assertTrue(all(isinstance(c, CaptchaButton) for c in view.children))
        self.assertIsNone(view.timeout, "Kalıcı butonların zaman aşımı olmamalı")
        self.assertEqual([c.item.label for c in view.children], [o.name for o in challenge.options])
        self.assertEqual([c.custom_id for c in view.children], [o.custom_id for o in challenge.options])

    async def test_button_recreated_from_custom_id(self):
        """Bot yeniden başladıktan sonra discord.py butonu custom_id'den yeniden oluşturabilmeli."""
        challenge = generate_captcha_challenge(user_id=303, guild_id=1, shift_id=99)
        opt = challenge.options[2]
        message_button = discord.ui.Button(label=opt.name, emoji=opt.emoji, custom_id=opt.custom_id)
        match = CaptchaButton.__discord_ui_compiled_template__.fullmatch(opt.custom_id)

        button = await CaptchaButton.from_custom_id(None, message_button, match)

        self.assertEqual((button.shift_id, button.user_id, button.session_id, button.idx),
                         (99, 303, challenge.session_id, 2))
        self.assertEqual(button.item.label, opt.name)
        self.assertEqual(button.custom_id, opt.custom_id)

    async def test_captcha_correct_interaction(self):
        """Doğru seçenek: doğrulama kaydedilmeli, mesaj 'Başarıyla Doğrulandı' olarak güncellenmeli."""
        user = FakeUser(301, "DogruSecen")
        guild_id = 7777
        _, shift, _ = await db.start_shift(guild_id, user.id, user.display_name, datetime.now(timezone.utc))
        challenge, _ = await send_captcha(guild_id, user.id, shift["id"])

        interaction = await click(challenge, option_index(challenge, True), FakeInteraction(user))

        self.assertIn("Başarıyla Doğrulandı", interaction.final_title())
        active = await db.get_active_shift(guild_id, user.id)
        self.assertIsNotNone(active["last_verified_at"])
        self.assertIsNone(active["verification_sent_at"])
        self.assertIsNone(active["captcha_session"])

    async def test_captcha_wrong_interaction(self):
        """Yanlış seçenek: mesai AFK cezasıyla kapanmalı ve kullanıcı bilgilendirilmeli."""
        user = FakeUser(302, "YanlisSecen")
        guild_id = 7777
        _, shift, _ = await db.start_shift(guild_id, user.id, user.display_name, datetime.now(timezone.utc))
        challenge, _ = await send_captcha(guild_id, user.id, shift["id"])

        interaction = await click(challenge, option_index(challenge, False), FakeInteraction(user))

        self.assertIn("Başarısız", interaction.final_title())
        self.assertIsNone(await db.get_active_shift(guild_id, user.id))

    async def test_captcha_unauthorized_user(self):
        """Başka bir kullanıcı (kanal yedeğinde) CAPTCHA'ya tıklarsa hiçbir şey değişmemeli."""
        owner = FakeUser(401, "AsilPersonel")
        other = FakeUser(402, "Baskasi")
        guild_id = 7777
        _, shift, _ = await db.start_shift(guild_id, owner.id, owner.display_name)
        challenge, _ = await send_captcha(guild_id, owner.id, shift["id"])

        interaction = await click(challenge, 0, FakeInteraction(other))

        self.assertEqual(interaction.calls, ["send_message"], "Butonlar kilitlenmemeli, mesaj düzenlenmemeli")
        self.assertTrue(interaction.response.sent_kwargs["ephemeral"])
        self.assertIn("Yetkisiz", interaction.response.sent_kwargs["embed"].title)
        active = await db.get_active_shift(guild_id, owner.id)
        self.assertEqual(active["captcha_session"], challenge.session_id, "Sahibinin CAPTCHA'sı bozulmamalı")


if __name__ == "__main__":
    unittest.main()
