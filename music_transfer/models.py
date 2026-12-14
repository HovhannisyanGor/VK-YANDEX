from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlencode


Status = Literal["ALREADY_EXISTS", "MATCHED", "AMBIGUOUS", "NOT_FOUND", "UNAVAILABLE", "ERROR"]


class TransferError(Exception):
    """Сообщение, пригодное для показа без данных запроса."""


class ServiceStop(TransferError):
    """Доступ или лимит сервиса требует остановки."""


class TemporaryError(TransferError):
    """Безопасные повторы чтения исчерпаны или результат записи неизвестен."""


@dataclass(frozen=True)
class Track:
    title: str
    artists: tuple[str, ...] = ()
    id: str | None = None
    duration_ms: int | None = None
    version: str = ""
    isrc: str | None = None
    album_id: str | None = None
    album: str = ""
    available: bool | None = None
    catalog: str = "vk"

    @property
    def label(self) -> str:
        artist = ", ".join(self.artists) or "Исполнитель неизвестен"
        title = f"{self.title} ({self.version})" if self.version else self.title
        return f"{artist} — {title}"

    @property
    def search_url(self) -> str:
        return "https://music.yandex.ru/search?" + urlencode({"text": self.label, "type": "tracks"})

    @property
    def track_url(self) -> str:
        if self.catalog == "yandex" and self.id and self.id.isdigit():
            if self.album_id and self.album_id.isdigit():
                return f"https://music.yandex.ru/album/{self.album_id}/track/{self.id}"
            return "https://music.yandex.ru/search?" + urlencode({"text": self.label})
        return self.search_url


@dataclass(frozen=True)
class Candidate:
    track: Track
    score: float
    reason: str


@dataclass
class Decision:
    row: int
    source: Track
    status: Status
    reason: str
    target: Track | None = None
    score: float | None = None
    candidates: list[Candidate] = field(default_factory=list)
    manual: bool = False
