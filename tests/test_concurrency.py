"""并发回归测试：多线程 + 多连接模拟两个浏览器窗口同时提交。

覆盖：
- 两个窗口同时各裁一处分歧 -> 两处裁决都保留，金标含两处结果；
- 裁决与换表交错 -> 串行生效：要么裁决先落库再被换表保留/作废，
  要么换表先生效、旧页裁决被退回且不改数据；
- 换表重算期间，其他录音的裁决照常保存；
- 写事务自 BEGIN IMMEDIATE 起持写锁，其它写事务只能排队等待。

运行：python -m unittest -v tests.test_concurrency
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest

from app import models
from app.db import SCHEMA, connect

# 全段覆盖、恰好两处分歧（3000-5000、8000-10000），裁完即可出金标
FULL_A = [(0, 3000, models.VOICE), (3000, 5000, models.SILENCE),
          (5000, 8000, models.VOICE), (8000, 10000, models.SILENCE),
          (10000, 12000, models.VOICE)]
FULL_B = [(0, 3000, models.VOICE), (3000, 5000, models.VOICE),
          (5000, 8000, models.VOICE), (8000, 10000, models.VOICE),
          (10000, 12000, models.VOICE)]
# 换表示例：3000-5000 改成有人声（与 B 一致，分歧消失），8000-10000 原判不变
FULL_A_V2 = [(0, 3000, models.VOICE), (3000, 5000, models.VOICE),
             (5000, 8000, models.VOICE), (8000, 10000, models.SILENCE),
             (10000, 12000, models.VOICE)]


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.db_path = tempfile.mktemp(suffix=".sqlite3")
        conn = connect(self.db_path)
        conn.executescript(SCHEMA)
        self.job_id = models.create_job(conn, "conc", 12000, FULL_A, FULL_B)
        conn.close()

    def _conn(self):
        return connect(self.db_path)

    def _run_concurrent(self, fns):
        """用 barrier 对齐起跑并发执行若干 fn(conn)，返回 [(结果, 异常), ...]。"""
        barrier = threading.Barrier(len(fns))
        outcomes = [None] * len(fns)

        def run(i, fn):
            conn = self._conn()
            try:
                barrier.wait(timeout=10)
                outcomes[i] = (fn(conn), None)
            except Exception as exc:  # 测试需要原样记录异常类型
                outcomes[i] = (None, exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
            self.assertFalse(t.is_alive(), "并发线程未在 30s 内结束（疑似死锁）")
        return outcomes

    def _active(self, job_id=None):
        conn = self._conn()
        rows = [
            (r["start_ms"], r["end_ms"], r["label"])
            for r in conn.execute(
                "SELECT * FROM adjudication WHERE job_id=? AND active=1 ORDER BY start_ms",
                (job_id or self.job_id,),
            )
        ]
        conn.close()
        return rows

    def _void_count(self, job_id=None):
        conn = self._conn()
        n = conn.execute(
            "SELECT COUNT(*) c FROM adjudication WHERE job_id=? AND active=0",
            (job_id or self.job_id,),
        ).fetchone()["c"]
        conn.close()
        return n

    # --------------------------------------------------------------- #
    # 两个窗口同时各裁一处
    # --------------------------------------------------------------- #
    def test_two_concurrent_adjudications_both_survive(self):
        """两张表都没变时，不同片段的并发裁决都要保留，金标含两处结果。"""
        outcomes = self._run_concurrent([
            lambda c: models.adjudicate(c, self.job_id, 3000, 5000, models.SILENCE, 1, 1),
            lambda c: models.adjudicate(c, self.job_id, 8000, 10000, models.SILENCE, 1, 1),
        ])
        for _, exc in outcomes:
            self.assertIsNone(exc, f"并发裁决不应报错：{exc!r}")
        self.assertEqual(
            self._active(),
            [(3000, 5000, models.SILENCE), (8000, 10000, models.SILENCE)],
        )
        conn = self._conn()
        job = models.get_job(conn, self.job_id)
        slices = models.build_view(conn, job)
        self.assertTrue(models.gold_ready(slices))
        csv_text = models.gold_csv(slices)
        conn.close()
        # 两处裁决的结果都体现在金标里
        self.assertIn("0,3000,有人声", csv_text)
        self.assertIn("3000,5000,无人声", csv_text)
        self.assertIn("5000,8000,有人声", csv_text)
        self.assertIn("8000,10000,无人声", csv_text)
        self.assertIn("10000,12000,有人声", csv_text)

    def test_sequential_adjudications_on_same_versions_both_kept(self):
        """顺序提交不同片段的裁决（版本号不变）也都要保留。"""
        conn = self._conn()
        models.adjudicate(conn, self.job_id, 3000, 5000, models.SILENCE, 1, 1)
        models.adjudicate(conn, self.job_id, 8000, 10000, models.VOICE, 1, 1)
        conn.close()
        self.assertEqual(
            self._active(),
            [(3000, 5000, models.SILENCE), (8000, 10000, models.VOICE)],
        )

    # --------------------------------------------------------------- #
    # 裁决与换表交错
    # --------------------------------------------------------------- #
    def test_adjudicate_and_replace_race_is_serializable(self):
        """裁决与换表并发：结果必为两种合法串行结局之一，且不会写坏数据。"""
        conn = self._conn()
        # 换表生效前已保存一条裁决（3000-5000 -> 无人声）
        models.adjudicate(conn, self.job_id, 3000, 5000, models.SILENCE, 1, 1)
        conn.close()

        outcomes = self._run_concurrent([
            lambda c: models.replace_table(c, self.job_id, "A", FULL_A_V2, 1, 1),
            lambda c: models.adjudicate(c, self.job_id, 8000, 10000, models.SILENCE, 1, 1),
        ])
        replace_exc, adj_exc = outcomes[0][1], outcomes[1][1]
        self.assertIsNone(replace_exc, f"换表不应失败：{replace_exc!r}")

        conn = self._conn()
        job = models.get_job(conn, self.job_id)
        self.assertEqual(job["version_a"], 2, "换表必须生效")
        conn.close()

        if adj_exc is None:
            # 串行结局一：裁决先落库 -> 换表按原判变化逐段处理：
            # 3000-5000 原判变了（作废），8000-10000 原判未变（保留为新行）；
            # 两条旧裁决行都置为作废，保留部分另起新行。
            self.assertEqual(self._active(), [(8000, 10000, models.SILENCE)])
            self.assertEqual(self._void_count(), 2)
        else:
            # 串行结局二：换表先生效 -> 旧页裁决被退回，数据不被改动；
            # 只有换表前那一条裁决被作废。
            self.assertIsInstance(adj_exc, models.StaleVersionError)
            self.assertEqual(self._active(), [])
            self.assertEqual(self._void_count(), 1)

    def test_stale_adjudicate_after_replace_leaves_data_untouched(self):
        """换表已生效后，旧页面的裁决提交被退回，有效/作废裁决均不变。"""
        conn = self._conn()
        models.adjudicate(conn, self.job_id, 3000, 5000, models.SILENCE, 1, 1)
        models.replace_table(conn, self.job_id, "A", FULL_A_V2, 1, 1)
        before_active = [
            (r["id"], r["start_ms"], r["end_ms"], r["label"])
            for r in conn.execute(
                "SELECT * FROM adjudication WHERE job_id=? AND active=1", (self.job_id,)
            )
        ]
        before_void = self._void_count()
        with self.assertRaises(models.StaleVersionError):
            models.adjudicate(conn, self.job_id, 8000, 10000, models.SILENCE, 1, 1)
        after_active = [
            (r["id"], r["start_ms"], r["end_ms"], r["label"])
            for r in conn.execute(
                "SELECT * FROM adjudication WHERE job_id=? AND active=1", (self.job_id,)
            )
        ]
        conn.close()
        self.assertEqual(before_active, after_active)
        self.assertEqual(before_void, self._void_count())

    def test_saved_adjudication_kept_or_voided_by_later_replace(self):
        """换表生效前已保存的裁决，按双方原判变化逐段保留或作废。"""
        conn = self._conn()
        models.adjudicate(conn, self.job_id, 3000, 5000, models.SILENCE, 1, 1)
        models.adjudicate(conn, self.job_id, 8000, 10000, models.SILENCE, 1, 1)
        # 换 A 表：3000-5000 原判变化 -> 作废；8000-10000 原判未变 -> 保留
        models.replace_table(conn, self.job_id, "A", FULL_A_V2, 1, 1)
        conn.close()
        self.assertEqual(self._active(), [(8000, 10000, models.SILENCE)])
        self.assertEqual(self._void_count(), 2)  # 两条旧裁决均置为作废，保留部分另起新行

    # --------------------------------------------------------------- #
    # 换表期间其他录音不受影响
    # --------------------------------------------------------------- #
    def test_other_job_adjudicate_during_replace(self):
        """换表重算时间轴期间，其他录音的裁决只是短暂排队，照常保存。"""
        conn = self._conn()
        job2 = models.create_job(conn, "other", 12000, FULL_A, FULL_B)
        conn.close()

        outcomes = self._run_concurrent([
            lambda c: models.replace_table(c, self.job_id, "A", FULL_A_V2, 1, 1),
            lambda c: models.adjudicate(c, job2, 3000, 5000, models.VOICE, 1, 1),
            lambda c: models.adjudicate(c, job2, 8000, 10000, models.SILENCE, 1, 1),
        ])
        for _, exc in outcomes:
            self.assertIsNone(exc, f"跨任务并发不应报错：{exc!r}")
        self.assertEqual(self._active(job2), [
            (3000, 5000, models.VOICE),
            (8000, 10000, models.SILENCE),
        ])
        conn = self._conn()
        job1 = models.get_job(conn, self.job_id)
        self.assertEqual(job1["version_a"], 2)
        conn.close()

    # --------------------------------------------------------------- #
    # 锁语义：写事务从 BEGIN IMMEDIATE 起持锁
    # --------------------------------------------------------------- #
    def test_write_lock_held_for_whole_transaction(self):
        """一个连接的写事务未结束时，其它连接的写操作只能等待（而不是读到旧快照再覆盖）。"""
        conn1 = self._conn()
        conn1.execute("BEGIN IMMEDIATE")  # 模拟正在进行中的写事务
        conn2 = self._conn()
        conn2.execute("PRAGMA busy_timeout = 200")  # 缩短等待，快速验证被挡在锁外
        with self.assertRaises(sqlite3.OperationalError):
            models.adjudicate(conn2, self.job_id, 3000, 5000, models.SILENCE, 1, 1)
        conn1.rollback()
        # 锁释放后同一请求可正常完成
        models.adjudicate(conn2, self.job_id, 3000, 5000, models.SILENCE, 1, 1)
        self.assertEqual(self._active(), [(3000, 5000, models.SILENCE)])
        conn1.close()
        conn2.close()


if __name__ == "__main__":
    unittest.main()
