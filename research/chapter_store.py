"""Persist Insight and Media chapters and the first Host outcome for each pair."""
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path


SECTIONS = (
    "background_overview",
    "heat_and_spread",
    "sentiment_and_opinion",
    "platform_and_group_diff",
    "deep_causes_and_impact",
)
SOURCES = ("insight", "media")
SCHEMA = """
CREATE TABLE IF NOT EXISTS host_chapters (
    task_id TEXT NOT NULL,
    section_key TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('insight', 'media')),
    body TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (task_id, section_key, source)
);
CREATE TABLE IF NOT EXISTS host_chapter_outcomes (
    task_id TEXT NOT NULL,
    section_key TEXT NOT NULL,
    judgement TEXT,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (task_id, section_key)
);
"""


@dataclass(frozen=True)
class Chapter:
    section_key: str
    source: str
    body: str


@dataclass(frozen=True)
class SectionJudgement:
    section_key: str
    aligned_points: list[str]
    conflicts: list[str]
    evidence_review: str
    host_judgement: str


@dataclass
class HostSnapshot:
    chapters: list[Chapter]
    judgements: list[SectionJudgement]
    failed_sections: list[str]

    def pending_pairs(self) -> list[tuple[Chapter, Chapter]]:
        """Return durable Insight/Media pairs still awaiting a Host outcome."""
        resolved = {item.section_key for item in self.judgements} | set(self.failed_sections)
        indexed = {(chapter.section_key, chapter.source): chapter for chapter in self.chapters}
        return [
            (indexed[key, "insight"], indexed[key, "media"])
            for key in SECTIONS
            if key not in resolved and (key, "insight") in indexed and (key, "media") in indexed
        ]

    @property
    def complete(self) -> bool:
        return len(self.judgements) == len(SECTIONS)


class HostChapterStore:
    """Use a file-backed SQLite database shared across process restarts."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def record_chapter(self, task_id: str, chapter: Chapter) -> bool:
        """Persist one source's chapter. A replay must carry the same body."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", task_id):
            raise ValueError("Invalid task ID")
        if chapter.section_key not in SECTIONS or chapter.source not in SOURCES:
            raise ValueError("Invalid chapter or source")
        key = task_id, chapter.section_key, chapter.source
        with self._transaction(write=True) as db:
            existing = db.execute(
                "SELECT body FROM host_chapters WHERE task_id=? AND section_key=? AND source=?", key,
            ).fetchone()
            if existing is not None:
                if existing["body"] != chapter.body:
                    raise ValueError("Conflicting chapter for the same task, section and source")
                return False
            db.execute("INSERT INTO host_chapters VALUES (?,?,?,?,?)",
                       (*key, chapter.body, datetime.now(timezone.utc).isoformat()))
            return True

    def record_outcome(self, task_id: str, section_key: str, judgement: SectionJudgement | None) -> bool:
        """Commit the first terminal outcome. None records a failed judgement."""
        if section_key not in SECTIONS or (judgement is not None and judgement.section_key != section_key):
            raise ValueError("Invalid judgement section")
        key = task_id, section_key
        body = json.dumps(asdict(judgement), ensure_ascii=False) if judgement is not None else None
        with self._transaction(write=True) as db:
            count = db.execute(
                "SELECT COUNT(*) FROM host_chapters WHERE task_id=? AND section_key=?", key,
            ).fetchone()[0]
            if count != 2:
                raise ValueError("Both source chapters must be recorded before a judgement")
            written = db.execute(
                "INSERT INTO host_chapter_outcomes VALUES (?,?,?,?) "
                "ON CONFLICT(task_id, section_key) DO NOTHING",
                (*key, body, datetime.now(timezone.utc).isoformat()),
            )
            return written.rowcount == 1

    def task_ids(self) -> list[str]:
        with self._transaction() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT task_id FROM host_chapters ORDER BY task_id")]

    def snapshot(self, task_id: str) -> HostSnapshot:
        """Read chapters and outcomes from one transaction in report order."""
        with self._transaction() as db:
            chapters = [Chapter(**row) for row in db.execute(
                "SELECT section_key, source, body FROM host_chapters WHERE task_id=?", (task_id,),
            )]
            outcomes = dict(db.execute(
                "SELECT section_key, judgement FROM host_chapter_outcomes WHERE task_id=?", (task_id,),
            ))
        chapters.sort(key=lambda chapter: (SECTIONS.index(chapter.section_key), chapter.source))
        judgements = []
        failed = []
        for key in SECTIONS:
            if key in outcomes:
                if outcomes[key] is None:
                    failed.append(key)
                else:
                    judgements.append(SectionJudgement(**json.loads(outcomes[key])))
        return HostSnapshot(chapters, judgements, failed)
