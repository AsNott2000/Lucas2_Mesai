import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Dict, Optional

@dataclass
class CaptchaOption:
    """Tek bir CAPTCHA buton seçeneğini temsil eden veri yapısı."""
    name: str
    emoji: str
    is_correct: bool
    custom_id: str

@dataclass
class CaptchaChallenge:
    """Tek bir CAPTCHA doğrulama oturumunu temsil eden veri yapısı."""
    session_id: str
    user_id: int
    guild_id: Optional[int]
    target_name: str
    target_emoji: str
    options: List[CaptchaOption]
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    timeout_seconds: int = 60
    solved: bool = False
    failed: bool = False
    # CAPTCHA'nın gönderildiği mesai. Kullanıcı sonradan yeni mesai açsa bile eski CAPTCHA ona dokunamaz.
    shift_id: Optional[int] = None

# Doğrulama için kullanılacak zengin nesne ve emoji kategorileri
CAPTCHA_ITEMS_POOL: List[Dict[str, str]] = [
    {"name": "Trafik Lambası", "emoji": "🚦"},
    {"name": "Otobüs", "emoji": "🚌"},
    {"name": "Bisiklet", "emoji": "🚲"},
    {"name": "Yaya Geçidi", "emoji": "🚶"},
    {"name": "Motosiklet", "emoji": "🏍️"},
    {"name": "Yangın Musluğu", "emoji": "🧯"},
    {"name": "Araba", "emoji": "🚗"},
    {"name": "Helikopter", "emoji": "🚁"},
    {"name": "Uçak", "emoji": "✈️"},
    {"name": "Gemi", "emoji": "🚢"},
    {"name": "Tren", "emoji": "🚆"},
    {"name": "Ağaç", "emoji": "🌳"},
    {"name": "Köpek", "emoji": "🐕"},
    {"name": "Kedi", "emoji": "🐱"},
    {"name": "Güneş", "emoji": "☀️"},
    {"name": "Yıldız", "emoji": "⭐"},
    {"name": "Telefon", "emoji": "📱"},
    {"name": "Bilgisayar", "emoji": "💻"},
    {"name": "Kitap", "emoji": "📚"},
    {"name": "Kahve", "emoji": "☕"},
    {"name": "Pizza", "emoji": "🍕"},
    {"name": "Elma", "emoji": "🍎"},
    {"name": "Müzik Notası", "emoji": "🎵"},
    {"name": "Anahtar", "emoji": "🔑"},
    {"name": "Saat", "emoji": "⏰"},
    {"name": "Kamera", "emoji": "📷"},
]

def build_captcha_custom_id(shift_id: int, user_id: int, session_id: str, idx: int) -> str:
    """CAPTCHA butonunun custom_id'si: cpt:<mesai_id>:<kullanici_id>:<oturum>:<sira>"""
    return f"cpt:{shift_id}:{user_id}:{session_id}:{idx}"

def find_item_emoji(name: str) -> str:
    """Havuzdaki bir nesnenin emojisini döndürür (bulunamazsa ❔)."""
    return next((item["emoji"] for item in CAPTCHA_ITEMS_POOL if item["name"] == name), "❔")

def generate_captcha_challenge(
    user_id: int,
    guild_id: Optional[int] = None,
    option_count: int = 4,
    timeout_seconds: int = 60,
    shift_id: Optional[int] = None
) -> CaptchaChallenge:
    """
    Rastgele hedef nesne ve yanıltıcı şıklardan oluşan dinamik bir CAPTCHA oturumu üretir.
    
    :param user_id: Doğrulama yapılacak personelin Discord ID'si
    :param guild_id: Mesainin ait olduğu sunucu ID'si
    :param option_count: Toplam gösterilecek buton sayısı (varsayılan 4)
    :param timeout_seconds: Yanıt verilmesi gereken süre (saniye)
    :param shift_id: CAPTCHA'nın ait olduğu mesai kaydının ID'si
    :return: CaptchaChallenge nesnesi
    """
    session_id = uuid.uuid4().hex[:12]
    option_count = max(3, min(option_count, len(CAPTCHA_ITEMS_POOL)))
    
    # 1. Doğru hedef nesneyi seç
    target = random.choice(CAPTCHA_ITEMS_POOL)
    
    # 2. Yanıltıcı şıkları seç (hedef nesne hariç)
    other_items = [item for item in CAPTCHA_ITEMS_POOL if item["name"] != target["name"]]
    distractors = random.sample(other_items, option_count - 1)
    
    # 3. Seçenekleri birleştir ve karıştır
    selected_raw = [
        {"name": target["name"], "emoji": target["emoji"], "is_correct": True}
    ] + [
        {"name": d["name"], "emoji": d["emoji"], "is_correct": False} for d in distractors
    ]
    random.shuffle(selected_raw)
    
    # 4. CaptchaOption nesnelerini benzersiz custom_id ile oluştur.
    # custom_id kullanıcının Discord istemcisine gider; doğru cevabı ASLA içermemeli
    # (aksi halde bir bot/otomatik tıklayıcı doğru butonu okuyabilir). Cevap veritabanında tutulur.
    options: List[CaptchaOption] = []
    for idx, opt in enumerate(selected_raw):
        opt_custom_id = build_captcha_custom_id(shift_id or 0, user_id, session_id, idx)
        options.append(
            CaptchaOption(
                name=opt["name"],
                emoji=opt["emoji"],
                is_correct=opt["is_correct"],
                custom_id=opt_custom_id
            )
        )
        
    return CaptchaChallenge(
        session_id=session_id,
        user_id=user_id,
        guild_id=guild_id,
        target_name=target["name"],
        target_emoji=target["emoji"],
        options=options,
        timeout_seconds=timeout_seconds,
        shift_id=shift_id
    )
