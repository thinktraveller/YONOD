"""Schema contracts introduced by step 30.1.

These functions validate already-parsed mappings and have no YAML loader on
purpose.  Step 30.2 will provide the single secure YAML loader and call this
module before any data, descriptor, or model dependency is loaded.
"""

from __future__ import annotations

import copy
from math import fsum, isclose
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Mapping, Sequence


CONFIG_SCHEMA_VERSION = "2.0"
MISSING = object()


class ConfigContractError(ValueError):
    """Raised when a runtime or feature-operation configuration is invalid."""


# This is a routing contract, rather than a permissive ``**kwargs`` promise.
# Parameter-name validation against the installed libraries is intentionally a
# step-30.6 responsibility; callers may only place parameters in these named
# API sections.
MODEL_PARAMETER_ROUTES: Dict[str, frozenset[str]] = {
    "rf": frozenset({"estimator", "fit", "runtime"}),
    "xgb": frozenset({"estimator", "fit", "runtime"}),
    "svm": frozenset({"estimator", "fit", "preprocessing", "runtime"}),
    "lightgbm": frozenset({"estimator", "fit", "runtime"}),
    "autogluon": frozenset({"predictor", "fit", "runtime"}),
}

_STAGES = frozenset({"features", "train", "all", "benchmark"})
_TOP_LEVEL_KEYS = frozenset({
    "schema_version", "project_name", "stage", "dataset", "descriptors",
    "artifacts", "models", "model_params", "evaluation", "outputs", "benchmark", "metadata", "hpo",
})
_DATASET_KEYS = frozenset({
    "path", "sample_id_col", "column_roles", "numeric_conditions",
    "smiles_preprocessing", "smiles_mapping",
})
_COLUMN_ROLE_KEYS = frozenset({
    "label", "reactants", "products", "others", "conditions", "categoricals",
})
_DESCRIPTOR_KEYS = frozenset({
    "id", "descriptor", "lifecycle", "mode", "columns", "extra_reactants", "params",
})
_ARTIFACT_KEYS = frozenset({"output_dir", "input_manifest"})
_OUTPUT_KEYS = frozenset({"root", "report_formats", "diagnostics", "ranking"})
_DEFAULT_RANKING_WEIGHTS = {"r2": 0.5, "rmse": 0.3, "mae": 0.2}
_DIAGNOSTIC_KEYS = frozenset({"enabled", "save_train_predictions"})
_EVALUATION_KEYS = frozenset({
    "protocol", "n_splits", "n_repeats", "shuffle", "seed", "grouping",
    "split_manifest", "population_manifest", "metrics", "external_test",
})
_BENCHMARK_KEYS = frozenset({"task_state", "reproduction_protocol", "population_id", "dataset_id"})
_BENCHMARK_TASK_STATE_KEYS = frozenset({"backend", "resumable"})
_EXTERNAL_TEST_KEYS = frozenset({
    "path", "sample_id_col", "label_col", "source_id_col", "column_map",
    "group_col", "expected_sha256", "audit_manifest", "audit_manifest_sha256",
})
_OPERATION_TOP_LEVEL_KEYS = frozenset({
    "schema_version", "operation", "input_manifest", "output_dir", "operations", "protected_columns", "metadata",
})
_DERIVE_KINDS = frozenset({"select_samples", "select_features", "join_features"})
_PREDICTION_KEYS = frozenset({"schema_version", "purpose", "project_name", "source", "input", "outputs"})
PREDICTION_STRATEGIES = ("fold_mean", "single_fold", "final")


def _as_mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigContractError(f"{field} 必须是 mapping")
    return value


def _reject_unknown(value: Mapping[str, Any], allowed: frozenset[str], field: str) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ConfigContractError(f"{field} 包含未知字段：{', '.join(unknown)}")


def _require_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigContractError(f"{field} 必须是非空字符串")
    return value.strip()


