"""CAPTCHA testleri için ortak sahte (fake) Discord nesneleri ve yardımcılar."""
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

import discord

from database import db
from services.captcha_service import CaptchaChallenge, generate_captcha_challenge
from views.captcha_view import CaptchaButton, CaptchaVerificationView, handle_captcha_click


def discord_error(cls=discord.NotFound, status=404, text="Unknown interaction"):
    response = MagicMock()
    response.status = status
    response.reason = text
    return cls(response, text)


class FakeUser:
    def __init__(self, user_id: int, display_name: str = "TestPersonel"):
        self.id = user_id
        self.display_name = display_name
        self.name = display_name.lower()
        self.mention = f"<@{user_id}>"
        self.send = AsyncMock()


class FakeResponse:
    """interaction.response taklidi. Çağrılar `calls` listesine sırayla yazılır."""

    def __init__(self, calls: List[str], fail_ack: bool = False):
        self._calls = calls
        self.fail_ack = fail_ack
        self.edit_kwargs: Optional[dict] = None
        self.sent_kwargs: Optional[dict] = None

    async def edit_message(self, **kwargs):
        if self.fail_ack:
            self._calls.append("ack_failed")
            raise discord_error()
        self._calls.append("ack")
        self.edit_kwargs = kwargs

    async def defer(self, **kwargs):
        if self.fail_ack:
            raise discord_error()
        self._calls.append("ack")

    async def send_message(self, **kwargs):
        self._calls.append("send_message")
        self.sent_kwargs = kwargs


class FakeInteraction:
    """
    CAPTCHA butonuna tıklama etkileşimi.
    fail_ack: Discord ilk cevabı reddeder (tıklama bota 3 sn'den geç ulaşmış gibi).
    fail_original_edit: ilk cevap kabul edilir ama sonuç etkileşim üzerinden gösterilemez.
    """

    def __init__(
        self,
        user: FakeUser,
        fail_ack: bool = False,
        fail_original_edit: bool = False,
        delay_seconds: float = 0.0,
        guild=None,
    ):
        self.calls: List[str] = []
        self.user = user
        self.created_at = datetime.now(timezone.utc) - timedelta(seconds=delay_seconds)
        self.guild_id = None
        self.response = FakeResponse(self.calls, fail_ack=fail_ack)
        self.message = MagicMock()
        self.message.id = 1
        self.message.edit = AsyncMock(side_effect=lambda **kw: self.calls.append("message_edit"))
        self.client = MagicMock()
        self.client.get_guild.return_value = guild

        async def edit_original(**kwargs):
            if fail_original_edit:
                self.calls.append("original_edit_failed")
                raise discord_error(discord.HTTPException, 500, "Server error")
            self.calls.append("original_edit")
        self.edit_original_response = AsyncMock(side_effect=edit_original)

    def final_kwargs(self) -> dict:
        """Kullanıcıya en son gösterilen sonucun (embed/view) parametreleri."""
        if self.edit_original_response.await_count and "original_edit" in self.calls:
            return self.edit_original_response.await_args.kwargs
        return self.message.edit.await_args.kwargs

    def final_title(self) -> str:
        return self.final_kwargs()["embed"].title


def option_index(challenge: CaptchaChallenge, correct: bool) -> int:
    return next(i for i, o in enumerate(challenge.options) if o.is_correct == correct)


def make_button(challenge: CaptchaChallenge, idx: int) -> CaptchaButton:
    """
    discord.py'nin tıklama anında yaptığını taklit eder: butonu custom_id'den yeniden oluşturur ve
    mesajdaki diğer butonlarla aynı view'e bağlar. Bellekte önceden tutulan hiçbir şey kullanılmaz.
    """
    opt = challenge.options[idx]
    button = CaptchaButton(
        challenge.shift_id or 0, challenge.user_id, challenge.session_id, idx,
        label=opt.name, emoji=opt.emoji,
    )
    button._view = CaptchaVerificationView(challenge)
    return button


async def click(challenge: CaptchaChallenge, idx: int, interaction: FakeInteraction) -> FakeInteraction:
    await handle_captcha_click(interaction, make_button(challenge, idx))
    return interaction


async def send_captcha(
    guild_id: int, user_id: int, shift_id: int, sent_at: Optional[datetime] = None
) -> Tuple[CaptchaChallenge, bool]:
    """Tracker'ın yaptığı gibi bir CAPTCHA oluşturup veritabanına 'gönderildi' olarak işler."""
    challenge = generate_captcha_challenge(
        user_id=user_id, guild_id=guild_id, timeout_seconds=900, shift_id=shift_id
    )
    ok = await db.set_verification_sent(
        guild_id, user_id, sent_at or datetime.now(timezone.utc), shift_id=shift_id,
        captcha_session=challenge.session_id, captcha_target=challenge.target_name,
    )
    return challenge, ok
