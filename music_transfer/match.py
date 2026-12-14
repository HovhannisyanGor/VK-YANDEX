import re
import unicodedata
from collections import defaultdict
from functools import lru_cache

from rapidfuzz.fuzz import ratio

from .models import Candidate, Decision, Track


FEATURE = re.compile(r"(?<!\w)(?:feat(?:uring)?|ft)\.?\s+", re.IGNORECASE)
ARTIST_SEPARATOR = re.compile(r"\s*(?:[,;]|\s[&×+]\s|\s+[xх]\s+)\s*", re.IGNORECASE)
VERSIONS = {
    "remix": r"remix(?:ed)?|ремикс",
    "live": r"live|concert|in concert|концерт(?:ная версия)?|лайв",
    "acoustic": r"acoustic(?: version)?|акустик\w*",
    "instrumental": r"instrumental(?: version)?|инструментал\w*",
    "slowed": r"slowed|slow(?:ed)?\s*(?:and|&)\s*reverb|замедлен\w*",
    "sped up": r"sped\s*up|speed\s*up|nightcore|ускорен\w*",
    "radio edit": r"radio\s*(?:edit|version|mix)|радиоверсия",
    "extended": r"extended(?:\s+(?:mix|edit|version))?",
    "cover": r"cover(?: version)?|кавер",
    "clean": r"clean(?: version| edit)?|censored|explicit|uncensored",
    "remastered": r"re\s*master(?:ed)?|ремастер\w*",
    "mix": r"alternate\s+mix|club\s+mix|dub\s+mix|\bmix\b",
    "edit": r"edit|re\s*record(?:ed|ing)|rerecord(?:ed|ing)|demo|демо|karaoke|караоке|mono|stereo|reprise",
}
VERSION_PATTERNS = {
    tag: re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE) for tag, pattern in VERSIONS.items()
}
QUOTES = str.maketrans("", "", "'’‘ʼ\"«»„“”")
DASHES = str.maketrans({ch: "-" for ch in "–—−‑‐‒"})
ORIGINAL = {"original", "original version", "original mix", "album version", "album mix", "studio version"}


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    text = text.translate(DASHES).translate(QUOTES)
    return " ".join(re.sub(r"[^\w]+|_", " ", text).split())


def split_artists(text: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in ARTIST_SEPARATOR.split(FEATURE.sub(", ", text)) if part.strip())


def version_tags(text: str) -> frozenset[str]:
    normalized = normalize(text)
    tags = {tag for tag, pattern in VERSION_PATTERNS.items() if pattern.search(normalized)}
    if tags & {"remix", "radio edit", "extended"}:
        tags.discard("mix")
        if "radio edit" in tags:
            tags.discard("edit")
    return frozenset(tags)


def canonical_version(text: str) -> str:
    normalized = normalize(text)
    if normalized in ORIGINAL:
        return ""
    aliases = {
        "remix": {"remix", "remixed", "ремикс"},
        "live": {"live", "live version", "concert", "лайв", "концертная версия"},
        "acoustic": {"acoustic", "acoustic version", "акустическая версия", "акустика"},
        "instrumental": {"instrumental", "instrumental version", "инструментал"},
        "cover": {"cover", "cover version", "кавер"},
        "radio edit": {"radio edit", "radio version", "радиоверсия"},
        "extended": {"extended", "extended mix", "extended version"},
        "remastered": {"remaster", "remastered", "ремастер"},
        "slowed": {"slowed", "slowed version"},
        "sped up": {"sped up", "sped up version", "speed up"},
    }
    for key, values in aliases.items():
        if normalized in values:
            return key
    return normalized


