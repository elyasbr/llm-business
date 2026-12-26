"""Validate the optional commercial fields in business knowledge documents."""

from math import isfinite
from typing import Any


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _price(value: Any, path: str) -> None:
    if not isinstance(value, list) or len(value) != 2 or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{path} باید شامل قیمت‌های ریال (IRR) و دلار (USD) باشد.")
    currencies = [item.get("currency") for item in value]
    if currencies.count("IRR") != 1 or currencies.count("USD") != 1:
        raise ValueError(f"{path} باید دقیقاً یک قیمت IRR و یک قیمت USD داشته باشد.")
    for item in value:
        amount = item.get("amount")
        if type(amount) not in (int, float) or amount < 0 or (type(amount) is float and not isfinite(amount)):
            raise ValueError(f"مبلغ {path} باید یک عدد نامنفی باشد.")


def _organization_ids(value: Any, path: str, registry: set[str] | None) -> None:
    if not isinstance(value, list) or not all(_identifier(item) for item in value):
        raise ValueError(f"{path} باید آرایه‌ای از شناسه‌های سازمان باشد.")
    identifiers = set(value)
    if len(identifiers) != len(value):
        raise ValueError(f"{path} دارای شناسهٔ تکراری است.")
    if registry is not None and not identifiers <= registry:
        raise ValueError(f"شناسه‌های {path} باید در contract_parties کسب‌وکار تعریف شوند.")


def _specialties(record: dict[str, Any], path: str) -> None:
    if "specialty" not in record:
        return
    value = record["specialty"]
    if isinstance(value, str) and value.strip():
        return
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"{path}.specialty باید آرایه‌ای از نام تخصص‌ها باشد.")


def _party_identifier(party: Any, path: str) -> str:
    if not isinstance(party, dict) or not _identifier(party.get("id")) or not _identifier(party.get("name")):
        raise ValueError(f"هر طرف قرارداد در {path} باید id و name معتبر داشته باشد.")
    return party["id"]


def _service(service: dict[str, Any], path: str, registry: set[str] | None) -> None:
    _specialties(service, path)
    if "price" in service:
        _price(service["price"], f"{path}.price")
    if "contract_parties" in service:
        field = f"{path}.contract_parties"
        parties = service["contract_parties"]
        if not isinstance(parties, list):
            raise ValueError(f"{field} باید آرایه‌ای از طرف‌های قرارداد باشد.")
        identifiers = [party if isinstance(party, str) else _party_identifier(party, field) for party in parties]
        _organization_ids(identifiers, field, None)
        _organization_ids([party for party in parties if isinstance(party, str)], field, registry)


def _staff(person: dict[str, Any], path: str, registry: set[str] | None) -> None:
    _specialties(person, path)
    if "supported_organizations" in person:
        _organization_ids(person["supported_organizations"], f"{path}.supported_organizations", registry)
    if "service_prices" not in person:
        return
    entries = person["service_prices"]
    if not isinstance(entries, list):
        raise ValueError(f"{path}.service_prices باید یک آرایه باشد.")
    services = person.get("services")
    service_ids = {value for value in services if isinstance(value, str)} if isinstance(services, list) else set()
    seen = set()
    for index, entry in enumerate(entries):
        field = f"{path}.service_prices[{index}]"
        identifier = entry.get("service_id") if isinstance(entry, dict) else None
        if not _identifier(identifier) or identifier not in service_ids or identifier in seen:
            raise ValueError(f"{field}.service_id باید یکتا و در services همین متخصص باشد.")
        seen.add(identifier)
        _price(entry.get("price"), f"{field}.price")


def validate_assets(document: dict[str, Any]) -> None:
    registry = None
    if "contract_parties" in document:
        parties = document["contract_parties"]
        if not isinstance(parties, list):
            raise ValueError("contract_parties باید آرایه‌ای از سازمان‌ها باشد.")
        registry = set()
        for party in parties:
            identifier = _party_identifier(party, "contract_parties")
            if identifier in registry:
                raise ValueError("شناسهٔ طرف قرارداد تکراری است.")
            registry.add(identifier)
    if "price" in document:
        _price(document["price"], "price")
    _staff(document, "document", registry)
    for field, validator in (("services", _service), ("staff", _staff)):
        records = document.get(field)
        if isinstance(records, list):
            for index, record in enumerate(records):
                if isinstance(record, dict):
                    validator(record, f"{field}[{index}]", registry)
