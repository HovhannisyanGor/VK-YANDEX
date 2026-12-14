import argparse
import os
import shutil
from contextlib import closing
from pathlib import Path

from rich.console import Console
from rich.progress import Progress
from rich.table import Table
from yandex_music.exceptions import YandexMusicError

from .files import import_vk, snapshot, validate_count
from .models import TransferError
from .playlist import create_ordered_playlist
from .report import LABELS, write_report
from .review import load_choices, write_review
from .review_playlist import insert_review_choices
from .state import State, local_lock
from .vk import export_vk
from .workflow import choose_candidate, counts, dry_run, migrate, verify
from .yandex import Yandex, authorize


ROOT = Path(__file__).resolve().parents[1]
CONSOLE = Console(highlight=False, markup=False)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Локальный перенос музыкальной коллекции VK → Яндекс Музыка")
    cli.add_argument("--run", default="", metavar="ИМЯ", help="Отдельный запуск внутри папки data")
    cli.add_argument("--expected", type=int, metavar="N", help="Проверенное число треков VK для первоначальной выгрузки")
    commands = cli.add_subparsers(dest="command", required=True)
    export = commands.add_parser("fetch-vk", help="Открыть VK и собрать метаданные личных треков")
    export.add_argument("--from-file", type=Path, help="Вместо браузера прочитать TXT, CSV или JSON")
    commands.add_parser("auth-yandex", help="Открыть вход в Яндекс в отдельном браузере")
    commands.add_parser("logout", help="Удалить локальный доступ VK и Яндекса из этого запуска")
    commands.add_parser("dry-run", help="Создать резервную копию Яндекса и план без изменений")
    choice = commands.add_parser("choose", help="Подтвердить вариант спорной строки до переноса")
    choice.add_argument("row", type=int, help="Номер строки в отчёте")
    choice.add_argument("track_id", help="ID варианта Яндекс Музыки")
    commands.add_parser("report", help="Собрать отчёт из локального состояния")
    commands.add_parser("review", help="Собрать локальный отчёт для ручного выбора спорных треков")
    reviewed = commands.add_parser("apply-review", help="Добавить выбранные вручную треки в плейлист VK")
    reviewed.add_argument("choices", type=Path, help="Сохранённый из локального отчёта JSON")
    commands.add_parser("verify", help="Сверить актуальные лайки с исходной копией и журналом")
    commands.add_parser("playlist", help="Создать приватный плейлист надёжных совпадений в порядке VK")
    for phase, message in (("pilot", "Добавить до пяти треков и сверить лайки"),
                           ("apply", "Продолжить массовое добавление после пробной сверки")):
        command = commands.add_parser(phase, help=message)
        command.add_argument("--confirm", required=True, help="Актуальный код этой стадии из отчёта CLI")
    return cli


def show_counts(state: State, expected: int) -> None:
    decisions = state.decisions()
    table = Table("Результат предварительного анализа", "Количество")
    table.add_row("Получено из VK", str(expected))
    table.add_row("Яндекс Музыка до переноса", str(len(state.before())))
    stats = counts(decisions)
    for code, label in LABELS.items():
        table.add_row(label, str(stats[code]))
    CONSOLE.print(table)
    if state.get("planned"):
        CONSOLE.print(f"Код пробного переноса: {state.confirmation('pilot')}")
    if state.get("pilot_verified"):
        CONSOLE.print(f"Код массового переноса: {state.confirmation('apply')}")


