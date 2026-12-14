from collections import Counter
from html import escape
from pathlib import Path
from urllib.parse import quote

from .files import atomic_file, save_csv
from .models import Decision, Track
from .state import State


LABELS = {
    "ALREADY_EXISTS": "Дубликаты",
    "MATCHED": "Надёжные совпадения",
    "AMBIGUOUS": "На ручную проверку",
    "NOT_FOUND": "Не найдено",
    "UNAVAILABLE": "Недоступно",
    "ERROR": "Ошибки",
}
FILES = {
    "ALREADY_EXISTS": "duplicates.csv",
    "AMBIGUOUS": "ambiguous.csv",
    "NOT_FOUND": "not_found.csv",
    "UNAVAILABLE": "unavailable.csv",
    "ERROR": "errors.csv",
    "ADDED": "added.csv",
    "MATCHED": "matched.csv",
}
COLUMNS = [
    "row", "status", "reason", "vk_id", "vk_title", "vk_artists", "vk_version", "vk_duration_ms",
    "vk_isrc", "yandex_id", "yandex_title", "yandex_artists", "yandex_version",
    "yandex_duration_ms", "yandex_isrc", "yandex_availability", "yandex_album",
    "yandex_url", "confidence", "search_url", "candidates", "phase", "result", "transfer_note",
]


def display(track: Track) -> str:
    pieces = [track.label]
    if track.duration_ms:
        minutes, seconds = divmod(round(track.duration_ms / 1000), 60)
        pieces.append(f"{minutes}:{seconds:02}")
    if track.album:
        pieces.append(track.album)
    if track.isrc:
        pieces.append(track.isrc)
    if track.available is False:
        pieces.append("Недоступно")
    return " · ".join(pieces)


def csv_row(item: Decision, entry: tuple[str, str, str] | None) -> dict:
    target, source = item.target, item.source
    return {
        "row": item.row, "status": item.status, "reason": item.reason, "vk_id": source.id,
        "vk_title": source.title, "vk_artists": ", ".join(source.artists), "vk_version": source.version,
        "vk_duration_ms": source.duration_ms, "vk_isrc": source.isrc,
        "yandex_id": target.id if target else "", "yandex_title": target.title if target else "",
        "yandex_artists": ", ".join(target.artists) if target else "",
        "yandex_version": target.version if target else "", "yandex_duration_ms": target.duration_ms if target else "",
        "yandex_isrc": target.isrc if target else "", "yandex_availability": target.available if target else "",
        "yandex_album": target.album if target else "", "yandex_url": target.track_url if target else "",
        "confidence": item.score, "search_url": source.search_url,
        "candidates": "\n".join(f"{hit.track.id or '—'} | {hit.score:g} | {display(hit.track)} | "
                                f"{hit.reason} | {hit.track.track_url}" for hit in item.candidates),
        "phase": entry[0] if entry else "", "result": entry[1] if entry else "",
        "transfer_note": entry[2] if entry else "",
    }


