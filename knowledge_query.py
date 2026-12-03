"""Find business information and recommend which result Exon should display."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from knowledge_text import contains_phrase, normalize_persian_text
from knowledge_store import KnowledgeStore, embed_passages


DEFAULT_RESULT_LIMIT = 3
MAX_RESULT_LIMIT = 10
MAX_QUERY_LENGTH = 1000
MIN_SIMILARITY = 0.80

_ACTIONS = {
    "business": "SHOW_BUSINESS",
    "doctor": "SHOW_DOCTOR",
    "specialty": "SHOW_SPECIALTY",
    "service": "SHOW_SERVICE",
}
_LABELS = {"business": "کلینیک کسب‌وکار", "doctor": "پزشک متخصص", "specialty": "تخصص پزشکی", "service": "خدمت پزشکی"}
_ENTITY_ALIASES = {
    "doctor": ("doctor", "physician", "person", "specialist"),
    "service": ("service",),
    "specialty": ("specialty", "speciality"),
    "business": ("business", "clinic", "medical_clinic"),
}
_INTENTS = (
    ("specialty", r"تخصص ها(?:یی)?|چه رشته|which specialties|what specialties"),
    ("doctor", r"\b(?:دکتر\w*|پزشک(?:ان|ها|هایی)?|متخصصان|متخصصین|doctor\w*|physician\w*)\b|چه کسی|(?:چه|کدام) (?:پزشکی|متخصص)"),
    ("specialty", r"چه تخصص|کدام تخصص|which specialt|what specialt"),
    ("business", r"\b(?:آدرس|نشانی|شعبه|address|location|business)\b|اطلاعات کلینیک|شماره تماس"),
    ("service", r"\b(?:خدمات\w*|خدمت\w*|ویزیت|انجام|service\w*)\b"),
)


@dataclass(frozen=True)
class _Entity:
    kind: str
    identifier: str
    name: str
    document_id: str
    business: dict[str, Any] | None
    data: dict[str, Any]
    keywords: tuple[str, ...]
    passage: str

    def result(self, similarity: float) -> dict[str, Any]:
        return {
            "type": self.kind, "id": self.identifier, "name": self.name, "document_id": self.document_id,
            "business": self.business, "data": self.data, "score": round(similarity, 4),
        }


def _normalize(value: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", normalize_persian_text(value)).split())


def _strings(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        return tuple(item for item in value if isinstance(item, str) and item.strip())
    return ()


def _records(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _kind(document: dict[str, Any]) -> str:
    declared = str(document.get("entity_type") or document.get("type") or document.get("role") or "").lower()
    prefix = document["id"].partition("-")[0].lower()
    for candidate in (declared, prefix):
        for kind, aliases in _ENTITY_ALIASES.items():
            if candidate in aliases:
                return kind
    return "business"


def _entity(
    kind: str, record: dict[str, Any], document_id: str, business: dict[str, Any] | None,
    related_keywords: tuple[str, ...] = (),
) -> _Entity:
    identifier = str(record.get("id") or record.get("name") or document_id)
    name = str(record.get("name") or record.get(f"{kind}_name") or record.get("specialty") or identifier)
    location = (business or {}).get("location")
    address = (*_strings(location.get("city")), *_strings(location.get("address"))) if isinstance(location, dict) else ()
    keywords = (*_strings(record.get("keywords")), *_strings(record.get("expertise")), *related_keywords)
    details = (
        *_strings(record.get("description")), *_strings(record.get("specialty")),
        *_strings(record.get("sub_specialties")), *keywords, *_strings(record.get("categories")),
        *_strings((business or {}).get("name")), *address,
    )
    passage = "، ".join(dict.fromkeys((f"{_LABELS[kind]} {name}", *details)))
    return _Entity(kind, identifier, name, document_id, business, record, keywords, passage)


@lru_cache(maxsize=64)
def _index_document(serialized: str) -> tuple[list[_Entity], list[list[float]]]:
    document = json.loads(serialized)
    document_id = document["id"]
    kind = _kind(document)
    business = None
    if kind == "business" or document.get("business_id"):
        name = document.get("business_name") or (document.get("name") if kind == "business" else None)
        business = {"id": str(document.get("business_id") or document_id), "name": str(name) if name else None}
        if isinstance(document.get("location"), dict):
            business["location"] = document["location"]

    entities = [_entity(kind, document, document_id, business)]
    services = _records(document.get("services"))
    staff = _records(document.get("staff"))
    services_by_id = {service["id"]: service for service in services if isinstance(service.get("id"), str)}
    for service in services:
        entities.append(_entity("service", service, document_id, business))
    for person in staff:
        if str(person.get("role", "doctor")).lower() not in _ENTITY_ALIASES["doctor"]:
            continue
        linked = tuple(
            item
            for service_id in _strings(person.get("services")) if service_id in services_by_id
            for item in (*_strings(services_by_id[service_id].get("name")), *_strings(services_by_id[service_id].get("keywords")))
        )
        entities.append(_entity("doctor", person, document_id, business, linked))

    specialties: dict[str, dict[str, Any]] = {}
    for entity in entities:
        if entity.kind in ("service", "doctor"):
            for name in _strings(entity.data.get("specialty")):
                group = specialties.setdefault(_normalize(name), {"id": name, "name": name, "service_ids": [], "doctor_ids": []})
                group[f"{entity.kind}_ids"].append(entity.identifier)
    entities.extend(_entity("specialty", record, document_id, business) for record in specialties.values())
    return entities, embed_passages([entity.passage for entity in entities])


def query_knowledge(store: KnowledgeStore, text: str, limit: int) -> dict[str, Any]:
    normalized = _normalize(text)
    preferred = next((kind for kind, pattern in _INTENTS if re.search(pattern, normalized)), None)
    vector, documents = store.nearest_documents(text, max(10, limit * 2))
    ranked = []
    for document in documents:
        entities, embeddings = _index_document(document)
        for entity, embedding in zip(entities, embeddings, strict=True):
            if preferred and entity.kind != preferred:
                continue
            similarity = sum(left * right for left, right in zip(vector, embedding, strict=True))
            names = (entity.name, entity.identifier)
            exact_name = any(contains_phrase(normalized, term) for name in names if (term := _normalize(name)))
            exact_keyword = any(contains_phrase(normalized, term) for keyword in entity.keywords if (term := _normalize(keyword)))
            if similarity < MIN_SIMILARITY and not (exact_name or exact_keyword):
                continue
            ranked.append((similarity + (0.10 if exact_name else 0.04 if exact_keyword else 0), similarity, exact_name or exact_keyword, entity))

    if not ranked:
        return {"action": "NO_MATCH", "results": []}

    ranked.sort(key=lambda hit: hit[0], reverse=True)
    top_rank, _, best_exact, best = ranked[0]
    matches = [
        entity.result(similarity)
        for rank, similarity, exact, entity in ranked
        if entity.kind == best.kind and rank >= top_rank - 0.06 and (not best_exact or exact)
    ]
    return {"action": _ACTIONS[best.kind], "results": matches[:limit]}