def _string_list(value: Any, field: str, *, required: bool = False) -> list[str]:
    if value is None:
        if required:
            raise ConfigContractError(f"{field} 必须是非空字符串列表")
        return []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ConfigContractError(f"{field} 必须是字符串列表")
    result = [_require_string(item, f"{field}[{index}]") for index, item in enumerate(value)]
    if required and not result:
        raise ConfigContractError(f"{field} 必须是非空字符串列表")
    if len(set(result)) != len(result):
        raise ConfigContractError(f"{field} 不能包含重复值")
    return result


def _integer_at_least(value: Any, field: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigContractError(f"{field} 必须为不小于 {minimum} 的整数")
    return value


def _validate_schema_version(raw: Mapping[str, Any]) -> None:
    version = raw.get("schema_version")
    if str(version) != CONFIG_SCHEMA_VERSION:
        raise ConfigContractError(
            f"schema_version 必须为 {CONFIG_SCHEMA_VERSION!r}，收到 {version!r}"
        )


def resolve_policy(dataset: Mapping[str, Any]) -> dict[str, str]:
    """Only absence of the entire block selects historical behaviour."""
    if "smiles_preprocessing" not in dataset:
        return {"mode": "legacy", "source": "implicit_legacy"}
    field = "dataset.smiles_preprocessing"
    value = _as_mapping(dataset["smiles_preprocessing"], field)
    _reject_unknown(value, frozenset({"mode"}), field)
    mode = value.get("mode")
    if mode not in ("canonical", "legacy"):
        raise ConfigContractError(f"{field}.mode 必须明确为 canonical 或 legacy")
    return {"mode": mode, "source": "explicit"}


def _validate_smiles_protocol(config: Mapping[str, Any]) -> None:
    if resolve_policy(config["dataset"])["mode"] != "canonical":
        return
    for i, spec in enumerate(config.get("descriptors") or ()):
        params = spec.get("params", {})
        raw_profile = (params.get("profile") == "vjethbkm" or
                       "profile" not in params and ("input_normalization" in params
                                                    or "blank_or_invalid_component" in params))
        if (spec["descriptor"].lower() == "mfp" and raw_profile
                or params.get("input_normalization") == "raw_csv_value"):
            raise ConfigContractError(
                f"dataset.smiles_preprocessing.mode=canonical 与 descriptors[{i}].params "
                "的原文协议 (vjethbkm/raw_csv_value) 冲突，请选择 legacy"
            )
    protocol = (config.get("benchmark") or {}).get("reproduction_protocol", {})
    def needs_original(value: Any) -> bool:
        if isinstance(value, Mapping):
            return any(needs_original(v) for v in value.values())
        if isinstance(value, list):
            return any(needs_original(v) for v in value)
        return isinstance(value, str) and any(
            key in value.lower() for key in ("paper_exact", "vjethbkm", "raw_csv_value")
        )
    if needs_original(protocol) or needs_original((config.get("evaluation") or {}).get("protocol")):
        raise ConfigContractError(
            "dataset.smiles_preprocessing.mode=canonical 与原文复现协议 "
            f"benchmark.reproduction_protocol / evaluation.protocol 冲突：{protocol}，请使用 legacy"
        )


def _validate_dataset(raw: Mapping[str, Any], *, stage: str) -> None:
    _reject_unknown(raw, _DATASET_KEYS, "dataset")
    _require_string(raw.get("path"), "dataset.path")
    _require_string(raw.get("sample_id_col"), "dataset.sample_id_col")
    resolve_policy(raw)
    if "smiles_mapping" in raw:
        field = "dataset.smiles_mapping"
        link = _as_mapping(raw["smiles_mapping"], field)
        _reject_unknown(link, frozenset({"path", "sha256"}), field)
        _require_string(link.get("path"), field + ".path")
        digest = _require_string(link.get("sha256"), field + ".sha256")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ConfigContractError(f"{field}.sha256 必须为 64 位小写十六进制摘要")
    roles = _as_mapping(raw.get("column_roles"), "dataset.column_roles")
    _reject_unknown(roles, _COLUMN_ROLE_KEYS, "dataset.column_roles")

    label = roles.get("label", MISSING)
    if stage in {"train", "all", "benchmark"}:
        _require_string(label, "dataset.column_roles.label")
    elif label is not MISSING and label is not None:
        _require_string(label, "dataset.column_roles.label")

    molecular_roles = ("reactants", "products", "others")
    assigned_molecular_columns: dict[str, str] = {}
    parsed_roles: dict[str, list[str]] = {}
    for name in ("reactants", "products", "others", "conditions", "categoricals"):
        if name in roles:
            columns = _string_list(roles[name], f"dataset.column_roles.{name}")
            parsed_roles[name] = columns
            if name in molecular_roles:
                for column in columns:
                    previous = assigned_molecular_columns.get(column)
                    if previous is not None:
                        raise ConfigContractError(
                            f"dataset.column_roles.{name} 与 dataset.column_roles.{previous} "
                            f"重复声明分子列：{column!r}"
                        )
                    assigned_molecular_columns[column] = name
    conditions = parsed_roles.get("conditions", [])
    if (set(assigned_molecular_columns) | set(parsed_roles.get("categoricals", []))) & {
            raw["sample_id_col"], label}:
        raise ConfigContractError("dataset.column_roles 分子列或类别列不能是样本 ID 或标签")
    protected = {str(raw["sample_id_col"])}
    for name in (*molecular_roles, "categoricals"):
        protected.update(parsed_roles.get(name, []))
    if isinstance(label, str):
        protected.add(label)
    overlaps = sorted(set(conditions) & protected)
    if overlaps:
        raise ConfigContractError("dataset.column_roles.conditions 与 ID、标签或其他输入角色重叠：" + ", ".join(overlaps))
    if "numeric_conditions" in raw or conditions:
        try:
            from yonod.features.numeric_conditions import NumericConditionsError, normalise_numeric_contract
            normalise_numeric_contract(raw)
        except NumericConditionsError as exc:
            raise ConfigContractError(str(exc)) from exc


def _validate_descriptors(value: Any, *, required: bool) -> None:
    if value is None:
        if required:
            raise ConfigContractError("descriptors 必须是非空对象列表")
        return
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or (required and not value):
        raise ConfigContractError("descriptors 必须是非空对象列表" if required else "descriptors 必须是对象列表")
    feature_ids: set[str] = set()
    for index, item in enumerate(value):
        field = f"descriptors[{index}]"
        entry = _as_mapping(item, field)
        _reject_unknown(entry, _DESCRIPTOR_KEYS, field)
        feature_id = _require_string(entry.get("id"), f"{field}.id")
        if feature_id in feature_ids:
            raise ConfigContractError(f"descriptors 的 id 重复：{feature_id!r}")
        feature_ids.add(feature_id)
        _require_string(entry.get("descriptor"), f"{field}.descriptor")
        if "lifecycle" in entry:
            lifecycle = _require_string(entry["lifecycle"], f"{field}.lifecycle")
            if lifecycle not in {"static_descriptor", "fold_transform"}:
                raise ConfigContractError(f"{field}.lifecycle 不受支持：{lifecycle!r}")
        if "mode" in entry:
            _require_string(entry["mode"], f"{field}.mode")
        if "columns" in entry:
            _string_list(entry["columns"], f"{field}.columns")
        if "extra_reactants" in entry:
            _string_list(entry["extra_reactants"], f"{field}.extra_reactants")
        if "params" in entry and not isinstance(entry["params"], Mapping):
            raise ConfigContractError(f"{field}.params 必须是 mapping")


def _validate_artifacts(raw: Mapping[str, Any], *, stage: str) -> None:
    _reject_unknown(raw, _ARTIFACT_KEYS, "artifacts")
    if stage in {"features", "all", "benchmark"}:
        _require_string(raw.get("output_dir"), "artifacts.output_dir")
    elif "output_dir" in raw and raw["output_dir"] is not None:
        _require_string(raw["output_dir"], "artifacts.output_dir")
    if stage == "train":
        _require_string(raw.get("input_manifest"), "artifacts.input_manifest")
    elif "input_manifest" in raw and raw["input_manifest"] is not None:
        _require_string(raw["input_manifest"], "artifacts.input_manifest")


def _validate_models(raw: Mapping[str, Any], *, required: bool) -> list[str]:
    value = raw.get("models", MISSING)
    if value is MISSING:
        if required:
            raise ConfigContractError("models 必须是非空模型标识符列表")
        return []
    models = _string_list(value, "models", required=required)
    unknown = [model for model in models if model not in MODEL_PARAMETER_ROUTES]
    if unknown:
        raise ConfigContractError(f"models 包含不支持的模型：{', '.join(unknown)}")
    return models


def _validate_model_params(raw: Mapping[str, Any], models: Sequence[str]) -> None:
    value = raw.get("model_params", {})
    mapping = _as_mapping(value, "model_params")
    for model_name, sections in mapping.items():
        model = _require_string(model_name, "model_params 模型名")
        if model not in MODEL_PARAMETER_ROUTES:
            raise ConfigContractError(f"model_params.{model} 不属于受支持模型")
        if models and model not in models:
            raise ConfigContractError(f"model_params.{model} 未出现在 models 中")
        section_mapping = _as_mapping(sections, f"model_params.{model}")
        unknown = sorted(str(key) for key in section_mapping if key not in MODEL_PARAMETER_ROUTES[model])
        if unknown:
            allowed = ", ".join(sorted(MODEL_PARAMETER_ROUTES[model]))
            raise ConfigContractError(
                f"model_params.{model} 的参数区段无路由：{', '.join(unknown)}；允许：{allowed}"
            )
        for section, params in section_mapping.items():
            if not isinstance(params, Mapping):
                raise ConfigContractError(f"model_params.{model}.{section} 必须是 mapping")


def _validate_evaluation(value: Any) -> None:
    if value is None:
        return
    mapping = _as_mapping(value, "evaluation")
    _reject_unknown(mapping, _EVALUATION_KEYS, "evaluation")
    for name, minimum in (("n_splits", 2), ("n_repeats", 1)):
        if name in mapping:
            _integer_at_least(mapping[name], f"evaluation.{name}", minimum)
    if "seed" in mapping:
        _integer_at_least(mapping["seed"], "evaluation.seed", -(2 ** 63))
    if "protocol" in mapping:
        _require_string(mapping["protocol"], "evaluation.protocol")
    for name in ("split_manifest", "population_manifest"):
        if name in mapping and mapping[name] is not None:
            _require_string(mapping[name], f"evaluation.{name}")
    if "external_test" in mapping:
        external = _as_mapping(mapping["external_test"], "evaluation.external_test")
        _reject_unknown(external, _EXTERNAL_TEST_KEYS, "evaluation.external_test")
        for name in ("path", "sample_id_col", "label_col", "source_id_col", "group_col", "audit_manifest"):
            if name in external:
                _require_string(external[name], f"evaluation.external_test.{name}")
        if "column_map" in external:
            column_map = _as_mapping(external["column_map"], "evaluation.external_test.column_map")
            if not column_map:
                raise ConfigContractError("evaluation.external_test.column_map 不能为空")
            for target, source in column_map.items():
                _require_string(target, "evaluation.external_test.column_map 目标列")
                _require_string(source, f"evaluation.external_test.column_map.{target}")
        for name in ("expected_sha256", "audit_manifest_sha256"):
            if name in external:
                value = _require_string(external[name], f"evaluation.external_test.{name}")
                if len(value) != 64 or any(character not in "0123456789abcdef" for character in value.lower()):
                    raise ConfigContractError(
                        f"evaluation.external_test.{name} 必须是 64 位 SHA-256 十六进制摘要"
                    )


def _validate_frozen_external_evaluation(value: Any) -> None:
    """Validate the non-CV portion of the frozen external-test protocol.

    This intentionally lives in the generic schema layer, before the
    benchmark adapter imports descriptors or models.  A one-time external
    test must not inherit CV fields and accidentally be interpreted as an
    underspecified outer-fold benchmark.
    """
    mapping = _as_mapping(value, "evaluation")
    if mapping.get("protocol") != "frozen_train_external_test":
        return
    forbidden = {
        "n_splits", "n_repeats", "shuffle", "grouping", "split_manifest",
        "population_manifest",
    }.intersection(mapping)
    if forbidden:
        raise ConfigContractError(
            "frozen_train_external_test 不得声明 CV/split 字段：" + ", ".join(sorted(forbidden))
        )
    if "seed" not in mapping:
        raise ConfigContractError("frozen_train_external_test 必须声明 evaluation.seed 以固化运行身份")
    external = _as_mapping(mapping.get("external_test"), "evaluation.external_test")
    required = {
        "path", "sample_id_col", "label_col", "source_id_col", "group_col", "column_map",
        "expected_sha256", "audit_manifest", "audit_manifest_sha256",
    }
    missing = sorted(required.difference(external))
    if missing:
        raise ConfigContractError(
            "frozen_train_external_test 缺少 evaluation.external_test 字段：" + ", ".join(missing)
        )


def ranking_weights(outputs: Mapping[str, Any] | None) -> dict[str, float]:
    """Resolve report scoring weights without modifying the modeling configuration."""
    if outputs is None or "ranking" not in outputs:
        return dict(_DEFAULT_RANKING_WEIGHTS)

    ranking = _as_mapping(outputs["ranking"], "outputs.ranking")
    _reject_unknown(ranking, frozenset({"weights"}), "outputs.ranking")
    values = _as_mapping(ranking.get("weights"), "outputs.ranking.weights")
    _reject_unknown(values, frozenset(_DEFAULT_RANKING_WEIGHTS), "outputs.ranking.weights")
    if values.keys() != _DEFAULT_RANKING_WEIGHTS.keys():
        raise ConfigContractError("outputs.ranking.weights 必须同时声明 r2、rmse 和 mae")

    weights = {}
    for metric, value in values.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ConfigContractError(f"outputs.ranking.weights.{metric} 必须是 0 到 1 之间的有限数值")
        weights[metric] = float(value)
    if not isclose(fsum(weights.values()), 1.0, rel_tol=0, abs_tol=1e-9):
        raise ConfigContractError("outputs.ranking.weights 三项之和必须为 1")
    return weights


def _validate_outputs(value: Any) -> None:
    if value is None:
        return
    mapping = _as_mapping(value, "outputs")
    _reject_unknown(mapping, _OUTPUT_KEYS, "outputs")
    if "root" in mapping:
        _require_string(mapping["root"], "outputs.root")
    ranking_weights(mapping)
    if "diagnostics" in mapping:
        diagnostics = _as_mapping(mapping["diagnostics"], "outputs.diagnostics")
        _reject_unknown(diagnostics, _DIAGNOSTIC_KEYS, "outputs.diagnostics")
        for key in _DIAGNOSTIC_KEYS:
            if key in diagnostics and type(diagnostics[key]) is not bool:
                raise ConfigContractError(f"outputs.diagnostics.{key} 必须是布尔值")
        if diagnostics.get("enabled") is False and diagnostics.get("save_train_predictions") is True:
            raise ConfigContractError("关闭诊断时不能保存训练逐行预测")
    if "report_formats" in mapping:
        formats = _string_list(mapping["report_formats"], "outputs.report_formats", required=True)
        normalised = [item.strip().lower() for item in formats]
        unknown = sorted(set(normalised) - {"html", "markdown", "md"})
        if unknown:
            raise ConfigContractError(
                "outputs.report_formats 仅支持 html、markdown（或 md）：" + ", ".join(unknown)
            )
        if len(set("markdown" if item == "md" else item for item in normalised)) != len(normalised):
            raise ConfigContractError("outputs.report_formats 不能包含重复格式（markdown 与 md 视为同一格式）")


def _validate_benchmark(value: Any, *, stage: str) -> None:
    """Validate the small schema-2 block unique to strict benchmarks.

    The generic runtime never consumes this block.  Keeping it explicit means
    a normal ``outer_kfold`` task cannot accidentally acquire resumable
    benchmark state or a benchmark cannot silently omit that state contract.
    """
    if stage != "benchmark":
        if value is not None:
            raise ConfigContractError("benchmark 仅可用于 stage: benchmark")
        return
    mapping = _as_mapping(value, "benchmark")
    _reject_unknown(mapping, _BENCHMARK_KEYS, "benchmark")
    task_state = _as_mapping(mapping.get("task_state"), "benchmark.task_state")
    _reject_unknown(task_state, _BENCHMARK_TASK_STATE_KEYS, "benchmark.task_state")
    if task_state.get("backend") != "sqlite":
        raise ConfigContractError("benchmark.task_state.backend 必须为 sqlite")
    if task_state.get("resumable") is not True:
        raise ConfigContractError("benchmark.task_state.resumable 必须为 true")
    protocol = mapping.get("reproduction_protocol", {})
    if not isinstance(protocol, Mapping):
        raise ConfigContractError("benchmark.reproduction_protocol 必须是 mapping")
    for name in ("population_id", "dataset_id"):
        if name in mapping:
            _require_string(mapping[name], f"benchmark.{name}")


def validate_run_config(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate the step-30 runtime schema without reading referenced files.

    The result is a detached deep copy, which permits a future loader to add
    resolved-path views without mutating a caller's parsed YAML mapping.
    """
    mapping = _as_mapping(raw, "运行配置")
    if mapping.get("purpose") == "predict":
        raise ConfigContractError("预测配置请交给 predict.py")
    _reject_unknown(mapping, _TOP_LEVEL_KEYS, "运行配置")
    _validate_schema_version(mapping)
    _require_string(mapping.get("project_name"), "project_name")
    stage = _require_string(mapping.get("stage"), "stage")
    if stage not in _STAGES:
        raise ConfigContractError("stage 必须为 features、train、all 或 benchmark")

    _validate_dataset(_as_mapping(mapping.get("dataset"), "dataset"), stage=stage)
    _validate_artifacts(_as_mapping(mapping.get("artifacts"), "artifacts"), stage=stage)
    _validate_descriptors(mapping.get("descriptors"), required=stage in {"features", "all", "benchmark"})
    models = _validate_models(mapping, required=stage in {"train", "all", "benchmark"})
    _validate_model_params(mapping, models)
    _validate_evaluation(mapping.get("evaluation"))
    _validate_benchmark(mapping.get("benchmark"), stage=stage)
    _validate_smiles_protocol(mapping)
    # The HPO contract is pure data: disabled and feature-only configurations
    # do not import the optional search engine or a model implementation.
    from yonod.hpo.contracts import HPOContractError, validate_hpo_declaration
    try:
        validate_hpo_declaration(
            mapping.get("hpo"), models=models, stage=stage,
            evaluation=mapping.get("evaluation"), model_params=mapping.get("model_params"),
            benchmark=mapping.get("benchmark"),
        )
    except HPOContractError as exc:
        raise ConfigContractError(str(exc)) from exc
    if stage == "benchmark":
        _validate_frozen_external_evaluation(mapping.get("evaluation"))
    _validate_outputs(mapping.get("outputs"))
    if "metadata" in mapping and not isinstance(mapping["metadata"], Mapping):
        raise ConfigContractError("metadata 必须是 mapping")
    return copy.deepcopy(dict(mapping))


def validate_prediction_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the separate schema-2 document for saved model prediction."""
    mapping = _as_mapping(raw, "预测配置")
    if "purpose" not in mapping and "stage" in mapping:
        raise ConfigContractError("特征、训练和 benchmark 配置请交给 yonod.py")
    if mapping.get("purpose") != "predict":
        raise ConfigContractError("预测配置必须声明 purpose: predict")
    _reject_unknown(mapping, _PREDICTION_KEYS, "预测配置")
    _validate_schema_version(mapping)
    name = _require_string(mapping.get("project_name"), "project_name")
    if (name != mapping["project_name"] or name.endswith(".") or
            any(char in '<>:"/\\|?*' or ord(char) < 32 for char in name) or PureWindowsPath(name).is_reserved()):
        raise ConfigContractError("project_name 必须是有效的 Linux 和 Windows 单级目录名")

    source = _as_mapping(mapping.get("source"), "source")
    _reject_unknown(source, frozenset({"run_manifest", "descriptor", "model", "strategy", "repeat", "fold"}), "source")
    for field in ("run_manifest", "descriptor", "model"):
        _require_string(source.get(field), f"source.{field}")
    strategy = source.get("strategy")
    if "strategy" in source and strategy not in PREDICTION_STRATEGIES:
        raise ConfigContractError("source.strategy 必须为 fold_mean、single_fold 或 final")
    if strategy == "single_fold":
        for field in ("repeat", "fold"):
            _integer_at_least(source.get(field), f"source.{field}", 0)
    elif "repeat" in source or "fold" in source:
        raise ConfigContractError("仅 single_fold 可以声明 source.repeat 和 source.fold")

    inputs = _as_mapping(mapping.get("input"), "input")
    _reject_unknown(inputs, frozenset({"csv", "units"}), "input")
    _require_string(inputs.get("csv"), "input.csv")
    for column, unit in _as_mapping(inputs.get("units", {}), "input.units").items():
        _require_string(column, "input.units 的列名")
        _require_string(unit, f"input.units.{column}")
    outputs = _as_mapping(mapping.get("outputs"), "outputs")
    _reject_unknown(outputs, frozenset({"root"}), "outputs")
    _require_string(outputs.get("root"), "outputs.root")
    return copy.deepcopy(dict(mapping))


def validate_operation_config(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate a separate, model-free intermediate-feature operation config."""
    mapping = _as_mapping(raw, "操作配置")
    _reject_unknown(mapping, _OPERATION_TOP_LEVEL_KEYS, "操作配置")
    _validate_schema_version(mapping)
    if _require_string(mapping.get("operation"), "operation") != "derive_features":
        raise ConfigContractError("operation 目前仅支持 derive_features")
    _require_string(mapping.get("input_manifest"), "input_manifest")
    _require_string(mapping.get("output_dir"), "output_dir")
    steps = mapping.get("operations")
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or not steps:
        raise ConfigContractError("operations 必须是非空操作列表")
    for index, step in enumerate(steps):
        entry = _as_mapping(step, f"operations[{index}]")
        kind = _require_string(entry.get("kind"), f"operations[{index}].kind")
        if kind not in _DERIVE_KINDS:
            raise ConfigContractError(f"operations[{index}].kind 不受支持：{kind!r}")
    if "protected_columns" in mapping:
        _string_list(mapping["protected_columns"], "protected_columns")
    if "metadata" in mapping and not isinstance(mapping["metadata"], Mapping):
        raise ConfigContractError("metadata 必须是 mapping")
    return copy.deepcopy(dict(mapping))


def resolve_config_path(config_path: Path | str, reference: str) -> Path:
    """Resolve ``./`` project paths from task YAMLs under ``config/``.

    Explicit ``../`` references and paths in external fixtures retain their
    historical YAML-relative meaning. Absolute paths remain absolute.
    """
    owner = Path(config_path).resolve()
    target = Path(_require_string(reference, "配置路径引用"))
    if target.is_absolute():
        return target.resolve()
    repository = Path(__file__).resolve().parents[2]
    config_root = repository / "config"
    if config_root in owner.parents and reference.startswith("./"):
        return (repository / target).resolve()
    return (owner.parent / target).resolve()
