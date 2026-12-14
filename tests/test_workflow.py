import csv
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from music_transfer import workflow
from music_transfer.files import import_vk, validate_count
from music_transfer.models import Candidate, Decision, ServiceStop, TemporaryError, Track, TransferError
from music_transfer.playlist import playlist_entries
from music_transfer.report import write_report
from music_transfer.review import load_choices, report_identity
from music_transfer.review_playlist import insert_review_choices
from music_transfer.state import State


class DemoApi:
    uid = "fake-account"

    def __init__(self):
        self.catalog = [Track(f"Song {i}", (f"Artist {i}",), str(i), 200000 + i * 1200,
                              available=True, catalog="yandex") for i in range(1, 10)]
        self.likes = [self.catalog[0]]
        self.calls = []
        self.searches = 0

    def collection(self):
        return list(self.likes)

    def liked_ids(self):
        return {track.id for track in self.likes}

    def disliked_ids(self):
        return set()

    def search(self, query):
        self.searches += 1
        return [track for track in self.catalog if track.title in query and track.artists[0] in query]

    def get_tracks(self, ids):
        return {track.id: track for track in self.catalog if track.id in ids}

    def add_like(self, track_id):
        self.calls.append(track_id)
        self.likes.insert(0, self.get_tracks([track_id])[track_id])


def no_update(*args):
    pass


def prepare(tmp_path, api):
    sources = [replace(track, catalog="vk", id=f"vk-{track.id}") for track in api.catalog]
    sources.append(replace(sources[1], id="vk-duplicate"))
    state = State(tmp_path / "test.sqlite3")
    result = workflow.dry_run(api, state, sources, tmp_path, no_update)
    return state, result


def test_dry_run_approval_pilot_and_resume(tmp_path):
    api = DemoApi()
    state, result = prepare(tmp_path, api)
    assert len(result) == 10
    assert api.calls == []
    assert [row.status for row in result].count("ALREADY_EXISTS") == 2
    assert api.searches == 9
    with pytest.raises(TransferError):
        workflow.migrate(api, state, tmp_path, "pilot", "incorrect", no_update)
    with pytest.raises(TransferError):
        workflow.migrate(api, state, tmp_path, "apply", state.confirmation("apply"), no_update)
    workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert api.calls == ["2", "3", "4", "5", "6"]
    state.close()
    state = State(tmp_path / "test.sqlite3")
    workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert len(api.calls) == 5
    workflow.migrate(api, state, tmp_path, "apply", state.confirmation("apply"), no_update)
    workflow.migrate(api, state, tmp_path, "apply", state.confirmation("apply"), no_update)
    assert api.calls == ["2", "3", "4", "5", "6", "9", "8", "7"]
    assert [track.id for track in api.likes] == ["7", "8", "9", "6", "5", "4", "3", "2", "1"]
    assert state.get("verification")["apply_order"]
    assert state.get("verification")["before_order"]
    assert not state.get("verification")["missing_before"]
    report = write_report(tmp_path, state, 10)
    assert "Добавлено" in report.read_text()
    with (tmp_path / "added.csv").open(encoding="utf-8-sig") as file:
        assert len(list(csv.DictReader(file))) == 8
    for name in ("duplicates", "ambiguous", "not_found", "unavailable", "errors",
                 "yandex_tracks_before", "yandex_tracks_after"):
        assert (tmp_path / f"{name}.csv").exists()
    state.close()


def test_add_that_timed_out_and_later_appeared_is_not_repeated(tmp_path, monkeypatch):
    api = DemoApi()
    state, _ = prepare(tmp_path, api)
    original = api.add_like

    def interrupted(track_id):
        original(track_id)
        raise ServiceStop("Stop after upstream accepted the write")

    monkeypatch.setattr(api, "add_like", interrupted)
    with pytest.raises(ServiceStop):
        workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert state.journal()[2][1] == "pending"
    monkeypatch.setattr(api, "add_like", original)
    workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert api.calls == ["2", "3", "4", "5", "6"]
    state.close()


def test_ambiguous_retry_can_be_reconciled_without_repeating_post(tmp_path, monkeypatch):
    api = DemoApi()
    state, _ = prepare(tmp_path, api)
    original = api.add_like

    def timeout(track_id):
        original(track_id)
        raise TemporaryError("Lost HTTP response")

    monkeypatch.setattr(api, "add_like", timeout)
    monkeypatch.setattr(workflow.time, "sleep", lambda _: None)
    workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert api.calls == ["2", "3", "4", "5", "6"]
    state.close()


def test_preserves_dislikes_and_skips_new_duplicates(tmp_path, monkeypatch):
    api = DemoApi()
    state, _ = prepare(tmp_path, api)
    api.likes.append(replace(api.catalog[1], id="111"))
    monkeypatch.setattr(api, "disliked_ids", lambda: {"3"})
    workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert api.calls == ["4", "5", "6", "7", "8"]
    assert state.journal()[2][1] == "duplicate"
    assert state.journal()[3][1] == "skipped"
    state.close()


