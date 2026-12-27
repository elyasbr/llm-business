"""Persist complete JSON documents and their multilingual embeddings in ChromaDB."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from knowledge_assets import validate_assets


_LOG = logging.getLogger(__name__)

EMBEDDING_MODEL = "intfloat/multilingual-e5-base"
OLLAMA_MODEL = "hf.co/tatsuyaaaaaaa/multilingual-e5-base-gguf:BF16"
_MODEL_REVISION = "d128750597153bb5987e10b1c3493a34e5a4502a"
_MOUNTED_MODEL = Path("/opt/embedding-model")
_MODEL_FILES = (
    "config.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "sentencepiece.bpe.model",
    "model.safetensors",
)
DEFAULT_COLLECTION = "clinic_knowledge"
MAX_DOCUMENT_BYTES = 64 * 1024
MODEL_MAX_TOKENS = 512


def embedding_backend() -> str:
    backend = os.environ.get("CLINIC_EMBEDDING_BACKEND", "transformers").strip().lower()
    if backend not in {"transformers", "ollama"}:
        raise ValueError("CLINIC_EMBEDDING_BACKEND must be transformers or ollama")
    return backend


def ollama_model_name() -> str:
    return os.environ.get("CLINIC_OLLAMA_MODEL", "").strip() or OLLAMA_MODEL


def open_chroma_client(path: Path):
    import chromadb
    from chromadb.config import Settings

    settings = Settings(anonymized_telemetry=False)
    url = os.environ.get("CLINIC_CHROMA_URL", "").strip()
    if not url:
        return chromadb.PersistentClient(path=str(path), settings=settings)
    address = urlsplit(url)
    if address.scheme not in {"http", "https"} or not address.hostname or address.path.rstrip("/"):
        raise ValueError("CLINIC_CHROMA_URL must be an HTTP(S) origin")
    use_tls = address.scheme == "https"
    return chromadb.HttpClient(
        host=address.hostname, port=address.port or (443 if use_tls else 80), ssl=use_tls, settings=settings,
    )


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


def business_scope(document: dict[str, Any]) -> str:
    try:
        return document_id(document.get("business_id", document.get("id")))
    except InvalidDocument as exc:
        raise InvalidDocument("فیلد business_id باید یک شناسهٔ معتبر باشد.") from exc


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


def _missing_model_files(path: Path) -> list[str]:
    return [name for name in _MODEL_FILES if not (path / name).is_file() or (path / name).stat().st_size == 0]


def _cached_model_path() -> Path:
    from huggingface_hub import constants, snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        cached = Path(snapshot_download(EMBEDDING_MODEL, revision=_MODEL_REVISION, local_files_only=True))
    except LocalEntryNotFoundError:
        absent = list(_MODEL_FILES)
    else:
        absent = _missing_model_files(cached)
        if not absent:
            return cached

    if constants.HF_HUB_OFFLINE:
        raise FileNotFoundError(f"Incomplete offline cache for {EMBEDDING_MODEL}. Missing: {', '.join(absent)}")
    _LOG.info("Downloading missing files for %s: %s", EMBEDDING_MODEL, ", ".join(absent))
    return Path(snapshot_download(EMBEDDING_MODEL, revision=_MODEL_REVISION, allow_patterns=list(_MODEL_FILES)))


@lru_cache(maxsize=1)
def embedding_model():
    os.environ.setdefault("USE_TF", "0")
    local_dir = os.environ.get("CLINIC_MODEL_DIR", "").strip()
    if local_dir:
        model_path = Path(local_dir)
    elif any((_MOUNTED_MODEL / name).is_file() for name in _MODEL_FILES):
        model_path = _MOUNTED_MODEL
    else:
        model_path = _cached_model_path()

    absent = _missing_model_files(model_path)
    if absent:
        raise FileNotFoundError(f"Incomplete embedding model at {model_path}. Missing: {', '.join(absent)}")

    from transformers import AutoModel, AutoTokenizer

    _LOG.info("Loading embedding model from %s", model_path)
    tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
    model = AutoModel.from_pretrained(model_path, local_files_only=True, use_safetensors=True)
    return tokenizer, model.eval()


class _OllamaContextLengthError(RuntimeError):
    pass


def _ollama_vectors(passages: list[str], prefix: str) -> list[list[float]]:
    address = os.environ.get("CLINIC_OLLAMA_URL", "").strip() or "http://127.0.0.1:11434"
    model = ollama_model_name()
    payload = {"model": model, "input": [f"{prefix}: {text}" for text in passages], "truncate": False}
    num_gpu = os.environ.get("CLINIC_OLLAMA_NUM_GPU", "").strip()
    if num_gpu:
        payload["options"] = {"num_gpu": int(num_gpu)}
    request = Request(
        f"{address.rstrip('/')}/api/embed",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=120) as response:
            data = json.load(response)
    except HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", errors="replace").lower()
        if exc.code == 400 and ("context length" in detail or "context window" in detail):
            raise _OllamaContextLengthError("Ollama input exceeds the embedding context") from exc
        raise RuntimeError(f"Ollama embedding request for {model!r} failed with HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise RuntimeError(f"Ollama embedding request for {model!r} failed") from exc

    vectors = data.get("embeddings") if isinstance(data, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(passages):
        raise RuntimeError("Unexpected embedding response from Ollama")
    for vector in vectors:
        if (not isinstance(vector, list) or len(vector) != 768
                or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in vector)):
            raise RuntimeError("Expected 768 finite values per multilingual E5 base embedding")
    return vectors


def _ollama_passage(text: str, prefix: str) -> list[list[float]]:
    try:
        return _ollama_vectors([text], prefix)
    except _OllamaContextLengthError:
        if len(text) < 2:
            raise
        middle = len(text) // 2
        split = text.rfind(" ", middle // 2, middle + 1)
        split = split if split > 0 else middle
        return _ollama_passage(text[:split], prefix) + _ollama_passage(text[split:], prefix)


def prepare_embedding_model() -> None:
    if embedding_backend() == "ollama":
        _ollama_vectors(["ready"], "query")
    else:
        embedding_model()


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
    if embedding_backend() == "ollama":
        vectors = _ollama_passage(text, prefix)
        combined = [sum(column) for column in zip(*vectors, strict=True)]
        norm = math.hypot(*combined)
        return [value / norm for value in combined] if norm else combined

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
    if embedding_backend() == "ollama":
        return [embed_text(passage) for passage in passages]
    return _encode_passages(passages, "passage").tolist()


class KnowledgeStore:
    def __init__(self, path: Path, collection_name: str = DEFAULT_COLLECTION) -> None:
        self.path = path
        self.collection_name = collection_name
        self._collection = None
        self._lock = threading.Lock()

    def _open_collection(self):
        if self._collection is None:
            client = open_chroma_client(self.path)
            collection = client.get_or_create_collection(name=self.collection_name, embedding_function=None)
            metadata = collection.metadata or {}
            model_name = metadata.get("embedding_model")
            current_model = (
                f"ollama:{ollama_model_name()}" if embedding_backend() == "ollama" else EMBEDDING_MODEL
            )
            if model_name is None and collection.count() == 0:
                collection.modify(metadata={**metadata, "embedding_model": current_model})
            elif model_name != current_model:
                raise RuntimeError(f"Collection {self.collection_name!r} uses a different embedding model.")
            self._backfill_business_scope(collection)
            self._collection = collection
        return self._collection

    def get(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            found = self._open_collection().get(ids=[identifier], include=["documents"])
            if not found["ids"]:
                raise DocumentNotFound(identifier)
            return json.loads(found["documents"][0])

    def check_collection(self) -> None:
        with self._lock:
            self._open_collection()

    def _backfill_business_scope(self, collection) -> None:
        # Legacy imports stored only the document and its vector. Include old records in scoped queries.
        for offset in range(0, collection.count(), 200):
            batch = collection.get(limit=200, offset=offset, include=["documents", "metadatas"])
            ids, metadata = [], []
            for identifier, serialized, existing in zip(batch["ids"], batch["documents"], batch["metadatas"], strict=True):
                try:
                    document = json.loads(serialized) if serialized else None
                except json.JSONDecodeError:
                    continue
                if not isinstance(document, dict):
                    continue
                try:
                    scope = business_scope(document)
                except InvalidDocument:
                    continue
                existing = existing or {}
                if existing.get("business_id") != scope:
                    ids.append(identifier)
                    metadata.append({**existing, "business_id": scope})
            if ids:
                collection.update(ids=ids, metadatas=metadata)

    def _matching_documents(self, documents: list[str], scopes: tuple[str, ...] | None) -> list[str]:
        matches = []
        for serialized in documents:
            try:
                document = json.loads(serialized) if serialized else None
            except json.JSONDecodeError:
                continue
            if (isinstance(document, dict) and isinstance(document.get("id"), str) and document["id"]
                    and (scopes is None or document.get("business_id", document["id"]) in scopes)):
                matches.append(serialized)
        return matches

    def documents_for_lookup(self, business_id: str | None) -> list[str]:
        scopes = (business_id,) if business_id is not None else None
        filters = {"where": {"business_id": business_id}} if scopes is not None else {}
        with self._lock:
            collection = self._open_collection()
            documents = []
            for offset in range(0, collection.count(), 200):
                batch = collection.get(limit=200, offset=offset, include=["documents"], **filters)
                documents.extend(self._matching_documents(batch["documents"], scopes))
                if len(batch["ids"]) < 200:
                    break
            return documents

    def nearest_documents(
        self, text: str, limit: int, *, scopes: tuple[str, ...] | None,
    ) -> tuple[list[float], list[str]]:
        filters = {} if scopes is None else {"where": {"business_id": {"$in": list(scopes)}}}
        with self._lock:
            collection = self._open_collection()
            count = collection.count()
            if count == 0:
                return [], []
            vector = embed_text(text, prefix="query")
            found = collection.query(
                query_embeddings=[vector], n_results=min(limit, count), include=["documents"], **filters,
            )
            return vector, self._matching_documents(found["documents"][0], scopes)

    def save(self, document: dict[str, Any], *, replace: bool) -> None:
        identifier = document_id(document.get("id"))
        scope = business_scope(document)
        try:
            validate_assets(document)
        except ValueError as exc:
            raise InvalidDocument(str(exc)) from exc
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
            write(ids=[identifier], documents=[serialized], embeddings=[vector], metadatas=[{"business_id": scope}])

    def delete(self, identifier: str) -> None:
        with self._lock:
            collection = self._open_collection()
            if not collection.get(ids=[identifier], include=[])["ids"]:
                raise DocumentNotFound(identifier)
            collection.delete(ids=[identifier])
