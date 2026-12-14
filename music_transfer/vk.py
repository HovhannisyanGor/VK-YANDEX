import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import TimeoutError as BrowserTimeout

from .browser import browser_profile
from .files import save_json, snapshot, source_track
from .models import ServiceStop, Track, TransferError


DOM = Path(__file__).with_name("vk_dom.js").read_text()
VK_URL = "https://vk.com/audio"
CHALLENGE = re.compile(r"captcha|blocked|sorry|challenge", re.IGNORECASE)


def music_host(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return host in {"vk.com", "vk.ru", "music.vk.com", "music.vk.ru", "m.vk.com", "m.vk.ru"}


def open_collection(page, check, console, expected: int) -> bool:
    my_music = re.compile(r"^\s*Моя музыка\s*$", re.IGNORECASE)
    my_tracks = re.compile(r"^\s*Мои (?:треки|аудиозаписи)(?:\s*\d[\d\s]*)?\s*$", re.IGNORECASE)
    controls = page.locator("a, button, [role=tab], [role=button]")
    deadline = time.monotonic() + 1200
    tried_music = False
    while time.monotonic() < deadline:
        check()
        if music_host(page.url):
            current = urlparse(page.url)
            own_audio = re.fullmatch(r"/audios-?\d+/?", current.path)
            if own_audio and parse_qs(current.query).get("section") == ["all"]:
                if page.evaluate(DOM, {"action": "find_collection"}):
                    check()
                    return True
            if not tried_music and not own_audio:
                links = page.locator("a[href][role=tab]").filter(has_text=my_music).filter(visible=True)
                if links.count() == 1:
                    url = links.evaluate("(a) => a.href")
                    personal = urlparse(url)
                    if (music_host(url) and personal.scheme == "https"
                            and re.fullmatch(r"/audios-?\d+/?", personal.path)):
                        tried_music = True
                        page.goto(url, wait_until="domcontentloaded", timeout=35000)
                        continue
            full = controls.filter(has_text=my_tracks).filter(visible=True)
            if full.count() == 1:
                try:
                    full.click(timeout=2000)
                    page.wait_for_timeout(1200)
                    check()
                    return True
                except BrowserTimeout:
                    pass
            tab = controls.filter(has_text=my_music).filter(visible=True)
            if not tried_music and tab.count() == 1:
                try:
                    tab.click(timeout=2000)
                    tried_music = True
                    page.wait_for_timeout(1000)
                    continue
                except BrowserTimeout:
                    pass
            heading = page.get_by_text(my_tracks).filter(visible=True)
            # У заголовка блока может быть отдельная кнопка «Показать все».
            if heading.count() == 1:
                section = heading.locator("xpath=../..")
                show_all = section.get_by_text(re.compile(r"^\s*(Показать все|Все треки|Смотреть все)\s*$",
                                                            re.IGNORECASE)).filter(visible=True)
                if show_all.count() == 1:
                    try:
                        show_all.click(timeout=2000)
                        page.wait_for_timeout(1200)
                        check()
                        return True
                    except BrowserTimeout:
                        pass
                # Если заголовок содержит ожидаемый счётчик, пользователь может указать строку.
                if str(expected) in heading.inner_text(timeout=2000):
                    break
            if tried_music and page.locator('.audio_page__audio_rows:visible').count() == 1:
                break
        page.wait_for_timeout(750)
    else:
        raise TransferError("Вход в VK или открытие «Моих треков» не подтверждены за 20 минут.")
    console.print("Если VK показывает несколько списков, щёлкните любую строку в полном списке «Мои треки».")
    return False


def harvest(page, expected: int, check=lambda: None, progress=lambda count: None,
            dwell_ms=450, settle_seconds=30, timeout_seconds=1800) -> tuple[list[Track], dict]:
    by_key = {}
    malformed = set()
    idle = time.monotonic()
    deadline = idle + timeout_seconds
    last_position = None
    near_end = False
    while time.monotonic() < deadline:
        check()
        state = page.evaluate(DOM, {"action": "read"})
        if state.get("detached"):
            raise TransferError("VK заменил контейнер треков. Откройте полный список и повторите выгрузку.")
        if state.get("waiting"):
            page.wait_for_timeout(dwell_ms)
            continue
        new = False
        for entry in state["rows"]:
            key = ((entry["id"], entry["entry"]) if entry["entry"] else entry["id"]) or (
                entry["title"], tuple(entry["artists"]), entry["duration"], entry["version"]
            )
            if not entry["title"]:
                if entry["id"] or entry["entry"]:
                    malformed.add(key)
                continue
            if key not in by_key:
                new = True
            try:
                track = source_track(entry)
            except ValueError:
                track = source_track({**entry, "duration": None})
            previous = by_key.get(key)
            if previous is None or sum(bool(x) for x in (track.artists, track.duration_ms, track.version)) >= sum(
                bool(x) for x in (previous.artists, previous.duration_ms, previous.version)
            ):
                by_key[key] = track
            malformed.discard(key)
        if new:
            progress(len(by_key))
        position = (state["top"], state["end"])
        if new or position != last_position:
            idle = time.monotonic()
        last_position = position
        near_end = state["top"] >= state["end"] - 4
        if near_end and not state["busy"] and time.monotonic() - idle >= settle_seconds:
            break
        if not near_end:
            page.evaluate(DOM, {"action": "scroll", "amount": max(35, int(state["view"] * 0.60))})
        page.wait_for_timeout(dwell_ms)
    return list(by_key.values()), {
        "expected": expected, "captured": len(by_key), "reached_bottom": near_end,
        "unreadable_rows": len(malformed), "settled": near_end and time.monotonic() - idle >= settle_seconds,
        "missing_artist": sum(not track.artists for track in by_key.values()),
        "missing_duration": sum(not track.duration_ms for track in by_key.values()),
        "missing_id": sum(not track.id for track in by_key.values()),
    }


def export_vk(directory: Path, expected: int, console, progress) -> list[Track]:
    with browser_profile(directory / "auth" / "vk-profile") as browser:
        browser.route("**/*", lambda route: route.abort() if route.request.resource_type == "media"
                      or re.search(r"\.(?:mp3|m4a|aac|ogg|flac|m3u8)(?:[?#]|$)", route.request.url, re.I)
                      else route.continue_())
        page = browser.pages[0] if browser.pages else browser.new_page()
        failures = []

        def observe(response):
            if (music_host(response.url) and response.request.resource_type in {"document", "xhr", "fetch"}
                    and response.status in {403, 418, 429, 451}):
                failures.append(response.status)

        page.on("response", observe)

        def check():
            if failures:
                raise ServiceStop(f"VK вернул HTTP {failures[0]}. Экспорт остановлен.")
            if CHALLENGE.search(urlparse(page.url).path):
                # Сайт может показать CAPTCHA при ручном входе. Её проходит пользователь.
                return
            if page.is_closed():
                raise TransferError("Окно VK закрыто.")

        page.goto(VK_URL, wait_until="domcontentloaded", timeout=35000)
        check()
        console.print("VK открыт в отдельном Chromium. Войдите в свой аккаунт в этом окне.")
        auto = open_collection(page, check, console, expected)
        chosen = page.evaluate(DOM, {"action": "choose", "auto": auto})
        if chosen:
            console.print("Полный раздел VK найден. Собираю строки при прокрутке.")
        tracks, diagnostic = harvest(page, expected, check, progress)
    save_json(directory / "vk_diagnostics.json", diagnostic)
    if len(tracks) != expected or not diagnostic["settled"] or diagnostic["unreadable_rows"]:
        snapshot(directory, "vk_tracks_partial", tracks)
        raise TransferError(
            f"VK: получено {len(tracks)} из {expected}, строк с ошибкой: {diagnostic['unreadable_rows']}. "
            "Для диагностики сохранены vk_tracks_partial.* и vk_diagnostics.json. "
            "Сверьте счётчик «Моих треков», выбранный список и наличие следующей страницы."
        )
    return tracks