def link(url: str, label: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'


def html_row(item: Decision, row: dict, status: str) -> str:
    options = "".join(
        f"<li>{link(hit.track.track_url, display(hit.track))} "
        f"<small>№ {escape(hit.track.id or '—')} · {hit.score:g} · {escape(hit.reason)}</small></li>"
        for hit in item.candidates
    )
    options = f"<details><summary>Варианты ({len(item.candidates)})</summary><ul>{options}</ul></details>" if options else ""
    target = link(item.target.track_url, display(item.target)) if item.target else "—"
    if item.target and item.target.id:
        target += f"<small>№ {escape(item.target.id)}</small>"
    score = f" · {item.score:g}" if item.score is not None else ""
    stage = {"added": "Добавлено", "duplicate": "Уже в лайках", "skipped": "Пропущено", "pending": "Требуется сверка"}
    phase = {"pilot": "Пробный перенос", "apply": "Массовый перенос"}
    detail = row["transfer_note"] or row["reason"]
    status_text = stage.get(row["result"], LABELS[item.status])
    stage_text = f"<small>{phase[row['phase']]}</small>" if row["phase"] else ""
    return (
        f'<tr data-status="{status}"><td>{item.row}</td><td>{escape(display(item.source))}'
        f'<small>{link(item.source.search_url, "Поиск в Яндекс Музыке")}</small></td>'
        f'<td>{target}{options}</td><td><strong>{status_text}{score}</strong>{stage_text}'
        f'<small>{escape(detail)}</small></td></tr>'
    )


def write_report(directory: Path, state: State, expected: int) -> Path:
    journal = state.journal()
    decisions = state.decisions()
    rows = {key: [] for key in FILES}
    table = []
    summary = Counter()
    for item in decisions:
        entry = journal.get(item.row)
        row = csv_row(item, entry)
        status = item.status
        if entry:
            status = {"added": "ADDED", "duplicate": "ALREADY_EXISTS", "pending": "ERROR",
                      "skipped": "UNAVAILABLE" if "Доступность" in entry[2] else "AMBIGUOUS"}[entry[1]]
        rows[status].append({**row, "status": status})
        summary[status] += 1
        table.append(html_row(item, row, status))
    for status, filename in FILES.items():
        save_csv(directory / filename, COLUMNS, rows[status])
    verification = state.get("verification")
    before = len(state.before())
    pilot = sum(phase == "pilot" and status == "added" for phase, status, _ in journal.values())
    cards = {"Треки VK": expected, "Лайки до переноса": before}
    if verification:
        cards["Лайки при последней сверке"] = verification["after"]
    cards.update({title: summary[key] for key, title in LABELS.items()})
    cards["Добавлено"] = summary["ADDED"]
    tiles = "".join(f'<div><b>{value}</b><span>{escape(title)}</span></div>' for title, value in cards.items())
    file_names = ["vk_tracks.csv", "yandex_tracks_before.csv", *FILES.values(), "yandex_tracks_after.csv"]
    downloads = " · ".join(link(quote(name), name) for name in file_names if (directory / name).exists())
    status_text = (f"Проверено {len(decisions)} из {expected} треков. "
                   f"Пробный перенос: {pilot} {'· сверка выполнена' if state.get('pilot_verified') else ''}.")
    if verification:
        missing = verification["missing_before"] + verification["missing_added"]
        if missing:
            status_text += " Отсутствуют при сверке, ID: " + ", ".join(missing) + "."
        else:
            status_text += " Исходные и подтверждённые добавленные лайки найдены."
        if verification.get("apply_count"):
            if verification["apply_order"]:
                status_text += f" Порядок {verification['apply_count']} треков массового этапа совпадает с VK."
            else:
                status_text += " Порядок треков массового этапа при сверке отличается от VK."
            status_text += " Строки отчёта следуют списку VK."
    filters = '<option value="">Все строки</option>' + "".join(
        f'<option value="{code}">{label}</option>' for code, label in {**LABELS, "ADDED": "Добавлено"}.items()
    )
    path = directory / "report.html"
    with atomic_file(path) as output:
        output.write(f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>VK → Яндекс Музыка</title>
<style>
:root {{color-scheme:light; font:16px/1.5 system-ui,sans-serif; color:#172331; background:#f6f7f9}}
body {{max-width:1260px; margin:0 auto; padding:24px}}
h1 {{font-size:clamp(1.7rem,4vw,2.7rem); margin:0}}
p {{margin:8px 0 20px}}
.cards {{display:grid; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); gap:10px; margin:18px 0}}
.cards div {{background:#fff; border:1px solid #dfe4ea; border-radius:12px; padding:12px 14px}}
.cards b {{display:block; font-size:1.55rem}} .cards span, small {{color:#43566c}}
nav {{font-size:.875rem; overflow-wrap:anywhere; margin:18px 0}}
label {{display:inline-flex; gap:8px; align-items:center; flex-wrap:wrap; margin:6px 12px 12px 0}}
input,select {{font:inherit; border:1px solid #bec9d5; border-radius:6px; background:white; padding:4px 8px}}
.table {{overflow-x:auto; background:#fff; border:1px solid #dfe4ea; border-radius:12px}}
table {{border-collapse:collapse; width:100%; min-width:640px}}
th,td {{padding:10px 12px; text-align:left; vertical-align:top; border-bottom:1px solid #e8edf2}}
th {{background:#e8eef5}}
small {{display:block; max-width:32em; margin-top:3px; line-height:1.4}}
a {{color:#13498b}} summary {{cursor:pointer}} ul {{margin:8px 0; padding-left:18px}}
</style></head>
<body><main><h1>VK → Яндекс Музыка</h1><p>{escape(status_text)}</p>
<section class="cards" aria-label="Итоги">{tiles}</section><nav aria-label="CSV">{downloads}</nav>
<label>Статус <select id="status">{filters}</select></label>
<label>Поиск по отчёту <input id="query" type="search"></label>
<div class="table"><table><thead><tr><th>№</th><th>VK Музыка</th><th>Яндекс Музыка</th><th>Результат</th></tr></thead>
<tbody>{''.join(table)}</tbody></table></div></main>
<script>
const statusFilter = document.getElementById('status');
const query = document.getElementById('query');
const rows = Array.from(document.querySelectorAll('tbody tr'));
function filterRows() {{
    const text = query.value.toLocaleLowerCase().trim();
    for (const row of rows) {{
        row.hidden = (statusFilter.value && row.dataset.status !== statusFilter.value)
            || (text && !row.textContent.toLocaleLowerCase().includes(text));
    }}
}}
statusFilter.addEventListener('change', filterRows);
query.addEventListener('input', filterRows);
</script></body></html>""")
    return path
