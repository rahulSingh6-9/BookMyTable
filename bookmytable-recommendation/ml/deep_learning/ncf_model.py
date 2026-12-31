"""NeuMF model definition and checkpoint helpers.

Architecture (He et al., 2017, Neural Collaborative Filtering):

    GMF branch:  user_gmf_embedding  element-wise-product item_gmf_embedding
    MLP branch:  concatenated user/mlp embeddings -> dense layers -> hidden
    Fusion:      concatenate GMF vector and MLP hidden vector -> linear -> logit

The model returns a raw logit. Sigmoid is applied only when probabilities are
needed for inference or reporting.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import torch
from torch import nn

from ml.deep_learning.config import NCFConfig


CHECKPOINT_FORMAT_VERSION = 1


class NCFModel(nn.Module):
    """Neural Matrix Factorization with a GMF and an MLP branch."""

    def __init__(
        self,
        num_users: int,
        num_items: int,
        config: NCFConfig,
    ) -> None:
        super().__init__()

        if num_users < 1 or num_items < 1:
            raise ValueError(
                "num_users and num_items must both be positive"
            )

        self.num_users = int(num_users)
        self.num_items = int(num_items)
        self.config = config

        self.gmf_user_embedding = nn.Embedding(
            self.num_users,
            config.gmf_dim,
        )
        self.gmf_item_embedding = nn.Embedding(
            self.num_items,
            config.gmf_dim,
        )
        self.mlp_user_embedding = nn.Embedding(
            self.num_users,
            config.mlp_dim,
        )
        self.mlp_item_embedding = nn.Embedding(
            self.num_items,
            config.mlp_dim,
        )

        mlp_modules: list[nn.Module] = []
        input_dim = config.mlp_dim * 2

        for hidden_dim in config.mlp_layers:
            mlp_modules.extend([
                nn.Linear(input_dim, hidden_dim),
                nn.ReLU(),
                nn.Dropout(config.dropout),
            ])
            input_dim = hidden_dim

        self.mlp = nn.Sequential(*mlp_modules)

        fusion_input_dim = config.gmf_dim + config.mlp_layers[-1]
        self.fusion = nn.Linear(fusion_input_dim, 1)

        self._initialize_weights()

    def _initialize_weights(self) -> None:
        # Standard NCF initialisation: small normal embeddings, Xavier
        # linear layers, zero biases.
        for embedding in [
            self.gmf_user_embedding,
            self.gmf_item_embedding,
            self.mlp_user_embedding,
            self.mlp_item_embedding,
        ]:
            nn.init.normal_(embedding.weight, mean=0.0, std=0.01)

        for module in self.mlp:
            if isinstance(module, nn.Linear):
                nn.init.xavier_uniform_(module.weight)
                nn.init.zeros_(module.bias)

        nn.init.xavier_uniform_(self.fusion.weight)
        nn.init.zeros_(self.fusion.bias)

    def forward(
        self,
        user_indices: torch.Tensor,
        item_indices: torch.Tensor,
    ) -> torch.Tensor:
        """Return one logit per (user, item) pair."""

        if user_indices.shape != item_indices.shape:
            raise ValueError(
                "user_indices and item_indices must have the same shape"
            )

        gmf_user = self.gmf_user_embedding(user_indices)
        gmf_item = self.gmf_item_embedding(item_indices)
        gmf_vector = gmf_user * gmf_item

        mlp_user = self.mlp_user_embedding(user_indices)
        mlp_item = self.mlp_item_embedding(item_indices)
        mlp_input = torch.cat([mlp_user, mlp_item], dim=-1)
        mlp_vector = self.mlp(mlp_input)

        fused = torch.cat([gmf_vector, mlp_vector], dim=-1)

        return self.fusion(fused).squeeze(-1)

    @torch.no_grad()
    def predict_proba(
        self,
        user_indices: torch.Tensor,
        item_indices: torch.Tensor,
    ) -> torch.Tensor:
        """Return probabilities in (0, 1) for inference/reporting."""

        return torch.sigmoid(
            self.forward(user_indices, item_indices)
        )

    def count_parameters(self) -> int:
        return sum(
            parameter.numel()
            for parameter in self.parameters()
            if parameter.requires_grad
        )


def build_model(
    mapper_num_users: int,
    mapper_num_items: int,
    config: NCFConfig,
) -> NCFModel:
    return NCFModel(
        num_users=mapper_num_users,
        num_items=mapper_num_items,
        config=config,
    )


# ==================================
# CHECKPOINT HELPERS
# ==================================

def save_checkpoint(
    path: Path,
    model: NCFModel,
    config: NCFConfig,
    user_ids: list[str],
    restaurant_ids: list[str],
    metadata: dict[str, Any] | None = None,
) -> None:
    """Save everything needed to rebuild the model deterministically."""

    path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "format_version": CHECKPOINT_FORMAT_VERSION,
        "model_name": "NeuMF",
        "config": config.to_dict(),
        "user_ids": [str(value) for value in user_ids],
        "restaurant_ids": [
            str(value) for value in restaurant_ids
        ],
        "state_dict": {
            key: value.detach().cpu()
            for key, value in model.state_dict().items()
        },
        "metadata": dict(metadata or {}),
    }

    torch.save(payload, path)


def load_checkpoint(
    path: Path,
    device: torch.device | str = "cpu",
) -> tuple[NCFModel, NCFConfig, dict[str, Any]]:
    """Load and validate a checkpoint produced by ``save_checkpoint``."""

    if not Path(path).exists():
        raise FileNotFoundError(f"Checkpoint not found: {path}")

    payload = torch.load(
        Path(path),
        map_location=device,
        weights_only=True,
    )

    required = {
        "format_version",
        "model_name",
        "config",
        "user_ids",
        "restaurant_ids",
        "state_dict",
        "metadata",
    }

    missing = required - set(payload)

    if missing:
        raise ValueError(
            f"Checkpoint is missing keys: {sorted(missing)}"
        )

    if payload["format_version"] != CHECKPOINT_FORMAT_VERSION:
        raise ValueError(
            "Unsupported checkpoint format version: "
            f"{payload['format_version']}"
        )

    if payload["model_name"] != "NeuMF":
        raise ValueError(
            f"Unexpected model name: {payload['model_name']}"
        )

    config = NCFConfig.from_dict(payload["config"])

    model = NCFModel(
        num_users=len(payload["user_ids"]),
        num_items=len(payload["restaurant_ids"]),
        config=config,
    )

    model.load_state_dict(payload["state_dict"])
    model.to(device)
    model.eval()

    return model, config, payload


def model_state_dict_equal(
    state_dict_a: dict[str, torch.Tensor],
    state_dict_b: dict[str, torch.Tensor],
) -> bool:
    """Exact tensor equality, used by tests and integrity checks."""

    if set(state_dict_a) != set(state_dict_b):
        return False

    return all(
        torch.equal(
            state_dict_a[key].detach().cpu(),
            state_dict_b[key].detach().cpu(),
        )
        for key in state_dict_a
    )
