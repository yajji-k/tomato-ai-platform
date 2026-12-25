"""Sentence embeddings with all-MiniLM-L6-v2, on the CPU, inside the gateway."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

MAX_TOKENS = 254  # the model reads 256, two of them are markers


class Embedder:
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
        self._pool = ThreadPoolExecutor(2, thread_name_prefix="embed")

    @classmethod
    def load(cls, directory: str) -> "Embedder | None":
        return cls(directory) if (Path(directory) / "model.onnx").exists() else None

    def _embed(self, text: str) -> np.ndarray | None:
        tokens = self._tokenizer.encode(text).ids
        if len(tokens) > MAX_TOKENS + 2:
            return None
        ids = np.array([tokens], dtype=np.int64)
        hidden = self._session.run(
            None,
            {
                "input_ids": ids,
                "attention_mask": np.ones_like(ids),
                "token_type_ids": np.zeros_like(ids),
            },
        )[0][0]
        mean = hidden.mean(axis=0)
        return mean / np.linalg.norm(mean)

    async def embed(self, text: str) -> np.ndarray | None:
        """A unit vector, or None when the text is too long to be represented whole."""
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._embed, text)

    async def similarity(self, a: str, b: str) -> float:
        va, vb = await asyncio.gather(self.embed(a), self.embed(b))
        return float(va @ vb) if va is not None and vb is not None else 0.0


def to_pgvector(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"