def execute(args, directory: Path) -> None:
    if args.command == "review":
        CONSOLE.print(f"Отчёт для ручной проверки: {write_review(directory)}")
        return
    if args.command == "auth-yandex":
        authorize(directory, CONSOLE)
        return
    if args.command == "logout":
        auth = directory / "auth"
        with local_lock(directory, "yandex-auth.lock"):
            if auth.exists():
                shutil.rmtree(auth)
        CONSOLE.print("Локальные профили и токен удалены.")
        return
    with closing(State(directory / "transfer.sqlite3")) as state:
        if args.command == "fetch-vk":
            if state.get("uid") is not None:
                raise TransferError("Список VK уже сохранён в плане. Для другого списка используйте --run.")
            if args.expected is None:
                raise TransferError("Сверьте число треков в VK и укажите --expected N перед fetch-vk.")
            with Progress(console=CONSOLE) as progress:
                task = progress.add_task("Сбор VK", total=args.expected)
                tracks = (import_vk(args.from_file) if args.from_file else export_vk(
                    directory, args.expected, CONSOLE, lambda count: progress.update(task, completed=count)
                ))
                progress.update(task, completed=len(tracks))
            validate_count(directory, tracks, args.expected)
            snapshot(directory, "vk_tracks", tracks)
            state.set("expected_vk_count", args.expected)
            CONSOLE.print(f"VK: сохранено {len(tracks)} треков в {directory}")
            return

        source = directory / "vk_tracks.json"
        tracks = import_vk(source)
        expected = args.expected or state.get("expected_vk_count")
        if expected is None and state.get("planned"):
            expected = len(state.decisions())
        if expected is not None:
            validate_count(directory, tracks, expected)
        if args.command in {"report", "choose"}:
            if args.command == "choose":
                choose_candidate(state, args.row, args.track_id)
            path = write_report(directory, state, len(tracks))
            show_counts(state, len(tracks))
            CONSOLE.print(f"Отчёт: {path}")
            return

        if args.command == "apply-review":
            choices = load_choices(args.choices, state.decisions())
            with Progress(console=CONSOLE) as progress:
                task = progress.add_task("Проверенные варианты в порядке VK", total=None)
                result = insert_review_choices(Yandex(directory), state, choices,
                    lambda count, total: progress.update(task, completed=count, total=total))
            CONSOLE.print(f"Подтверждённые вставки: {len(result['additions'])}. Всего в плейлисте: {result['track_count']}.")
            for item in result["omitted"]:
                CONSOLE.print(f"VK № {item['row']} · {item['reason']}")
            CONSOLE.print(f"Лайки при сверке: {result['like_count']}. Совпали: {result['likes_unchanged']}.")
            CONSOLE.print(result["url"])
            return

        if args.command == "playlist":
            with Progress(console=CONSOLE) as progress:
                task = progress.add_task("Плейлист в порядке VK", total=None)
                result = create_ordered_playlist(
                    Yandex(directory), state,
                    lambda count, total: progress.update(task, completed=count, total=total),
                )
            CONSOLE.print(f"{result['title']} · {len(result['entries'])} треков · {result['url']}")
            CONSOLE.print(f"«Мне нравится»: {result['like_count'] if result['likes_unchanged'] else 'список изменился при сверке'}")
            return

        # Случайная опечатка в подтверждении не должна запускать сетевые операции.
        if args.command in {"pilot", "apply"} and (
                not state.get("planned") or state.confirmation(args.command) != args.confirm):
            raise TransferError("Сначала завершите dry-run и подтвердите актуальный код этапа.")
        with Progress(console=CONSOLE) as progress:
            api = Yandex(directory)
            try:
                if args.command == "dry-run":
                    task = progress.add_task("Сверка и поиск", total=len(tracks))
                    dry_run(api, state, tracks, directory, lambda count: progress.update(task, completed=count))
                elif args.command == "verify":
                    if state.get("uid") != api.uid:
                        raise TransferError("Для сверки нужен аккаунт из исходной копии Яндекса.")
                    after, missing, added_missing = verify(api, state, directory)
                    CONSOLE.print(f"Яндекс Музыка: {len(after)} лайков при итоговой сверке.")
                    if missing or added_missing:
                        raise TransferError("Сверка выявила отсутствующие лайки.")
                else:
                    label = "Пробный перенос" if args.command == "pilot" else "Массовый перенос"
                    task = progress.add_task(label, total=None)
                    after = migrate(api, state, directory, args.command, args.confirm,
                                    lambda done, total: progress.update(task, completed=done, total=total))
                    CONSOLE.print(f"Яндекс Музыка: {len(after)} лайков при сверке.")
            finally:
                if state.get("uid") == api.uid:
                    path = write_report(directory, state, len(tracks))
                    CONSOLE.print(f"Отчёт: {path}")
        show_counts(state, len(tracks))


def main() -> int:
    args = parser().parse_args()
    if args.expected is not None and args.expected < 1:
        parser().error("--expected должен быть положительным")
    if args.run and (not args.run.replace("-", "").replace("_", "").isalnum() or len(args.run) > 60):
        parser().error("--run принимает имя из букв, цифр, дефисов и подчёркиваний")
    directory = ROOT / "data" / args.run
    os.umask(0o077)
    try:
        lock_name = "yandex-auth.lock" if args.command == "auth-yandex" else "transfer.lock"
        with local_lock(directory, lock_name):
            execute(args, directory)
    except KeyboardInterrupt:
        CONSOLE.print("Выполнение прервано. Промежуточный прогресс сохранён.")
        return 130
    except TransferError as error:
        CONSOLE.print(str(error))
        return 1
    except (YandexMusicError, OSError, ValueError, TypeError, KeyError) as error:
        # Исключения внешних библиотек могут включать адреса, тела запросов и данные аккаунта.
        CONSOLE.print(f"Операция остановлена: {type(error).__name__}. Проверьте запуск, сеть и локальные файлы.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
