from datetime import datetime, timezone
from typing import Optional, Tuple


class ConnectionMonitor:
    """
    Discord gateway bağlantısının ne zaman koptuğunu ve ne kadar sürede geri geldiğini takip eder.

    discord.py, yeniden bağlanma denemeleri sırasında on_disconnect'i birden fazla kez
    tetikleyebilir; kesintinin başlangıcı olarak her zaman İLK kopma anı esas alınır.
    """

    def __init__(self) -> None:
        self._disconnected_at: Optional[datetime] = None

    @property
    def is_disconnected(self) -> bool:
        return self._disconnected_at is not None

    def mark_disconnected(self, now: Optional[datetime] = None) -> None:
        if self._disconnected_at is None:
            self._disconnected_at = now or datetime.now(timezone.utc)

    def mark_connected(self, now: Optional[datetime] = None) -> Optional[Tuple[datetime, float]]:
        """
        Bağlantı geri geldiğinde çağrılır.
        Öncesinde bir kopma kaydı varsa (kopma_anı, süre_saniye) döner, yoksa None.
        """
        if self._disconnected_at is None:
            return None
        now = now or datetime.now(timezone.utc)
        started = self._disconnected_at
        self._disconnected_at = None
        return started, max(0.0, (now - started).total_seconds())