@lru_cache(maxsize=16000)
def signature(track: Track) -> tuple[str, tuple[str, ...], tuple[str, ...], frozenset[str]]:
    title = unicodedata.normalize("NFKC", track.title).translate(DASHES).strip()
    artists = list(track.artists)
    version = [track.version]
    feature = FEATURE.search(title)
    if feature and feature.start() > 0:
        featured = title[feature.end():]
        # Оставляем суффикс версии у названия: Song (feat. X) [Live].
        if title[:feature.start()].rstrip().endswith(("(", "[")):
            end = re.search(r"[)\]]", featured)
            if end:
                artists.extend(split_artists(featured[:end.start()]))
                title = title[:feature.start()].rstrip()[:-1] + featured[end.end():]
        else:
            end = re.search(r"\s+-\s+|\s*[([]", featured)
            artists.extend(split_artists(featured[:end.start()] if end else featured))
            title = title[:feature.start()] + (featured[end.start():] if end else "")

    def cut_version(match: re.Match[str]) -> str:
        part = match.group(1)
        if version_tags(part) or normalize(part) in ORIGINAL:
            version.append(part)
            return " "
        return match.group()

    title = re.sub(r"[([]([^()\[\]]+)[)\]]", cut_version, title)
    pieces = re.split(r"\s+-\s+", title)
    while len(pieces) > 1 and (version_tags(pieces[-1]) or normalize(pieces[-1]) in ORIGINAL):
        version.append(pieces.pop())
    base = normalize(" - ".join(pieces))
    canonical = tuple(sorted({name for piece in version if (name := canonical_version(piece))}))
    # Маркер без скобок оставляем частью названия и применяем как защиту от подмены.
    bare_tag = re.search(
        r"\b(?:remix|remastered|live|acoustic|instrumental|cover|slowed|sped up|radio edit|extended mix|"
        r"ремикс|лайв|кавер)$", base
    )
    tags = version_tags(" ".join(version + ([bare_tag.group()] if bare_tag else [])))
    names = tuple(sorted({name for artist in artists for part in split_artists(artist)
                          if (name := normalize(part))}))
    return base, names, canonical, tags


def search_queries(track: Track) -> tuple[str, ...]:
    title, artists, _, _ = signature(track)
    full = " ".join((*track.artists, track.title, track.version)).strip()
    simplified = " ".join((title, *artists)).strip()
    if normalize(full) == normalize(simplified) or not simplified:
        return (full,)
    return full, simplified


def compare(source: Track, target: Track) -> tuple[float, bool, str]:
    left_title, left_artists, left_version, left_tags = signature(source)
    right_title, right_artists, right_version, right_tags = signature(target)
    if source.catalog == target.catalog and source.id and source.id == target.id:
        return 100, True, "Один идентификатор в каталоге"
    if not left_title or not right_title or not left_artists or not right_artists:
        return 0, False, "Не хватает названия или исполнителей"
    title_score = ratio(left_title, right_title)
    artist_score = ratio(" / ".join(left_artists), " / ".join(right_artists))
    close = title_score >= 78 and artist_score >= 67
    if left_tags != right_tags:
        return (46 if close else 0), False, "Разные типы версий"
    if left_version != right_version:
        # Неизвестные уточнения и имена ремиксеров требуют ручной проверки.
        return (85 if close else 0), False, "Уточнение версии отличается"
    delta = (abs(source.duration_ms - target.duration_ms)
             if source.duration_ms and target.duration_ms else None)
    if source.isrc and target.isrc and source.isrc == target.isrc and (delta is None or delta <= 5000):
        if title_score >= 78 and artist_score >= 75:
            return 100, True, "Совпадает ISRC"
    if not close:
        return 0, False, "Название или исполнители отличаются"
    if delta is not None and delta > 6000:
        return 72, False, f"Длительность отличается на {delta / 1000:.1f} с"
    if source.isrc and target.isrc and source.isrc != target.isrc:
        return 87, False, "Разные ISRC"
    exact = left_title == right_title and left_artists == right_artists
    if exact:
        if delta is None:
            return 94, False, "Совпали название и исполнители, требуется сверка длительности"
        if delta <= 3500:
            return 99, True, f"Совпали название и исполнители, разница {delta / 1000:.1f} с"
        return 90, False, f"Пограничная разница длительности {delta / 1000:.1f} с"
    score = 0.62 * title_score + 0.38 * artist_score
    same_numbers = re.findall(r"\d+", left_title) == re.findall(r"\d+", right_title)
    if (left_artists == right_artists and len(left_title) >= 12 and len(right_title) >= 12
            and same_numbers and title_score >= 96 and delta is not None and delta <= 1500):
        return min(score, 97), True, "Очень близкие названия, те же исполнители и длительность"
    return min(score, 93), False, "Нечёткое совпадение"


