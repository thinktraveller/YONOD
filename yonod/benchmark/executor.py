"""由外部 split manifest 驱动的单折 benchmark 执行器。"""

from __future__ import annotations

import copy
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import sys
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

import numpy as np
import pandas as pd
from sklearn.preprocessing import StandardScaler
from yonod import smiles
from yonod.features.numeric_conditions import (
    NumericConditionsError, NumericConditionsTransformer, numeric_input_identity,
)

from .config import BenchmarkContract
from .fold_integrity import verify_fold
from .layout import resolve_benchmark_output_layout
from .task_state import TaskSpec
from yonod.runtime_identity import runtime_identity, require_runtime_identity


class FoldExecutionError(RuntimeError):
    """Raised when a requested external fold cannot be executed safely."""


@dataclass(frozen=True)
class FoldExecutionResult:
    prediction_path: Path
    metadata_path: Path
    n_train: int
    n_valid: int
    train_time_s: float
    predict_time_s: float


def _software_versions() -> Dict[str, str]:
    """Return a small, serialisable environment fingerprint for one fold."""
    versions = {
        "python": sys.version,
        "platform": platform.platform(),
    }
    for distribution in (
        "numpy", "pandas", "scikit-learn", "pyarrow", "xgboost", "lightgbm",
        "autogluon.common", "autogluon.core", "autogluon.tabular", "catboost",
    ):
        try:
            versions[distribution] = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            continue
    return versions


def _feature_schema_hash(
    X_smiles: Optional[np.ndarray],
    X_numeric: Optional[np.ndarray],
    feature_metadata: Optional[Mapping[str, Any]] = None,
) -> str:
    schema = {
        "smiles_shape": list(X_smiles.shape),
        "smiles_dtype": str(X_smiles.dtype),
        "numeric_shape": list(X_numeric.shape) if X_numeric is not None else None,
        "numeric_dtype": str(X_numeric.dtype) if X_numeric is not None else None,
        "feature_metadata": dict(feature_metadata or {}),
    }
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode("utf-8")).hexdigest()


def _build_estimator(model_name: str, model_kwargs: Mapping[str, Any], n_features: int, n_train: int):
    """Return a single-fit estimator; legacy cross_validate remains untouched."""
    if model_name == "rf":
        from ..models.rf_model import RFYieldModel
        return RFYieldModel(**dict(model_kwargs))._build()
    if model_name == "xgb":
        from ..models.xgb_model import XGBYieldModel
        return XGBYieldModel(**dict(model_kwargs))._build()
    if model_name == "svm":
        from ..models.svm_model import SVMYieldModel
        adapter = SVMYieldModel(**dict(model_kwargs))
        return adapter._build(n_features=n_features, n_train=n_train)
    if model_name == "lightgbm":
        from ..models.lightgbm_model import LightGBMYieldModel
        return LightGBMYieldModel(**dict(model_kwargs))._build()
    raise FoldExecutionError(
        "模型 {0!r} 尚未具备严格外部 fold 适配器；AutoGluon 在其内部 holdout "
        "行为被验证前不得进入公平比较矩阵。".format(model_name)
    )


