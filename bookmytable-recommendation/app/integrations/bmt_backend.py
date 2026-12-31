"""Client for the existing BookMyTable availability implementation.

FastAPI never re-implements availability. It calls the Node backend's
protected internal bridge (``GET /api/ai/internal/availability``), which
executes the existing ``availability.service.generateAvailability`` logic.
Any failure surfaces as ``AvailabilityUnavailableError`` so the assistant can
never claim unverified availability.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.exceptions import AvailabilityUnavailableError
from app.core.text import clean_text

logger = logging.getLogger(__name__)

_MAX_TABLES_REPORTED = 50


class AvailabilityClient:
    def __init__(
        self,
        base_url: str,
        internal_secret: str,
        *,
        timeout_seconds: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.internal_secret = internal_secret or ""
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    def check(self, *, branch_slug: str, date: str, guests: int, table_type: str | None = None) -> dict[str, Any]:
        if not self.base_url:
            raise AvailabilityUnavailableError("availability backend URL is not configured")
        if not self.internal_secret:
            raise AvailabilityUnavailableError("internal service secret is not configured")
        params: dict[str, Any] = {"branchSlug": branch_slug, "date": date, "guests": int(guests)}
        if table_type:
            params["tableType"] = table_type
        url = f"{self.base_url}/api/ai/internal/availability"
        headers = {"X-Internal-Secret": self.internal_secret, "Accept": "application/json"}
        try:
            with httpx.Client(timeout=self.timeout_seconds, transport=self._transport) as client:
                response = client.get(url, params=params, headers=headers)
        except Exception as exc:
            logger.warning("availability_bridge_failed error_type=%s", type(exc).__name__)
            raise AvailabilityUnavailableError(f"availability bridge failed: {type(exc).__name__}") from exc

        if response.status_code == 404:
            raise AvailabilityUnavailableError("restaurant is not available for table checks")
        if response.status_code != 200:
            logger.warning("availability_bridge_status status=%s", response.status_code)
            raise AvailabilityUnavailableError(f"availability bridge returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except Exception as exc:
            raise AvailabilityUnavailableError("availability bridge returned invalid JSON") from exc
        if not isinstance(payload, dict) or not payload.get("success"):
            raise AvailabilityUnavailableError("availability bridge reported failure")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        return self._sanitize(data)

    @staticmethod
    def _sanitize(data: dict[str, Any]) -> dict[str, Any]:
        slots = data.get("slots") if isinstance(data.get("slots"), list) else []
        clean_slots: list[str] = []
        for slot in slots:
            text = clean_text(slot, max_length=12)
            if text and len(text) <= 5 and text not in clean_slots:
                clean_slots.append(text)
        slots_sorted = sorted(clean_slots, key=_slot_sort_key)
        tables_raw = data.get("tables") if isinstance(data.get("tables"), list) else []
        tables: list[dict[str, Any]] = []
        available_tables = 0
        for table in tables_raw[:_MAX_TABLES_REPORTED]:
            if not isinstance(table, dict):
                continue
            available_slots_raw = table.get("availableSlots") if isinstance(table.get("availableSlots"), list) else []
            table_slots = sorted(
                {
                    clean_text(slot, max_length=12)
                    for slot in available_slots_raw
                    if clean_text(slot, max_length=12) and len(clean_text(slot, max_length=12)) <= 5
                },
                key=_slot_sort_key,
            )
            if table_slots:
                available_tables += 1
            raw_price = table.get("price")
            price_source = clean_text(table.get("priceSource"), max_length=32) or "none"
            try:
                parsed_price = (
                    float(raw_price)
                    if raw_price is not None and not isinstance(raw_price, bool)
                    else None
                )
            except (TypeError, ValueError):
                parsed_price = None
            # Only expose a numeric price as authoritative when the backend reports
            # a real pricing source or a positive resolved value.
            if price_source == "none" and (parsed_price is None or parsed_price <= 0):
                price_value: float | None = None
            else:
                price_value = parsed_price
            raw_min_spend = table.get("minimumSpend")
            try:
                min_spend = (
                    float(raw_min_spend)
                    if raw_min_spend is not None and not isinstance(raw_min_spend, bool)
                    else None
                )
            except (TypeError, ValueError):
                min_spend = None
            if min_spend is not None and min_spend <= 0:
                min_spend = None
            features_raw = table.get("features") if isinstance(table.get("features"), list) else []
            features = [
                clean_text(f, max_length=40)
                for f in features_raw[:12]
                if clean_text(f, max_length=40)
            ]
            tables.append(
                {
                    "table_id": clean_text(table.get("id"), max_length=64) or None,
                    "name": clean_text(table.get("name"), max_length=60) or None,
                    "display_name": clean_text(table.get("displayName"), max_length=80) or None,
                    "capacity": table.get("capacity"),
                    "min_capacity": table.get("minCapacity"),
                    "max_capacity": table.get("maxCapacity"),
                    "type": clean_text(table.get("type"), max_length=40) or None,
                    "status": clean_text(table.get("status"), max_length=32) or None,
                    "price": price_value,
                    "price_source": price_source,
                    "minimum_spend": min_spend,
                    "requires_deposit": bool(table.get("requiresDeposit", False)),
                    "floor_label": clean_text(table.get("floorLabel"), max_length=60) or None,
                    "section_label": clean_text(table.get("sectionLabel"), max_length=60) or None,
                    "features": features,
                    "available_slots": table_slots,
                    "is_available": bool(table_slots),
                }
            )
        return {
            "slots": slots_sorted,
            "table_count": len(tables_raw),
            "available_table_count": available_tables,
            "tables": tables,
        }


def _slot_sort_key(value: str) -> tuple[int, str]:
    try:
        hour, minute = value.split(":")[:2]
        return int(hour) * 60 + int(minute), value
    except Exception:
        return 10_000, value


__all__ = ["AvailabilityClient"]
