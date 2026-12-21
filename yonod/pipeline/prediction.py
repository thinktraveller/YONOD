"""Restore one trusted fold model and transform new raw rows without refitting."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping

import joblib
import numpy as np
import pandas as pd
import yaml

from yonod.descriptors.ohe import OHEFeature
from yonod.descriptors.registry import normalise_feature_specs
from yonod.features.numeric_conditions import NumericConditionsError, NumericConditionsTransformer
from yonod.pipeline.features import _production_feature_computer
from yonod.runtime_identity import RuntimeIdentityError, require_runtime_identity, runtime_identity
from yonod import smiles


class PredictionContractError(ValueError):
    """A saved fold cannot safely consume the requested prediction rows."""


def _require_bundle_runtime(bundle: Mapping[str, Any], config_path: Path | str | None = None) -> None:
    """Check before OHE's own joblib loader as well as model/descriptor code."""
    try:
        if not isinstance(bundle.get("runtime_identity"), Mapping):
            require_runtime_identity(None, {})
        spec = bundle.get("feature_spec")
        if not isinstance(spec, Mapping):
            raise RuntimeIdentityError("模型包缺少描述符运行时声明；请回到原历史环境或重新建模")
        require_runtime_identity(
            bundle["runtime_identity"],
            runtime_identity(descriptors=[spec], models=[str(bundle.get("model", ""))], config_path=config_path),
        )
    except ValueError as exc:
        raise PredictionContractError(str(exc)) from exc


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _within(root: Path, reference: str, *, file: bool = True) -> Path:
    path = (root / reference).resolve()
    if path == root or root not in path.parents or (file and not path.is_file()) or (not file and not path.is_dir()):
        raise PredictionContractError(f"模型包引用无效：{reference}")
    return path


def _verify_strict_fold_state(layout: Any, metadata_path: Path, metadata: Mapping[str, Any]) -> None:
    """Bind strict fold metadata to the successful SQLite task-state record."""
    database = layout.state / "tasks.sqlite"
    if not database.is_file():
        raise PredictionContractError("严格折级任务状态数据库不存在")
    try:
        with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            rows = connection.execute(
                """SELECT output_record_json FROM tasks WHERE run_id=? AND config_hash=? AND split_id=?
                   AND descriptor=? AND model=? AND repeat_index=? AND fold=? AND status='succeeded'""",
                (metadata["run_id"], metadata["config_hash"], metadata["split_id"],
                 metadata["descriptor"], metadata["model"], metadata["repeat"], metadata["fold"]),
            ).fetchall()
        if len(rows) != 1:
            raise PredictionContractError("严格折级任务状态不是唯一 succeeded")
        record = json.loads(rows[0][0])
        if (Path(record["metadata_path"]).resolve() != metadata_path.resolve() or
            record["metadata_sha256"] != _sha256_file(metadata_path)):
            raise PredictionContractError("严格折级元数据与任务状态哈希不匹配")
    except PredictionContractError:
        raise
    except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        raise PredictionContractError("严格折级任务状态审计无效") from exc


def _prediction_row(frame: pd.DataFrame, index: int, identifier: str) -> str:
    lines = frame.attrs.get("prediction_csv_lines")
    location = f"CSV 第 {lines[index]} 行" if lines else f"输入第 {index + 1} 行"
    return f"{location}，sample_id {identifier!r}"


def _require_encodable_rows(frame, valid, identifiers) -> None:
    bad = np.flatnonzero(~np.asarray(valid, dtype=bool))
    if len(bad):
        rows = (_prediction_row(frame, index, identifiers[index]) for index in bad[:5])
        raise PredictionContractError("预测分子输入不可编码：" + "；".join(rows))


def prepare_prediction_batch(source, inputs, raw: smiles.SourceCSV, frame: pd.DataFrame) -> smiles.SmilesBatch:
    """Project the training rules onto this model's actual columns, once per batch."""
    roles = {role + "s": [item.name for item in inputs.fields if item.role == role]
             for role in ("reactant", "product", "other")}
    record = source.manifest.get("smiles_preprocessing")
    try:
        return smiles.prepare_smiles(
            raw, frame, id_col=inputs.id_column, roles=roles, policy=source.policy,
            training_rules=record["rules"] if record else None, trace_origin="prediction_input",
        )
    except ValueError as exc:
        raise PredictionContractError(f"预测分子输入未通过已保存预处理规则：{exc}") from exc


