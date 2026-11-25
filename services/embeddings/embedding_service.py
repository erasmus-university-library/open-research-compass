import os
import threading

import torch
from fastapi import FastAPI
from pydantic import BaseModel
from sentence_transformers import SentenceTransformer
from config import EMBEDDING_MODEL

app = FastAPI()


def _use_half_precision() -> bool:
    """fp16 only pays off on an accelerator; on a CPU it is far slower than fp32.

    EMBED_DTYPE=fp16 / fp32 forces a choice (fp16 restores the previous behaviour).
    """
    choice = os.getenv("EMBED_DTYPE", "auto").lower()
    if choice in ("fp16", "half"):
        return True
    if choice in ("fp32", "float32"):
        return False
    return torch.cuda.is_available() or torch.backends.mps.is_available()


print("Loading embedding model...")
model = SentenceTransformer(EMBEDDING_MODEL)
HALF = _use_half_precision()
if HALF:
    model = model.half()
embedding_dim = (
    model.get_sentence_embedding_dimension()
    )
model.encode("warmup")
print(f"Model loaded ({'fp16' if HALF else 'fp32'}).")

# Documents per forward pass in /embed_batch. Small, so a bulk request cannot starve
# the short /embed queries (live search) that share the same CPU cores.
BATCH_CHUNK = int(os.getenv("EMBED_BATCH_CHUNK", "4"))
# One bulk request at a time: concurrent or abandoned batches must not stack up.
_batch_lock = threading.Lock()


class EmbeddingRequest(BaseModel):
    text: str

@app.post("/embed")
async def embed(req: EmbeddingRequest):
    embedding = model.encode(req.text).tolist()

    return {
        "embedding": embedding,
        "embedding_dim":embedding_dim
    }


class EmbeddingBatchRequest(BaseModel):
    texts: list[str]


# Plain `def` so FastAPI runs it in a worker thread instead of blocking the
# event loop (the sync job sends batches here).
@app.post("/embed_batch")
def embed_batch(req: EmbeddingBatchRequest):
    embeddings = []
    with _batch_lock:
        for i in range(0, len(req.texts), BATCH_CHUNK):
            chunk = req.texts[i:i + BATCH_CHUNK]
            embeddings.extend(model.encode(
                chunk, batch_size=len(chunk), normalize_embeddings=True
            ).tolist())

    return {
        "embeddings": embeddings,
        "embedding_dim": embedding_dim
    }
