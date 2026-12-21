"""Small, shared content identities for schema-2 feature/training boundaries."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

import pandas as pd


def _normalise(value: Any) -> Any:
    if value is None or pd.isna(value):
        return None
    # CSV-oriented feature inputs are scalar.  Preserve a stable string view
    # for values such as RDKit SMILES and categorical condition identifiers.
    return str(value)


def feature_dataset_identity(
    frame: pd.DataFrame,
    *,
    sample_id_col: str,
    column_roles: Mapping[str, Any],
    smiles_preprocessing: Mapping[str, Any] | None = None,
    source_columns: Sequence[str] | None = None,
) -> str:
    """Hash only sample IDs and feature-source columns, never the label.

    This separation is what permits a corrected target column to create a new
    training result while safely reusing static descriptors that did not depend
    on the target.  Conditions are training-time auxiliary inputs, so they are
    likewise excluded from static-feature identity.
    """
    columns: list[str] = []
    for role in ("reactants", "products", "others", "categoricals"):
        columns.extend(str(item) for item in (column_roles.get(role, []) or []))
    columns = list(dict.fromkeys(columns if source_columns is None else source_columns))
    required = [sample_id_col, *columns]
    missing = [column for column in required if column not in frame.columns]
    if missing:
        raise ValueError("计算特征数据身份时缺少列：" + ", ".join(missing))
    records = []
    for _, row in frame.loc[:, required].iterrows():
        records.append({column: _normalise(row[column]) for column in required})
    payload = {"sample_id_col": sample_id_col, "feature_source_columns": columns, "records": records}
    if smiles_preprocessing is not None:
        from yonod.smiles import feature_binding
        payload["smiles_preprocessing"] = feature_binding(smiles_preprocessing, columns)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()

def ordinary_run_id(
    *, version: str, feature_content_identity: str, artifact_id: str, model: str,
    model_config: Mapping[str, Any], label_identity: str, split_identity: str,
    runtime: Mapping[str, Any], numeric_identity: str | None,
    hpo_identity: Mapping[str, Any] | None, diagnostic_request: Mapping[str, Any] | None,
    smiles_preprocessing: Mapping[str, Any] | None,
) -> str:
    """Reconstruct the training identity without a matrix, model or source CSV."""
    from yonod.smiles import digest

    if version not in ("1.0", "2.0") or (version == "1.0") != (smiles_preprocessing is None):
        raise ValueError("训练版本与分子输入记录不一致")
    payload = {
        "training_schema_version": version, "feature_content_identity": feature_content_identity,
        "artifact_id": artifact_id, "model": model, "model_config": model_config,
        "label_identity": label_identity, "split_identity": split_identity, "runtime_identity": runtime,
    }
    if smiles_preprocessing is not None:
        payload["smiles_preprocessing"] = digest(smiles_preprocessing)
    if numeric_identity is not None:
        payload["numeric_identity"] = numeric_identity
    if hpo_identity is not None:
        payload["hpo"] = dict(hpo_identity)
    if diagnostic_request is not None:
        payload["diagnostic_request"] = dict(diagnostic_request)
    return ("train-v2-" if version == "2.0" else "train-") + digest(payload)[:20]
