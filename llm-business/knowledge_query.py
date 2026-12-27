"""Find business information and recommend which result Exon should display."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from knowledge_text import DoctorProfile, KnowledgeTopic, contains_phrase, doctor_label, format_prices, looks_like_surname, normalize_persian_text
from knowledge_store import KnowledgeStore, embed_passages, embed_text


DEFAULT_RESULT_LIMIT = 3
MAX_RESULT_LIMIT = 10
MAX_QUERY_LENGTH = 1000
MIN_SIMILARITY = 0.80
_PRICE_QUERY = re.compile(r"\b(?:قیمت|هزینه|تعرفه|نرخ|چقدر\w*|price|cost|fees?)\b")
_PRICE_STOPWORDS = {
    "قیمت", "هزینه", "تعرفه", "نرخ", "چقدر", "چقدره", "چند", "است", "چیست", "برای",
    "دکتر", "پزشک", "خانم", "آقای", "و", "با", "در", "چنده", "price", "cost", "fee", "fees", "of", "the",
}

_FACILITY_MARKER = re.compile(r"\b(?:کلینیک|درمانگاه|بیمارستان|مرکز درمانی|clinic|hospital)\b")
_FACILITY_END = re.compile(
    r"\b(?:کجا\w*|چقدر\w*|چیست|چیه|چه|کدام|هست\w*|است|دارد|داره|می|قیمت|تعرفه|هزینه|نوبت|"
    r"آدرس|نشانی|شماره|خدمات|خدمت|تخصص|انجام|ویزیت|where|address|price|services?)\b"
)
_FACILITY_QUALIFIERS = {"تخصصی", "فوق", "عمومی", "درمانی", "پزشکی", "specialist", "general"}
_SPECIALTY_PRICE_WORDS = {"خدمات", "خدمت", "تخصص", "متخصص", "services", "specialty"}
_DOCTOR_NAME_TITLE = re.compile(r"^(?:(?:آقای|خانم) )?(?:دکتر|پزشک|doctor|dr) ")
_DOCTOR_SEARCH_WORDS = {
    "برای", "چه", "کی", "کجا", "کجاس", "کدوم", "کدام", "بهتر", "معرفی", "می", "میخوام", "میخواستم",
    "نوبت", "وقت", "خالی", "خدمات", "ویزیت", "تخصص", "متخصص", "قیمت", "هزینه", "تعرفه", "آدرس",
    "کلینیک", "مطب", "شعبه", "شماره", "بیمه", "داره", "دارد", "چطور", "اطلاعات",
    "درد", "آسیب", "بیمار", "قلب", "عروق", "پوست", "مو", "گوش", "حلق", "بینی", "ارتوپد", "ارتوپدی",
    "داخلی", "عمومی", "روانشناس", "کودک", "کودکان", "اطفال", "زنان", "زایمان", "چشم", "چشمپزشک",
    "نزدیک", "آنلاین", "خوب", "گوشم", "ریه", "مغز", "اعصاب", "دندان", "تغذیه",
    "what", "which", "for", "available", "specialist", "cardiology", "dermatology", "orthopedics",
}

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
_FOLLOW_UP_FIELDS = {
    "price": r"(?:هزینه|قیمت|تعرفه)(?:ش| اش)?(?: ویزیت(?:ش| اش)?)?|ویزیت(?:ش| اش)?",
    "specialty": r"(?:تخصص|رشته)(?:ش| اش)?",
    "insurance": r"بیمه(?:(?: ها| های| هاش| هاشون| شون| اش)|ش)?",
    "address": r"(?:آدرس|نشانی|مطب)(?:ش| اش)?",
    "services": r"(?:خدمات|خدمت ها)(?:ش| اش)?",
}
_FOLLOW_UP_SUBJECT = r"(?:همون|همان|این|اون) (?:دکتر|پزشک|کلینیک|خدمت)"
_FOLLOW_UP_END = (
    r"چقدره|چقدر است|چنده|چند است|چیه|چیست|چی|کجاست|کجاس|کجا است|کدومه|کدام است|رو بگو"
    r"|(?:چی|چه|کدوم|کدام) (?:داره|دارد|قبول می کنه|قبول می کند)"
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
    asset: dict[str, Any] | None = None

    def result(self, similarity: float, provider: _Entity | None = None) -> dict[str, Any]:
        result = {
            "type": self.kind, "id": self.identifier, "name": self.name, "document_id": self.document_id,
            "business": self.business, "data": self.data, "score": round(similarity, 4),
        }
        if self.asset is not None:
            result["asset"] = self.asset
        if provider is not None:
            provider_asset = next(item for item in provider.asset["services"] if item["service_id"] == self.identifier)
            result["asset"] = {
                **(self.asset or {}), "price": provider_asset["price"] or (self.asset or {}).get("price", []),
                "doctor_id": provider.identifier, "doctor_name": provider.name,
            }
        return result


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
    asset: dict[str, Any] | None = None,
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
    return _Entity(kind, identifier, name, document_id, business, record, keywords, passage, asset)


def _organization_records(parties: Any, registry: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(parties, list):
        return []
    return [dict(party) if isinstance(party, dict) else registry.get(party, {"id": party})
            for party in parties if isinstance(party, str) or isinstance(party, dict) and isinstance(party.get("id"), str)]


def _doctor_asset(
    person: dict[str, Any], services: dict[str, dict[str, Any]], registry: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    overrides = {item["service_id"]: _records(item.get("price")) for item in _records(person.get("service_prices"))
                 if isinstance(item.get("service_id"), str)}
    linked_services = []
    for identifier in _strings(person.get("services")):
        service = services.get(identifier, {})
        linked_services.append({
            "service_id": identifier, "name": service.get("name"), "specialty": list(_strings(service.get("specialty"))),
            "price": overrides.get(identifier, _records(service.get("price"))),
            "contract_parties": _organization_records(service.get("contract_parties"), registry),
        })
    return {
        "services": linked_services,
        "supported_organizations": _organization_records(person.get("supported_organizations"), registry),
    }


def _specialty_record(record: dict[str, Any]) -> dict[str, Any]:
    return {**record, "specialty": list(_strings(record.get("specialty")))}


def _facility_parts(value: str) -> tuple[str | None, str]:
    normalized = _normalize(value)
    marker = _FACILITY_MARKER.match(normalized)
    words = (normalized[marker.end():] if marker else normalized).split()
    while words and words[0] in _FACILITY_QUALIFIERS:
        words.pop(0)
    family = ("hospital" if marker.group() in ("بیمارستان", "hospital") else "clinic") if marker else None
    return family, " ".join(words)


def _requested_facility(normalized: str) -> tuple[str, str, str] | None:
    marker = _FACILITY_MARKER.search(normalized)
    if marker is None:
        return None
    tail = normalized[marker.end():].strip()
    boundary = _FACILITY_END.search(tail)
    name = tail[:boundary.start()] if boundary else tail
    family, key = _facility_parts(f"{marker.group()} {name}")
    if not key:
        return None
    intent_text = f"{normalized[:marker.start()]} {tail[boundary.start():] if boundary else ''}".strip()
    return family, key, intent_text


def _facility_documents(store: KnowledgeStore, family: str, key: str, business_id: str | None) -> tuple[tuple[str, ...], list[str]]:
    scopes: dict[str, None] = {}
    roots = []
    for serialized in store.documents_for_lookup(business_id):
        document = json.loads(serialized)
        is_business = _kind(document) == "business"
        names = _strings(document.get("business_name"))
        if is_business:
            names += (*_strings(document.get("name")), *_strings(document.get("aliases")))
        names += _strings(document.get("business_aliases"))
        declared = str(document.get("business_type") or "").lower()
        declared_family = "hospital" if declared == "hospital" else "clinic" if declared in {"clinic", "medical_clinic"} else None
        if not any((name_family or declared_family or family) == family and name_key == key
                   for name_family, name_key in map(_facility_parts, names)):
            continue
        scope = document.get("business_id", document["id"])
        if not isinstance(scope, str) or not scope:
            continue
        scopes[scope] = None
        if is_business:
            roots.append(serialized)
    return tuple(scopes), roots


@lru_cache(maxsize=64)
def _document_entities(serialized: str) -> list[_Entity]:
    document = json.loads(serialized)
    document_id = document["id"]
    kind = _kind(document)
    name = document.get("business_name") or (document.get("name") if kind == "business" else None)
    business = {"id": str(document.get("business_id") or document_id), "name": str(name) if name else None}
    if isinstance(document.get("location"), dict):
        business["location"] = document["location"]

    services = _records(document.get("services"))
    staff = _records(document.get("staff"))
    services_by_id = {service["id"]: service for service in services if isinstance(service.get("id"), str)}
    registry = {org["id"]: org for org in _records(document.get("contract_parties")) if isinstance(org.get("id"), str)}
    root_asset = None
    if kind == "business":
        root_asset = {"contract_parties": list(registry.values())}
    elif kind == "doctor":
        root_asset = _doctor_asset(document, services_by_id, registry)
    elif kind == "service":
        root_asset = {"price": _records(document.get("price")), "contract_parties": list(registry.values())}
    record = _specialty_record(document) if kind in {"doctor", "service"} else document
    entities = [_entity(kind, record, document_id, business, asset=root_asset)]
    for service in services:
        asset = {
            "price": _records(service.get("price")),
            "contract_parties": _organization_records(service.get("contract_parties"), registry),
        }
        record = {**_specialty_record(service), "contract_parties": asset["contract_parties"]}
        entities.append(_entity("service", record, document_id, business, asset=asset))
    for person in staff:
        if str(person.get("role", "doctor")).lower() not in _ENTITY_ALIASES["doctor"]:
            continue
        linked = tuple(
            item
            for service_id in _strings(person.get("services")) if service_id in services_by_id
            for item in (*_strings(services_by_id[service_id].get("name")), *_strings(services_by_id[service_id].get("keywords")))
        )
        entities.append(_entity("doctor", _specialty_record(person), document_id, business, linked, _doctor_asset(person, services_by_id, registry)))

    specialties: dict[str, dict[str, Any]] = {}
    for entity in entities:
        if entity.kind in ("service", "doctor"):
            for name in _strings(entity.data.get("specialty")):
                group = specialties.setdefault(_normalize(name), {"id": name, "name": name, "service_ids": [], "doctor_ids": []})
                group[f"{entity.kind}_ids"].append(entity.identifier)
    entities.extend(_entity("specialty", record, document_id, business) for record in specialties.values())
    return entities


@lru_cache(maxsize=64)
def _index_document(serialized: str) -> tuple[list[_Entity], list[list[float]]]:
    entities = _document_entities(serialized)
    return entities, embed_passages([entity.passage for entity in entities])


def _doctor_surnames(entity: _Entity) -> tuple[str, ...]:
    explicit = _strings(entity.data.get("last_name"))
    words = _normalize(entity.name).split()
    return explicit or ((words[-1],) if len(words) > 1 else ())


def _names_match(normalized: str, entity: _Entity, *, by_surname: bool = False) -> bool:
    names = (entity.name, entity.identifier)
    if entity.kind == "doctor":
        names += (re.sub(r"^(?:دکتر|doctor|dr)\s+", "", _normalize(entity.name)),)
        if by_surname:
            names += _doctor_surnames(entity)
    return any(contains_phrase(normalized, term) for name in names if (term := _normalize(name)))


def _doctor_lookup_term(text: str) -> str:
    term = _normalize(text)
    term = re.sub(r"^(?:(?:آقای|خانم|دکتر|پزشک|doctor|dr)\s+)+", "", term)
    return re.sub(r"\s+(?:کیست|کیه|کجاست|(?:رو )?(?:دارید|دارین)|هست|هستن)$", "", term)


def _requested_doctor_name(text: str) -> str | None:
    if not _DOCTOR_NAME_TITLE.match(_normalize(text)):
        return None
    name = _doctor_lookup_term(text)
    words = name.split()
    if 1 <= len(words) <= 5 and all(word.isalpha() and word not in _DOCTOR_SEARCH_WORDS for word in words):
        return name
    return None


def doctor_surname_query(text: str) -> str | None:
    term = _doctor_lookup_term(text)
    return term if looks_like_surname(term) else None


def is_doctor_name_query(text: str, hit: dict[str, Any]) -> bool:
    term = _doctor_lookup_term(text)
    name = _doctor_lookup_term(hit["name"])
    explicit = _strings(hit["data"].get("last_name"))
    surnames = tuple(_normalize(value) for value in explicit) or tuple(name.split()[-1:])
    return bool(term and term in (name, _normalize(hit["id"]), *surnames))


def _doctors_in_scope(store: KnowledgeStore, scope: str | None) -> Iterator[_Entity]:
    for document in store.documents_for_lookup(scope):
        yield from (entity for entity in _document_entities(document) if entity.kind == "doctor")


def _asset_price(value: Any) -> str:
    return format_prices(
        (item["currency"], item["amount"]) for item in _records(value)
        if isinstance(item.get("currency"), str) and type(item.get("amount")) in (int, float)
    )


def _visit_fees(asset: dict[str, Any]) -> str:
    visits = []
    for service in _records(asset.get("services")):
        name = service.get("name")
        if isinstance(name, str) and contains_phrase(_normalize(name), "ویزیت"):
            price = _asset_price(service.get("price"))
            if price:
                visits.append((name, price))
    if len(visits) == 1:
        return visits[0][1]
    return "، ".join(f"{name} {price}" for name, price in visits)


def doctor_directory(store: KnowledgeStore, scope: str | None) -> dict[tuple[str, str], DoctorProfile]:
    return {(entity.business["id"], entity.identifier): DoctorProfile(
        entity.name, _strings(entity.data.get("specialty")), _visit_fees(entity.asset or {}),
        _strings(entity.data.get("appointment_topics")),
    ) for entity in _doctors_in_scope(store, scope)}


def _exact_doctor_results(store: KnowledgeStore, text: str, scopes: tuple[str, ...] | None) -> list[dict[str, Any]]:
    term = _doctor_lookup_term(text)
    if not term or len(term.split()) > 5:
        return []
    matches = {}
    for scope in scopes or (None,):
        for entity in _doctors_in_scope(store, scope):
            hit = entity.result(1.0)
            if is_doctor_name_query(term, hit):
                matches.setdefault((hit["business"]["id"], hit["id"]), hit)
    return list(matches.values())


def knowledge_message(hits: list[dict[str, Any]], *, include_prices: bool = False) -> str:
    lines = []
    for hit in hits:
        data, asset = hit["data"], hit.get("asset") or {}
        label = hit["name"]
        if hit["type"] == "doctor":
            label = doctor_label(label, _strings(data.get("specialty")))
        elif hit["type"] == "business":
            location = hit["business"].get("location", {})
            address = "، ".join((*_strings(location.get("city")), *_strings(location.get("address"))))
            if address:
                label += f"، {address}"
        elif hit["type"] == "service":
            if asset.get("doctor_name"):
                label += f" نزد {asset['doctor_name']}"
            price = _asset_price(asset.get("price")) if include_prices else ""
            if price:
                label += f"، {price}"
            parties = "، ".join(item["name"] for item in _records(asset.get("contract_parties"))
                                if isinstance(item.get("name"), str))
            if parties:
                label += f". طرف‌های قرارداد {parties}"
        lines.append(label)
    return "\n".join(dict.fromkeys(lines)) or "اشتباه گرفتید، اینجا کلینیک سلامته."


def knowledge_follow_up(text: str, *, has_topic: bool) -> str | None:
    normalized = _normalize(text)
    if not has_topic and not re.search(r"\b(?:همون|همان|این|اون|اش|شون|ویزیتش|هزینهش|تخصصش|آدرسش|نشانی\w*ش|مطبش|بیمهش|خدماتش|هاش)\b", normalized):
        return None
    for field, term in _FOLLOW_UP_FIELDS.items():
        if re.fullmatch(rf"(?:و )?(?:{term})(?: {_FOLLOW_UP_SUBJECT})?(?: (?:{_FOLLOW_UP_END}))?", normalized):
            return field
    return None


def contextual_knowledge_message(
    store: KnowledgeStore, field: str, topic: KnowledgeTopic | None, *, business_id: str | None,
) -> str:
    clarify = "منظورتون کدوم پزشک، خدمت یا کلینیکه؟ لطفاً اسمش رو بگید."
    if topic is None or (business_id is not None and business_id != topic.business_id):
        return clarify

    entities = [
        entity for document in store.documents_for_lookup(topic.business_id)
        for entity in _document_entities(document)
    ]
    entity = next((item for item in entities if (item.kind, item.identifier) == (topic.kind, topic.entity_id)), None)
    if entity is None:
        return clarify

    asset = entity.asset or {}
    if field == "price":
        if entity.kind == "doctor":
            price = _visit_fees(asset)
        elif topic.doctor_id:
            provider = next((item for item in entities if item.kind == "doctor" and item.identifier == topic.doctor_id), None)
            service = next((item for item in _records((provider.asset or {}).get("services"))
                            if item.get("service_id") == entity.identifier), None) if provider else None
            price = _asset_price(service.get("price") or asset.get("price")) if service else ""
        else:
            price = _asset_price(asset.get("price"))
        detail = f"هزینهٔ {'ویزیت ' if entity.kind == 'doctor' else ''}{entity.name}، {price}"
        return detail if price else f"تعرفه‌ای برای {entity.name} ثبت نشده."
    if field == "specialty":
        specialties = (entity.name,) if entity.kind == "specialty" else _strings(entity.data.get("specialty"))
        detail = "، ".join(specialties)
        return f"تخصص {entity.name}، {detail}" if detail else f"تخصصی برای {entity.name} ثبت نشده."
    if field == "insurance":
        parties = asset.get("supported_organizations") if entity.kind == "doctor" else asset.get("contract_parties")
        detail = "، ".join(item["name"] for item in _records(parties) if isinstance(item.get("name"), str))
        return f"بیمه‌های طرف قرارداد {entity.name}، {detail}" if detail else f"بیمهٔ طرف قراردادی برای {entity.name} ثبت نشده."
    if field == "address":
        location = (entity.business or {}).get("location", {})
        detail = "، ".join((*_strings(location.get("city")), *_strings(location.get("address"))))
        return f"نشانی محل فعالیت {entity.name}، {detail}" if detail else f"نشانی‌ای برای {entity.name} ثبت نشده."
    services = (
        [item.name for item in entities if item.kind == "service"] if entity.kind == "business"
        else [name for item in _records(asset.get("services")) for name in _strings(item.get("name"))]
    )
    detail = "، ".join(dict.fromkeys(services))
    return f"خدمات {entity.name}، {detail}" if detail else f"خدمتی برای {entity.name} ثبت نشده."


def query_knowledge(store: KnowledgeStore, text: str, limit: int, *, business_id: str | None = None) -> dict[str, Any]:
    normalized = _normalize(text)
    facility = _requested_facility(normalized)
    intent_text = facility[2] if facility is not None else normalized
    pricing = bool(_PRICE_QUERY.search(intent_text))
    preferred = "service" if pricing else next((kind for kind, pattern in _INTENTS if re.search(pattern, intent_text)), None)
    scopes = (business_id,) if business_id is not None else None
    if facility is not None:
        family, key, _ = facility
        scopes, roots = _facility_documents(store, family, key, business_id)
        if not scopes:
            return {"action": "NO_MATCH", "results": []}
        preferred = preferred or "business"
    if not pricing and (facility is None or intent_text):
        doctors = _exact_doctor_results(store, intent_text, scopes)
        if doctors:
            return {"action": "SHOW_DOCTOR", "results": doctors[:limit]}
        if missing_doctor := _requested_doctor_name(intent_text):
            if business_id is not None and not store.documents_for_lookup(business_id):
                return {"action": "NO_MATCH", "results": []}
            return {"action": "NO_MATCH", "results": [], "missing_doctor": missing_doctor}
    if facility is not None and preferred == "business":
        if not roots:
            return {"action": "NO_MATCH", "results": []}
        vector, documents = embed_text(text, prefix="query"), roots
    else:
        vector, documents = store.nearest_documents(text, max(10, limit * 2), scopes=scopes)
    indexed = [_index_document(document) for document in documents]
    doctors = [entity for entities, _ in indexed for entity in entities if entity.kind == "doctor"]
    if preferred is None and any(normalized == _normalize(surname) for doctor in doctors for surname in _doctor_surnames(doctor)):
        preferred = "doctor"

    full_name_matches = [doctor for doctor in doctors if _names_match(intent_text, doctor)]
    named_providers = []
    if pricing:
        named_providers = full_name_matches or [doctor for doctor in doctors if _names_match(intent_text, doctor, by_surname=True)]
    price_terms = set(intent_text.split()) - _PRICE_STOPWORDS if pricing else set()
    for provider in named_providers:
        price_terms.difference_update(_normalize(provider.name).split())
    grouped_pricing = pricing and bool(price_terms & {"خدمات", "services"})
    ranked = []
    for entities, embeddings in indexed:
        for entity, embedding in zip(entities, embeddings, strict=True):
            if preferred and entity.kind != preferred:
                continue
            if preferred == "doctor" and full_name_matches and entity not in full_name_matches:
                continue
            providers = [doctor for doctor in named_providers if doctor.business["id"] == entity.business["id"]
                         and any(service["service_id"] == entity.identifier for service in doctor.asset["services"])]
            if named_providers and not providers:
                continue
            similarity = sum(left * right for left, right in zip(vector, embedding, strict=True))
            exact_name = (facility is not None and entity.kind == "business") or _names_match(intent_text, entity, by_surname=preferred == "doctor")
            exact_keyword = any(contains_phrase(intent_text, term) for keyword in entity.keywords if (term := _normalize(keyword)))
            covered = price_terms & set(_normalize(entity.name).split())
            keyword_coverage = price_terms & set(_normalize(" ".join(entity.keywords)).split())
            specialty_terms = set(_normalize(" ".join(_strings(entity.data.get("specialty")))).split()) - _PRICE_STOPWORDS
            specialty_match = bool(price_terms & specialty_terms and price_terms <= specialty_terms | _SPECIALTY_PRICE_WORDS)
            if providers and price_terms and not (exact_name or exact_keyword or covered or keyword_coverage or specialty_match):
                continue
            exact = exact_name or exact_keyword or bool(covered or keyword_coverage) or specialty_match or bool(providers and not price_terms)
            if similarity < MIN_SIMILARITY and not exact:
                continue
            lexical = 0.20 if exact_name else 0.06 if exact_keyword else 0.0
            score = similarity + lexical + 0.08 * min(len(covered), 3) + 0.025 * min(len(keyword_coverage - covered), 2)
            if specialty_match:
                score += 0.10
            ranked.extend((score, similarity, exact, entity, provider, specialty_match) for provider in providers or [None])

    if not ranked:
        return {"action": "NO_MATCH", "results": []}

    ranked.sort(key=lambda hit: hit[0], reverse=True)
    top_rank, _, best_exact, best, _, best_specialty = ranked[0]
    matches = [
        entity.result(similarity, provider)
        for rank, similarity, exact, entity, provider, specialty_match in ranked
        if entity.kind == best.kind and (specialty_match if grouped_pricing and best_specialty
                                        else rank >= top_rank - 0.06 and (not best_exact or exact))
    ]
    return {"action": _ACTIONS[best.kind], "results": matches[:limit], "include_prices": pricing}
