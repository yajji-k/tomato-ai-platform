"""Sentence embeddings with all-MiniLM-L6-v2, on the CPU, inside the gateway."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

MAX_TOKENS = 128  # longer text is slow to embed and blurs together; it gets exact matches only
MAX_BATCH = 16


class Embedder:
    """Texts that arrive together are embedded together, which is over twice as fast."""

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
        self._thread = ThreadPoolExecutor(1, thread_name_prefix="embed")
        self._waiting: list[tuple[str, asyncio.Future]] = []
        self._worker: asyncio.Task | None = None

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

    async def _work(self) -> None:
        loop = asyncio.get_running_loop()
        while self._waiting:
            batch, self._waiting = self._waiting[:MAX_BATCH], self._waiting[MAX_BATCH:]
            try:
                vectors = await loop.run_in_executor(
                    self._thread, self._embed, [text for text, _ in batch]
                )
            except Exception as e:
                for _, future in batch:
                    if not future.done():
                        future.set_exception(e)
                continue
            for (_, future), vector in zip(batch, vectors, strict=True):
                if not future.done():
                    future.set_result(vector)

    async def embed(self, text: str) -> np.ndarray | None:
        """A unit vector, or None when the text is too long."""
        future = asyncio.get_running_loop().create_future()
        self._waiting.append((text, future))
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work())
        return await future

    async def similarity(self, a: str, b: str) -> float:
        va, vb = await asyncio.gather(self.embed(a), self.embed(b))
        return float(va @ vb) if va is not None and vb is not None else 0.0


def to_pgvector(v: np.ndarray) -> str:
    return str(v.tolist())
