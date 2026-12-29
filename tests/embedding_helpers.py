import hashlib

import numpy as np


def fake_embed(texts, *, catalogue=False):
    """Words hashed into a small space: similar texts get similar vectors."""
    vectors = np.zeros((len(texts), 64), dtype=np.float32)
    for row, text in enumerate(texts):
        for word in text.lower().split():
            vectors[row, int(hashlib.md5(word.strip(".,").encode()).hexdigest(), 16) % 64] += 1
    return vectors / (np.linalg.norm(vectors, axis=1, keepdims=True) + 1e-9)
