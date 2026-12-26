"""Local sentence embeddings (all-MiniLM-L6-v2, int8 ONNX).

Local because a remote embedding call would spend the whole gateway latency budget. Requests that
arrive together are embedded as one batch, so 50 at once cost a few batches rather than 50 runs.
"""
import asyncio
import logging
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from ..common.config import settings

log = logging.getLogger("tomato.embed")
DIM = 384


class Embedder:
    MAX_BATCH = 16

    def __init__(self, model_dir: str | None = None):
        self.dir = Path(model_dir or settings.model_dir)
        self.session = None
        self.pool = ThreadPoolExecutor(1, "embed")
        self.queue: asyncio.Queue | None = None
        self.task = None
        self.lru: OrderedDict[str, np.ndarray] = OrderedDict()

    @property
    def ready(self) -> bool:
        return self.session is not None

    @property
    def backlog(self) -> int:
        return self.queue.qsize() if self.queue else 0

    def load(self) -> bool:
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = opts.inter_op_num_threads = 1
            self.tok = Tokenizer.from_file(str(self.dir / "tokenizer.json"))
            self.tok.enable_truncation(256)
            self.tok.enable_padding()
            self.session = ort.InferenceSession(str(self.dir / "model.onnx"), opts, providers=["CPUExecutionProvider"])
            self.encode(["warm up"])
            return True
        except Exception as e:
            self.session = None
            log.error("embedding model unavailable (%s). Run scripts/fetch_model.py. "
                      "Until then the cache matches exact text only.", e)
            return False

    def encode(self, texts: list[str]) -> np.ndarray:
        enc = self.tok.encode_batch(texts)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        hidden = self.session.run(None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})[0]
        m = mask[..., None].astype(np.float32)
        v = (hidden * m).sum(1) / m.sum(1)
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    async def embed(self, text: str) -> np.ndarray | None:
        if not self.ready:
            return None
        if text in self.lru:
            self.lru.move_to_end(text)
            return self.lru[text]
        if self.task is None or self.task.done():
            self.queue = asyncio.Queue()
            self.task = asyncio.create_task(self._loop())
        fut = asyncio.get_running_loop().create_future()
        self.queue.put_nowait((text, fut))
        return await fut

    async def _loop(self):
        loop = asyncio.get_running_loop()
        while True:
            batch = [await self.queue.get()]
            while len(batch) < self.MAX_BATCH and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            try:
                vecs = await loop.run_in_executor(self.pool, self.encode, [t for t, _ in batch])
            except Exception as e:
                log.exception("embedding failed")
                for _, f in batch:
                    if not f.done():
                        f.set_exception(RuntimeError(str(e)))
                continue
            for (t, f), v in zip(batch, vecs):
                self.lru[t] = v
                if len(self.lru) > 2048:
                    self.lru.popitem(last=False)
                if not f.done():
                    f.set_result(v)


embedder = Embedder()
