"""Adapter around the existing NCF NeuMF recommendation model.

The existing model (``ml/deep_learning/inference.py`` -> ``NCFRecommender``,
checkpoint ``models/deep_learning/ncf_best.pt``) is invoked unchanged when the
authenticated user id and candidate restaurant ids exist in its trained
vocabulary (``U001..U100`` / ``R001..R050`` in the current checkpoint).

Live BookMyTable users and restaurants use MongoDB ObjectIds that are not in
the synthetic NCF vocabulary. Rather than fabricating personalised scores, the
adapter reports ``ml_used=False`` with an explicit ``fallback_reason`` and the
workflow ranks live candidates with transparent structured/history signals.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Iterable

from app.core.exceptions import MLUnavailableError

logger = logging.getLogger(__name__)


class MLAdapter:
    def __init__(self, ncf_recommender: Any | None = None, *, loader: Callable[[], Any] | None = None) -> None:
        self._ncf = ncf_recommender
        self._loader = loader or self._default_loader
        self._lock = threading.Lock()
        self._load_error: str | None = None

    # ------------------------------------------------------------------ #
    # Lazy singleton loading (model loaded once per process)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _default_loader():
        # Imported lazily so ordinary chat/search paths do not pay torch import cost.
        from ml.deep_learning.inference import NCFRecommender

        return NCFRecommender()

    def _get_ncf(self):
        if self._ncf is not None:
            return self._ncf
        with self._lock:
            if self._ncf is None and self._load_error is None:
                try:
                    self._ncf = self._loader()
                except Exception as exc:
                    self._load_error = f"{type(exc).__name__}: {str(exc)[:240]}"
                    logger.error("ncf_model_load_failed error_type=%s", type(exc).__name__)
            if self._ncf is None:
                raise MLUnavailableError(self._load_error or "NCF model is not loaded")
        return self._ncf

    @property
    def loaded(self) -> bool:
        return self._ncf is not None

    def status(self) -> dict[str, Any]:
        checkpoint_available = False
        try:
            from ml.deep_learning.config import NCF_BEST_PATH

            checkpoint_available = bool(NCF_BEST_PATH.exists())
        except Exception:
            checkpoint_available = False
        return {
            "model": "ncf_neumf",
            "checkpoint_available": checkpoint_available,
            "loaded": self._ncf is not None,
            "load_error": bool(self._load_error),
            "vocabulary_note": "Current checkpoint vocabulary is synthetic (U001..U100 / R001..R050); live ObjectIds use the structured fallback.",
        }

    # ------------------------------------------------------------------ #
    # Ranking
    # ------------------------------------------------------------------ #
    def rank(
        self,
        user_id: str,
        candidate_ids: Iterable[str],
        fallback_scores: dict[str, float],
        *,
        has_history: bool = False,
    ) -> dict[str, Any]:
        candidate_list: list[str] = []
        for cid in candidate_ids:
            text = str(cid)
            if text and text not in candidate_list:
                candidate_list.append(text)

        fallback_mode = "history_informed_fallback" if has_history else "structured_fallback"
        result: dict[str, Any] = {
            "scores": {},
            "mode": fallback_mode,
            "ml_used": False,
            "fallback_reason": None,
            "model_user": None,
        }
        if not candidate_list:
            result["fallback_reason"] = "no_candidates"
            return result

        try:
            ncf = self._get_ncf()
        except MLUnavailableError:
            result["fallback_reason"] = "model_unavailable"
            return result

        try:
            user_vocab = set(str(v) for v in getattr(getattr(ncf, "mapper", None), "user_ids", []) or [])
            active_items = set(str(v) for v in getattr(ncf, "active_ids", set()) or set())
            positive = getattr(ncf, "positive_history", {}) or {}
            seen_items = set(str(v) for v in positive.get(str(user_id), set()) or set())
        except Exception as exc:  # defensive: unexpected model adapter shape
            logger.error("ncf_metadata_access_failed error_type=%s", type(exc).__name__)
            result["fallback_reason"] = "model_unavailable"
            return result

        if str(user_id) not in user_vocab:
            result["fallback_reason"] = "user_not_in_model_vocabulary"
            return result
        if not seen_items and hasattr(ncf, "positive_history") and str(user_id) not in positive:
            result["fallback_reason"] = "cold_start_user"
            return result

        eligible = [cid for cid in candidate_list if cid in active_items and cid not in seen_items]
        if not eligible:
            result["fallback_reason"] = "restaurant_ids_not_in_model_vocabulary"
            return result

        try:
            frame = ncf.score(str(user_id), restaurant_ids=eligible)
        except Exception as exc:
            logger.warning("ncf_score_failed error_type=%s", type(exc).__name__)
            result["fallback_reason"] = "model_error"
            return result

        scores: dict[str, float] = {}
        try:
            for row in frame.to_dict(orient="records"):
                rid = str(row.get("restaurant_id"))
                score = float(row.get("ncf_score"))
                if score != score:  # NaN guard
                    continue
                scores[rid] = max(0.0, min(1.0, score))
        except Exception as exc:
            logger.warning("ncf_result_parse_failed error_type=%s", type(exc).__name__)
            result["fallback_reason"] = "model_error"
            return result

        if not scores:
            result["fallback_reason"] = "model_returned_no_scores"
            return result

        result.update(
            {
                "scores": scores,
                "mode": "ncf_model",
                "ml_used": True,
                "fallback_reason": None,
                "model_user": str(user_id),
            }
        )
        return result


__all__ = ["MLAdapter"]
