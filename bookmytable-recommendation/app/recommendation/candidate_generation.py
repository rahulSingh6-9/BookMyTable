"""Candidate generation over the verified application catalog.

This is the only entry point the assistant uses to obtain restaurant
candidates. It delegates to the existing read-only ``RestaurantRepository``
and keeps ordering stable while removing duplicate restaurant ids.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping


def dedupe_candidates(candidates: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Return candidate cards with duplicate restaurant ids removed (stable order)."""
    seen: set[str] = set()
    output: list[dict[str, Any]] = []
    for raw in candidates or []:
        if not isinstance(raw, Mapping):
            continue
        card = dict(raw)
        rid = str(card.get("restaurant_id") or "")
        if rid:
            if rid in seen:
                continue
            seen.add(rid)
        output.append(card)
    return output


class CatalogCandidateGenerator:
    """Deterministic catalog candidate generator backed by the application DB."""

    def __init__(self, repo: Any) -> None:
        self.repo = repo

    def generate(
        self,
        *,
        city: str | None = None,
        area: str | None = None,
        cuisines: list[str] | None = None,
        budget_max: float | None = None,
        budget_min: float | None = None,
        keyword: str | None = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        candidates = self.repo.search_restaurants(
            city=city,
            area=area,
            cuisines=cuisines,
            budget_max=budget_max,
            budget_min=budget_min,
            keyword=keyword,
            limit=limit,
        )
        return dedupe_candidates(candidates)


__all__ = ["CatalogCandidateGenerator", "dedupe_candidates"]
