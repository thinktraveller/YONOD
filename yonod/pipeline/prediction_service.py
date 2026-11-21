"""Run one batch against previously fitted models and align results by sample ID."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path

import numpy as np
import pandas as pd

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


def _prediction_input(path: Path, inputs: PredictionInputs) -> tuple[pd.DataFrame, str]:
    raw = path.read_bytes()
    stream = StringIO(raw.decode("utf-8-sig"), newline="")
    reader = csv.reader(stream, strict=True)
    line = 1
    try:
        header = next(reader, [])
        if not header or any(not column.strip() for column in header):
            raise PredictionContractError("预测 CSV 第 1 行必须有非空列名")
        seen = set()
        for column in header:
            if column in seen:
                raise PredictionContractError(f"预测 CSV 第 1 行重复列名：{column!r}")
            seen.add(column)
        missing = [column for column in inputs.columns if column not in seen]
        if missing:
            raise PredictionContractError("预测 CSV 缺少必需列：" + ", ".join(missing))
        selected = [header.index(column) for column in inputs.columns]
        lines = []
        ids = {}
        records = []
        while True:
            line = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                break
            if len(row) != len(header):
                raise PredictionContractError(f"预测 CSV 第 {line} 行含 {len(row)} 列，应有 {len(header)} 列")
            identifier = row[selected[0]]
            if not identifier.strip():
                raise PredictionContractError(f"预测 CSV 第 {line} 行的样本 ID 为空")
            if identifier in ids:
                raise PredictionContractError(f"预测 CSV 第 {line} 行的样本 ID {identifier!r} 重复（首次见第 {ids[identifier]} 行）")
            ids[identifier] = line
            records.append([row[index] for index in selected])
            lines.append(line)
    except csv.Error as exc:
        raise PredictionContractError(f"预测 CSV 第 {line} 行格式无效：{exc}") from exc
    if not records:
        raise PredictionContractError("预测 CSV 没有样本行，请先填写模板")
    frame = pd.DataFrame(records, columns=inputs.columns)
    # Training reads molecule and categorical inputs with pandas' CSV missing
    # markers. Numeric conditions and identifiers instead use the raw strings.
    text_columns = [field.name for field in inputs.fields if field.role != "numeric"]
    if text_columns:
        text_frame = pd.read_csv(BytesIO(raw), encoding="utf-8-sig", usecols=text_columns, dtype=str)
        if len(text_frame) != len(frame):
            raise PredictionContractError("预测 CSV 的样本计数在列解析时不一致")
        frame[text_columns] = text_frame[text_columns]
    frame.attrs["prediction_csv_lines"] = lines
    return frame, sha256(raw).hexdigest()


def _member_predictions(source, member, frame, units, ids) -> np.ndarray:
    name = "final" if member.repeat is None else f"repeat={member.repeat} fold={member.fold}"
    try:
        if _sha256_file(member.bundle_path) != member.bundle_sha256:
            raise PredictionContractError("模型包在选择后发生变化")
        kwargs = {
            "input_units": units,
            "descriptor_config_path": member.descriptor_config_path,
            "reject_invalid_components": True,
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
    frame, input_hash = _prediction_input(config.input_csv, inputs)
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
    return PredictionBatch(table, input_hash, strategy, source, manifest_hash, members, len(members))
