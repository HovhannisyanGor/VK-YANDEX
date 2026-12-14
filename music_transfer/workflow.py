import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from .files import snapshot
from .match import TrackIndex, compare, decide, normalize, search_queries, signature
from .models import Decision, ServiceStop, TemporaryError, Track, TransferError
from .state import State


def dry_run(api, state: State, source: list[Track], directory: Path, update) -> list[Decision]:
    baseline = api.collection() if state.get("uid") is None else state.before()
    state.initialize(api.uid, source, baseline)
    snapshot(directory, "yandex_tracks_before", baseline)
    if state.get("planned"):
        return state.decisions()
    planned = TrackIndex(baseline)
    real_ids = {track.id for track in baseline}
    previous = {item.row: item for item in state.decisions()}
    for row, track in enumerate(source, 1):
        decision = previous.get(row)
        if decision is None or decision.status == "ERROR":
            try:
                candidates = {}
                queries = search_queries(track)
                for query in queries:
                    broadens_search = Counter(normalize(query).split()) != Counter(normalize(queries[0]).split())
                    if candidates and not broadens_search and any(
                        compare(track, candidate)[1] for candidate in candidates.values()
                    ):
                        continue
                    for candidate in state.search(api, query):
                        if candidate.id not in candidates:
                            candidates[candidate.id] = candidate
                decision = decide(row, track, list(candidates.values()), planned)
                if decision.status == "ALREADY_EXISTS" and decision.target.id not in real_ids:
                    decision.reason = "Повтор записи в выгрузке VK или в плане добавления"
            except (ServiceStop, TemporaryError) as error:
                state.save_decision(Decision(row, track, "ERROR", str(error)))
                raise
            except TransferError as error:
                decision = Decision(row, track, "ERROR", str(error))
            state.save_decision(decision)
        if decision.status == "MATCHED":
            planned.add(decision.target)
        update(row)
    state.set("planned", True)
    return state.decisions()


def verify(api, state: State, directory: Path) -> tuple[list[Track], set[str], set[str]]:
    after = api.collection()
    snapshot(directory, "yandex_tracks_after", after)
    after_ids = [track.id for track in after]
    ids = set(after_ids)
    planned = {item.row: item for item in state.decisions()}
    journal = state.journal()
    before = state.before()
    before_ids = {track.id for track in before}
    before_missing = before_ids - ids
    added_missing = {planned[row].target.id for row, (_, status, _) in journal.items()
                     if status == "added" and planned[row].target.id not in ids}
    apply_ids = [planned[row].target.id for row, (phase, status, _) in sorted(journal.items())
                 if phase == "apply" and status == "added"]
    apply_id_set = set(apply_ids)
    state.set("verification", {
        "after": len(after),
        "missing_before": sorted(before_missing),
        "missing_added": sorted(added_missing),
        "apply_count": len(apply_ids),
        "apply_order": [track_id for track_id in after_ids if track_id in apply_id_set] == apply_ids,
        "before_order": [track_id for track_id in after_ids if track_id in before_ids]
                        == [track.id for track in before],
    })
    return after, before_missing, added_missing


def reconciliation(api, track_id: str) -> bool:
    for delay in (1, 2, 4):
        time.sleep(delay)
        if track_id in api.liked_ids():
            return True
    return False


