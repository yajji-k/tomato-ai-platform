"""Sentence embeddings with all-MiniLM-L6-v2, on the CPU, inside the gateway."""

import asyncio
import threading
import time
from pathlib import Path
from queue import SimpleQueue

import numpy as np

DIMENSIONS = 384
MAX_TOKENS = 128  # longer text is slow to embed and blurs together; it gets exact matches only
MAX_BATCH = 4  # larger ones gain almost nothing, and nobody gets an answer until all are done


class Embedder:
    """Embeds on a thread of its own, which takes the next texts without waiting for the event loop:
    in a burst the loop is busy for many milliseconds at a time."""

    def __init__(self, directory: str):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(Path(directory) / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )
        tokenizer = Tokenizer.from_file(str(Path(directory) / "tokenizer.json"))
        tokenizer.padding = None
        tokenizer.truncation = None
        self._tokenizer = tokenizer.compile()
        self._queue: SimpleQueue[tuple[str, asyncio.Future]] = SimpleQueue()
        self._submitted = 0  # changed only by the event loop
        self._finished = 0  # changed only by the thread
        self._ms_per_text = 2.0  # a moving average, once there is something to measure
        threading.Thread(target=self._work, name="embed", daemon=True).start()

    @classmethod
    def load(cls, directory: str) -> "Embedder | None":
        return cls(directory) if (Path(directory) / "model.onnx").exists() else None

    def _embed(self, texts: list[str]) -> list[np.ndarray | None]:
        tokens = [self._tokenizer.encode(t).ids for t in texts]
        vectors: list[np.ndarray | None] = [None] * len(texts)
        fitting = [i for i, ids in enumerate(tokens) if len(ids) <= MAX_TOKENS]
        if not fitting:
            return vectors
        width = max(len(tokens[i]) for i in fitting)
        ids = np.zeros((len(fitting), width), dtype=np.int64)
        mask = np.zeros_like(ids)
        for row, i in enumerate(fitting):
            ids[row, : len(tokens[i])] = tokens[i]
            mask[row, : len(tokens[i])] = 1
        inputs = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        hidden = self._session.run(None, inputs)[0]
        sums = (hidden * mask[:, :, None]).sum(axis=1)
        units = sums / np.linalg.norm(sums, axis=1, keepdims=True)
        for row, i in enumerate(fitting):
            vectors[i] = units[row]
        return vectors

    def _work(self) -> None:
        while True:
            batch = [self._queue.get()]
            while len(batch) < MAX_BATCH and not self._queue.empty():
                batch.append(self._queue.get())
            started = time.monotonic()
            try:
                results: list = self._embed([text for text, _ in batch])
            except Exception as e:
                results = [e] * len(batch)
            took = (time.monotonic() - started) * 1000 / len(batch)
            self._ms_per_text += 0.1 * (took - self._ms_per_text)
            self._finished += len(batch)
            try:
                batch[0][1].get_loop().call_soon_threadsafe(_deliver, batch, results)
            except RuntimeError:  # the event loop has closed, so nobody is waiting
                pass

    def queue_ms(self) -> float:
        """How long a text handed in now would wait for its turn. 0 when nothing is ahead of it."""
        return (self._submitted - self._finished) * self._ms_per_text

    async def embed(self, text: str) -> np.ndarray | None:
        """A unit vector, or None when the text is too long."""
        future = asyncio.get_running_loop().create_future()
        self._submitted += 1
        self._queue.put((text, future))
        return await future

    async def similarity(self, a: str, b: str) -> float:
        va, vb = await asyncio.gather(self.embed(a), self.embed(b))
        return float(va @ vb) if va is not None and vb is not None else 0.0


def _deliver(batch: list[tuple[str, asyncio.Future]], results: list) -> None:
    for (_, future), result in zip(batch, results, strict=True):
        if future.done():
            continue
        if isinstance(result, Exception):
            future.set_exception(result)
        else:
            future.set_result(result)


def to_pgvector(v: np.ndarray) -> str:
    return str(v.tolist())
