import csv
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, fields
from pathlib import Path
from tempfile import NamedTemporaryFile

from .models import Track, TransferError


@contextmanager
def atomic_file(path: Path, encoding="utf-8"):
    stream = NamedTemporaryFile("w", dir=path.parent, encoding=encoding, newline="", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            yield stream
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def save_json(path: Path, value) -> None:
    with atomic_file(path) as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write("\n")


def save_csv(path: Path, columns: list[str], rows) -> None:
    with atomic_file(path, encoding="utf-8-sig") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            # При открытии в табличном редакторе текст песни остаётся текстом.
            safe = {key: ("'" + value if isinstance(value, str) and
                          value.lstrip().startswith(("=", "+", "-", "@")) else value)
                    for key, value in row.items()}
            writer.writerow(safe)


def snapshot(directory: Path, name: str, tracks: list[Track]) -> None:
    rows = [asdict(track) for track in tracks]
    save_json(directory / f"{name}.json", rows)
    csv_rows = ({**row, "artists": ", ".join(row["artists"])} for row in rows)
    save_csv(directory / f"{name}.csv", [item.name for item in fields(Track)], csv_rows)


def duration_ms(value) -> int | None:
    if value in ("", None):
        return None
    if isinstance(value, str) and re.fullmatch(r"\d+(?::[0-5]\d){1,2}", value):
        seconds = 0
        for part in value.split(":"):
            seconds = seconds * 60 + int(part)
        return seconds * 1000 or None
    if isinstance(value, bool):
        raise ValueError("Invalid duration")
    return max(0, round(float(value))) or None


def normalize_isrc(value) -> str | None:
    normalized = re.sub(r"[\s-]", "", str(value or "")).upper()
    return normalized if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", normalized) else None


def track_from_dict(row: dict) -> Track:
    return Track(**{**row, "artists": tuple(row.get("artists", ())) })


def source_track(row: dict) -> Track:
    title = str(row.get("title") or row.get("название") or "").strip()
    if not title:
        raise ValueError("Missing title")
    artists = row.get("artists") or row.get("artist") or row.get("performer") or row.get("исполнитель") or ""
    if isinstance(artists, str):
        artists = (artists,)
    if not isinstance(artists, (list, tuple)) or not all(isinstance(item, str) for item in artists):
        raise ValueError("Invalid artists")
    raw_duration = row.get("duration_ms")
    if raw_duration in ("", None):
        seconds = row.get("duration") or row.get("duration_sec") or row.get("длительность")
        raw_duration = seconds if not seconds or ":" in str(seconds) else float(seconds) * 1000
    source_id = row.get("id") or row.get("source_id") or row.get("track_id")
    return Track(title=title, artists=tuple(artist.strip() for artist in artists if artist.strip()),
                 id=str(source_id).strip() if source_id else None, duration_ms=duration_ms(raw_duration),
                 version=str(row.get("version") or "").strip(), isrc=normalize_isrc(row.get("isrc")))


def import_vk(path: Path) -> list[Track]:
    suffix = path.suffix.casefold()
    try:
        content = path.read_text(encoding="utf-8-sig")
        if suffix == ".json":
            rows = json.loads(content)
            if isinstance(rows, dict):
                if rows.get("complete") is False:
                    raise TransferError("В JSON отмечено, что выгрузка VK неполная.")
                rows = rows["tracks"]
            if not isinstance(rows, list):
                raise ValueError("Missing list")
        elif suffix == ".csv":
            dialect = csv.Sniffer().sniff(content[:4096], delimiters=",;\t")
            rows = [{key.strip().casefold(): value for key, value in row.items() if key}
                    for row in csv.DictReader(content.splitlines(keepends=True), dialect=dialect)]
        elif suffix == ".txt":
            rows = []
            for line_number, line in enumerate(content.splitlines(), 1):
                if not line.strip():
                    continue
                pair = re.split(r"\s[-–—]\s", line.strip(), maxsplit=1)
                if len(pair) != 2 or not all(item.strip() for item in pair):
                    raise TransferError(f"В строке {line_number} TXT ожидается «Исполнитель — Название».")
                rows.append(dict(artist=pair[0], title=pair[1]))
        else:
            raise TransferError("Для импорта нужен локальный файл TXT, CSV или JSON.")
    except (OSError, UnicodeError, csv.Error, KeyError, ValueError):
        raise TransferError("Не удалось прочитать файл VK. Проверьте кодировку UTF-8 и формат.") from None

    tracks = []
    for number, row in enumerate(rows, 1):
        try:
            tracks.append(source_track(row))
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise TransferError(f"Проверьте название, исполнителей и длительность строки {number}.") from None
    return tracks


def validate_count(directory: Path, tracks: list[Track], expected: int) -> None:
    if len(tracks) != expected:
        snapshot(directory, "vk_tracks_partial", tracks)
        raise TransferError(
            f"VK: получено {len(tracks)} из {expected}. Частичная выгрузка сохранена. "
            "Проверьте счётчик раздела «Мои треки», фильтры, конец списка и сообщения VK о загрузке."
        )
