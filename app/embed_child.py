"""Offline model2vec inference in a disposable process, streaming one .npy to stdout."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import numpy as np
from model2vec import StaticModel
from model2vec.types import StaticModelConfig
from safetensors import safe_open
from tokenizers import Tokenizer

BATCH = 256


class _MappedModel(StaticModel):
    """Inference-only model2vec 0.10 adapter for the image's dense embedding table.

    The general constructor retains every token string, sorts the vocabulary and
    deep-copies a tokenizer. This process already owns its tokenizer exclusively.
    Keep the library's encode, truncation, averaging and normalization code.
    """

    def __init__(self, root: Path, embedding: np.ndarray, config: StaticModelConfig):
        path = root / "tokenizer.json"
        # Unigram's Rust API doesn't expose unk_id. Read it before allocating
        # the tokenizer so both representations don't have to be live together.
        unknown = json.loads(path.read_bytes())["model"].get("unk_id")
        tokenizer = Tokenizer.from_file(str(path))
        tokenizer.no_padding()
        size = tokenizer.get_vocab_size()
        if size != len(embedding):
            raise ValueError("Embedding vocabulary mismatch")
        if hasattr(tokenizer.model, "unk_token"):
            token = tokenizer.model.unk_token
            unknown = tokenizer.token_to_id(token) if token is not None else None

        def token_lengths() -> Iterator[int]:
            for i in range(size):
                text = tokenizer.id_to_token(i)
                if text is None:
                    raise ValueError("Embedding vocabulary must have contiguous token IDs")
                yield len(text)

        lengths = np.fromiter(token_lengths(), np.int32, size)
        self.median_token_length = int(np.median(lengths))
        self.unk_token_id = unknown
        self.embedding = embedding
        self.tokenizer = tokenizer
        self.token_mapping = self.weights = None
        self.config = config
        self.max_length = config.get("max_length", 512)
        self.normalize = config.get("normalize", False)


def load_model(root: Path) -> StaticModel:
    if not root.is_dir():
        raise ValueError("Expected a local model directory")
    path = root / "model.safetensors"
    config_path = root / "config.json"
    if path.is_file() and config_path.is_file() and (root / "tokenizer.json").is_file():
        with safe_open(path, framework="numpy") as tensors:
            # safetensors validates offsets and file length. A single tensor
            # occupies the entire payload immediately after the JSON header.
            if tensors.keys() == ["embeddings"]:
                table = tensors.get_slice("embeddings")
                shape = tuple(table.get_shape())
                dtype = {"F16": "<f2", "F32": "<f4"}.get(table.get_dtype())
                if dtype and len(shape) == 2 and min(shape) > 0:
                    with path.open("rb") as stream:
                        offset = 8 + int.from_bytes(stream.read(8), "little")
                        weights = np.memmap(stream, dtype=dtype, mode="r", offset=offset, shape=shape)
                    return _MappedModel(root, weights, json.loads(config_path.read_bytes()))
    # Weighted, quantized and alternate layouts still use the standard loader.
    return StaticModel.from_pretrained(str(root), force_download=False)


def encode(model, texts, output, *, catalogue=False):
    dtype = np.float16 if catalogue else np.float32
    header = {"descr": np.dtype(dtype).str, "fortran_order": False, "shape": (len(texts), model.dim)}
    np.lib.format.write_array_header_1_0(output, header)
    for start in range(0, len(texts), BATCH):
        vectors = model.encode(texts[start:start + BATCH], use_multiprocessing=False)
        batch = np.asarray(vectors, dtype=np.float32)
        if catalogue:
            # Normalize at full precision before rounding into the index's storage format.
            batch = batch / (np.linalg.norm(batch, axis=1, keepdims=True) + 1e-9)
        output.write(batch.astype(dtype, copy=False).tobytes())


if __name__ == "__main__":
    encode(load_model(Path(sys.argv[1])), json.load(sys.stdin), sys.stdout.buffer,
           catalogue=sys.argv[2:] == ["--catalogue"])
