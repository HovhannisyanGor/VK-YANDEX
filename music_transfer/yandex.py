import json
import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import requests
from yandex_music import Client
from yandex_music.exceptions import YandexMusicError
from yandex_music.utils.request import Request

from .browser import browser_profile
from .files import normalize_isrc, save_json
from .models import ServiceStop, TemporaryError, Track, TransferError


logging.getLogger("yandex_music").disabled = True
logging.getLogger("yandex_music").setLevel(logging.CRITICAL + 1)


def retry_after(value: str | None, now: float | None = None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        try:
            return float(int(value))
        except OverflowError:
            return None
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        now = time.time() if now is None else now
        return max(0, until.timestamp() - now)
    except (ValueError, TypeError, OverflowError):
        return None


class MusicRequest(Request):
    """Использует сериализацию клиента и сохраняет HTTP-заголовки для ограничения частоты."""

    def __init__(self, directory: Path, interval=0.9):
        super().__init__()
        self.interval = interval
        self.last = float("-inf")
        self.directory = directory

    def _request_wrapper(self, method, url, *args, **kwargs):
        from yandex_music.utils.schema_mismatch import set_current_endpoint

        set_current_endpoint(method, url)
        mutating = bool(kwargs.pop("migration_write", False))
        kwargs = self._prepare_kwargs(kwargs)
        kwargs["timeout"] = (8, 18)
        kwargs["allow_redirects"] = False
        backoff_path = self.directory / "yandex_retry_after.json"
        if backoff_path.exists():
            wait = json.loads(backoff_path.read_text())["until"] - time.time()
            if wait > 0:
                local = datetime.fromtimestamp(time.time() + wait).astimezone()
                raise ServiceStop(f"Яндекс ограничил частоту. Повторите после {local:%d.%m %H:%M:%S %Z}.")
        attempts = 1 if mutating else 4
        for attempt in range(attempts):
            time.sleep(max(0, self.interval - (time.monotonic() - self.last)))
            self.last = time.monotonic()
            try:
                response = requests.request(method, url, *args, **kwargs)
            except requests.exceptions.SSLError:
                raise ServiceStop("Не удалось проверить TLS-сертификат Яндекса.") from None
            except (requests.Timeout, requests.ConnectionError):
                response = None
            except requests.RequestException:
                raise TransferError("Сбой HTTP-клиента Яндекса.") from None
            if response is not None:
                status = response.status_code
                if 200 <= status < 300:
                    return response.content
                if status in {401, 403, 418, 451} or 300 <= status < 400:
                    raise ServiceStop(f"Яндекс вернул HTTP {status}. Проверьте авторизацию и доступность сервиса.")
                if status == 429:
                    delay = retry_after(response.headers.get("Retry-After"))
                    delay = max(2 ** attempt, delay if delay is not None else 30 * 2 ** attempt)
                    save_json(backoff_path, {"until": time.time() + delay})
                    # Только короткое ожидание, которое явно разрешил сервер. Для записи нужна сверка лайков.
                    if not mutating and attempt + 1 < attempts and delay <= 15:
                        time.sleep(delay)
                        continue
                    raise ServiceStop(f"Яндекс вернул HTTP 429. Запросы остановлены минимум на {delay:.0f} с.")
                if status not in {408, 425, 500, 502, 503, 504}:
                    self._handle_error_response(status, response.content)
            if attempt + 1 < attempts:
                time.sleep(2 ** attempt)
        raise TemporaryError("Яндекс не ответил на запрос после допустимых попыток.")


def authorize(directory: Path, console) -> None:
    auth = directory / "auth"
    auth.mkdir(mode=0o700, exist_ok=True)
    identity = auth / "yandex_device.json"
    if not identity.exists():
        save_json(identity, {"id": uuid4().hex})
    client = Client(request=MusicRequest(directory))
    code = client.request_device_code(
        device_id=json.loads(identity.read_text())["id"], device_name="Перенос музыки на Mac"
    )
    url = urlparse(code.verification_url)
    if url.scheme != "https" or url.netloc not in {"ya.ru", "oauth.yandex.ru", "oauth.yandex.com"} or url.path != "/device":
        raise ServiceStop("Яндекс вернул неожиданный адрес входа.")
    with browser_profile(auth / "yandex-profile") as browser:
        local = browser.pages[0] if browser.pages else browser.new_page()
        local.goto("about:blank")
        local.set_content(
            '<meta charset="utf-8"><title>Код для входа в Яндекс</title>'
            '<main style="max-width:35rem;margin:10vh auto;font:18px system-ui">'
            '<h1>Вход в Яндекс</h1><p>Введите этот код на вкладке Яндекс OAuth.</p>'
            f'<p><code style="font-size:2rem">{escape(code.user_code)}</code></p>'
            f'<p><a target="_blank" rel="noopener" href="{escape(code.verification_url)}">Открыть Яндекс OAuth</a></p>'
            '</main>'
        )
        page = browser.new_page()
        page.goto(code.verification_url, wait_until="domcontentloaded", timeout=35000)
        console.print("Яндекс OAuth открыт. Одноразовый код показан на соседней вкладке Chromium.")
        deadline = time.monotonic() + code.expires_in
        while time.monotonic() + code.interval < deadline and not page.is_closed():
            page.wait_for_timeout(max(1, code.interval) * 1000)
            token = client.poll_device_token(code.device_code)
            if token and token.access_token:
                ttl = token.expires_in
                save_json(auth / "yandex_token.json",
                          {"token": token.access_token, "expires": time.time() + ttl if ttl else None})
                console.print("Вход в Яндекс подтверждён.")
                return
    raise ServiceStop("Время ожидания Яндекс OAuth истекло или окно было закрыто.")


def yandex_track(model, album_id=None, premium: bool | None = None) -> Track:
    albums = model.albums or []
    album = next((item for item in albums if str(item.id) == album_id), None)
    if album is None and not album_id and albums:
        album = albums[0]
    available = model.available
    if model.available_for_premium_users is True and available is not True:
        if premium is not True:
            available = False if premium is False else None
    if model.substituted is not None and str(model.substituted.id) != str(model.id):
        available = False
    return Track(
        title=model.title or "", artists=tuple(artist.name for artist in model.artists or [] if artist.name),
        id=str(model.id) if model.id is not None else None, duration_ms=model.duration_ms or None,
        version=model.version or "", isrc=normalize_isrc(model.isrc),
        album_id=album_id or (str(album.id) if album and album.id else None),
        album=(album.title or "") if album else "", available=available, catalog="yandex",
    )


class Yandex:
    def __init__(self, directory: Path):
        path = directory / "auth" / "yandex_token.json"
        if not path.exists():
            raise ServiceStop("Сначала авторизуйтесь командой auth-yandex.")
        data = json.loads(path.read_text())
        if data.get("expires") and data["expires"] < time.time():
            raise ServiceStop("Время действия сессии Яндекса истекло. Повторите auth-yandex.")
        self.client = Client(data["token"], request=MusicRequest(directory)).init()
        account = self.client.me.account if self.client.me else None
        if not account or account.uid is None:
            raise ServiceStop("Яндекс не подтвердил аккаунт. Повторите auth-yandex.")
        if account.service_available is False:
            raise ServiceStop("Яндекс сообщает, что Музыка недоступна для этого аккаунта.")
        self.uid = str(account.uid)
        self.premium = getattr(self.client.me, "plus", None)
        self.premium = getattr(self.premium, "has_plus", None)

    def short_tracks(self, dislikes=False) -> list:
        lookup = self.client.users_dislikes_tracks if dislikes else self.client.users_likes_tracks
        result = lookup()
        if result is None or result.tracks is None:
            raise TransferError("Не удалось получить полный список отметок Яндекс Музыки.")
        if any(track.id is None for track in result.tracks):
            raise TransferError("Яндекс вернул строку отметок без идентификатора.")
        return result.tracks

    def liked_ids(self) -> set[str]:
        return {str(track.id) for track in self.short_tracks()}

    def disliked_ids(self) -> set[str]:
        return {str(track.id) for track in self.short_tracks(dislikes=True)}

    def collection(self) -> list[Track]:
        short_tracks = self.short_tracks()
        tracks = []
        for offset in range(0, len(short_tracks), 80):
            chunk = short_tracks[offset:offset + 80]
            models = self.client.tracks([item.track_id for item in chunk])
            metadata = {str(item.id): item for item in models}
            for item in chunk:
                track_id = str(item.id)
                album_id = str(item.album_id) if item.album_id else None
                model = metadata.get(track_id)
                if model is not None:
                    tracks.append(yandex_track(model, album_id=album_id, premium=self.premium))
                else:
                    # Даже у удалённого из каталога трека сохраняем идентификатор лайка.
                    tracks.append(Track("", id=track_id, album_id=album_id, catalog="yandex"))
        return tracks

    def search(self, query: str) -> list[Track]:
        try:
            result = self.client.search(query, type_="track", nocorrect=True)
        except YandexMusicError:
            raise TransferError("Запрос поиска Яндекс Музыки завершился ошибкой.") from None
        results = result.tracks.results if result and result.tracks else []
        return [yandex_track(item, premium=self.premium) for item in (results or [])[:12]
                if getattr(item, "id", None) is not None and getattr(item, "title", None)]

    def get_tracks(self, ids: list[str]) -> dict[str, Track]:
        models = self.client.tracks(ids)
        return {str(item.id): yandex_track(item, premium=self.premium) for item in models}

    def add_like(self, track_id: str) -> None:
        try:
            ok = self.client.users_likes_tracks_add(track_id, migration_write=True)
        except YandexMusicError:
            raise TemporaryError("Результат лайка неизвестен. Нужна повторная сверка коллекции.") from None
        if not ok:
            raise TemporaryError("Яндекс не подтвердил запись лайка. Нужна повторная сверка.")