def _prepare_fold_features(
    X_smiles: np.ndarray,
    X_numeric: Optional[np.ndarray],
    train_idx: np.ndarray,
    valid_idx: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Build fold matrices, fitting numeric preprocessing on training rows only."""
    X_train, X_valid = X_smiles[train_idx], X_smiles[valid_idx]
    if X_numeric is None:
        return X_train, X_valid
    scaler = StandardScaler()
    numeric = np.asarray(X_numeric, dtype=float)
    return (
        np.hstack([X_train, scaler.fit_transform(numeric[train_idx])]),
        np.hstack([X_valid, scaler.transform(numeric[valid_idx])]),
    )


def _append_fold_numeric_features(
    X_train: np.ndarray,
    X_valid: np.ndarray,
    X_numeric: Optional[np.ndarray],
    train_idx: np.ndarray,
    valid_idx: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Append numeric covariates with the same fold-local scaler contract."""
    if X_numeric is None:
        return X_train, X_valid
    scaler = StandardScaler()
    numeric = np.asarray(X_numeric, dtype=float)
    return (
        np.hstack([X_train, scaler.fit_transform(numeric[train_idx])]),
        np.hstack([X_valid, scaler.transform(numeric[valid_idx])]),
    )


def _atomic_write_parquet(frame: pd.DataFrame, path: Path) -> Path:
    if path.exists():
        existing = pd.read_parquet(path)
        if existing.equals(frame):
            return path
        raise FoldExecutionError("预测分片已存在且内容不同，拒绝覆盖：{0}".format(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".parquet.tmp")
    frame.to_parquet(temporary, index=False)
    verified = pd.read_parquet(temporary)
    if len(verified) != len(frame) or list(verified.columns) != list(frame.columns):
        temporary.unlink(missing_ok=True)
        raise FoldExecutionError("预测分片临时文件校验失败")
    temporary.replace(path)
    return path


def _atomic_write_json(payload: Dict[str, Any], path: Path) -> Path:
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
        if previous == payload:
            return path
        raise FoldExecutionError("折级元数据已存在且内容不同，拒绝覆盖：{0}".format(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def _json_safe_estimator_params(estimator: Any) -> Dict[str, Any]:
    """Capture fitted-estimator construction parameters in stable JSON form."""
    try:
        params = estimator.get_params(deep=True)
    except AttributeError as exc:  # pragma: no cover - all supported adapters expose sklearn estimators
        raise FoldExecutionError("估计器不支持 get_params() 审计") from exc
    return json.loads(json.dumps(params, ensure_ascii=False, sort_keys=True, default=str))


DEFAULT_EVALUATION_PROTOCOL = "manifest_outer_cv"
PAPER_EXACT_EVALUATION_PROTOCOL = "paper_exact_5x5"


def _protocol_block(contract: BenchmarkContract) -> Mapping[str, Any]:
    block = contract.config.raw.get("reproduction_protocol", {})
    return block if isinstance(block, Mapping) else {}


def _contract_evaluation_protocol(contract: BenchmarkContract) -> str:
    raw_protocol = contract.config.raw.get("evaluation_protocol")
    if raw_protocol:
        return str(raw_protocol)
    block = _protocol_block(contract)
    if block.get("evaluation_protocol"):
        return str(block["evaluation_protocol"])
    name = str(block.get("name", ""))
    if "paper_exact" in name:
        return PAPER_EXACT_EVALUATION_PROTOCOL
    return DEFAULT_EVALUATION_PROTOCOL


def _fold_manifest_seed(part: pd.DataFrame) -> int:
    seeds = pd.to_numeric(part["seed"], errors="coerce").dropna().astype(int).unique().tolist()
    if len(seeds) != 1:
        raise FoldExecutionError("manifest 当前折必须恰有一个 seed")
    return int(seeds[0])


def _optional_fold_value(part: pd.DataFrame, column: str, default: Any = None) -> Any:
    if column not in part.columns:
        return default
    values = part[column].dropna().astype(str).unique().tolist()
    if len(values) == 1:
        return values[0]
    if not values:
        return default
    raise FoldExecutionError("manifest 当前折的 {0} 不唯一".format(column))


def _hash_values(values: Sequence[Any]) -> str:
    payload = [str(value) for value in values]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _dataset_id_for_contract(contract: BenchmarkContract, population_id: Optional[str]) -> str:
    if contract.config.raw.get("dataset_id"):
        return str(contract.config.raw["dataset_id"])
    block = _protocol_block(contract)
    if block.get("dataset_id"):
        return str(block["dataset_id"])
    if population_id:
        return str(population_id).split("_")[0].upper()
    return Path(contract.config.dataset_path).stem


def _fit_predict_model(
    *,
    model: str,
    effective_model_kwargs: Mapping[str, Any],
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_valid: np.ndarray,
    fold: int,
    protocol_seed: Optional[int],
    config_seed: Any,
    layout: Any,
    suffix: str,
    evaluation_protocol: str = DEFAULT_EVALUATION_PROTOCOL,
    schema2_model_config: Optional[Mapping[str, Any]] = None,
    persist_estimator: bool = False,
    diagnostic_enabled: bool = False,
    task_budget: Any = None,
    diagnostic_only_persistence: bool = False,
) -> tuple[np.ndarray, float, float, Dict[str, Any], Dict[str, Any]]:
    """Fit one external fold and return predictions plus audit metadata."""
    if model == "autogluon":
        from ..models.autogluon_model import AutoGluonYieldModel

        adapter_kwargs = dict(effective_model_kwargs)
        keep_artifacts = bool(adapter_kwargs.pop("keep_autogluon_artifacts", False))
        cleanup = bool(adapter_kwargs.pop("cleanup", not keep_artifacts))
        model_root = adapter_kwargs.pop("model_root", None)
        save_path = adapter_kwargs.pop("save_path", None)
        if save_path is not None and model_root is None:
            model_root = save_path
        artifact_root = Path(model_root) if model_root is not None else layout.run_dir / "models"
        artifact_path = artifact_root / suffix
        adapter = AutoGluonYieldModel(**adapter_kwargs, cleanup=cleanup)
        outer_seed = protocol_seed if protocol_seed is not None else int(config_seed)
        prediction, metadata = adapter.fit_predict_fold(
            X_train,
            y_train,
            X_valid,
            fold_index=fold,
            context={
                "evaluation_protocol": evaluation_protocol,
                "protocol_family": DEFAULT_EVALUATION_PROTOCOL,
                "outer_seed": outer_seed,
                "model_artifact_path": str(artifact_path),
                "cleanup": cleanup,
            },
        )
        if not np.isfinite(prediction).all():
            raise FoldExecutionError("AutoGluon 预测包含 NaN 或 inf")
        snapshot = {
            "adapter": "AutoGluonYieldModel",
            "time_limit": adapter.time_limit,
            "presets": adapter.presets,
            "num_cpus": adapter.num_cpus,
            "random_state": adapter.random_state,
            "cleanup": cleanup,
            "keep_autogluon_artifacts": keep_artifacts,
        }
        return (
            np.asarray(prediction, dtype=float),
            float(metadata.get("train_time_s", 0.0)),
            float(metadata.get("predict_time_s", 0.0)),
            snapshot,
            metadata,
        )

    if schema2_model_config is not None:
        # The public schema-2 route does not inherit defaults from the legacy
        # benchmark adapters.  It constructs the exact estimator declared in
        # the shared model factory, while retaining this executor's immutable
        # manifest train/valid boundary.
        from ..model_factory import ModelConfigurationError, construct_estimator, resolve_model_config

        try:
            model_config = copy.deepcopy(dict(schema2_model_config))
            if model == "rf" and protocol_seed is not None:
                estimator_config = model_config.setdefault("estimator", {})
                if "random_state" in estimator_config and estimator_config["random_state"] != protocol_seed:
                    raise ModelConfigurationError(
                        "论文 RF 协议的 estimator.random_state 必须与 manifest seed 一致"
                    )
                estimator_config["random_state"] = protocol_seed
            resolved = resolve_model_config(model, model_config)
            if resolved.fit:
                raise ModelConfigurationError(
                    "strict benchmark executor 不接受 model_params.<model>.fit；"
                    "此路径尚未实现逐折数据列物化"
                )
            if "early_stopping" in resolved.runtime:
                raise ModelConfigurationError(
                    "strict benchmark executor 尚未实现 runtime.early_stopping 的内层验证拆分"
                )
            estimator, factory_audit = construct_estimator(
                resolved, n_features=X_train.shape[1], n_train=len(y_train)
            )
        except ModelConfigurationError as exc:
            raise FoldExecutionError("schema-2 模型配置无法构造：{0}".format(exc)) from exc
        estimator_params_snapshot = {
            # Preserve the public flat snapshot consumed by fold metadata and
            # historical reports, together with the full schema-2 factory audit.
            **factory_audit["effective_estimator_params"],
            "construction": "schema2_model_factory",
            **factory_audit,
        }
    else:
        estimator = _build_estimator(model, effective_model_kwargs, X_train.shape[1], len(y_train))
        estimator_params_snapshot = _json_safe_estimator_params(estimator)
    start = time.perf_counter()
    estimator.fit(X_train, y_train)
    train_time_s = time.perf_counter() - start
    start = time.perf_counter()
    prediction = np.asarray(estimator.predict(X_valid), dtype=float)
    predict_time_s = time.perf_counter() - start
    model_metadata: Dict[str, Any] = {}
    if diagnostic_enabled and model in {"rf", "xgb", "lightgbm"}:
        started = time.perf_counter()
        try:
            context = task_budget.exclude_time() if hasattr(task_budget, "exclude_time") else nullcontext()
            with context:
                train_prediction = np.asarray(estimator.predict(X_train), dtype=float).reshape(-1)
            if len(train_prediction) != len(X_train) or not np.isfinite(train_prediction).all():
                raise FoldExecutionError("训练诊断预测长度不匹配或包含非有限值")
            model_metadata["__diagnostic_train_prediction"] = train_prediction
        except Exception as exc:
            model_metadata["__diagnostic_error"] = f"{type(exc).__name__}: {exc}"
        model_metadata["diagnostic_predict_time_s"] = float(time.perf_counter() - started)
    if persist_estimator:
        import joblib
        context = (task_budget.exclude_time() if diagnostic_only_persistence and hasattr(task_budget, "exclude_time")
                   else nullcontext())
        with context:
            model_dir = layout.run_dir / "models" / suffix
            model_dir.mkdir(parents=True, exist_ok=True)
            model_path = model_dir / ("model-" + uuid.uuid4().hex + ".joblib")
            temporary = model_dir / (".model-" + uuid.uuid4().hex + ".tmp")
            try:
                joblib.dump(estimator, temporary, compress=3)
                os.replace(temporary, model_path)
            finally:
                temporary.unlink(missing_ok=True)
            model_metadata.update({
                "model_path": model_path.relative_to(layout.run_dir).as_posix(),
                "model_sha256": hashlib.sha256(model_path.read_bytes()).hexdigest(),
            })
    return prediction, train_time_s, predict_time_s, estimator_params_snapshot, model_metadata


def _effective_model_kwargs(
    contract: BenchmarkContract,
    part: pd.DataFrame,
    model: str,
    requested: Optional[Mapping[str, Any]],
) -> tuple[Dict[str, Any], Optional[int]]:
    """Inject manifest seeds for paper protocols without changing legacy runs."""
    requested_kwargs = dict(requested or {})
    effective_kwargs = dict(requested_kwargs)
    protocol_name = str(_protocol_block(contract).get("name", ""))
    evaluation_protocol = _contract_evaluation_protocol(contract)
    uses_paper_seed = (
        evaluation_protocol == PAPER_EXACT_EVALUATION_PROTOCOL
        or (model == "rf" and protocol_name == "vjethbkm_rf_5x5")
    )
    if not uses_paper_seed:
        return effective_kwargs, None

    seed = _fold_manifest_seed(part)
    if model == "rf":
        if "random_state" in requested_kwargs and int(requested_kwargs["random_state"]) != seed:
            raise FoldExecutionError(
                "论文 RF 协议禁止 model_params.rf.random_state 与 manifest seed 冲突；"
                "请删除该参数，当前折应使用 {0}".format(seed)
            )
        effective_kwargs["random_state"] = seed
    return effective_kwargs, seed


def _result_from_existing(prediction_path: Path, metadata_path: Path) -> FoldExecutionResult:
    """Return an already completed fold without retraining it."""
    if not prediction_path.exists() and not metadata_path.exists():
        raise FileNotFoundError
    if not prediction_path.exists() or not metadata_path.exists():
        raise FoldExecutionError(
            "发现不完整的折级输出（预测分片与元数据必须同时存在），拒绝静默重跑：{0}".format(
                prediction_path.parent
            )
        )
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        prediction = pd.read_parquet(prediction_path)
    except Exception as exc:  # pragma: no cover - exact parquet errors depend on backend
        raise FoldExecutionError("无法读取已有折级输出：{0}".format(exc)) from exc
    required = {"sample_id", "y_true", "y_pred"}
    if prediction.empty or not required.issubset(prediction.columns):
        raise FoldExecutionError("已有预测分片不完整，拒绝将其视为成功：{0}".format(prediction_path))
    try:
        return FoldExecutionResult(
            prediction_path=prediction_path,
            metadata_path=metadata_path,
            n_train=int(metadata["n_train"]),
            n_valid=int(metadata["n_valid"]),
            train_time_s=float(metadata["train_time_s"]),
            predict_time_s=float(metadata["predict_time_s"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise FoldExecutionError("已有折级元数据字段不完整：{0}".format(metadata_path)) from exc


def _quarantine_incomplete_hpo_fold(
    contract: BenchmarkContract, layout: Any, prediction_path: Path, metadata_path: Path,
    part: pd.DataFrame, valid_ids: Sequence[str], descriptor: str, model: str,
    repeat: int, fold: int,
) -> None:
    """Preserve one identity-matched orphan before retrying an HPO fold."""
    present = [path for path in (prediction_path, metadata_path) if path.exists()]
    if len(present) != 1:
        return
    orphan = present[0]
    try:
        orphan.resolve().relative_to(Path(layout.run_dir).resolve())
        split_id = str(part["split_id"].iloc[0])
        if orphan == prediction_path:
            frame = pd.read_parquet(orphan)
            if (len(frame) != len(valid_ids) or
                frame["sample_id"].astype(str).tolist() != list(valid_ids)):
                raise ValueError("预测样本与当前 manifest 不一致")
            expected = {
                "run_id": contract.run_id, "config_hash": contract.config_hash,
                "split_id": split_id, "descriptor": descriptor, "model": model,
                "repeat": repeat, "fold": fold,
            }
            if any(column not in frame or frame[column].nunique(dropna=False) != 1 or
                   frame[column].iloc[0] != value for column, value in expected.items()):
                raise ValueError("预测身份与当前任务不一致")
        else:
            payload = json.loads(orphan.read_text(encoding="utf-8"))
            expected = {
                "run_id": contract.run_id, "config_hash": contract.config_hash,
                "split_id": split_id, "descriptor": descriptor, "model": model,
                "repeat": repeat, "fold": fold, "n_valid": len(valid_ids),
                "valid_sample_ids_hash": _hash_values(valid_ids),
            }
            if any(payload.get(key) != value for key, value in expected.items()):
                raise ValueError("元数据身份与当前任务不一致")
            if contract.manifest.get("schema_version") == 3:
                spec = TaskSpec(contract.run_id, contract.config_hash, split_id, descriptor, model, repeat, fold)
                verify_fold(contract, spec, part, metadata_only=True)
            else:
                _verify_existing_hpo_fold(metadata_path, Path(layout.run_dir))
    except Exception as exc:
        raise FoldExecutionError("孤立 HPO 折输出损坏或身份冲突，拒绝恢复：{0}".format(orphan)) from exc
    digest = hashlib.sha256(orphan.read_bytes()).hexdigest()
    destination = layout.docs / "incomplete_folds" / (
        prediction_path.stem + "-" + uuid.uuid4().hex
    )
    destination.mkdir(parents=True, exist_ok=False)
    try:
        _atomic_write_json({
            "reason": "one_of_prediction_or_metadata_missing",
            "original_path": orphan.relative_to(layout.run_dir).as_posix(),
            "sha256": digest, "run_id": contract.run_id,
        }, destination / "recovery.json")
        os.replace(orphan, destination / orphan.name)
    except BaseException:
        if orphan.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raise


def _verify_existing_hpo_fold(metadata_path: Path, output_root: Path) -> None:
    """An old fixed fold is never accepted as an optimized fold."""
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        audit = metadata["hpo"]
        relative = Path(audit["study_dir"])
        study_dir = (output_root / relative).resolve()
        study_dir.relative_to(output_root.resolve())
        manifest = study_dir / "study_manifest.json"
        trials = study_dir / "trials.json"
        if not manifest.is_file() or not trials.is_file():
            raise FoldExecutionError("已有 HPO 折缺少持久 study 证据")
        if hashlib.sha256(manifest.read_bytes()).hexdigest() != audit["study_manifest_sha256"]:
            raise FoldExecutionError("已有 HPO study manifest 哈希不匹配")
        if hashlib.sha256(trials.read_bytes()).hexdigest() != audit["study_trials_sha256"]:
            raise FoldExecutionError("已有 HPO trial 导出哈希不匹配")
        model_audit = metadata["model_adapter_metadata"]
        bundle_path = (output_root / model_audit["bundle_path"]).resolve()
        bundle_path.relative_to(output_root.resolve())
        if hashlib.sha256(bundle_path.read_bytes()).hexdigest() != model_audit["bundle_sha256"]:
            raise FoldExecutionError("已有 HPO 模型包哈希不匹配")
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        if bundle.get("schema_version") != "yonod_strict_model_bundle/v1" or bundle.get("hpo", {}).get("study_id") != audit["study_id"]:
            raise FoldExecutionError("已有 HPO 模型包身份不匹配")
        model_path = (output_root / bundle["model_path"]).resolve()
        model_path.relative_to(output_root.resolve())
        if hashlib.sha256(model_path.read_bytes()).hexdigest() != bundle["model_sha256"]:
            raise FoldExecutionError("已有 HPO 模型文件哈希不匹配")
        if bundle.get("numeric_state_path"):
            numeric_path = (output_root / bundle["numeric_state_path"]).resolve()
            numeric_path.relative_to(output_root.resolve())
            if hashlib.sha256(numeric_path.read_bytes()).hexdigest() != bundle["numeric_state_sha256"]:
                raise FoldExecutionError("已有 HPO 数值状态哈希不匹配")
        if bundle.get("ohe_state_path"):
            from yonod.descriptors.ohe import OHEFeature
            ohe_path = (output_root / bundle["ohe_state_path"]).resolve()
            ohe_path.relative_to(output_root.resolve())
            if hashlib.sha256((ohe_path / "metadata.json").read_bytes()).hexdigest() != bundle.get("ohe_state_metadata_sha256"):
                raise FoldExecutionError("已有 HPO OHE 状态元数据哈希不匹配")
            OHEFeature.load(ohe_path)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise FoldExecutionError("已有 strict 折缺少完整 HPO 身份，拒绝复用") from exc


def execute_fold(
    contract: BenchmarkContract,
    split_manifest: pd.DataFrame,
    sample_ids: Sequence[str],
    X_smiles: np.ndarray,
    y: Sequence[float],
    descriptor: str,
    model: str,
    repeat: int,
    fold: int,
    X_numeric: Optional[np.ndarray] = None,
    model_kwargs: Optional[Mapping[str, Any]] = None,
    component_frame: Optional[pd.DataFrame] = None,
    fold_transformer: Optional[Any] = None,
    schema2_model_config: Optional[Mapping[str, Any]] = None,
    numeric_frame: Optional[pd.DataFrame] = None,
    numeric_contract: Optional[Mapping[str, Any]] = None,
    hpo_raw: Optional[Mapping[str, Any]] = None,
    task_budget: Any = None,
) -> FoldExecutionResult:
    """Fit exactly one manifest-defined fold and write its prediction shard.

    Numeric columns are standardized inside the declared train fold; molecular
    features are passed through untouched because their construction is
    descriptor-specific and already complete before this boundary.
    """
    record = contract.manifest.get("smiles_preprocessing")
    if "smiles_policy" in contract.config.raw or contract.manifest.get("schema_version") == 3:
        smiles.validate_record(record)
        if (contract.manifest.get("schema_version") != 3
                or record != contract.manifest["benchmark_config"].get("smiles_preprocessing")
                or contract.smiles_batch is None or contract.smiles_batch.record != record):
            raise FoldExecutionError("严格折的 SMILES 策略或本批输入与运行清单不符")
    feature_spec = next(
        (dict(item) for item in contract.config.feature_sets if item["name"] == descriptor), None
    )
    require_runtime_identity(
        contract.manifest["benchmark_config"].get("runtime_identity"),
        runtime_identity(descriptors=contract.config.feature_sets, models=contract.config.models,
                         config_path=contract.config.source_path, hpo=bool(contract.config.raw.get("hpo", {}).get("enabled"))),
    )
    ids = np.asarray([str(value) for value in sample_ids], dtype=str)
    y_array = np.asarray(y, dtype=float)
    if len(ids) != len(y_array):
        raise FoldExecutionError("sample_ids 与 y 的行数必须一致")
    if X_smiles is not None:
        X_smiles = np.asarray(X_smiles)
        if len(ids) != len(X_smiles):
            raise FoldExecutionError("sample_ids、X_smiles 与 y 的行数必须一致")
    elif fold_transformer is None:
        raise FoldExecutionError("必须提供预计算 X_smiles 或 fold_transformer")
    if len(np.unique(ids)) != len(ids):
        raise FoldExecutionError("sample_ids 必须唯一，才能连接 split manifest")
    if X_numeric is not None and len(X_numeric) != len(ids):
        raise FoldExecutionError("X_numeric 与 sample_ids 的行数必须一致")
    if numeric_frame is not None:
        if X_numeric is not None or numeric_contract is None:
            raise FoldExecutionError("声明式 numeric_frame 需要独立契约，不能同时提供旧 X_numeric")
        if len(numeric_frame) != len(ids):
            raise FoldExecutionError("numeric_frame 与 sample_ids 的行数必须一致")
    if fold_transformer is not None and (component_frame is None or len(component_frame) != len(ids)):
        raise FoldExecutionError("fold_transformer 需要与 sample_ids 等长的 component_frame")
    if X_smiles is not None:
        if X_smiles.ndim != 2 or X_smiles.shape[1] == 0:
            raise FoldExecutionError("X_smiles 必须是至少包含一列特征的二维数组")
        if not np.isfinite(X_smiles).all():
            raise FoldExecutionError("特征包含 NaN 或 inf")
    if not np.isfinite(y_array).all():
        raise FoldExecutionError("标签包含 NaN 或 inf")
    if X_numeric is not None:
        numeric_array = np.asarray(X_numeric, dtype=float)
        if numeric_array.ndim != 2 or not np.isfinite(numeric_array).all():
            raise FoldExecutionError("X_numeric 必须是无 NaN/inf 的二维数组")
    part = split_manifest[(split_manifest["repeat"] == repeat) & (split_manifest["fold"] == fold)]
    evaluation_protocol = _contract_evaluation_protocol(contract)
    if part.empty:
        raise FoldExecutionError("manifest 中不存在 repeat={0}, fold={1}".format(repeat, fold))
    valid_ids = set(part.loc[part["role"] == "valid", "sample_id"].astype(str))
    train_ids = set(part.loc[part["role"] == "train", "sample_id"].astype(str))
    if valid_ids.intersection(train_ids):
        raise FoldExecutionError("manifest 的 train/valid sample_id 发生重叠")
    if set(ids) != valid_ids.union(train_ids):
        raise FoldExecutionError("输入 sample_ids 与 manifest 当前折的样本集合不一致")
    train_idx = np.flatnonzero(np.isin(ids, list(train_ids)))
    valid_idx = np.flatnonzero(np.isin(ids, list(valid_ids)))
    if len(train_idx) == 0 or len(valid_idx) == 0:
        raise FoldExecutionError("manifest 当前折存在空训练集或验证集")
    requested_model_kwargs = dict(model_kwargs or {})
    diagnostic_raw = (contract.config.raw.get("outputs") or {}).get("diagnostics") or {}
    diagnostic_enabled = diagnostic_raw.get("enabled", True) and model in {"rf", "xgb", "lightgbm"}
    save_train_predictions = bool(diagnostic_raw.get("save_train_predictions", False))
    effective_model_kwargs, protocol_seed = _effective_model_kwargs(
        contract, part, model, requested_model_kwargs
    )
    spec = TaskSpec(contract.run_id, contract.config_hash, str(part["split_id"].iloc[0]),
                    descriptor, model, repeat, fold)
    suffix = spec.output_stem
    layout = resolve_benchmark_output_layout(contract.run_dir)
    prediction_path = layout.predictions / (suffix + ".parquet")
    metadata_path = layout.folds / (suffix + ".json")
    if hpo_raw and hpo_raw.get("enabled") and model in hpo_raw.get("models", []):
        _quarantine_incomplete_hpo_fold(
            contract, layout, prediction_path, metadata_path, part,
            ids[valid_idx].tolist(), descriptor, model, repeat, fold,
        )
    try:
        existing = _result_from_existing(prediction_path, metadata_path)
    except FileNotFoundError:
        pass
    else:
        if record is not None:
            verify_fold(contract, spec, part)
        elif hpo_raw and hpo_raw.get("enabled") and model in hpo_raw.get("models", []):
            _verify_existing_hpo_fold(metadata_path, layout.run_dir)
        return existing
    hpo_audit = None
    if hpo_raw and hpo_raw.get("enabled") and model in hpo_raw.get("models", []):
        if schema2_model_config is None:
            raise FoldExecutionError("HPO 必须经 schema-2 模型工厂接入")
        from yonod.hpo.strict import select_strict_outer_parameters
        if fold_transformer is not None:
            from .fold_preprocessors import ReactionComponentOHE
            ohe_factory = lambda: ReactionComponentOHE.from_spec(feature_spec)
        else:
            ohe_factory = None
        hpo_audit = select_strict_outer_parameters(
            output_root=layout.run_dir, sample_ids=ids.tolist(), labels=y_array,
            split_manifest=split_manifest, repeat=repeat, fold=fold,
            descriptor=descriptor, model=model, model_config=schema2_model_config,
            hpo_raw=hpo_raw, models=contract.config.models,
            grouping_strategy=str(contract.config.grouping.get("strategy", "")),
            feature_matrix=X_smiles, categorical_frame=component_frame,
            ohe_factory=ohe_factory, numeric_frame=numeric_frame,
            numeric_contract=numeric_contract,
            smiles_preprocessing=record, feature_spec=feature_spec,
            task_budget=task_budget,
        )
        schema2_model_config = copy.deepcopy(dict(schema2_model_config))
        schema2_model_config["estimator"] = hpo_audit["constructor_parameters"]
        if task_budget is not None:
            task_budget.require_start("严格外层重训")
    feature_metadata: Dict[str, Any] = {}
    if fold_transformer is not None:
        try:
            fold_transformer.fit(component_frame.iloc[train_idx], sample_ids=ids[train_idx])
            X_train = fold_transformer.transform(component_frame.iloc[train_idx], partition="train")
            X_valid = fold_transformer.transform(component_frame.iloc[valid_idx], partition="valid")
            feature_metadata = dict(fold_transformer.metadata())
        except Exception as exc:
            raise FoldExecutionError("fold-local 特征转换失败：{0}".format(exc)) from exc
        if X_train.ndim != 2 or X_valid.ndim != 2 or X_train.shape[1] == 0:
            raise FoldExecutionError("fold-local 特征转换必须产生非空二维矩阵")
        if not np.isfinite(X_train).all() or not np.isfinite(X_valid).all():
            raise FoldExecutionError("fold-local 特征转换产生 NaN 或 inf")
        X_train, X_valid = _append_fold_numeric_features(
            X_train, X_valid, X_numeric, train_idx, valid_idx
        )
        schema_source = np.vstack([X_train, X_valid])
    else:
        assert X_smiles is not None
        X_train, X_valid = _prepare_fold_features(X_smiles, X_numeric, train_idx, valid_idx)
        schema_source = X_smiles
    if numeric_frame is not None:
        try:
            transformer = NumericConditionsTransformer(numeric_contract)
            numeric_train = transformer.fit_transform(
                numeric_frame.iloc[train_idx], ids[train_idx], phase=f"repeat={repeat}/fold={fold}/train"
            )
            numeric_valid = transformer.transform(
                numeric_frame.iloc[valid_idx], ids[valid_idx], phase=f"repeat={repeat}/fold={fold}/valid"
            )
            numeric_state = transformer.state_dict()
            feature_metadata["numeric_conditions"] = {
                "input_identity": numeric_input_identity(numeric_frame, ids, numeric_contract),
                "state": numeric_state,
                "dimension": int(numeric_train.shape[1]),
                "block_order": "after_molecular_or_categorical_features",
            }
            X_train = np.hstack([X_train, numeric_train])
            X_valid = np.hstack([X_valid, numeric_valid])
        except NumericConditionsError as exc:
            raise FoldExecutionError(str(exc)) from exc
    started_at_utc = datetime.now(timezone.utc).isoformat()
    prediction, train_time_s, predict_time_s, estimator_params_snapshot, model_metadata = _fit_predict_model(
        model=model,
        effective_model_kwargs=effective_model_kwargs,
        X_train=X_train,
        y_train=y_array[train_idx],
        X_valid=X_valid,
        fold=fold,
        protocol_seed=protocol_seed,
        config_seed=contract.config.cv["seed"],
        layout=layout,
        suffix=suffix,
        evaluation_protocol=evaluation_protocol,
        schema2_model_config=schema2_model_config,
        persist_estimator=hpo_audit is not None or (diagnostic_enabled and schema2_model_config is not None),
        diagnostic_enabled=diagnostic_enabled,
        task_budget=task_budget,
        diagnostic_only_persistence=diagnostic_enabled and hpo_audit is None,
    )
    model_metadata = dict(model_metadata)
    diagnostic_train_prediction = model_metadata.pop("__diagnostic_train_prediction", None)
    diagnostic_error = model_metadata.pop("__diagnostic_error", None)
    if not np.isfinite(prediction).all():
        raise FoldExecutionError("模型预测包含 NaN 或 inf")
    if hpo_audit is not None or (diagnostic_enabled and schema2_model_config is not None and model_metadata.get("model_path")):
        model_dir = layout.run_dir / "models" / suffix
        ohe_state_dir = None
        if fold_transformer is not None:
            ohe_state_dir = model_dir / ("ohe-" + uuid.uuid4().hex)
            fold_transformer.save(ohe_state_dir, context={
                "run_id": contract.run_id, "descriptor": descriptor,
                "model": model, "repeat": repeat, "fold": fold,
            })
        numeric_state_path = None
        if numeric_frame is not None:
            numeric_state_path = model_dir / ("numeric-" + uuid.uuid4().hex + ".json")
            _atomic_write_json(numeric_state, numeric_state_path)
        bundle = {
            "schema_version": "yonod_strict_model_bundle/v2" if record else "yonod_strict_model_bundle/v1",
            **({"smiles_preprocessing": record} if record else {}),
            "run_id": contract.run_id, "config_hash": contract.config_hash,
            "descriptor": descriptor, "model": model,
            "repeat": repeat, "fold": fold,
            "feature_spec": feature_spec,
            "dataset_roles": contract.config.raw.get("dataset_roles"),
            "sample_id_col": contract.config.sample_id_col,
            "feature_dim": int(X_train.shape[1]),
            "descriptor_dim": int(X_train.shape[1] - (len(numeric_contract["columns"]) if numeric_frame is not None else 0)),
            "model_path": model_metadata["model_path"],
            "model_sha256": model_metadata["model_sha256"],
            "ohe_state_path": ohe_state_dir.relative_to(layout.run_dir).as_posix() if ohe_state_dir else None,
            "ohe_state_metadata_sha256": (
                hashlib.sha256((ohe_state_dir / "metadata.json").read_bytes()).hexdigest() if ohe_state_dir else None
            ),
            "numeric_contract": dict(numeric_contract) if numeric_frame is not None else None,
            "numeric_state_path": numeric_state_path.relative_to(layout.run_dir).as_posix() if numeric_state_path else None,
            "numeric_state_sha256": hashlib.sha256(numeric_state_path.read_bytes()).hexdigest() if numeric_state_path else None,
            "train_sample_ids_hash": _hash_values(ids[train_idx]),
            **({"hpo": hpo_audit} if hpo_audit is not None else {}),
            "software_versions": _software_versions(),
            "runtime_identity": runtime_identity(descriptors=[feature_spec], models=[model], config_path=contract.config.source_path),
        }
        bundle_path = model_dir / ("bundle-" + uuid.uuid4().hex + ".json")
        _atomic_write_json(bundle, bundle_path)
        model_metadata["bundle_path"] = bundle_path.relative_to(layout.run_dir).as_posix()
        model_metadata["bundle_sha256"] = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    unique_part = part.drop_duplicates("sample_id").set_index("sample_id")
    group_by_id = unique_part["group_id"].astype(str)
    source_row_by_id = unique_part["source_row_index"].astype(int) if "source_row_index" in unique_part else None
    split_id = str(part["split_id"].iloc[0])
    split_hash = _optional_fold_value(part, "split_hash")
    population_id = _optional_fold_value(part, "population_id", contract.config.raw.get("population_id"))
    dataset_id = _dataset_id_for_contract(contract, population_id)
    manifest_seed = _fold_manifest_seed(part)
    schema_hash = _feature_schema_hash(schema_source, X_numeric, feature_metadata)
    prediction_payload = {
        "run_id": contract.run_id,
        "config_hash": contract.config_hash,
        "split_id": split_id,
        "sample_id": ids[valid_idx],
        "group_id": [group_by_id.loc[sample_id] for sample_id in ids[valid_idx]],
        "descriptor": descriptor,
        "model": model,
        "repeat": repeat,
        "fold": fold,
        "y_true": y_array[valid_idx],
        "y_pred": prediction,
        "feature_schema_hash": schema_hash,
        "train_time_s": train_time_s,
        "predict_time_s": predict_time_s,
    }
    if evaluation_protocol == PAPER_EXACT_EVALUATION_PROTOCOL:
        if source_row_by_id is None:
            raise FoldExecutionError("paper_exact 预测输出必须包含 source_row_index")
        prediction_payload.update({
            "evaluation_protocol": evaluation_protocol,
            "protocol_family": DEFAULT_EVALUATION_PROTOCOL,
            "population_id": population_id,
            "dataset_id": dataset_id,
            "feature_id": descriptor,
            "source_row_index": [int(source_row_by_id.loc[sample_id]) for sample_id in ids[valid_idx]],
            "seed": manifest_seed,
            "dataset_sha256": contract.dataset_sha256,
            "split_hash": split_hash,
            "feature_hash": schema_hash,
        })
    prediction_frame = pd.DataFrame(prediction_payload)
    expected = set(ids[valid_idx])
    if len(prediction_frame) != len(expected) or set(prediction_frame["sample_id"]) != expected:
        raise FoldExecutionError("预测分片与 manifest 验证集不能一一对应")
    prediction_path = _atomic_write_parquet(prediction_frame, prediction_path)
    diagnostic_record: Dict[str, Any] = {"status": "disabled"}
    if model not in {"rf", "xgb", "lightgbm"}:
        diagnostic_record["status"] = "unsupported"
    elif diagnostic_enabled:
        diagnostic_budget_context = task_budget.exclude_time() if hasattr(task_budget, "exclude_time") else nullcontext()
        diagnostic_budget_context.__enter__()
        try:
            from yonod.diagnostics import build_fold_diagnostic
            if diagnostic_error is not None:
                raise FoldExecutionError(diagnostic_error)
            if diagnostic_train_prediction is None:
                raise FoldExecutionError("最终严格折模型缺少训练预测")
            diagnostic = build_fold_diagnostic(
                identity={"run_id": contract.run_id, "config_hash": contract.config_hash,
                          "descriptor": descriptor, "model": model, "split_id": split_id,
                          "repeat": repeat, "fold": fold,
                          "source_predictions": prediction_path.relative_to(layout.run_dir).as_posix(),
                          "model_bundle": model_metadata.get("bundle_path")},
                train_ids=ids[train_idx], heldout_ids=ids[valid_idx],
                y_train=y_array[train_idx], pred_train=diagnostic_train_prediction,
                y_heldout=y_array[valid_idx], pred_heldout=prediction,
                label_column=str(contract.config.label_col),
                preprocessing_fit_ids=ids[train_idx],
            )
            diagnostic["prediction_time_s"] = model_metadata.get("diagnostic_predict_time_s")
            diagnostic["source_predictions_sha256"] = hashlib.sha256(prediction_path.read_bytes()).hexdigest()
            if save_train_predictions:
                train_prediction_path = layout.run_dir / "diagnostics" / (suffix + "-train.parquet")
                train_prediction_path = _atomic_write_parquet(pd.DataFrame({
                    "sample_id": ids[train_idx], "repeat": repeat, "fold": fold,
                    "population": "outer_train", "y_true": y_array[train_idx],
                    "y_pred": diagnostic_train_prediction,
                }), train_prediction_path)
                diagnostic["train_predictions"] = {
                    "path": train_prediction_path.relative_to(layout.run_dir).as_posix(),
                    "sha256": hashlib.sha256(train_prediction_path.read_bytes()).hexdigest(),
                }
            diagnostic_path = _atomic_write_json(diagnostic, layout.run_dir / "diagnostics" / (suffix + ".json"))
            diagnostic_record = {"status": "complete",
                                 "path": diagnostic_path.relative_to(layout.run_dir).as_posix(),
                                 "sha256": hashlib.sha256(diagnostic_path.read_bytes()).hexdigest()}
        except Exception as exc:
            diagnostic_record = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
        finally:
            diagnostic_budget_context.__exit__(None, None, None)
    metadata = {
        "run_id": contract.run_id,
        "config_hash": contract.config_hash,
        "split_id": split_id,
        "descriptor": descriptor,
        "model": model,
        "evaluation_protocol": evaluation_protocol,
        "protocol_family": DEFAULT_EVALUATION_PROTOCOL if evaluation_protocol == PAPER_EXACT_EVALUATION_PROTOCOL else evaluation_protocol,
        "population_id": population_id,
        "dataset_id": dataset_id,
        "split_hash": split_hash,
        "repeat": repeat,
        "fold": fold,
        "n_train": int(len(train_idx)),
        "n_valid": int(len(valid_idx)),
        "feature_dim": int(X_train.shape[1]),
        "feature_schema_hash": schema_hash,
        "train_time_s": train_time_s,
        "predict_time_s": predict_time_s,
        "model_random_seed": estimator_params_snapshot.get("random_state"),
        "manifest_seed": manifest_seed,
        "outer_seed": protocol_seed if protocol_seed is not None else manifest_seed,
        "train_sample_ids_hash": _hash_values(ids[train_idx]),
        "valid_sample_ids_hash": _hash_values(ids[valid_idx]),
        "valid_source_row_index_hash": _hash_values(
            [int(source_row_by_id.loc[sample_id]) for sample_id in ids[valid_idx]]
            if source_row_by_id is not None else []
        ),
        "model_kwargs": effective_model_kwargs,
        "requested_model_kwargs": requested_model_kwargs,
        "effective_model_kwargs": effective_model_kwargs,
        "estimator_params_snapshot": estimator_params_snapshot,
        "feature_transformer": feature_metadata or None,
        "started_at_utc": started_at_utc,
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        "software_versions": _software_versions(),
        "prediction_path": str(prediction_path),
        "diagnostic": diagnostic_record,
        **({"smiles_preprocessing": record,
            "prediction_sha256": hashlib.sha256(prediction_path.read_bytes()).hexdigest()} if record else {}),
        **({"hpo": hpo_audit} if hpo_audit is not None else {}),
    }
    if model_metadata:
        metadata["model_adapter_metadata"] = model_metadata
        metadata["autogluon_time_limit"] = model_metadata.get("time_limit")
        metadata["autogluon_presets"] = model_metadata.get("presets")
        metadata["autogluon_num_cpus"] = model_metadata.get("num_cpus")
        metadata["autogluon_seed_policy"] = model_metadata.get("random_state_policy")
        metadata["model_artifact_path"] = model_metadata.get("model_artifact_path")
        metadata["model_artifact_cleanup"] = model_metadata.get("model_artifact_cleanup")
        versions = model_metadata.get("autogluon_versions") or {}
        metadata["autogluon_version"] = versions.get("autogluon.tabular")
    metadata_path = _atomic_write_json(metadata, metadata_path)
    return FoldExecutionResult(prediction_path, metadata_path, len(train_idx), len(valid_idx), train_time_s, predict_time_s)
