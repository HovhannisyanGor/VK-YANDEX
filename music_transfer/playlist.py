from urllib.parse import quote

from yandex_music.utils.difference import Difference

from .match import TrackIndex
from .models import TransferError
from .workflow import same_metadata


TITLE = "VK Музыка — порядок VK"


def playlist_entries(decisions, catalog) -> list[dict]:
    index = TrackIndex()
    entries = []
    for item in decisions:
        if item.status not in {"MATCHED", "ALREADY_EXISTS"} or not item.target:
            continue
        track = catalog.get(item.target.id)
        if (not track or track.available is not True or not track.album_id
                or not same_metadata(item.target, track) or index.check(track)):
            continue
        entries.append({"row": item.row, "id": track.id, "album_id": track.album_id})
        index.add(track)
    return entries


def available_title(playlists) -> str:
    titles = {playlist.title for playlist in playlists}
    title, suffix = TITLE, 2
    while title in titles:
        title = f"{TITLE} ({suffix})"
        suffix += 1
    return title


def read_playlist(api, kind):
    playlist = api.client.users_playlists(kind)
    if playlist is None or playlist.kind != kind or playlist.visibility != "private":
        raise TransferError("Яндекс не подтвердил созданный приватный плейлист.")
    owner = playlist.uid or getattr(playlist.owner, "uid", None)
    if owner is not None and str(owner) != api.uid:
        raise TransferError("Владелец плейлиста не совпадает с текущим аккаунтом.")
    if playlist.revision is None or len(playlist.tracks) != playlist.track_count:
        raise TransferError("Яндекс не вернул полную копию плейлиста для проверки позиций.")
    return playlist


def create_ordered_playlist(api, state, update) -> dict:
    if not state.get("planned") or state.get("uid") != api.uid:
        raise TransferError("Для создания плейлиста нужен завершённый план этого аккаунта.")

    record = state.get("ordered_playlist")
    if record is None:
        collection = api.collection()
        catalog = {track.id: track for track in collection}
        decisions = state.decisions()
        requested = dict.fromkeys(item.target.id for item in decisions
                                  if item.status in {"MATCHED", "ALREADY_EXISTS"} and item.target)
        missing = [track_id for track_id in requested if track_id not in catalog or not catalog[track_id].album_id]
        for offset in range(0, len(missing), 80):
            catalog.update(api.get_tracks(missing[offset:offset + 80]))
        entries = playlist_entries(decisions, catalog)
        if not entries:
            raise TransferError("В плане нет доступных надёжных треков для плейлиста.")
        record = {
            "title": available_title(api.client.users_playlists_list()),
            "entries": entries,
            "liked_ids": sorted(track.id for track in collection),
        }
        state.set("ordered_playlist", record)
    if "kind" not in record:
        if record.get("create_sent"):
            matches = [playlist for playlist in api.client.users_playlists_list()
                       if playlist.title == record["title"] and playlist.visibility == "private"]
            if len(matches) != 1:
                raise TransferError("Результат создания ещё не подтверждён. Повторный запрос создания остановлен.")
            created = matches[0]
        else:
            record["create_sent"] = True
            state.set("ordered_playlist", record)
            created = api.client.users_playlists_create(record["title"], visibility="private",
                                                        migration_write=True)
        if created is None or created.kind is None or created.kind <= 0:
            raise TransferError("Яндекс не подтвердил создание плейлиста. Повторите команду для сверки.")
        record["kind"] = created.kind
        state.set("ordered_playlist", record)

    playlist = read_playlist(api, record["kind"])
    if playlist.title != record["title"]:
        raise TransferError("Название созданного плейлиста изменилось. Нужна сверка перед продолжением.")
    entries = record["entries"]
    expected = [entry["id"] for entry in entries]
    ids = [str(track.id) for track in playlist.tracks]
    if ids != expected[:len(ids)]:
        raise TransferError("Состав плейлиста отличается от плана. Автоматическое изменение остановлено.")
    update(len(ids), len(entries))
    start = len(ids)
    while start < len(entries):
        # Сначала проверяем направление вставки на двух треках.
        limit = 2 if start == 0 else 40
        chunk = entries[start:start + limit]
        diff = Difference().add_insert(start, [
            {"id": entry["id"], "album_id": entry["album_id"]} for entry in chunk
        ])
        api.client.users_playlists_change(playlist.kind, diff.to_json(), revision=playlist.revision,
                                          migration_write=True)
        playlist = read_playlist(api, record["kind"])
        end = start + len(chunk)
        if [str(track.id) for track in playlist.tracks] != expected[:end]:
            raise TransferError("Яндекс вернул неожиданный состав или порядок. Дальнейшие вставки остановлены.")
        start = end
        update(start, len(entries))

    record["like_count"] = len(record["liked_ids"])
    record["likes_unchanged"] = api.liked_ids() == set(record["liked_ids"])
    reference = playlist.playlist_uuid
    if reference:
        url = f"https://music.yandex.ru/playlists/{quote(reference, safe='')}"
    else:
        owner = getattr(playlist.owner, "login", None) or api.uid
        url = f"https://music.yandex.ru/users/{quote(owner, safe='')}/playlists/{playlist.kind}"
    record["url"] = url
    record["verified"] = True
    state.set("ordered_playlist", record)
    return record
