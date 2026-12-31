"""Single recommendation pipeline reused by the API, tools and chatbot graph.

Stages:
  1. candidate generation from the verified application catalog
  2. optional knowledge retrieval via the existing Atlas Vector Search adapter
  3. optional NCF scoring via the preserved NeuMF adapter (honest fallback)
  4. deterministic merge/ranking in :mod:`app.recommendation.candidate_merger`

The LangGraph assistant calls these stages through :class:`ChatbotTools`; there
is no second recommendation engine.
"""
from __future__ import annotations

from typing import Any, Iterable

from app.recommendation.candidate_generation import CatalogCandidateGenerator, dedupe_candidates
from app.recommendation.candidate_merger import (
    fallback_scores_for,
    rank_structured,
    rank_with_ml,
    structured_order_from_ml_result,
)


class RecommendationPipeline:
    def __init__(self, *, repo: Any, vector_adapter: Any, ml_adapter: Any, settings: Any | None = None) -> None:
        self.repo = repo
        self.vector = vector_adapter
        self.ml = ml_adapter
        self.settings = settings
        self.candidate_generator = CatalogCandidateGenerator(repo)

    # -- Stage 1: verified candidate generation -------------------------- #
    def search_restaurants(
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
        return self.candidate_generator.generate(
            city=city,
            area=area,
            cuisines=cuisines,
            budget_max=budget_max,
            budget_min=budget_min,
            keyword=keyword,
            limit=limit,
        )

    # -- Stage 2: knowledge retrieval ------------------------------------ #
    def retrieve_knowledge(
        self,
        query: str,
        *,
        limit: int = 5,
        restaurant_id: str | None = None,
        source_type: str | None = None,
        city: str | None = None,
        min_score: float | None = None,
        num_candidates: int | None = None,
    ) -> list[dict[str, Any]]:
        if num_candidates is None and self.settings is not None:
            num_candidates = getattr(self.settings, "rag_num_candidates", None)
        return self.vector.retrieve(
            query,
            limit=limit,
            restaurant_id=restaurant_id,
            source_type=source_type,
            city=city,
            min_score=min_score,
            num_candidates=num_candidates,
        )

    # -- Stage 3: existing NCF model (or honest fallback) ---------------- #
    def personalized_scores(
        self,
        user_id: str,
        candidate_ids: Iterable[str],
        fallback_scores: dict[str, float],
        *,
        has_history: bool = False,
    ) -> dict[str, Any]:
        return self.ml.rank(
            user_id,
            list(candidate_ids),
            {str(k): float(v) for k, v in fallback_scores.items()},
            has_history=bool(has_history),
        )

    # -- Stage 4: deterministic merge/ranking ---------------------------- #
    def rank_structured(self, candidates, prefs, **kwargs):
        return rank_structured(candidates, prefs, **kwargs)

    def rank_with_ml(self, candidates, prefs, ml_result, **kwargs):
        return rank_with_ml(candidates, prefs, ml_result, **kwargs)

    def fallback_scores_for(self, candidates, prefs, **kwargs):
        return fallback_scores_for(candidates, prefs, **kwargs)

    def structured_order_from_ml_result(self, candidates, prefs, ml_result, **kwargs):
        return structured_order_from_ml_result(candidates, prefs, ml_result, **kwargs)

    # -- Supporting reads used by tools ---------------------------------- #
    def restaurant_details(self, reference: str) -> dict[str, Any] | None:
        return self.repo.get_restaurant_details(reference)

    def user_context(self, user_id: str) -> dict[str, Any]:
        return self.repo.get_user_context(user_id)


__all__ = ["RecommendationPipeline", "dedupe_candidates"]