def _checked_frame(root, bundle_path, bundle, frame, prepared_member, repeat, fold):
    """Apply the same source preflight to direct DataFrame calls as to the CLI."""
    if prepared_member is not None:
        if prepared_member.bundle_path != bundle_path or _sha256_file(bundle_path) != prepared_member.bundle_sha256:
            raise PredictionContractError("模型包在验证后发生变化")
        return frame
    from yonod.pipeline.prediction_sources import discover_sources, inspect_members

    descriptor = bundle.get("descriptor") or bundle["feature_spec"].get("id")
    candidates = [s for s in discover_sources(root) if (s.descriptor, s.model) == (descriptor, bundle["model"])]
    if len(candidates) != 1:
        raise PredictionContractError("模型包未唯一匹配已保存的训练运行")
    source = candidates[0]
    _, (member,) = inspect_members(source).select("final" if repeat is None else "single_fold", repeat, fold)
    if member.bundle_path != bundle_path or _sha256_file(bundle_path) != member.bundle_sha256:
        raise PredictionContractError("模型包与运行清单不一致")
    if source.policy["mode"] == "legacy":
        return frame
    inputs = member.inputs
    missing = [key for key in inputs.columns if key not in frame.columns]
    if missing:
        raise PredictionContractError("预测数据缺少列：" + ", ".join(missing))
    values = frame.loc[:, inputs.columns].copy()
    strings = values.fillna("").astype(str)
    raw = smiles.SourceCSV(
        Path("DataFrame"), "utf-8", smiles.digest(strings.values.tolist()), strings,
        tuple(range(1, len(strings) + 1)), (),
    )
    return prepare_prediction_batch(source, inputs, raw, values).frame


def _transform_ohe(transformer, frame, identifiers):
    if transformer.missing_policy == "error":
        for column in transformer.columns:
            values = frame[column]
            bad = np.flatnonzero(values.isna() | values.astype(str).str.strip().eq(""))
            if len(bad):
                index = bad[0]
                raise PredictionContractError(
                    f"OHE 列 {column!r} 不接受缺失值，{_prediction_row(frame, index, identifiers[index])}"
                )
    return transformer.transform(frame, partition="predict")


def _transform_numeric(transformer, frame, identifiers):
    try:
        return transformer.transform(frame, identifiers, phase="predict")
    except NumericConditionsError as exc:
        for index, identifier in enumerate(identifiers):
            if f"sample_id {identifier!r}" in str(exc):
                raise PredictionContractError(f"{_prediction_row(frame, index, identifier)}：{exc}") from exc
        raise


def predict_saved_fold(
    run_dir: Path | str,
    frame: pd.DataFrame,
    *,
    repeat: int,
    fold: int,
    input_units: Mapping[str, str] | None = None,
    descriptor_config_path: Path | str | None = None,
    reject_invalid_components: bool = False,
    _prepared_member=None,
) -> pd.DataFrame:
    """Predict from raw named columns using one immutable fold's fitted state.

    ``input_units`` must name each dimensioned numeric source column. A
    chemical-VAE descriptor also needs the original YAML path to resolve its
    separately versioned model asset. The caller is responsible for treating
    untrusted joblib files as untrusted code and should load only local runs.
    """
    return _predict_saved_ordinary(
        run_dir, frame, bundle_reference=f"model_bundles/repeat-{repeat:02d}-fold-{fold:02d}.yaml",
        repeat=repeat, fold=fold, input_units=input_units,
        descriptor_config_path=descriptor_config_path,
        reject_invalid_components=reject_invalid_components, _prepared_member=_prepared_member,
    )


def predict_saved_final(
    run_dir: Path | str,
    frame: pd.DataFrame,
    *,
    input_units: Mapping[str, str] | None = None,
    descriptor_config_path: Path | str | None = None,
    reject_invalid_components: bool = False,
    _prepared_member=None,
) -> pd.DataFrame:
    """Predict from the explicitly trained full-development final model."""
    return _predict_saved_ordinary(
        run_dir, frame, bundle_reference="model_bundles/final.yaml",
        repeat=None, fold=None, input_units=input_units,
        descriptor_config_path=descriptor_config_path,
        reject_invalid_components=reject_invalid_components, _prepared_member=_prepared_member,
    )


