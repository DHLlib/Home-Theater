"""BGE ONNX embedding 模型加载与编码（纯 CPU，可选依赖）。"""

from __future__ import annotations

import importlib.util
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

from app.config import settings
from app.constants import (
    EMBEDDING_MODEL_FILES,
    EMBEDDING_MODEL_FILE,
    EMBEDDING_MAX_SEQUENCE_LENGTH,
    EMBEDDING_QUERY_INSTRUCTION,
)

BACKEND_DIR = Path(__file__).resolve().parents[3]
_REQUIRED_MODULES = ("onnxruntime", "numpy", "tokenizers")


@dataclass(frozen=True)
class EmbeddingAvailability:
    dependencies_ok: bool
    missing_dependencies: tuple[str, ...]
    model_files_ok: bool
    missing_model_files: tuple[str, ...]
    model_dir: Path

    @property
    def available(self) -> bool:
        return self.dependencies_ok and self.model_files_ok


def resolve_model_dir() -> Path:
    if settings.embedding_model_dir:
        path = Path(settings.embedding_model_dir).expanduser()
        if not path.is_absolute():
            path = BACKEND_DIR / path
        return path.resolve()
    return (BACKEND_DIR / "models" / settings.embedding_model).resolve()


def read_model_dim() -> int:
    config_path = resolve_model_dir() / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    dim = int(config.get("hidden_size") or 0)
    if dim <= 0:
        raise RuntimeError("embedding 模型配置缺少 hidden_size")
    return dim


def check_availability() -> EmbeddingAvailability:
    missing_dependencies = tuple(
        name for name in _REQUIRED_MODULES if importlib.util.find_spec(name) is None
    )
    model_dir = resolve_model_dir()
    missing_files = tuple(
        name for name in EMBEDDING_MODEL_FILES if not (model_dir / name).is_file()
    )
    return EmbeddingAvailability(
        dependencies_ok=not missing_dependencies,
        missing_dependencies=missing_dependencies,
        model_files_ok=not missing_files,
        missing_model_files=missing_files,
        model_dir=model_dir,
    )


class TextEmbedder:
    """BGE-small-zh-v1.5 的单线程安全封装；一次编码调用内的分词与推理串行执行。"""

    def __init__(self, model_dir: Path, *, threads: int) -> None:
        if importlib.util.find_spec("onnxruntime") is None:
            raise RuntimeError("未安装 onnxruntime（EMBEDDING_ENABLED 需要安装 embedding 可选依赖）")
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._np = np
        self.model_dir = Path(model_dir)
        model_path = self.model_dir / EMBEDDING_MODEL_FILE
        if not model_path.is_file():
            raise RuntimeError(f"找不到 embedding 模型：{model_path}")

        config = json.loads((self.model_dir / "config.json").read_text(encoding="utf-8"))
        tokenizer_config = json.loads(
            (self.model_dir / "tokenizer_config.json").read_text(encoding="utf-8")
        )
        self.dim = int(config.get("hidden_size") or 0)
        if self.dim <= 0:
            raise RuntimeError("embedding 模型配置缺少 hidden_size")

        self.tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
        pad_token = tokenizer_config.get("pad_token") or "[PAD]"
        pad_id = self.tokenizer.token_to_id(pad_token)
        if pad_id is None:
            pad_id = config.get("pad_token_id", 0)
        self.tokenizer.enable_truncation(max_length=EMBEDDING_MAX_SEQUENCE_LENGTH)
        self.tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)

        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.log_severity_level = 3
        self.session = ort.InferenceSession(
            str(model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.input_names = [item.name for item in self.session.get_inputs()]
        self._lock = threading.Lock()

    def embed_passages(self, texts: list[str]) -> "np.ndarray":
        return self._embed(texts, prefix="")

    def embed_query(self, text: str) -> "np.ndarray":
        return self._embed([text], prefix=EMBEDDING_QUERY_INSTRUCTION)[0]

    def _embed(self, texts: list[str], *, prefix: str):
        if not texts:
            np = self._np
            return np.empty((0, self.dim), dtype=np.float32)
        np = self._np
        with self._lock:
            encodings = self.tokenizer.encode_batch([prefix + text for text in texts])
            input_ids = np.asarray([encoding.ids for encoding in encodings], dtype=np.int64)
            attention_mask = np.asarray(
                [encoding.attention_mask for encoding in encodings], dtype=np.int64
            )
            feeds = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in self.input_names:
                feeds["token_type_ids"] = np.zeros_like(input_ids)
            hidden = self.session.run(None, feeds)[0]
            # BGE 系列使用 CLS pooling + L2 normalize。
            pooled = hidden[:, 0, :]
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            pooled = pooled / np.maximum(norms, 1e-12)
            return pooled.astype(np.float32)


_embedder: TextEmbedder | None = None
_embedder_key: tuple[str, int] | None = None
_embedder_lock = threading.Lock()


def get_embedder() -> TextEmbedder:
    """按模型目录和线程数复用模型；模型加载不在事件循环线程执行由调用方保证。"""
    global _embedder, _embedder_key
    model_dir = resolve_model_dir()
    key = (str(model_dir), int(settings.embedding_threads))
    if _embedder is not None and _embedder_key == key:
        return _embedder
    with _embedder_lock:
        if _embedder is not None and _embedder_key == key:
            return _embedder
        _embedder = TextEmbedder(model_dir, threads=int(key[1]))
        _embedder_key = key
        return _embedder


def reset_embedder() -> None:
    """测试和配置热切换用。"""
    global _embedder, _embedder_key
    with _embedder_lock:
        _embedder = None
        _embedder_key = None


def model_files_ready() -> bool:
    return all((resolve_model_dir() / name).is_file() for name in EMBEDDING_MODEL_FILES)
