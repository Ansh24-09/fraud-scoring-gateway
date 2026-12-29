"""In-process ONNX model with a hard latency budget."""

from __future__ import annotations

import asyncio
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import onnxruntime as ort

from .features import FEATURE_NAMES
from .schemas import Decision


def live_thresholds(meta: dict, review: float | None, decline: float | None) -> tuple[float, float]:
    """(review, decline): the overrides from the settings, or else the ones chosen at training time."""
    trained = meta.get("thresholds") or {}
    return (
        review if review is not None else trained.get("review", 0.35),
        decline if decline is not None else trained.get("decline", 0.80),
    )


def decide(score: float, review: float, decline: float) -> Decision:
    if score >= decline:
        return Decision.decline
    return Decision.review if score >= review else Decision.approve


class ModelTimeout(Exception):
    pass


class ModelOverBudget(Exception):
    """Inline mode: the call finished but took longer than its budget."""

    def __init__(self, score: float, elapsed_ms: float) -> None:
        super().__init__(f"{elapsed_ms:.2f} ms")
        self.score = score
        self.elapsed_ms = elapsed_ms


class OnnxScorer:
    """LightGBM exported to ONNX, run in-process.

    Two execution modes:

    * ``score_inline`` runs on the caller's thread. Single-row inference takes
      about 10 us, while handing work to a thread pool and waking the event loop
      back up costs far more than that under load. Budget overruns are reported
      after the fact so the circuit breaker can cut off a model that turns slow.
    * ``score`` runs on a dedicated thread pool and waits at most ``budget_ms``;
      past that the caller falls back to rules and the late result is dropped.
      This gives a hard timeout and suits heavier models.
    """

    def __init__(self, model_path: Path, threads: int = 4) -> None:
        meta_path = model_path.with_suffix(".json")
        self.meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        if self.meta.get("features", FEATURE_NAMES) != FEATURE_NAMES:
            raise RuntimeError("model was trained on a different feature list; retrain or roll back")
        self.version: str = self.meta.get("version", model_path.stem)

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1  # one request = one core; parallelism comes from the pool
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._sess = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])
        self._input = self._sess.get_inputs()[0].name
        self._prob_output = self._sess.get_outputs()[-1].name
        self._pool = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="onnx")

        # Fault injection for demos and load tests: add latency to a share of calls.
        self.chaos_delay_ms = 0.0
        self.chaos_probability = 0.0

    def _infer(self, row: np.ndarray) -> float:
        if self.chaos_probability and random.random() < self.chaos_probability:
            time.sleep(self.chaos_delay_ms / 1000.0)
        probs = self._sess.run([self._prob_output], {self._input: row.reshape(1, -1)})[0]
        return float(probs[0][1])

    def score_batch(self, rows: np.ndarray) -> np.ndarray:
        return self._sess.run([self._prob_output], {self._input: rows})[0][:, 1]

    def score_sync(self, row: np.ndarray) -> float:
        return self._infer(row)

    def score_inline(self, row: np.ndarray, budget_ms: float) -> float:
        t = time.perf_counter()
        p = self._infer(row)
        elapsed = (time.perf_counter() - t) * 1000.0
        if elapsed > budget_ms:
            raise ModelOverBudget(p, elapsed)
        return p

    async def score(self, row: np.ndarray, budget_ms: float) -> float:
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._pool, self._infer, row)
        try:
            return await asyncio.wait_for(fut, timeout=budget_ms / 1000.0)
        except TimeoutError as e:
            raise ModelTimeout from e

    def warmup(self, n: int = 200) -> None:
        row = np.zeros(len(FEATURE_NAMES), dtype=np.float32)
        for _ in range(n):
            self._infer(row)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
