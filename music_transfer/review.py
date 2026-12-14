from contextlib import closing
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import sqlite3

from .files import atomic_file
from .models import Candidate, Decision, Track, TransferError
from .state import decision_from_json, dump


TEMPLATE = Path(__file__).with_name("review_page.html")


def details(track: Track) -> str:
    artists = ", ".join(track.artists) or "Исполнитель не указан"
    if track.duration_ms:
        minutes, seconds = divmod(round(track.duration_ms / 1000), 60)
        duration = f"{minutes}:{seconds:02}"
    else:
        duration = "Длительность не указана"
    parts = [artists, duration]
    if track.version:
        parts.append(f"версия «{track.version}»")
    if track.album:
        parts.append(f"альбом «{track.album}»")
    return escape(" · ".join(parts))


def external_link(url: str, label: str) -> str:
    return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(label)}</a>'


def option(item: Decision, hit: Candidate) -> str:
    track = hit.track
    availability = {True: "Доступно", False: "Недоступно", None: "Доступность не подтверждена"}[track.available]
    note = escape(f"{hit.reason} · {hit.score:g}/100 · {availability} · ID {track.id or '—'}")
    return (
        '<li class="candidate">'
        f'<strong>{external_link(track.track_url, track.title or "Трек в Яндекс Музыке")}</strong>'
        f'<span>{details(track)}</span><small>{note}</small>'
        f'<label class="choice"><input type="radio" name="row-{item.row}" data-action="choose"'
        f' data-track-id="{escape(track.id or "", quote=True)}"'
        f' data-album-id="{escape(track.album_id or "", quote=True)}"'
        f' aria-label="{escape(f"Выбрать {track.label} ({details_label(track)})", quote=True)}"'
        '> Выбрать этот вариант</label></li>'
    )


def details_label(track: Track) -> str:
    return ", ".join(value for value in (track.version, track.album, track.id) if value) or "вариант из поиска"


def card(item: Decision) -> str:
    main = "".join(option(item, hit) for hit in item.candidates if hit.score >= 65)
    additional = [hit for hit in item.candidates if hit.score < 65]
    more = (
        f'<details><summary>Другие результаты поиска ({len(additional)})</summary>'
        f'<ul class="candidates">{"".join(option(item, hit) for hit in additional)}</ul></details>'
        if additional else ""
    )
    source_id = escape(item.source.id or "", quote=True)
    return (
        f'<article id="vk-{item.row}" data-row="{item.row}" data-source-id="{source_id}" class="track">'
        f'<h2><a class="position" href="#vk-{item.row}" aria-label="Строка VK {item.row}">№ {item.row}</a>'
        f'{escape(item.source.title)}</h2>'
        f'<p class="source">{details(item.source)}</p>'
        f'<p class="search">{external_link(item.source.search_url, "Поиск по треку в Яндекс Музыке")}</p>'
        '<fieldset><legend class="sr-only">Решение по строке '
        f'VK № {item.row}</legend><ul class="candidates">{main}</ul>{more}'
        f'<div class="row-actions"><label class="choice"><input type="radio" name="row-{item.row}"'
        ' data-action="skip"> Пропустить</label>'
        '<button class="reset" type="button" disabled>Сбросить выбор</button></div></fieldset></article>'
    )



def report_identity(decisions: list[Decision]) -> str:
    identity = [(item.row, item.source.id, item.source.title, item.source.artists, item.source.version,
                 [(hit.track.id, hit.track.album_id) for hit in item.candidates]) for item in decisions]
    return sha256(dump(identity).encode()).hexdigest()[:24]


def load_choices(path: Path, decisions: list[Decision]) -> dict[int, Track | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise TransferError("Не удалось прочитать файл выбора. Нужен JSON, сохранённый из отчёта.") from None
    reviewed = [item for item in decisions if item.status == "AMBIGUOUS"]
    if (not isinstance(payload, dict) or payload.get("format") != "vk-yandex-review"
            or payload.get("version") != 1 or payload.get("report_id") != report_identity(reviewed)
            or not isinstance(payload.get("choices"), list)):
        raise TransferError("Этот файл выбора относится к другому отчёту или имеет другой формат.")
    by_row = {item.row: item for item in reviewed}
    selected = {}
    for entry in payload["choices"]:
        row = entry.get("vk_row") if isinstance(entry, dict) else None
        if type(row) is not int or row not in by_row or row in selected or entry.get("vk_id") != by_row[row].source.id:
            raise TransferError("Файл содержит неизвестную или повторяющуюся строку VK.")
        if entry.get("action") == "skip":
            selected[row] = None
        elif entry.get("action") == "choose":
            match = next((hit.track for hit in by_row[row].candidates
                          if hit.track.catalog == "yandex" and hit.track.id is not None
                          and (hit.track.id, hit.track.album_id) ==
                          (entry.get("yandex_id"), entry.get("yandex_album_id"))), None)
            if match is None:
                raise TransferError(f"Вариант для строки VK № {row} отсутствует в отчёте.")
            selected[row] = match
        else:
            raise TransferError(f"В строке VK № {row} указано неподдерживаемое действие.")
    return dict(sorted(selected.items()))

def write_review(directory: Path) -> Path:
    db_path = directory / "transfer.sqlite3"
    if not db_path.is_file():
        raise TransferError("Сначала выполните предварительный анализ.")
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        records = db.execute(
            "SELECT value FROM decisions WHERE json_extract(value, '$.status')='AMBIGUOUS' ORDER BY row"
        ).fetchall()
    decisions = [decision_from_json(value) for (value,) in records]
    substitutions = {
        "@@COUNT@@": str(len(decisions)),
        "@@RESULTS@@": str(sum(len(item.candidates) for item in decisions)),
        "@@REPORT_ID@@": report_identity(decisions),
    }
    markup = TEMPLATE.read_text(encoding="utf-8")
    for marker, value in substitutions.items():
        markup = markup.replace(marker, value)
    markup = markup.replace("@@CARDS@@", "\n".join(map(card, decisions)))
    output = directory / "ambiguous_review.html"
    with atomic_file(output) as file:
        file.write(markup)
    return output
