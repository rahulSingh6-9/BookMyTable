"""Phase 6 Neural Collaborative Filtering package.

Modules:

* ``config``              paths, NCFConfig, validation grid, seeds
* ``dataset``             ID mapping, training-only loading, split, Dataset
* ``negative_sampling``   controlled negative sampling and validation universes
* ``ncf_model``           NeuMF (GMF + MLP) and checkpoint helpers
* ``train_ncf``           validation grid, early stopping, final retraining
* ``evaluate_ncf``        Phase 5-compatible ranking evaluation
* ``inference``           checkpoint-backed recommendation service
"""

__all__ = []
