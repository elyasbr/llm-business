"""Persist complete JSON documents and their multilingual embeddings in ChromaDB."""

from __future__ import annotations

import json
import logging
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator


_LOG = logging.getLogger(__name__)

EMBEDDING_MODEL = "intfloat/multilingual-e5-base"
DEFAULT_COLLECTION = "clinic_knowledge"
MAX_DOCUMENT_BYTES = 64 * 1024
MODEL_MAX_TOKENS = 512


class InvalidDocument(ValueError):
    """The supplied document or ID is invalid."""


class DocumentExists(Exception):
    """Create was called with an existing document ID."""


class DocumentNotFound(Exception):
    """The requested document is absent."""


def document_id(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or value != value.strip():
        raise InvalidDocument("فیلد id باید یک رشتهٔ غیرخالی تا ۲۵۶ نویسه باشد و فاصلهٔ ابتدا یا انتها نداشته باشد.")
    if any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise InvalidDocument("شناسهٔ سند نویسهٔ نامعتبر دارد.")
    return value


def serialize_document(document: dict[str, Any]) -> str:
    try:
        serialized = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(serialized.encode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise InvalidDocument("محتوای سند باید JSON معتبر باشد.") from exc
    if size > MAX_DOCUMENT_BYTES:
        raise InvalidDocument("اندازهٔ سند نباید از ۶۴ کیلوبایت بیشتر باشد.")
    return serialized


def _text_values(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _text_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _text_values(item)
    elif isinstance(value, str) and value.strip():
        yield value
    elif isinstance(value, (int, float)):
        yield str(value)


@lru_cache(maxsize=1)
def embedding_model():
    os.environ.setdefault("USE_TF", "0")
    from transformers import AutoModel, AutoTokenizer

    local_dir = os.environ.get("CLINIC_MODEL_DIR", "").strip()
    if local_dir:
        model_path = Path(local_dir)
        if not model_path.is_dir():
            raise FileNotFoundError(f"Embedding model directory does not exist: {model_path}")
        _LOG.info("Loading embedding model from %s", model_path)
        tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
        model = AutoModel.from_pretrained(model_path, local_files_only=True, use_safetensors=True)
        return tokenizer, model.eval()

    try:
        tokenizer = AutoTokenizer.from_pretrained(EMBEDDING_MODEL, local_files_only=True)
        model = AutoModel.from_pretrained(EMBEDDING_MODEL, local_files_only=True, use_safetensors=True)
    except OSError:
        if os.environ.get("HF_HUB_OFFLINE", "").upper() in {"1", "ON", "YES", "TRUE"}:
            raise
        _LOG.info("Downloading %s from Hugging Face, including about 1.1 GB of model weights", EMBEDDING_MODEL)
        tokenizer = AutoTokenizer.from_pretrained(EMBEDDING_MODEL)
        model = AutoModel.from_pretrained(EMBEDDING_MODEL, use_safetensors=True)
    return tokenizer, model.eval()


def _encode_passages(passages: list[str], prefix: str):
    import torch
    from torch.nn.functional import normalize

    tokenizer, model = embedding_model()
    vectors = []
    with torch.inference_mode():
        for start in range(0, len(passages), 4):
            batch = tokenizer(
                [f"{prefix}: {passage}" for passage in passages[start:start + 4]],
                max_length=MODEL_MAX_TOKENS, padding=True, truncation=True, return_tensors="pt",
            )
            hidden = model(**batch).last_hidden_state
            mask = batch["attention_mask"].unsqueeze(-1)
            mean = (hidden * mask).sum(dim=1) / mask.sum(dim=1)
            vectors.append(normalize(mean, dim=1))
        return torch.cat(vectors)


def embed_text(text: str, *, prefix: str = "passage") -> list[float]:
    from torch.nn.functional import normalize

    tokenizer, _ = embedding_model()
    tokens = tokenizer.encode(text, add_special_tokens=False, verbose=False)
    passage_size = MODEL_MAX_TOKENS - 16
    passages = [text]
    if len(tokens) > passage_size:
        passages = [tokenizer.decode(tokens[start:start + passage_size])
                    for start in range(0, len(tokens), passage_size)]
    return normalize(_encode_passages(passages, prefix).mean(dim=0), dim=0).tolist()


def embed_passages(passages: list[str]) -> list[list[float]]:
    return _encode_passages(passages, "passage").tolist()


class KnowledgeStore:
    def __init__(self, path: Path, collection_name: str = DEFAULT_COLLECTION) -> None:
        self.path = path
        self.collection_name = collection_name
        self._collection = None
        self._lock = threading.Lock()

    def _open_collection(self):
        if self._collection is None:
            import chromadb
            from chromadb.config import Settings

            client = chromadb.PersistentClient(path=str(self.path), settings=Settings(anonymized_telemetry=False))
            collection = client.get_or_create_collection(name=self.collection_name, embedding_function=None)
            metadata = collection.metadata or {}
            model_name = metadata.get("embedding_model")
            if model_name is None and collection.count() == 0:
                collection.modify(metadata={**metadata, "embedding_model": EMBEDDING_MODEL})
            elif model_name != EMBEDDING_MODEL:
                raise RuntimeError(f"Collection {self.collection_name!r} uses a different embedding model.")
            self._collection = collection
        return self._collection

    def get(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            found = self._open_collection().get(ids=[identifier], include=["documents"])
            if not found["ids"]:
                raise DocumentNotFound(identifier)
            return json.loads(found["documents"][0])

    def nearest_documents(self, text: str, limit: int) -> tuple[list[float], list[str]]:
        with self._lock:
            collection = self._open_collection()
            count = collection.count()
            if count == 0:
                return [], []
            vector = embed_text(text, prefix="query")
            found = collection.query(query_embeddings=[vector], n_results=min(limit, count), include=["documents"])
            return vector, found["documents"][0]

    def save(self, document: dict[str, Any], *, replace: bool) -> None:
        identifier = document_id(document.get("id"))
        serialized = serialize_document(document)
        with self._lock:
            collection = self._open_collection()
            exists = bool(collection.get(ids=[identifier], include=[])["ids"])
            if replace and not exists:
                raise DocumentNotFound(identifier)
            if not replace and exists:
                raise DocumentExists(identifier)
            vector = embed_text("\n".join(_text_values(document)))
            write = collection.update if replace else collection.add
            write(ids=[identifier], documents=[serialized], embeddings=[vector])

    def delete(self, identifier: str) -> None:
        with self._lock:
            collection = self._open_collection()
            if not collection.get(ids=[identifier], include=[])["ids"]:
                raise DocumentNotFound(identifier)
            collection.delete(ids=[identifier])
