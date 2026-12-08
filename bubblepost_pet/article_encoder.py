"""Local BGE encoder and source character offsets for anonymous article passages."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import threading
import time


MODEL_REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
PROFILE = "bge-small-zh-v1.5/" + MODEL_REVISION + "/body-sentence-v2"
MODEL_FILES = {
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    "model_quantized.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
}


class ModelUnavailable(RuntimeError):
    pass


class ArticleEncoder:
    profile = PROFILE
    dimension = 512

    def __init__(self, directory):
        self.directory = Path(directory)
        self.lock = threading.Lock()
        self.session = None
        self.retry_after = 0.0

    def load(self):
        with self.lock:
            if self.session is not None:
                return
            if time.monotonic() < self.retry_after:
                raise ModelUnavailable("本地文章模型暂不可用")
            try:
                import numpy as np
                import onnxruntime as ort
                from tokenizers import Tokenizer

                files = {}
                for name, digest in MODEL_FILES.items():
                    data = (self.directory / name).read_bytes()
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise ValueError("文章模型文件校验失败")
                    files[name] = data
                tokenizer = Tokenizer.from_str(files["tokenizer.json"].decode("utf-8"))
                tokenizer.no_truncation()
                tokenizer.no_padding()
                options = ort.SessionOptions()
                options.intra_op_num_threads = 2
                options.inter_op_num_threads = 1
                session = ort.InferenceSession(files["model_quantized.onnx"], sess_options=options,
                                               providers=["CPUExecutionProvider"])
                self.np, self.tokenizer, self.session = np, tokenizer, session
            except Exception as error:
                self.retry_after = time.monotonic() + 30
                raise ModelUnavailable("请检查本地文章模型文件及 requirements-rag.txt 依赖") from error

    def passages(self, text):
        """Yield start, end and complete encoder input. Offsets refer to the untouched original chunk."""
        self.load()
        if not text.strip():
            return
        if len(self.tokenizer.encode(text).ids) <= 192:
            yield 0, len(text), text
            return
        for match in re.finditer(r"[^。！？!?\n]+[。！？!?]*|[。！？!?]+", text):
            sentence = match.group()
            offsets = self.tokenizer.encode(sentence, add_special_tokens=False).offsets
            first = 0
            while first < len(offsets):
                stop = min(first + 320, len(offsets))
                start_char = match.start() + (offsets[first][0] if first else 0)
                end_char = match.start() + (offsets[stop - 1][1] if stop < len(offsets) else len(sentence))
                yield start_char, end_char, text[start_char:end_char]
                if stop == len(offsets):
                    break
                first = stop - 32

    def token_count(self, text):
        self.load()
        return len(self.tokenizer.encode(text, add_special_tokens=False).ids)

    def encode(self, texts, *, query=False):
        self.load()
        # Both sides are short passages. The explicit title route already resolves named articles.
        rows = [self.tokenizer.encode(t).ids for t in texts]
        if query:
            rows = [r if len(r) <= 512 else r[:511] + [r[-1]] for r in rows]
        width = max(map(len, rows))
        if width > 512:
            raise ValueError("检索片段超过编码器窗口")
        np = self.np
        ids = np.zeros((len(rows), width), dtype=np.int64)
        mask = np.zeros_like(ids)
        for i, row in enumerate(rows):
            ids[i, :len(row)] = row
            mask[i, :len(row)] = 1
        inputs = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        try:
            hidden = self.session.run(None, {n.name: inputs[n.name] for n in self.session.get_inputs()})[0][:, 0, :]
            norms = np.linalg.norm(hidden, axis=1, keepdims=True)
            if hidden.shape != (len(rows), self.dimension) or not np.isfinite(norms).all() or (norms == 0).any():
                raise ValueError("文章模型输出无效")
            return (hidden / norms).astype("<f4")
        except Exception as error:
            raise ModelUnavailable("本地文章编码失败") from error