class TrackIndex:
    def __init__(self, tracks=()):
        self.ids = {}
        self.titles = defaultdict(list)
        self.isrcs = defaultdict(list)
        self.artists = defaultdict(list)
        for track in tracks:
            self.add(track)

    def add(self, track: Track) -> None:
        if track.id:
            self.ids[track.catalog, track.id] = track
        title, artists, _, _ = signature(track)
        if track.isrc:
            self.isrcs[track.isrc].append(track)
        if title:
            self.titles[title].append(track)
        if artists:
            self.artists[artists].append(track)

    def check(self, track: Track) -> tuple[Candidate, bool] | None:
        direct = self.ids.get((track.catalog, track.id))
        if direct:
            return Candidate(direct, 100, "Один идентификатор в каталоге"), True
        title, artists, _, _ = signature(track)
        pool = dict.fromkeys((*self.titles.get(title, []), *self.artists.get(artists, []),
                              *self.isrcs.get(track.isrc, [])))
        best = None
        for other in pool:
            score, reliable, reason = compare(track, other)
            if score >= 86 and (best is None or (reliable, score) > (best[1], best[0].score)):
                best = Candidate(other, score, reason), reliable
        return best


def decide(row: int, source: Track, results: list[Track], existing: TrackIndex) -> Decision:
    ranked = [(Candidate(track, round(score, 1), reason), reliable)
              for track in results for score, reliable, reason in [compare(source, track)]]
    ranked.sort(key=lambda hit: (hit[1], hit[0].score, hit[0].track.available is True), reverse=True)
    candidates = [candidate for candidate, _ in ranked[:8]]
    duplicate = existing.check(source)
    if duplicate and duplicate[1]:
        hit = duplicate[0]
        return Decision(row, source, "ALREADY_EXISTS", hit.reason, hit.track, hit.score, candidates)
    strong = [hit for hit, reliable in ranked if reliable]
    # Найденная запись может уже быть в лайках под другим альбомным релизом.
    for hit in strong:
        liked = existing.check(hit.track)
        if liked and liked[1]:
            return Decision(row, source, "ALREADY_EXISTS", liked[0].reason,
                            liked[0].track, hit.score, candidates)
    playable = [hit for hit in strong if hit.track.available is True]
    if playable:
        best = playable[0]
        competing = [hit for hit, reliable in ranked
                     if hit.track.available is True and hit.track.id != best.track.id
                     and (reliable or hit.score >= best.score - 7)
                     and not compare(best.track, hit.track)[1]]
        possible_duplicate = duplicate or existing.check(best.track)
        if not competing and not possible_duplicate:
            return Decision(row, source, "MATCHED", best.reason, best.track, best.score, candidates)
    if strong and all(hit.track.available is False for hit in strong):
        best = strong[0]
        return Decision(row, source, "UNAVAILABLE", "Подходящая запись недоступна",
                        best.track, best.score, candidates)
    if duplicate and duplicate[0] not in candidates:
        candidates.insert(0, duplicate[0])
    if (strong or duplicate or any(hit.score >= 65 for hit in candidates)):
        return Decision(row, source, "AMBIGUOUS", "Нужна сверка записи, версии или возможного дубля",
                        candidates=candidates)
    return Decision(row, source, "NOT_FOUND", "Подходящая запись не найдена в результатах поиска",
                    candidates=candidates)
