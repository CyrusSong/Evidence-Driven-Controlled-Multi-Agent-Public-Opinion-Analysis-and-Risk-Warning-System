"""Run from the repository root with python -m unittest research.test_chapter_store."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from .chapter_store import Chapter, HostChapterStore, SECTIONS, SectionJudgement
else:
    from chapter_store import Chapter, HostChapterStore, SECTIONS, SectionJudgement


def judgement(key):
    return SectionJudgement(key, ["shared observation"], [], "available from both sources", "reviewed")


class ChapterStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "host.sqlite3"
        self.store = HostChapterStore(self.path)
        self.key = SECTIONS[0]

    def test_resume_only_paired_chapters_within_task(self):
        a = Chapter(self.key, "media", "A")
        b = Chapter(self.key, "insight", "B")
        self.store.record_chapter("one", a)
        self.store.record_chapter("two", b)
        self.assertEqual(self.store.snapshot("one").pending_pairs(), [])
        with self.assertRaises(ValueError):
            self.store.record_outcome("one", self.key, judgement(self.key))
        self.store.record_chapter("one", b)
        restored = HostChapterStore(self.path)
        self.assertEqual(restored.task_ids(), ["one", "two"])
        self.assertEqual(restored.snapshot("one").pending_pairs(), [(b, a)])
        self.assertEqual(restored.snapshot("two").pending_pairs(), [])

    def test_concurrent_retries_preserve_original(self):
        chapter = Chapter(self.key, "insight", "original")
        decision = judgement(self.key)
        with ThreadPoolExecutor(max_workers=4) as pool:
            writes = [pool.submit(self.store.record_chapter, "one", chapter) for _ in range(8)]
            self.assertEqual(sum(write.result() for write in writes), 1)
            with self.assertRaises(ValueError):
                self.store.record_chapter("one", Chapter(self.key, "insight", "changed"))
            self.store.record_chapter("one", Chapter(self.key, "media", "second source"))
            writes = [pool.submit(self.store.record_outcome, "one", self.key, decision) for _ in range(8)]
            self.assertEqual(sum(write.result() for write in writes), 1)
        self.assertFalse(self.store.record_outcome("one", self.key, None))
        snapshot = self.store.snapshot("one")
        self.assertEqual(snapshot.judgements, [decision])
        self.assertEqual(snapshot.failed_sections, [])
        self.assertEqual(snapshot.pending_pairs(), [])

    def test_failed_judgement_is_durable(self):
        for source in ("media", "insight"):
            self.store.record_chapter("one", Chapter(self.key, source, "evidence"))
        self.assertTrue(self.store.record_outcome("one", self.key, None))
        restored = HostChapterStore(self.path)
        self.assertFalse(restored.record_outcome("one", self.key, judgement(self.key)))
        snapshot = restored.snapshot("one")
        self.assertEqual(snapshot.failed_sections, [self.key])
        self.assertEqual(snapshot.pending_pairs(), [])
        self.assertFalse(snapshot.complete)

    def test_five_sections_complete_in_report_order(self):
        for key in reversed(SECTIONS):
            self.assertFalse(self.store.snapshot("one").complete)
            for source in ("media", "insight"):
                self.store.record_chapter("one", Chapter(key, source, "evidence"))
            self.store.record_outcome("one", key, judgement(key))
        snapshot = HostChapterStore(self.path).snapshot("one")
        self.assertEqual(snapshot.judgements, [judgement(key) for key in SECTIONS])
        self.assertEqual(len(snapshot.chapters), 10)
        self.assertEqual(snapshot.pending_pairs(), [])
        self.assertTrue(snapshot.complete)


if __name__ == "__main__":
    unittest.main()
