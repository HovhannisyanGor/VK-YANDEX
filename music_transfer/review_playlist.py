from bisect import bisect_left
from hashlib import sha256

from yandex_music.utils.difference import Difference

from .match import TrackIndex
from .models import Track, TransferError
from .playlist import TITLE, read_playlist
from .state import State, dump
from .workflow import same_metadata


def plan_insertions(base: list[dict], choices: dict[int, Track | None], catalog: dict[str, Track]):
    index = TrackIndex(catalog[entry["id"]] for entry in base if entry["id"] in catalog)
    used_rows = {entry["row"] for entry in base}
    used_ids = {entry["id"] for entry in base}
    additions, omitted = [], []
    for row, choice in sorted(choices.items()):
        if choice is None:
            reason = "Отмечено «Пропустить»"
        elif row in used_rows or choice.id in used_ids:
            reason = "Трек уже в плейлисте"
        else:
            target = catalog.get(choice.id)
            if not target or target.available is not True:
                reason = "Доступность не подтверждена"
            elif not same_metadata(choice, target) or not (choice.album_id or target.album_id):
                reason = "Метаданные выбранной записи не подтверждены"
            elif (duplicate := index.check(target)):
                reason = "Дубль" if duplicate[1] else "Возможный дубль"
            else:
                additions.append({"row": row, "id": target.id, "album_id": choice.album_id or target.album_id})
                index.add(target)
                used_ids.add(target.id)
                continue
        omitted.append({"row": row, "reason": reason})
    return additions, omitted


def insert_review_choices(api, state: State, choices: dict[int, Track | None], update) -> dict:
    record = state.get("ordered_playlist")
    if not record or not record.get("verified") or record.get("title") != TITLE or state.get("uid") != api.uid:
        raise TransferError(f"Для этого аккаунта не подтверждён плейлист «{TITLE}» из переноса.")
    kind = record["kind"]
    playlist = read_playlist(api, kind)
    if playlist.title != record["title"]:
        raise TransferError("Название плейлиста изменилось. Нужна сверка перед вставкой.")

    choice_key = sha256(dump([
        (row, (track.id, track.album_id) if track else None) for row, track in choices.items()
    ]).encode()).hexdigest()
    work = state.get("playlist_review")
    if work and work["key"] != choice_key and not work.get("verified"):
        raise TransferError("Предыдущая вставка ещё не сверена. Для продолжения нужен тот же файл выбора.")

    actual = [str(track.id) for track in playlist.tracks]
    if not work or work["key"] != choice_key:
        base = record["entries"]
        if actual != [entry["id"] for entry in base]:
            raise TransferError("Состав или порядок плейлиста изменился с последней сверки.")
        track_ids = list(dict.fromkeys([*actual, *(track.id for track in choices.values() if track)]))
        catalog = {}
        for offset in range(0, len(track_ids), 80):
            catalog.update(api.get_tracks(track_ids[offset:offset + 80]))
        for decision in state.decisions():
            if decision.target and decision.target.id in actual:
                catalog.setdefault(decision.target.id, decision.target)
        additions, omitted = plan_insertions(base, choices, catalog)
        work = {"key": choice_key, "base": base, "additions": additions, "omitted": omitted,
                "liked_ids": sorted(api.liked_ids())}
        state.set("playlist_review", work)

    additions = work["additions"]
    actual_ids = set(actual)
    resumed = sum(entry["id"] in actual_ids for entry in additions)
    current = sorted([*work["base"], *additions[:resumed]], key=lambda entry: entry["row"])
    if actual != [entry["id"] for entry in current]:
        raise TransferError("Состав или порядок плейлиста отличается от плана. Вставка остановлена.")
    rows = [entry["row"] for entry in current]
    update(resumed, len(additions))
    for done, entry in enumerate(additions[resumed:], resumed + 1):
        index = bisect_left(rows, entry["row"])
        diff = Difference().add_insert(index, {"id": entry["id"], "album_id": entry["album_id"]})
        api.client.users_playlists_change(kind, diff.to_json(), revision=playlist.revision, migration_write=True)
        playlist = read_playlist(api, kind)
        rows.insert(index, entry["row"])
        current.insert(index, entry)
        if [str(track.id) for track in playlist.tracks] != [entry["id"] for entry in current]:
            raise TransferError("Яндекс вернул неожиданный состав или порядок. Дальнейшие вставки остановлены.")
        update(done, len(additions))

    current_likes = api.liked_ids()
    work["likes_unchanged"] = current_likes == set(work["liked_ids"])
    work["like_count"] = len(current_likes)
    work["verified"] = True
    record["entries"] = current
    state.set_many({"ordered_playlist": record, "playlist_review": work})
    return {**work, "url": record["url"], "track_count": len(current)}
