"""A local, CPU-only meaning index of public vacancies: one shared file, no tokens, no API.

Each vacancy is reduced to the words that say something (no stop words, nothing that
appears in more than one in five vacancies) and turned into a vector by a static
model2vec model. Static models average word vectors, so generic job-ad words would
only blur the meaning; dropping them makes the vectors sharper and faster.

Only the worker uses the model, each time in a short-lived child process
(`embed_child.py`), so its memory is returned at once. The web process reads the stored
vectors for small selections. Large reranks run on the worker. Without a model the index
is simply absent and ranking works as before.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import config, feedback, memory, store
from .config import env
from .store.learning import public_texts

log = logging.getLogger("jobcraft")

COMMON_SHARE = 0.2
MAX_WORDS = 300
WORD = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9\-]+")
COUNTED = re.compile(r"[a-zà-ÿ]{4,}")  # the words feedback counts per vacancy

_model_lock = threading.Lock()  # only one tokenizer resident at a time
_refresh_lock = threading.Lock()
_cache: dict = {}
ROOT = Path(__file__).resolve().parent.parent


def model_path() -> str:
    return env("EMBED_MODEL").strip()


def model_available() -> bool:
    """A local folder in a process that may run it: the web container has too little memory."""
    path = model_path()
    if env("APP_ROLE").strip() == "web":
        return False
    return bool(path) and path != "0" and Path(path, "model.safetensors").exists()


def _index_file() -> Path:
    return config.DATA_DIR / "index" / "public-vacancies.npz"


def embed(texts: list[str], *, catalogue: bool = False) -> np.ndarray:
    """Unit vectors, one row per text, made by the model in a child process."""
    with _model_lock, tempfile.TemporaryFile() as output:
        subprocess.run(
            [sys.executable, "-m", "app.embed_child", model_path()] + (["--catalogue"] if catalogue else []),
            input=json.dumps(texts).encode(),
            stdout=output, stderr=subprocess.PIPE,
            env={**os.environ, "HF_HUB_OFFLINE": "1"},
            check=True,
            timeout=900,
            cwd=ROOT,
        )
        output.seek(0)
        vectors = np.load(output, allow_pickle=False)
    if catalogue:
        return vectors
    # np.linalg.norm squares its input. Bound that temporary and reuse the writable
    # decode buffer instead of materializing a second catalogue-sized matrix.
    for start in range(0, len(vectors), 2048):
        batch = vectors[start:start + 2048]
        batch /= np.linalg.norm(batch, axis=1, keepdims=True) + 1e-9
    return vectors


def key_text(title: str | None, description: str | None, df: dict[str, int], total: int) -> str:
    """The title plus the words that tell this vacancy apart from the others."""
    words = []
    for word in WORD.findall(description or ""):
        low = word.lower()
        if COUNTED.fullmatch(low):
            count = df.get(low, 0)
            if low in feedback.STOPWORDS or count < 2 or (total and count / total > COMMON_SHARE):
                continue
        elif not (word.isupper() and 2 <= len(word) <= 6):  # keep ICT, HR, BIM and the like
            continue
        words.append(word)
        if len(words) >= MAX_WORDS:
            break
    return f"{title or ''}. {' '.join(words)}".strip()


@lru_cache(maxsize=4)
def _fingerprint(files: tuple) -> str:
    digest = hashlib.sha256(b"public-key-text-v2")
    for path, *_stamp in files:
        with path.open("rb") as handle:
            digest.update(hashlib.file_digest(handle, "sha256").digest())
    return digest.hexdigest()


def model_key() -> str:
    """Different model weights or tokenizer invalidate both job and wish vectors."""
    root = Path(model_path())
    files = []
    for name in ("config.json", "model.safetensors", "tokenizer.json"):
        path = root / name
        if path.is_file():
            info = path.stat()
            files.append((path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return _fingerprint(tuple(files))


@dataclass(frozen=True)
class Index:
    ids: np.ndarray
    vectors: np.ndarray
    hashes: list[str]
    keys: list[str]
    vocabulary: str
    rows: dict[int, int]

    def __getitem__(self, number: int) -> np.ndarray:
        return (self.ids, self.vectors)[number]


def _finite(vectors: np.ndarray) -> bool:
    """Bound the validation mask even for a full catalogue rebuild."""
    return all(np.isfinite(vectors[i:i + 2048]).all() for i in range(0, len(vectors), 2048))


def load() -> Index | None:
    """An atomic snapshot. Ignore retired, corrupt or incompatible caches until refresh."""
    path = _index_file()
    try:
        if path.is_symlink() or path.parent.is_symlink():
            return None
        info = path.stat()
        if info.st_nlink != 1:
            return None
        model = model_key()
        stamp = (path, info.st_ino, info.st_size, info.st_mtime_ns, model)
        cached = _cache.get("snapshot")
        if cached and cached[0] == stamp:
            return cached[1]
        with np.load(path, allow_pickle=False) as data:
            if data["model"].item() != model:
                return None
            ids, hashes, keys, vectors = (data[key] for key in ("ids", "hashes", "keys", "vectors"))
            vocab = data["vocabulary"].item()
            width = data["width"].item()
            if (ids.ndim != 1 or ids.dtype != np.int64 or not len(ids) or np.any(ids < 1)
                    or np.any(ids[1:] <= ids[:-1]) or hashes.shape != ids.shape or keys.shape != ids.shape
                    or hashes.dtype.kind != "U" or keys.dtype.kind not in ("U", "S") or not isinstance(vocab, str)
                    or type(width) is not int or width < 1 or vectors.shape != (len(ids), width)
                    or vectors.dtype != np.float16 or not _finite(vectors)):
                return None
            # Older snapshots stored hexadecimal keys as four-byte Unicode.
            key_list = [key.decode("ascii") for key in keys] if keys.dtype.kind == "S" else keys.tolist()
            index = Index(ids, vectors, hashes.tolist(), key_list, vocab,
                          {int(job_id): i for i, job_id in enumerate(ids)})
        _cache["snapshot"] = (stamp, index)
        return index
    except (OSError, EOFError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
        return None


def refresh() -> int:
    """Index new or changed vacancies and forget removed ones; returns how many were embedded."""
    if not model_available():
        return 0
    with _refresh_lock:
        return _refresh()


def _refresh() -> int:
    model = model_key()
    with memory.catalogue():
        index = load()
        if store.meta_get("token_df_catalogue") != store.catalogue_stamp():
            feedback.refresh_document_frequency()
        counts, total = feedback._document_frequency()
        # A word can cross a frequency threshold after another vacancy changes.
        vocabulary = hashlib.sha256(" ".join(sorted(
            word for word, n in counts.items() if n >= 2 and n <= total * COMMON_SHARE
        )).encode()).hexdigest()
        same_words = index is not None and index.vocabulary == vocabulary
        ids: list[int] = []
        hashes, keys, texts, todo, reuse = [], [], [], [], []
        with public_texts(for_index=True) as rows:
            for row in rows:
                pos = len(ids)
                job_id, digest = row["id"], row["content_hash"] or ""
                ids.append(job_id)
                hashes.append(digest)
                old = index.rows.get(job_id) if index is not None else None
                if index is not None and old is not None and same_words and digest and digest == index.hashes[old]:
                    keys.append(index.keys[old])
                    reuse.append((pos, old))
                    continue
                text = key_text(row["title"], row["description"], counts, total)
                key = hashlib.sha256(text.encode()).hexdigest()
                keys.append(key)
                if index is not None and old is not None and digest == index.hashes[old] and key == index.keys[old]:
                    reuse.append((pos, old))
                else:
                    texts.append(text)
                    todo.append(pos)
    path = _index_file()
    if path.parent.is_symlink():
        raise ValueError("Invalid index folder")
    if not ids:
        path.unlink(missing_ok=True)
        _cache.clear()
        return 0
    if index is not None and not todo and same_words and len(ids) == len(index.ids):
        return 0
    # Release the catalogue before starting the memory-intensive short-lived child.
    fresh = embed(texts, catalogue=True) if texts else None
    del texts, counts
    if model != model_key():
        raise RuntimeError("Embedding model changed during refresh")
    if fresh is not None and (fresh.ndim != 2 or not fresh.shape[1] or fresh.shape[0] != len(todo) or not _finite(fresh)):
        raise ValueError("Invalid model results")
    if not reuse:
        assert fresh is not None  # non-empty catalogue with every row newly embedded
        vectors = fresh.astype(np.float16, copy=False)
        width = vectors.shape[1]
    else:
        assert index is not None  # reuse positions only come from the previous index
        width = fresh.shape[1] if fresh is not None else index.vectors.shape[1]
        vectors = np.empty((len(ids), width), dtype=np.float16)
        for pos, old in reuse:
            vectors[pos] = index.vectors[old]
        if todo:
            vectors[todo] = fresh
    del fresh, reuse
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            np.savez(output, model=model, width=width, ids=np.asarray(ids, dtype=np.int64), hashes=hashes,
                     keys=np.asarray(keys, dtype="S64"),
                     vocabulary=vocabulary, vectors=vectors)
            output.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    log.info("vacancy index: %d embedded, %d in total", len(todo), len(ids))
    return len(todo)
