"""Compatibility adapters for strict benchmark fold-local transformers."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence

import pandas as pd

from ..descriptors.ohe import OHEFeature, OHEFeatureError


class FoldPreprocessorError(OHEFeatureError):
    """Legacy strict-benchmark exception name."""


class ReactionComponentOHE(OHEFeature):
    """Paper-compatible alias of :class:`OHEFeature`.

    The strict paper protocol retains its ``zero_block`` missing-component
    semantics and historic metadata keys, while sharing the public encoding
    implementation used by ordinary tasks.
    """

    def __init__(
        self, component_cols: Sequence[str], *, missing_token: str = "__YONOD_MISSING_COMPONENT__",
        missing_policy: str = "zero_block", dtype: str = "float64", handle_unknown: str = "ignore",
        molecular_columns: Sequence[str] | None = None,
    ) -> None:
        try:
            super().__init__(
                component_cols,
                missing_policy=missing_policy,
                dtype=dtype,
                handle_unknown=handle_unknown,
                missing_token=missing_token,
            )
        except OHEFeatureError as exc:
            raise FoldPreprocessorError(str(exc)) from exc
        self.component_cols = self.columns
        self.molecular_columns = tuple(component_cols if molecular_columns is None else molecular_columns)

    @classmethod
    def from_spec(cls, feature_set: Mapping[str, Any]) -> "ReactionComponentOHE":
        """Create a fresh, unfitted encoder for this inner/outer/final scope."""
        return cls(
            feature_set["component_cols"],
            molecular_columns=feature_set.get("molecular_columns"),
            **feature_set.get("ohe_options", {}),
        )

    def fit(self, train_component_frame: pd.DataFrame, *, sample_ids: Optional[Sequence[str]] = None) -> "ReactionComponentOHE":
        try:
            super().fit(train_component_frame, sample_ids=sample_ids)
        except OHEFeatureError as exc:
            raise FoldPreprocessorError(str(exc)) from exc
        return self

    def transform(self, component_frame: pd.DataFrame, *, partition: str):
        try:
            return super().transform(component_frame, partition=partition)
        except OHEFeatureError as exc:
            raise FoldPreprocessorError(str(exc)) from exc

    def metadata(self) -> Dict[str, Any]:
        try:
            result = super().metadata()
        except OHEFeatureError as exc:
            raise FoldPreprocessorError(str(exc)) from exc
        result.update({
            "transformer": "ReactionComponentOHE",
            "missing_component_policy": (
                "encode_then_zero_component_block" if self.missing_policy == "zero_block" else self.missing_policy
            ),
            "train_missing_block_count": result.pop("train_missing_count"),
            "valid_missing_block_count": result.pop("valid_missing_count"),
            "valid_unseen_component_count": result.pop("valid_unseen_count"),
        })
        if hasattr(self, "molecular_columns"):  # Historical pickles lack this attribute.
            result["molecular_columns"] = list(self.molecular_columns)
        result.pop("predict_missing_count", None)
        result.pop("predict_unseen_count", None)
        return result
