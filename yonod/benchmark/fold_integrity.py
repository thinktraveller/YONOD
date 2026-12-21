"""Read-only verification of strict checkpoint evidence, without unpickling."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .. import smiles
from ..runtime_identity import require_runtime_identity, runtime_identity
from .layout import resolve_benchmark_output_layout
from .task_state import TaskSpec, _sha256_file


def _checked(root: Path, name: str | Path, expected: str) -> Path:
    path = (root / name).resolve()
    path.relative_to(root.resolve())
    if not path.is_file() or _sha256_file(path) != expected:
        raise ValueError(f"严格折的引用缺失或 SHA-256 不匹配：{path}")
    return path


def _read(path: Path) -> Mapping[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"严格折的记录格式不正确：{path}")
    return payload


def _match(payload: Mapping[str, Any], expected: Mapping[str, Any], where: str) -> None:
    for key, value in expected.items():
        if key not in payload or payload[key] != value:
            raise ValueError(f"严格折的 {where}.{key} 与当前任务不符")


def _verify_study(root, spec, audit, feature, record, train_ids) -> None:
    from ..hpo.storage import STORAGE_SCHEMA, study_identity

    directory = Path(audit["study_dir"])
    if (root / directory).resolve().parent.parent != root / "hpo":
        raise ValueError("严格外折 study 路径越界")
    study = _read(_checked(root, directory / "study_manifest.json", audit["study_manifest_sha256"]))
    _checked(root, directory / "trials.json", audit["study_trials_sha256"])
    identity = study["identity"]
    _match(study, {"schema": STORAGE_SCHEMA, "study_id": study_identity(identity)}, "study")
    _match(audit, {"study_id": study["study_id"], "purpose": "outer_fold"}, "hpo")
    _match(identity, {
        "purpose": "outer_fold", "outer_fold": {"repeat": spec.repeat, "fold": spec.fold},
        "training_ids": train_ids,
    }, "study.identity")
    _match(identity["preprocessing"], {
        "smiles_binding": smiles.feature_binding(record, feature["molecular_columns"]),
        "component_columns": feature["component_cols"], "ohe_options": feature.get("ohe_options"),
    }, "study.preprocessing")


def verify_fold(
    contract, spec: TaskSpec, part, *, sqlite_record: Mapping[str, Any] | None = None,
    metadata_only: bool = False,
) -> None:
    """Check all persisted files before accepting an existing v3 fold."""
    root = Path(contract.run_dir).resolve()
    layout = resolve_benchmark_output_layout(root)
    metadata_path = layout.folds / (spec.output_stem + ".json")
    prediction = layout.predictions / (spec.output_stem + ".parquet")
    if sqlite_record is not None:
        _match(sqlite_record, {
            "metadata_path": str(metadata_path), "prediction_path": str(prediction),
        }, "SQLite")
        _checked(root, metadata_path, sqlite_record["metadata_sha256"])
    metadata = _read(metadata_path)
    ordered = part.sort_values("source_row_index")
    train_ids = ordered.loc[ordered.role.eq("train"), "sample_id"].astype(str).tolist()
    valid_ids = ordered.loc[ordered.role.eq("valid"), "sample_id"].astype(str).tolist()
    record = contract.smiles_batch.record
    identity = {key: value for key, value in spec.as_dict().items() if key != "task_key"}
    _match(metadata, {
        **identity, "smiles_preprocessing": record, "prediction_path": str(prediction),
        "n_train": len(train_ids), "n_valid": len(valid_ids),
        "train_sample_ids_hash": smiles.digest(train_ids), "valid_sample_ids_hash": smiles.digest(valid_ids),
    }, "metadata")
    if not metadata_only:
        _checked(root, prediction, metadata["prediction_sha256"])
    config = contract.config
    feature = next(item for item in config.feature_sets if item["name"] == spec.descriptor)
    hpo = config.raw.get("hpo") or {}
    optimized = bool(hpo.get("enabled") and spec.model in hpo["models"])
    if optimized != ("hpo" in metadata):
        raise ValueError("严格折的 HPO 状态不一致")
    if optimized:
        _verify_study(root, spec, metadata["hpo"], feature, record, train_ids)
    adapter = metadata.get("model_adapter_metadata") or {}
    diagnostics = config.raw["outputs"]["diagnostics"].get("enabled", True)
    persisted = optimized or (diagnostics and spec.model in {"rf", "xgb", "lightgbm"})
    if not persisted:
        if "bundle_path" in adapter:
            raise ValueError("未声明持久化的严格折存在未知模型包")
        return

    bundle = _read(_checked(root, adapter["bundle_path"], adapter["bundle_sha256"]))
    identity.pop("split_id")
    numeric = config.raw["numeric_contract"]
    _match(bundle, {
        **identity, "schema_version": "yonod_strict_model_bundle/v2",
        "smiles_preprocessing": record, "feature_spec": feature,
        "dataset_roles": config.raw["dataset_roles"], "sample_id_col": config.sample_id_col,
        "train_sample_ids_hash": metadata["train_sample_ids_hash"], "feature_dim": metadata["feature_dim"],
        "model_path": adapter["model_path"], "model_sha256": adapter["model_sha256"],
        "numeric_contract": numeric if numeric["columns"] else None,
    }, "bundle")
    if bundle.get("hpo") != metadata.get("hpo"):
        raise ValueError("严格折模型与 HPO 记录不符")
    require_runtime_identity(bundle["runtime_identity"], runtime_identity(
        descriptors=[feature], models=[spec.model], config_path=config.source_path,
    ))
    _checked(root, bundle["model_path"], bundle["model_sha256"])
    transformer = metadata.get("feature_transformer") or {}
    if bool(bundle["numeric_state_path"]) != bool(numeric["columns"]):
        raise ValueError("严格折数值状态与声明的数值列不一致")
    if numeric["columns"]:
        state = _read(_checked(root, bundle["numeric_state_path"], bundle["numeric_state_sha256"]))
        if state != transformer["numeric_conditions"]["state"] or state["contract"] != numeric:
            raise ValueError("严格折数值状态与元数据不一致")
    if bool(bundle["ohe_state_path"]) != (feature["kind"] == "fold_transform"):
        raise ValueError("严格折的 OHE 状态与生命周期不一致")
    if bundle["ohe_state_path"]:
        directory = Path(bundle["ohe_state_path"])
        ohe = _read(_checked(root, directory / "metadata.json", bundle["ohe_state_metadata_sha256"]))
        _match(ohe, {
            "columns": feature["component_cols"], "molecular_columns": feature["molecular_columns"],
            "context": {k: v for k, v in identity.items() if k != "config_hash"},
            "train_sample_ids_hash": metadata["train_sample_ids_hash"],
            "output_dim": bundle["descriptor_dim"], "categories_hash": transformer["categories_hash"],
            "state_file": "state.joblib", **feature["ohe_options"],
        }, "OHE")
        _checked(root, directory / ohe["state_file"], ohe["state_sha256"])
