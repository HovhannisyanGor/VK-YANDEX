import fcntl
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from .files import track_from_dict
from .models import Candidate, Decision, Track, TransferError


@contextmanager
def local_lock(directory: Path, filename: str = "transfer.lock"):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / filename).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TransferError("С этой папкой данных уже работает другая команда переноса.") from None
        yield


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def decision_from_json(data: str) -> Decision:
    row = json.loads(data)
    row["source"] = track_from_dict(row["source"])
    if row["target"]:
        row["target"] = track_from_dict(row["target"])
    row["candidates"] = [
        Candidate(track_from_dict(item["track"]), item["score"], item["reason"]) for item in row["candidates"]
    ]
    return Decision(**row)


def track_list(data) -> list[Track]:
    return [track_from_dict(item) for item in data]


SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS search_cache (
    uid TEXT NOT NULL, query TEXT NOT NULL, created REAL NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (uid, query)
);
CREATE TABLE IF NOT EXISTS decisions (row INTEGER PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transfer (
    row INTEGER PRIMARY KEY,
    phase TEXT NOT NULL CHECK (phase IN ('pilot', 'apply')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'added', 'duplicate', 'skipped')),
    reason TEXT NOT NULL
);
"""


class State:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value):
        self.set_many({key: value})

    def set_many(self, entries: dict):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                                ((key, dump(value)) for key, value in entries.items()))

    def initialize(self, uid: str, input_tracks: list[Track], snapshot: list[Track]):
        source_digest = sha256(dump([asdict(track) for track in input_tracks]).encode()).hexdigest()
        if self.get("uid") is not None:
            if self.get("uid") != uid or self.get("input") != source_digest:
                raise TransferError("Папка уже связана с другим аккаунтом Яндекса или списком VK. Выберите новый запуск.")
            return
        with self.db:
            self.db.executemany("INSERT INTO metadata VALUES (?, ?)", (
                ("uid", dump(uid)), ("input", dump(source_digest)),
                ("before", dump([asdict(track) for track in snapshot])),
            ))

    def before(self) -> list[Track]:
        return track_list(self.get("before", []))

    def decisions(self) -> list[Decision]:
        return [decision_from_json(value) for (value,) in
                self.db.execute("SELECT value FROM decisions ORDER BY row")]

    def save_decision(self, decision: Decision):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO decisions VALUES (?, ?)",
                            (decision.row, dump(asdict(decision))))

    def search(self, api, query: str) -> list[Track]:
        hit = self.db.execute("SELECT value FROM search_cache WHERE uid=? AND query=? AND created>?",
                              (api.uid, query, time.time() - 3 * 86400)).fetchone()
        if hit:
            return track_list(json.loads(hit[0]))
        tracks = api.search(query)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO search_cache VALUES (?, ?, ?, ?)",
                            (api.uid, query, time.time(), dump([asdict(track) for track in tracks])))
        return tracks

    def journal(self) -> dict[int, tuple[str, str, str]]:
        return {row: (phase, state, reason) for row, phase, state, reason in
                self.db.execute("SELECT row, phase, state, reason FROM transfer ORDER BY row")}

    def log(self, row: int, phase: str, state: str, reason: str):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO transfer VALUES (?, ?, ?, ?)",
                            (row, phase, state, reason))

    def confirmation(self, phase: str) -> str:
        payload = [phase, self.get("uid"), self.get("input"),
                   [asdict(item) for item in self.decisions()]]
        return sha256(dump(payload).encode()).hexdigest()[:12]
