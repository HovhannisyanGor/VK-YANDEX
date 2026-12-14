from pathlib import Path

import pytest
import requests
from playwright.sync_api import sync_playwright
from yandex_music import Client, Track as Model

from music_transfer.models import ServiceStop, TemporaryError
from music_transfer.vk import DOM, harvest
from music_transfer.yandex import MusicRequest, retry_after, yandex_track


def test_transport_retries_reads_and_persists_retry_after(tmp_path, monkeypatch):
    sleeps = []
    statuses = iter([503, 200, 429])
    monkeypatch.setattr("music_transfer.yandex.time.sleep", sleeps.append)

    def fake(*args, **kwargs):
        response = requests.Response()
        response.status_code = next(statuses)
        response.headers = {"Retry-After": "240"}
        response._content = b'{"result":"ok"}'
        return response

    monkeypatch.setattr(requests, "request", fake)
    transport = MusicRequest(tmp_path, interval=0)
    Client(request=transport)
    assert transport.get("https://api.music.yandex.net/test") == "ok"
    assert 1 in sleeps
    with pytest.raises(ServiceStop, match="429"):
        transport.get("https://api.music.yandex.net/test")
    with pytest.raises(ServiceStop, match="ограничил частоту"):
        MusicRequest(tmp_path, interval=0).get("https://api.music.yandex.net/test")
    assert retry_after("Thu, 01 Jan 1970 00:01:00 GMT", now=30) == 30


def test_transport_does_not_repeat_an_uncertain_write(tmp_path, monkeypatch):
    calls = []

    def lost(*args, **kwargs):
        calls.append(args)
        raise requests.Timeout

    monkeypatch.setattr(requests, "request", lost)
    transport = MusicRequest(tmp_path, interval=0)
    with pytest.raises(TemporaryError):
        transport.post("https://api.music.yandex.net/test", migration_write=True)
    assert len(calls) == 1


def test_actual_yandex_model_conversion():
    model = Model.de_json({"id": "42", "title": "Title", "available": True,
                           "duration_ms": 180000, "isrc": "US-GGR-26-12345",
                           "artists": [{"id": 8, "name": "Artist"}]}, None)
    clean = yandex_track(model)
    assert (clean.title, clean.artists, clean.duration_ms, clean.isrc, clean.available) == (
        "Title", ("Artist",), 180000, "USGGR2612345", True
    )


def test_vk_harvests_virtualized_rows(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    if (root / ".browsers").exists():
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(root / ".browsers"))
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Для браузерного теста установите Chromium")
        with playwright.chromium.launch(channel="chromium", headless=True) as browser:
            page = browser.new_page()
            page.set_content("""<div id="box" style="height:140px;overflow:auto;position:relative">
              <div class="audio_page__audio_rows" style="height:1200px;position:relative"></div>
            </div><aside><div class="audio_row" data-audio-id="99">
              <div class="audio_row__title_inner">Не из коллекции</div></div></aside>""")
            page.evaluate("""() => {
                const box = document.querySelector('#box');
                const list = box.firstElementChild;
                function render() {
                    const start = Math.floor(box.scrollTop / 40);
                    list.innerHTML = '';
                    for (let i = start; i < Math.min(30, start + 5); i++) {
                        const row = document.createElement('div');
                        row.setAttribute('data-audio-id', '1_' + i);
                        row.setAttribute('data-testentitytag', 'audio');
                        row.style.cssText = 'height:40px;position:absolute;top:' + (i*40) + 'px';
                        row.innerHTML = '<div class="MusicTrackRow_Title">Title ' + i + '</div>'
                           + '<span class="MusicTrackRow_Authors">Artist</span>'
                           + '<span class="MusicTrackRow_Duration">3:20</span>';
                        list.appendChild(row);
                    }
                }
                box.addEventListener('scroll', render);
                render();
            }""")
            assert page.evaluate(DOM, {"action": "choose", "auto": True})
            tracks, diagnostics = harvest(page, 30, dwell_ms=65, settle_seconds=.2, timeout_seconds=6)
            page.set_content("""<section><span>Моя музыка</span><div data-audio-id="99"
                data-testentitytag="audio"><a href="https://vk.ru/audio1_99">Витрина</a></div></section>
                <section><span>Треки</span>
                <div data-audio-id="1_0" data-testentitytag="audio">
                    <a href="https://vk.ru/audio1_0">Первая песня</a>
                    <a href="https://vk.ru/artist/1">Исполнитель</a>
                    <span class="vkuiTypography__host">3:20</span>
                </div>
                <div data-audio-id="1_1" data-testentitytag="audio">
                    <a href="https://vk.ru/audio1_1">Вторая песня</a>
                    <a href="https://vk.ru/artist/2">Другой исполнитель</a>
                </div></section>""")
            assert page.evaluate(DOM, {"action": "find_collection"})
            assert page.evaluate(DOM, {"action": "choose", "auto": True})
            modern = page.evaluate(DOM, {"action": "read"})["rows"]
            assert [(row["id"], row["title"], row["artists"], row["duration"]) for row in modern] == [
                ("1_0", "Первая песня", ["Исполнитель"], "3:20"),
                ("1_1", "Вторая песня", ["Другой исполнитель"], ""),
            ]
    assert [track.id for track in tracks] == [f"1_{number}" for number in range(30)]
    assert diagnostics["settled"]
    assert tracks[-1].duration_ms == 200000