def migrate(api, state: State, directory: Path, phase: str, confirmation: str, update):
    if not state.get("planned") or state.confirmation(phase) != confirmation:
        raise TransferError("Сначала завершите dry-run и подтвердите актуальный код этапа.")
    if state.get("uid") != api.uid:
        raise TransferError("Текущий аккаунт Яндекса отличается от аккаунта в отчёте.")
    if phase == "apply" and not state.get("pilot_verified"):
        raise TransferError("Сначала завершите и проверьте пробный перенос.")
    if phase == "pilot" and state.get("apply_started"):
        raise TransferError("Массовый этап уже начат. Продолжите командой apply.")
    current = api.collection()
    current_ids = {track.id for track in current}
    if any(track.id not in current_ids for track in state.before()):
        raise TransferError("В текущих лайках отсутствуют треки исходной копии. Требуется сверка коллекции.")
    excluded = api.disliked_ids()
    if phase == "apply":
        state.set("apply_started", True)
    index = TrackIndex(current)
    decisions = [item for item in state.decisions() if item.status == "MATCHED"]
    journal = state.journal()
    for item in decisions:
        entry = journal.get(item.row)
        if entry and entry[1] == "added" and item.target.id not in current_ids:
            raise TransferError("Ранее подтверждённый лайк больше не виден. Требуется сверка коллекции.")
        if entry and entry[1] == "pending" and item.target.id in current_ids:
            state.log(item.row, entry[0], "added", "Подтверждён в «Мне нравится» после возобновления")
    journal = state.journal()
    pilot_count = sum(entry[0] == "pilot" and entry[1] == "added" for entry in journal.values())

    # Каталог проверяется повторно, даже если исходный поиск взят из кеша.
    pending = [row for row in decisions if journal.get(row.row, ("", ""))[1] in {"", "pending"}]
    initial_pending = len(pending)
    if phase == "apply":
        # Яндекс ставит свежий лайк в начало, поэтому начинаем с конца списка VK.
        pending.reverse()
    if phase == "pilot":
        pilot_total = min(5, pilot_count + initial_pending)
        update(pilot_count, pilot_total)
        if pilot_count >= 5:
            pending = []
    processed = 0
    for start in range(0, len(pending), 25):
        if phase == "pilot" and pilot_count >= 5:
            break
        chunk = pending[start:start + 25]
        fresh = api.get_tracks([item.target.id for item in chunk])
        for item in chunk:
            if phase == "pilot" and pilot_count >= 5:
                break
            processed += 1
            if phase == "apply":
                update(processed, initial_pending)
            target = fresh.get(item.target.id)
            origin = journal[item.row][0] if item.row in journal else phase
            if target is None or target.available is not True:
                state.log(item.row, origin, "skipped", "Доступность записи при повторной проверке не подтверждена")
                continue
            if not (item.manual or compare(item.source, target)[1]) or not same_metadata(item.target, target):
                state.log(item.row, origin, "skipped", "Метаданные каталога изменились. Нужна повторная сверка")
                continue
            if target.id in excluded:
                state.log(item.row, origin, "skipped", "У трека есть отметка «Не рекомендовать»")
                continue
            duplicate = index.check(target)
            if duplicate:
                status = "duplicate" if duplicate[1] else "skipped"
                state.log(item.row, origin, status, f"Последняя сверка лайков: {duplicate[0].reason}")
                continue
            state.log(item.row, origin, "pending", "Запрос отправляется, результат ещё не подтверждён")
            try:
                api.add_like(target.id)
            except TemporaryError:
                if not reconciliation(api, target.id):
                    raise TemporaryError(
                        "Ответ о добавлении потерян и лайк пока не виден. Повторите эту команду для сверки."
                    ) from None
            state.log(item.row, origin, "added", "Добавление принято Яндексом")
            index.add(target)
            if origin == "pilot":
                pilot_count += 1
            if phase == "pilot":
                update(pilot_count, pilot_total)

    after, before_missing, added_missing = verify(api, state, directory)
    if before_missing or added_missing:
        raise TransferError("Итоговая копия выявила отсутствующие лайки. Подробности в отчёте.")
    if phase == "pilot":
        journal = state.journal()
        by_id = {track.id: track for track in after}
        pilot_items = [item for item in decisions if journal.get(item.row, ("", ""))[:2]
                       == ("pilot", "added")]
        if not pilot_items and pending:
            raise TransferError("Для теста не удалось добавить ни одной записи. Проверьте отчёт.")
        if any(not same_metadata(item.target, by_id[item.target.id]) for item in pilot_items):
            raise TransferError("Метаданные пробных лайков не прошли итоговую сверку.")
        state.set("pilot_verified", True)
    return after


def same_metadata(planned: Track, fresh: Track) -> bool:
    # Сравниваем метаданные даже при совпадающем ID.
    left = replace(planned, id=None, duration_ms=planned.duration_ms or fresh.duration_ms)
    right = replace(fresh, id=None, duration_ms=fresh.duration_ms or planned.duration_ms)
    score, reliable, _ = compare(left, right)
    return reliable or (score == 94 and planned.available == fresh.available)


def counts(decisions: list[Decision]) -> Counter:
    return Counter(decision.status for decision in decisions)


def choose_candidate(state: State, row: int, track_id: str) -> None:
    if not state.get("planned") or state.journal() or state.get("pilot_verified"):
        raise TransferError("Ручной выбор доступен после dry-run и до начала переноса.")
    item = next((item for item in state.decisions() if item.row == row), None)
    if not item or item.status != "AMBIGUOUS":
        raise TransferError("Укажите строку AMBIGUOUS из отчёта.")
    hit = next((hit for hit in item.candidates if hit.track.catalog == "yandex" and
                hit.track.id == track_id and hit.track.available is True), None)
    if not hit:
        raise TransferError("Укажите ID доступного варианта этой строки из отчёта.")
    if signature(item.source)[2:] != signature(hit.track)[2:] or hit.score < 80:
        raise TransferError("Этот вариант отличается по версии или метаданным и не подходит для переноса.")
    state.save_decision(replace(item, status="MATCHED", target=hit.track, score=hit.score,
                                reason="Соответствие подтверждено вручную", manual=True))