def _predict_saved_ordinary(
    run_dir: Path | str, frame: pd.DataFrame, *, bundle_reference: str,
    repeat: int | None, fold: int | None,
    input_units: Mapping[str, str] | None,
    descriptor_config_path: Path | str | None,
    reject_invalid_components: bool,
    _prepared_member,
) -> pd.DataFrame:
    root = Path(run_dir).resolve()
    bundle_path = _within(root, bundle_reference)
    manifest_path = _within(root, "run_manifest.yaml")
    config_path = _within(root, "effective_config.yaml")
    try:
        bundle = yaml.safe_load(bundle_path.read_text(encoding="utf-8"))
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PredictionContractError(f"无法读取预测契约：{exc}") from exc
    if not isinstance(manifest, dict) or not isinstance(bundle, dict):
        raise PredictionContractError("模型包或训练清单格式不正确")
    _require_bundle_runtime(bundle, descriptor_config_path or config_path)
    expected_prefix = "yonod_final_model_bundle/" if repeat is None else "yonod_model_bundle/"
    expected_schema = expected_prefix + ("v2" if manifest.get("schema_version") == "2.0" else "v1")
    if not isinstance(bundle, dict) or bundle.get("schema_version") != expected_schema:
        raise PredictionContractError("模型包版本不受支持")
    if not isinstance(manifest, dict) or bundle.get("run_id") != manifest.get("run_id"):
        raise PredictionContractError("模型包与训练结果身份不一致")
    if manifest.get("hpo") or manifest.get("schema_version") == "2.0":
        hashes = manifest.get("model_bundle_sha256")
        if not isinstance(hashes, Mapping) or _sha256_file(bundle_path) != hashes.get(bundle_reference):
            raise PredictionContractError("HPO 模型包与运行 manifest 哈希不匹配")
    if repeat is None:
        final_info = manifest.get("hpo", {}).get("final_model")
        if (bundle.get("purpose") != "final_model" or not isinstance(final_info, Mapping) or
            final_info.get("bundle_path") != bundle_reference or
            _sha256_file(bundle_path) != final_info.get("bundle_sha256") or
            bundle.get("hpo", {}).get("study_id") != final_info.get("study", {}).get("study_id")):
            raise PredictionContractError("最终模型包与独立 final-purpose study 不一致")
    elif int(bundle.get("repeat", -1)) != repeat or int(bundle.get("fold", -1)) != fold:
        raise PredictionContractError("模型包 repeat/fold 不匹配")
    if not isinstance(frame, pd.DataFrame) or frame.columns.has_duplicates:
        raise PredictionContractError("预测数据必须是列名唯一的 DataFrame")
    id_col = config["dataset"]["sample_id_col"]
    if id_col not in frame.columns or frame[id_col].isna().any():
        raise PredictionContractError(f"预测数据缺少有效 sample_id 列 {id_col!r}")
    sample_ids = frame[id_col].astype(str).tolist()
    if not sample_ids or any(not value.strip() for value in sample_ids) or len(set(sample_ids)) != len(sample_ids):
        raise PredictionContractError("预测 sample_id 必须唯一、非空")

    frame = _checked_frame(root, bundle_path, bundle, frame, _prepared_member, repeat, fold)
    spec_raw = bundle.get("feature_spec")
    lifecycle = bundle.get("feature_lifecycle")
    if lifecycle == "fold_transform":
        directory = _within(root, str(bundle.get("ohe_state_path")), file=False)
        if bundle.get("ohe_state_metadata_sha256") or bundle.get("hpo") or bundle.get("purpose") == "final_model":
            metadata_path = _within(root, str(Path(bundle["ohe_state_path"]) / "metadata.json"))
            if _sha256_file(metadata_path) != bundle.get("ohe_state_metadata_sha256"):
                raise PredictionContractError("OHE 状态元数据哈希不匹配")
        transformer = OHEFeature.load(directory)
        descriptor = _transform_ohe(transformer, frame, sample_ids)
    elif lifecycle == "static_descriptor":
        if not isinstance(spec_raw, Mapping):
            raise PredictionContractError("模型包缺少静态描述符声明")
        spec = normalise_feature_specs([spec_raw])[0]
        columns = list(bundle.get("descriptor_source_columns") or spec_raw.get("columns") or [])
        if not columns:
            raise PredictionContractError("模型包缺少描述符源列")
        missing = [column for column in columns if column not in frame.columns]
        if missing:
            raise PredictionContractError("预测数据缺少描述符列：" + ", ".join(missing))
        if spec.descriptor == "chemical_vae" and descriptor_config_path is None:
            raise PredictionContractError("chemical_vae 预测需提供原始 YAML 路径以定位经验证资产")
        source = Path(descriptor_config_path) if descriptor_config_path is not None else config_path
        roles = bundle.get("descriptor_roles") or {"reactant": columns, "product": [], "other": []}
        matrix, valid, _ = _production_feature_computer(
            spec, frame, columns, roles, config_path=source,
            reject_invalid_components=reject_invalid_components,
            smiles_preprocessing=bundle.get("smiles_preprocessing"),
        )
        _require_encodable_rows(frame, valid, sample_ids)
        descriptor = np.asarray(matrix, dtype=float)
    else:
        raise PredictionContractError(f"不支持的特征生命周期：{lifecycle!r}")
    descriptor_dim = bundle.get("descriptor_dim")
    if descriptor.shape != (len(frame), descriptor_dim):
        raise PredictionContractError("重新计算的描述符维度与模型包不一致")

    contract = bundle.get("numeric_contract")
    if contract is not None:
        units = dict(input_units or {})
        for entry in contract["columns"]:
            source_unit = entry["unit"]["source"]
            if source_unit != "dimensionless" and units.get(entry["source"]) != source_unit:
                raise PredictionContractError(
                    f"预测列 {entry['source']!r} 必须声明输入单位 {source_unit!r}"
                )
            if entry["source"] in units and units[entry["source"]] != source_unit:
                raise PredictionContractError(f"预测列 {entry['source']!r} 的单位不匹配")
        state_path = _within(root, str(bundle.get("numeric_state_path")))
        if _sha256_file(state_path) != bundle.get("numeric_state_sha256"):
            raise PredictionContractError("数值折状态哈希不匹配")
        state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
        numeric = NumericConditionsTransformer.from_state_dict(state)
        if numeric.contract != contract:
            raise PredictionContractError("模型包与数值状态契约不一致")
        descriptor = np.hstack([descriptor, _transform_numeric(numeric, frame, sample_ids)])
    if descriptor.shape[1] != bundle.get("feature_dim") or not np.isfinite(descriptor).all():
        raise PredictionContractError("模型实际输入维度或有限性与模型包不一致")
    model_path = _within(root, str(bundle.get("model_path")))
    if _sha256_file(model_path) != bundle.get("model_sha256"):
        raise PredictionContractError("模型文件哈希不匹配")
    estimator = joblib.load(model_path)
    prediction = np.asarray(estimator.predict(descriptor), dtype=float).reshape(-1)
    if len(prediction) != len(sample_ids) or not np.isfinite(prediction).all():
        raise PredictionContractError("模型预测数量或有限性无效")
    return pd.DataFrame({"sample_id": sample_ids, "y_pred": prediction})