def test_local_formats_and_expected_count(tmp_path):
    txt = tmp_path / "sample.txt"
    txt.write_text("Artist — Song (Live)\nBand - Song2\n")
    assert len(import_vk(txt)) == 2
    csv_file = tmp_path / "sample.csv"
    csv_file.write_text("artist;title;duration\nBand;Song;3:20\n")
    assert import_vk(csv_file)[0].duration_ms == 200000
    file = tmp_path / "sample.json"
    file.write_text('{"complete":false,"tracks":[]}')
    with pytest.raises(TransferError):
        import_vk(file)
    with pytest.raises(TransferError):
        validate_count(tmp_path, import_vk(txt), 3)
    assert (tmp_path / "vk_tracks_partial.json").exists()


def test_manual_choice_allows_txt_match_without_duration(tmp_path):
    api = DemoApi()
    sources = [Track(api.catalog[1].title, api.catalog[1].artists)]
    state = State(tmp_path / "test.sqlite3")
    result = workflow.dry_run(api, state, sources, tmp_path, no_update)
    assert result[0].status == "AMBIGUOUS"
    previous = state.confirmation("pilot")
    workflow.choose_candidate(state, 1, "2")
    assert state.confirmation("pilot") != previous
    workflow.migrate(api, state, tmp_path, "pilot", state.confirmation("pilot"), no_update)
    assert api.calls == ["2"]
    state.close()


def test_playlist_entries_keep_vk_order_and_exclude_duplicates_and_ambiguous(tmp_path):
    api = DemoApi()
    state, decisions = prepare(tmp_path, api)
    decisions[2] = replace(decisions[2], status="AMBIGUOUS")
    catalog = {track.id: replace(track, album_id="123", available=track.id != "5")
               for track in api.catalog}
    entries = playlist_entries(decisions, catalog)
    assert [(entry["row"], entry["id"]) for entry in entries] == [
        (1, "1"), (2, "2"), (4, "4"), (6, "6"), (7, "7"), (8, "8"), (9, "9")
    ]
    state.close()


def test_review_playlist_inserts_at_vk_positions_and_resumes(tmp_path):
    api = DemoApi()
    api.catalog = [replace(track, album_id="123") for track in api.catalog]
    tracks = {track.id: track for track in api.catalog}
    state = State(tmp_path / "test.sqlite3")
    state.set("uid", api.uid)
    state.set("ordered_playlist", {
        "title": "VK Музыка — порядок VK",
        "verified": True,
        "kind": 1001,
        "url": "https://music.yandex.ru/playlists/example",
        "entries": [{"row": row, "id": str(row), "album_id": "123"} for row in (1, 3, 7)],
    })
    api.playlist_ids = ["1", "3", "7"]
    api.client = SimpleNamespace()
    api.client.users_playlists = lambda kind: SimpleNamespace(
        kind=kind, visibility="private", uid=api.uid, revision=len(api.playlist_ids),
        tracks=[tracks[track_id] for track_id in api.playlist_ids],
        track_count=len(api.playlist_ids), title="VK Музыка — порядок VK",
    )

    def change(kind, diff, revision, migration_write):
        assert kind == 1001 and revision == len(api.playlist_ids) and migration_write
        operation, = json.loads(diff)
        assert operation["op"] == "insert"
        at = operation["at"]
        target = operation["tracks"][0]["id"]
        api.calls.append(target)
        api.playlist_ids.insert(at, target)
        if len(api.calls) == 1:
            raise ServiceStop("Ответ потерян после записи")

    api.client.users_playlists_change = change
    choices = {2: tracks["2"], 4: None, 5: tracks["1"], 6: tracks["6"]}
    with pytest.raises(ServiceStop):
        insert_review_choices(api, state, choices, no_update)
    result = insert_review_choices(api, state, choices, no_update)
    assert api.playlist_ids == ["1", "2", "3", "6", "7"]
    assert api.calls == ["2", "6"]
    assert result["likes_unchanged"]
    assert [entry["row"] for entry in result["omitted"]] == [4, 5]
    assert [entry["row"] for entry in state.get("ordered_playlist")["entries"]] == [1, 2, 3, 6, 7]
    insert_review_choices(api, state, choices, no_update)
    assert api.calls == ["2", "6"]
    state.close()


def test_review_choice_json_must_reference_the_same_report_and_exact_track(tmp_path):
    vk = Track("Запись", ("Исполнитель",), id="101_55")
    ym = replace(vk, id="42", album_id="86", catalog="yandex")
    decisions = [Decision(13, vk, "AMBIGUOUS", "Для проверки", candidates=[Candidate(ym, 90, "Сверка")])]
    payload = {"format": "vk-yandex-review", "version": 1, "report_id": report_identity(decisions),
               "choices": [{"vk_row": 13, "vk_id": vk.id, "action": "choose",
                            "yandex_id": ym.id, "yandex_album_id": ym.album_id}]}
    file = tmp_path / "choices.json"
    file.write_text(json.dumps(payload))
    assert load_choices(file, decisions) == {13: ym}
    payload["choices"][0]["yandex_id"] = "100"
    file.write_text(json.dumps(payload))
    with pytest.raises(TransferError):
        load_choices(file, decisions)
