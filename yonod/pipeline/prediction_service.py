"""Run one batch against previously fitted models and align results by sample ID."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from yonod import smiles
from yonod.config.loader import LoadedPredictionConfig
from yonod.pipeline import prediction
from yonod.pipeline.prediction import PredictionContractError, _sha256_file
from yonod.pipeline.prediction_sources import (
    PredictionInputs, PredictionSource, SavedMember, select_prediction_members,
)


@dataclass(frozen=True)
class PredictionBatch:
    table: pd.DataFrame
    input_sha256: str
    strategy: str
    source: PredictionSource
    source_manifest_sha256: str
    members: tuple[SavedMember, ...]
    expected_member_count: int
    smiles_batch: smiles.SmilesBatch


def _prediction_input(path: Path, inputs: PredictionInputs, source: PredictionSource) -> smiles.SmilesBatch:
    """Read only the selected training-ready columns, retaining their literal CSV cells."""
    raw = smiles.read_source(path, usecols=inputs.columns)
    if raw.frame.empty:
        raise PredictionContractError("预测 CSV 没有样本行，请先填写模板")
    ids = {}
    for line, identifier in zip(raw.lines, raw.frame[inputs.id_column]):
        if not identifier.strip():
            raise PredictionContractError(f"预测 CSV 第 {line} 行的样本 ID 为空")
        if identifier in ids:
            raise PredictionContractError(
                f"预测 CSV 第 {line} 行的样本 ID {identifier!r} 重复（首次见第 {ids[identifier]} 行）"
            )
        ids[identifier] = line
    frame = raw.frame.copy()
    if source.policy["mode"] == "legacy":
        text = [field.name for field in inputs.fields if field.role != "numeric"]
        if text:
            old = pd.read_csv(path, encoding="utf-8-sig", usecols=text, dtype=str)
            if len(old) != len(frame) or _sha256_file(path) != raw.sha256:
                raise PredictionContractError("预测 CSV 在读取期间发生变化")
            frame[text] = old[text]
    frame.attrs["prediction_csv_lines"] = list(raw.lines)
    return prediction.prepare_prediction_batch(source, inputs, raw, frame)


def _member_predictions(source, member, frame, units, ids) -> np.ndarray:
    name = "final" if member.repeat is None else f"repeat={member.repeat} fold={member.fold}"
    try:
        if _sha256_file(member.bundle_path) != member.bundle_sha256:
            raise PredictionContractError("模型包在选择后发生变化")
        kwargs = {
            "input_units": units,
            "descriptor_config_path": member.descriptor_config_path,
            "reject_invalid_components": True,
            "_prepared_member": member,
        }
        if source.strict:
            kwargs.update(descriptor=source.descriptor, model=source.model)
            run = prediction.predict_saved_strict_final if member.repeat is None else prediction.predict_saved_strict_fold
        else:
            run = prediction.predict_saved_final if member.repeat is None else prediction.predict_saved_fold
        if member.repeat is not None:
            kwargs.update(repeat=member.repeat, fold=member.fold)
        rows = run(source.root, frame, **kwargs)
        if not isinstance(rows, pd.DataFrame) or rows.columns.tolist() != ["sample_id", "y_pred"]:
            raise PredictionContractError("成员结果缺少 sample_id 和 y_pred")
        identifiers = rows["sample_id"].tolist()
        if len(identifiers) != len(ids) or len(set(identifiers)) != len(ids) or set(identifiers) != set(ids):
            raise PredictionContractError("成员结果的 sample_id 重复、缺失或多出")
        values = rows.set_index("sample_id").loc[ids, "y_pred"].to_numpy(dtype=float)
        if not np.isfinite(values).all():
            raise PredictionContractError("成员存在非有限预测值")
        if (_sha256_file(member.bundle_path) != member.bundle_sha256 or
                _sha256_file(member.model_path) != member.model_sha256):
            raise PredictionContractError("模型包或模型文件在预测期间发生变化")
        return values
    except Exception as exc:
        raise PredictionContractError(f"{source.descriptor} × {source.model} {name}：{exc}") from exc


def predict_rows(config: LoadedPredictionConfig) -> PredictionBatch:
    """Read and predict rows using only the fitted state of selected members."""
    source, strategy, members, manifest_hash = select_prediction_members(config)
    inputs = members[0].inputs
    batch = _prediction_input(config.input_csv, inputs, source)
    frame = batch.frame
    input_hash = batch.record["batch"]["submitted_sha256"]
    identifiers = frame[inputs.id_column].tolist()
    predictions = np.zeros(len(identifiers), dtype=float)
    for member in members:
        predictions += _member_predictions(
            source, member, frame, config.data["input"].get("units", {}), identifiers,
        ) / len(members)
    if not np.isfinite(predictions).all():
        raise PredictionContractError("折均值包含非有限值")
    if _sha256_file(source.manifest_path) != manifest_hash:
        raise PredictionContractError("源训练清单在预测期间发生变化")
    prediction_column = "predicted_value" if inputs.id_column == "y_pred" else "y_pred"
    table = pd.DataFrame({inputs.id_column: identifiers, prediction_column: predictions})
    return PredictionBatch(table, input_hash, strategy, source, manifest_hash, members, len(members), batch)
