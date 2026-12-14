from dataclasses import replace

import pytest

from music_transfer.match import TrackIndex, compare, decide, normalize, signature
from music_transfer.models import Track


def yandex(track_id, title, *, artists=("Артист",), duration=213000, version="", isrc=None, available=True):
    return Track(title, artists, str(track_id), duration, version, isrc, available=available, catalog="yandex")


def test_unicode_quotes_feature_and_artist_order():
    assert normalize(' Ｓｏｎｇ   —  «Ё» ') == normalize('song - е')
    vk = Track("Лето (feat. Б) [Acoustic Version]", ("А",), duration_ms=213000)
    ym = yandex(12, "Лето", version="Acoustic", artists=("Б", "А"))
    assert signature(vk) == signature(ym)
    assert compare(vk, ym)[1]


@pytest.mark.parametrize("version", [
    "Remix", "Live", "Acoustic", "Instrumental", "Slowed", "Sped Up",
    "Radio Edit", "Extended Mix", "Cover", "2024 Remastered",
])
def test_original_cannot_match_version(version):
    vk = Track("Song", ("Артист",), duration_ms=213000)
    ym = yandex(12, f"Song - {version}")
    assert not compare(vk, ym)[1]
    assert decide(1, vk, [ym], TrackIndex()).status == "NOT_FOUND"


def test_named_remixes_do_not_collapse():
    vk = Track("Song (Dubrov Remix)", ("Артист",), duration_ms=213000)
    other = yandex(12, "Song", version="Someone's Remix")
    assert decide(1, vk, [other], TrackIndex()).status == "AMBIGUOUS"


def test_ids_are_catalog_specific_albums_can_be_duplicates():
    vk = Track("Song", ("Артист",), id="12", duration_ms=213000)
    irrelevant = yandex(12, "Another song")
    assert not compare(vk, irrelevant)[1]
    first = yandex(21, "Song")
    second = replace(first, id="22", album_id="345")
    assert decide(1, vk, [irrelevant, second], TrackIndex([first])).status == "ALREADY_EXISTS"
    assert compare(first, replace(first, title=""))[1]


def test_fuzzy_requires_same_artists_near_identical_time():
    title = "The Spring Takes Another Turn"
    left = Track(title, ("Бэнд",), duration_ms=210000)
    target = yandex(17, "The Spring Takes Anothr Turn", artists=("Бэнд",), duration=210500)
    assert compare(left, target)[1]
    assert not compare(left, replace(target, duration_ms=218000))[1]
    assert not compare(left, replace(target, artists=("Бэнд 2",)))[1]
    assert not compare(replace(left, title=title + ", part 1"),
                       replace(target, title=title + ", part 2"))[1]


def test_ranked_results_and_unavailable():
    source = Track("Song", ("Артист",), duration_ms=213000)
    remix = yandex(12, "Song", version="Remix")
    unavailable = yandex(13, "Song", available=False)
    correct = yandex(14, "Song")
    assert decide(1, source, [remix, unavailable, correct], TrackIndex()).target == correct
    assert decide(1, source, [remix, unavailable], TrackIndex()).status == "UNAVAILABLE"
    assert decide(1, source, [replace(correct, available=None)], TrackIndex()).status == "AMBIGUOUS"
    assert decide(1, replace(source, duration_ms=None), [correct], TrackIndex()).status == "AMBIGUOUS"


def test_isrc_and_competing_versions():
    source = Track("Song", ("Артист",), duration_ms=213000)
    first = yandex(12, "Song", isrc="USAAA2400001")
    second = yandex(13, "Song", isrc="USAAA2400002")
    assert decide(1, source, [first, second], TrackIndex()).status == "AMBIGUOUS"
    assert decide(1, replace(source, isrc=first.isrc), [first, second], TrackIndex()).target == first
    assert not compare(replace(source, isrc=first.isrc), replace(first, version="Live"))[1]
