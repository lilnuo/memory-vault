#!/usr/bin/env python3
"""16-process concurrency stress tests for WAL, BEGIN IMMEDIATE transactions, and atomic mirror refresh."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from lib.store import MemoryStore  # noqa: E402


class Concurrency16ProcessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "vault" / "memories.db"
        self.store = MemoryStore(db_path=self.db, auto_mirror=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_16_processes_concurrent_observe_single_promotion_zero_locks(self):
        worker = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
            "from lib.store import MemoryStore; "
            "s = MemoryStore(db_path=Path(sys.argv[1]), auto_mirror=True); "
            "cid = sys.argv[2]; "
            "r = s.observe("
            "  facet_key='pref.stress16', "
            "  category='preference', "
            "  title='16进程并发压测偏好', "
            "  content='16个独立进程并发 observe 同一 facet_key 必须严格原子晋升', "
            "  conversation_id=cid, "
            "  sample=f'sample-{cid}', "
            "  promote_threshold=2, "
            "  importance=4"
            "); "
            "assert r['action'] in ('observing', 'promoted', 'already_promoted'), r"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker, str(self.db), f"p16_conv_{i}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(16)
        ]
        failures = []
        for p in procs:
            out, err = p.communicate(timeout=30)
            if p.returncode != 0:
                failures.append((p.returncode, out, err))
        self.assertEqual(failures, [], f"16-process observe failures: {failures}")

        mems = self.store.list_memories(category="preference", limit=50)
        self.assertEqual(len(mems), 1)
        obs = self.store.list_observations(status="all", limit=20)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["status"], "promoted")
        self.assertEqual(obs[0]["evidence_count"], 16)
        self.assertEqual(obs[0]["promoted_memory_id"], mems[0]["id"])
        self.assertEqual(list(self.db.parent.glob("MEMORIES.md.*.tmp")), [])

    def test_16_processes_mixed_concurrent_save_and_search(self):
        worker = (
            "import sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from lib.store import MemoryStore\n"
            "s = MemoryStore(db_path=Path(sys.argv[1]), auto_mirror=True)\n"
            "wid = int(sys.argv[2])\n"
            "for j in range(5):\n"
            "    s.save(category='pitfall', key=f'pitfall.w{wid}_{j}', title=f'Worker {wid} Pitfall {j}', "
            "content=f'现象: err_{wid}_{j} | 根因: stress_token_{wid} | 避坑: retry', importance=3)\n"
            "    hits = s.search(f'stress_token_{wid}', record_hits=False)\n"
            "    assert len(hits) >= 1\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker, str(self.db), str(i)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(16)
        ]
        failures = []
        for p in procs:
            out, err = p.communicate(timeout=40)
            if p.returncode != 0:
                failures.append((p.returncode, out, err))
        self.assertEqual(failures, [], f"16-process mixed save/search failures: {failures}")

        self.assertEqual(self.store.stats()["total"], 80)
        self.assertTrue(self.store.mirror_path.is_file())
        self.assertEqual(list(self.db.parent.glob("MEMORIES.md.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