def predict_saved_strict_fold(
    task_root: Path | str,
    frame: pd.DataFrame,
    *,
    descriptor: str,
    model: str,
    repeat: int,
    fold: int,
    input_units: Mapping[str, str] | None = None,
    descriptor_config_path: Path | str | None = None,
    reject_invalid_components: bool = False,
    _prepared_member=None,
    _purpose: str = "outer_fold",
) -> pd.DataFrame:
    """Load a strict HPO fold bundle and predict raw rows without refitting."""
    import json

    from yonod.benchmark.layout import resolve_benchmark_output_layout

    root = Path(task_root).resolve()
    layout = resolve_benchmark_output_layout(root)
    if _purpose == "final_model":
        try:
            run_manifest = json.loads((layout.manifests / "run_manifest.json").read_text(encoding="utf-8"))
            status = json.loads((root / "final_models" / "final_status.json").read_text(encoding="utf-8"))
            matches = [item for item in status["completed"] if item["combination"] == f"{descriptor}__{model}"]
            if len(matches) != 1:
                raise PredictionContractError("严格最终模型未完整发布")
            info = matches[0]
            bundle_path = _within(root, info["bundle_path"])
            if _sha256_file(bundle_path) != info["bundle_sha256"]:
                raise PredictionContractError("严格最终模型包哈希不匹配")
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            audit = info["study"]
            study_dir = (root / audit["study_dir"]).resolve()
            if study_dir.parent.parent != root / "hpo":
                raise PredictionContractError("严格最终 study 路径越界")
            if (_sha256_file(_within(root, str(Path(audit["study_dir"]) / "study_manifest.json"))) != audit["study_manifest_sha256"] or
                _sha256_file(_within(root, str(Path(audit["study_dir"]) / "trials.json"))) != audit["study_trials_sha256"]):
                raise PredictionContractError("严格最终 study 哈希不匹配")
            metadata = {"run_id": run_manifest["run_id"]}
        except PredictionContractError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PredictionContractError("严格最终模型状态或模型包无效") from exc
    else:
        suffix = f"{descriptor}__{model}__r{repeat:02d}__f{fold:02d}"
        metadata_path = layout.folds / (suffix + ".json")
        if not metadata_path.is_file():
            raise PredictionContractError("严格折级元数据不存在")
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            _verify_strict_fold_state(layout, metadata_path, metadata)
            adapter = metadata["model_adapter_metadata"]
            bundle_path = _within(root, adapter["bundle_path"])
            if _sha256_file(bundle_path) != adapter["bundle_sha256"]:
                raise PredictionContractError("严格模型包哈希不匹配")
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        except PredictionContractError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PredictionContractError("严格模型包或折级元数据无效") from exc
    _require_bundle_runtime(bundle, descriptor_config_path)
    if _purpose != "final_model":
        run_manifest = json.loads((layout.manifests / "run_manifest.json").read_text(encoding="utf-8"))
    prefix = "yonod_strict_final_model_bundle/" if _purpose == "final_model" else "yonod_strict_model_bundle/"
    expected_schema = prefix + ("v2" if run_manifest.get("schema_version") == 3 else "v1")
    if bundle.get("schema_version") != expected_schema:
        raise PredictionContractError("严格模型包版本不受支持")
    identity = (bundle.get("run_id"), bundle.get("descriptor"), bundle.get("model"))
    if identity != (metadata.get("run_id"), descriptor, model):
        raise PredictionContractError("严格模型包与折级身份不一致")
    if _purpose == "final_model":
        if bundle.get("purpose") != "final_model" or bundle.get("hpo", {}).get("study_id") != info["study"]["study_id"]:
            raise PredictionContractError("严格最终模型包与独立 study 不一致")
    elif (bundle.get("repeat"), bundle.get("fold")) != (repeat, fold):
        raise PredictionContractError("严格模型包 repeat/fold 不匹配")
    if not isinstance(frame, pd.DataFrame) or frame.columns.has_duplicates or frame.empty:
        raise PredictionContractError("预测输入必须是非空且列名唯一的 DataFrame")
    source_roles = bundle.get("dataset_roles") or {}
    id_col = source_roles.get("sample_id_col")
    if id_col is None:
        # The schema-2 strict bundle includes its resolved dataset sample ID
        # separately so that the caller need not load the original task YAML.
        id_col = bundle.get("sample_id_col")
    if not isinstance(id_col, str) or id_col not in frame.columns:
        raise PredictionContractError("严格模型包或预测输入缺少 sample_id 列")
    sample_ids = frame[id_col].astype(str).tolist()
    if frame[id_col].isna().any() or len(set(sample_ids)) != len(sample_ids) or any(not item.strip() for item in sample_ids):
        raise PredictionContractError("预测 sample_id 必须非空且唯一")
    frame = _checked_frame(
        root, bundle_path, bundle, frame, _prepared_member,
        None if _purpose == "final_model" else repeat, None if _purpose == "final_model" else fold,
    )
    spec_raw = bundle.get("feature_spec")
    if not isinstance(spec_raw, Mapping):
        raise PredictionContractError("严格模型包缺少特征声明")
    algorithm = str(spec_raw.get("algorithm", ""))
    columns = list(spec_raw.get("component_cols") or [])
    if spec_raw.get("kind") == "fold_transform":
        state_dir = _within(root, str(bundle.get("ohe_state_path")), file=False)
        metadata_path = _within(root, str(Path(bundle["ohe_state_path"]) / "metadata.json"))
        if _sha256_file(metadata_path) != bundle.get("ohe_state_metadata_sha256"):
            raise PredictionContractError("严格 OHE 状态元数据哈希不匹配")
        transformer = OHEFeature.load(state_dir)
        descriptor_matrix = _transform_ohe(transformer, frame, sample_ids)
    else:
        if not columns or any(column not in frame.columns for column in columns):
            raise PredictionContractError("预测数据缺少严格描述符源列")
        if algorithm == "chemical_vae" and descriptor_config_path is None:
            raise PredictionContractError("chemical_vae 预测需提供原始 YAML 路径以定位资产")
        spec = normalise_feature_specs([{
            "id": spec_raw["name"], "descriptor": algorithm,
            "lifecycle": "static_descriptor", "mode": spec_raw.get("mode", "concat"),
            "columns": columns, "params": spec_raw.get("params", {}),
        }])[0]
        from yonod.benchmark.molecular_inputs import descriptor_roles
        smiles_roles = descriptor_roles(bundle.get("dataset_roles") or {}, columns)
        matrix, valid, _ = _production_feature_computer(
            spec, frame, columns, smiles_roles,
            config_path=Path(descriptor_config_path) if descriptor_config_path is not None else bundle_path,
            reject_invalid_components=reject_invalid_components,
            smiles_preprocessing=bundle.get("smiles_preprocessing"),
        )
        _require_encodable_rows(frame, valid, sample_ids)
        descriptor_matrix = np.asarray(matrix, dtype=float)
    if descriptor_matrix.shape != (len(frame), bundle.get("descriptor_dim")):
        raise PredictionContractError("严格描述符维度与模型包不一致")
    contract = bundle.get("numeric_contract")
    if contract is not None:
        units = dict(input_units or {})
        for entry in contract["columns"]:
            unit = entry["unit"]["source"]
            if unit != "dimensionless" and units.get(entry["source"]) != unit:
                raise PredictionContractError(f"预测列 {entry['source']!r} 必须声明输入单位 {unit!r}")
            if entry["source"] in units and units[entry["source"]] != unit:
                raise PredictionContractError("预测数值列单位与训练不一致")
        state_path = _within(root, bundle["numeric_state_path"])
        if _sha256_file(state_path) != bundle["numeric_state_sha256"]:
            raise PredictionContractError("严格数值状态哈希不匹配")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        numeric = NumericConditionsTransformer.from_state_dict(state)
        if numeric.contract != contract:
            raise PredictionContractError("严格数值状态契约不匹配")
        descriptor_matrix = np.hstack([
            descriptor_matrix, _transform_numeric(numeric, frame, sample_ids)
        ])
    if descriptor_matrix.shape[1] != bundle.get("feature_dim") or not np.isfinite(descriptor_matrix).all():
        raise PredictionContractError("严格模型实际输入维度或有限性无效")
    model_path = _within(root, bundle["model_path"])
    if _sha256_file(model_path) != bundle["model_sha256"]:
        raise PredictionContractError("严格模型文件哈希不匹配")
    estimator = joblib.load(model_path)
    prediction = np.asarray(estimator.predict(descriptor_matrix), dtype=float).reshape(-1)
    if len(prediction) != len(sample_ids) or not np.isfinite(prediction).all():
        raise PredictionContractError("严格模型预测数量或有限性无效")
    return pd.DataFrame({"sample_id": sample_ids, "y_pred": prediction})


def predict_saved_strict_final(
    task_root: Path | str,
    frame: pd.DataFrame,
    *, descriptor: str, model: str,
    input_units: Mapping[str, str] | None = None,
    descriptor_config_path: Path | str | None = None,
    reject_invalid_components: bool = False,
    _prepared_member=None,
) -> pd.DataFrame:
    """Load only an explicit full-development strict final model."""
    return predict_saved_strict_fold(
        task_root, frame, descriptor=descriptor, model=model, repeat=0, fold=0,
        input_units=input_units, descriptor_config_path=descriptor_config_path,
        reject_invalid_components=reject_invalid_components,
        _purpose="final_model", _prepared_member=_prepared_member,
    )
