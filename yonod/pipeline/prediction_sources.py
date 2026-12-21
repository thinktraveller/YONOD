"""Inspect saved prediction members and input contracts without deserializing models."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Mapping

from yonod import smiles
from yonod.provenance import ordinary_run_id
from yonod.runtime_identity import runtime_identity
from yonod.benchmark.layout import resolve_benchmark_output_layout
from yonod.config.loader import LoadedPredictionConfig, load_yaml_mapping
from yonod.pipeline.prediction import (
    PredictionContractError, _require_bundle_runtime, _sha256_file, _verify_strict_fold_state, _within,
)


Fold = tuple[int, int]
_FOLD_PATH = re.compile(r"model_bundles/repeat-(\d+)-fold-(\d+)\.yaml")
_FINAL_PATH = "model_bundles/final.yaml"


def _error(message: str) -> None:
    raise PredictionContractError(message)


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.suffix == ".json" else load_yaml_mapping(path)
    except (OSError, ValueError) as exc:
        raise PredictionContractError(f"无法读取 {path}：{exc}") from exc
    if not isinstance(value, dict):
        _error(f"文件需包含映射：{path}")
    return value


def _checked(root: Path, reference: str, checksum: Any) -> Path:
    path = _within(root, reference)
    if not isinstance(checksum, str) or _sha256_file(path) != checksum:
        _error(f"SHA-256 不匹配：{path}")
    return path


def _check_values(actual: Mapping[str, Any], expected: Mapping[str, Any], label: str) -> None:
    for key, value in expected.items():
        if key not in actual or actual[key] != value:
            _error(f"{label}的 {key} 与源运行不一致")


def _positive_count(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        _error(f"{label} 必须是正整数")
    return value


@dataclass(frozen=True)
class PredictionField:
    name: str
    role: str
    unit: str | None = None
    missing: str | None = None


@dataclass(frozen=True)
class PredictionInputs:
    id_column: str
    target: str
    target_unit: str | None
    target_scale: str | None
    fields: tuple[PredictionField, ...]

    @property
    def units(self) -> dict[str, str]:
        return {field.name: field.unit for field in self.fields if field.unit is not None}

    @property
    def columns(self) -> list[str]:
        return [self.id_column, *(field.name for field in self.fields)]


@dataclass(frozen=True)
class SavedMember:
    repeat: int | None
    fold: int | None
    bundle_path: Path
    bundle_sha256: str
    model_path: Path
    model_sha256: str
    inputs: PredictionInputs
    descriptor_config_path: Path | None
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class PredictionSource:
    manifest_path: Path
    root: Path
    protocol: str
    descriptor: str
    model: str
    manifest: Mapping[str, Any]

    @property
    def strict(self) -> bool:
        return self.manifest_path.suffix == ".json"

    @property
    def historical(self) -> bool:
        return self.manifest.get("schema_version") == (2 if self.strict else "1.0")

    @property
    def policy(self) -> dict[str, str]:
        if self.historical:
            return {"mode": "legacy", "source": "historical_legacy"}
        record = self.manifest["smiles_preprocessing"]
        return {"mode": record["rules"]["mode"], "source": record["source"]}

    @property
    def task_root(self) -> Path:
        if not self.strict and self.root.parent.name == "runs":
            return self.root.parent.parent
        return self.root


@dataclass(frozen=True)
class MemberAvailability:
    source: PredictionSource
    expected_folds: tuple[Fold, ...]
    folds: dict[Fold, SavedMember]
    fold_issues: dict[Fold, str]
    group_issue: str | None
    final: SavedMember | None
    final_issue: str | None

    def select(
        self, strategy: str | None, repeat: int | None = None, fold: int | None = None,
    ) -> tuple[str, tuple[SavedMember, ...]]:
        if strategy is None:
            if self.final is not None or not self.expected_folds:
                _error("请显式选择 source.strategy：fold_mean、single_fold 或 final")
            strategy = "fold_mean"
        if strategy == "final":
            if self.final is None:
                _error(f"最终模型不可用：{self.final_issue}")
            return strategy, (self.final,)
        if strategy == "single_fold":
            key = (repeat, fold)
            if key not in self.folds:
                reason = self.fold_issues.get(key) or f"不在预期成员 {self.expected_folds} 中"
                _error(f"repeat={repeat} fold={fold} 不可用：{reason}")
            return strategy, (self.folds[key],)
        if strategy != "fold_mean":
            _error(f"未知预测策略：{strategy}")
        issues = [self.group_issue] if self.group_issue else []
        issues.extend(f"repeat={r} fold={f}：{reason}" for (r, f), reason in self.fold_issues.items())
        if issues or not self.expected_folds:
            _error("完整折均值不可用：" + "；".join(issues or ["无预期折成员"]))
        return strategy, tuple(self.folds[key] for key in self.expected_folds)


def _ordinary_source(path: Path) -> PredictionSource:
    manifest = _read(path)
    if manifest.get("kind") != "yonod_training_run" or manifest.get("status") != "complete":
        _error(f"源训练组合未完整完成：{path}")
    for field in ("run_id", "feature_id", "model", "label_column", "dataset_identity", "split_identity"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            _error(f"普通源运行缺少 {field}：{path}")
    return PredictionSource(path, path.parent, "ordinary", manifest["feature_id"], manifest["model"], manifest)


def _strict_sources(root: Path, manifest_path: Path) -> list[PredictionSource]:
    manifest = _read(manifest_path)
    config = manifest.get("benchmark_config")
    if not isinstance(config, dict):
        _error("benchmark 运行缺少规范化配置")
    protocol = str(manifest.get("evaluation_protocol") or config.get("evaluation_protocol") or "manifest_outer_cv")
    if protocol == "frozen_train_external_test" or config.get("external_test"):
        _error("冻结外部测试结果没有可重放的已保存模型")
    if not isinstance(config.get("cv"), dict) or not config.get("feature_sets"):
        _error("benchmark 源运行缺少严格交叉验证的配置或特征")
    return [
        PredictionSource(manifest_path, root, protocol, feature["name"], model, manifest)
        for feature in config["feature_sets"] for model in config["models"]
    ]


def discover_sources(path: Path | str) -> list[PredictionSource]:
    """Find the completed ordinary combinations or the strict task manifest."""
    candidate = Path(path).resolve()
    try:
        if candidate.is_file():
            if candidate.name == "run_manifest.yaml":
                return [_ordinary_source(candidate)]
            if candidate.name == "run_manifest.json":
                root = candidate.parent.parent
                if root.name == "docs":
                    root = root.parent
                if candidate != resolve_benchmark_output_layout(root).manifests / candidate.name:
                    _error("请指定源 benchmark 的正式运行清单")
                return _strict_sources(root, candidate)
        if candidate.is_dir():
            direct = candidate / "run_manifest.yaml"
            if direct.is_file():
                return [_ordinary_source(direct)]
            strict_path = resolve_benchmark_output_layout(candidate).manifests / "run_manifest.json"
            if strict_path.is_file():
                return _strict_sources(candidate, strict_path)
            manifests = sorted((candidate / "runs").glob("*/run_manifest.yaml"))
            if manifests:
                return [_ordinary_source(item.resolve()) for item in manifests]
        _error(f"未找到可检查的训练运行清单：{candidate}。只有报告或 OOF 的结果无法预测")
    except (KeyError, TypeError) as exc:
        raise PredictionContractError(f"源训练运行清单格式无效：{candidate}（{exc}）") from exc


def _check_source_policy(source: PredictionSource, dataset: Mapping[str, Any]) -> None:
    """Establish the generation from mutually consistent evidence, before opening a model."""
    manifest = source.manifest
    version = manifest.get("schema_version")
    if source.strict:
        supported = type(version) is int and version in (2, 3)
    else:
        supported = version in ("1.0", "2.0")
    if not supported:
        _error(f"不支持的训练清单版本 {version!r}")
    if source.historical:
        if (any(key in manifest for key in ("smiles_preprocessing", "feature_source_columns", "molecular_columns",
                                           "structure_overlap", "smiles_overlap", "source_config_snapshot")) or
                "smiles_preprocessing" in dataset or "smiles_mapping" in dataset):
            _error("历史版本与新版分子输入证据混用，拒绝降级")
        return
    record = manifest.get("smiles_preprocessing")
    smiles.validate_record(record)
    if (source.policy != smiles.resolve_policy(dataset)
            or record["rules"]["roles"] != smiles.molecular_roles(dataset["column_roles"])
            or record["batch"]["mapping_sha256"] != (dataset.get("smiles_mapping") or {}).get("sha256")
            or record["batch"]["trace_origin"] == "prediction_input"):
        _error("训练配置、分子角色与 smiles_preprocessing 不一致")
    smiles.verify_audit(record, source.task_root / "feature" / "docs")


def _check_run_id(source, config, spec, config_path):
    manifest = source.manifest
    hpo = (manifest.get("hpo") or {}).get("declaration")
    runtime = manifest["runtime_identity"]
    if hpo is not None:
        runtime = runtime_identity(descriptors=[spec], models=[source.model], hpo=True, config_path=config_path)
    run_id = ordinary_run_id(
        version=manifest["schema_version"], smiles_preprocessing=manifest.get("smiles_preprocessing"),
        feature_content_identity=manifest["feature_content_identity"], artifact_id=manifest["artifact_id"],
        model=source.model, model_config=manifest["model_request"], label_identity=manifest["label_identity"],
        split_identity=manifest["split_identity"], numeric_identity=manifest.get("numeric_identity"),
        hpo_identity=hpo, runtime=runtime, diagnostic_request=(
            manifest["diagnostics"]["request"] if "diagnostics" in (config.get("outputs") or {}) else None
        ),
    )
    if manifest["run_id"] != run_id:
        _error("普通运行身份与配置、模型或分子输入证据不符")


def _ordinary_context(source: PredictionSource):
    manifest = source.manifest
    refs = manifest.get("outputs") or {}
    src_path = _checked(source.root, refs.get("source_config", "source_config.yaml"), manifest.get("source_config_sha256"))
    effective = _checked(source.root, refs.get("effective_config", "effective_config.yaml"), manifest.get("effective_config_sha256"))
    config = _read(effective)
    raw_config = _read(src_path)
    dataset = config["dataset"]
    if raw_config.get("dataset") != dataset:
        _error("原始配置与生效配置的数据集声明不一致")
    _check_source_policy(source, dataset)
    if not source.historical and not isinstance(manifest.get("model_bundle_sha256"), dict):
        _error("新版训练清单缺少模型包摘要")
    if dataset["column_roles"]["label"] != manifest["label_column"]:
        _error("源配置目标列与普通运行清单不一致")
    cv = manifest["evaluation"]
    configured_cv = config.get("evaluation") or {}
    for field in ("protocol", "n_repeats", "n_splits"):
        if field in configured_cv and cv.get(field) != configured_cv[field]:
            _error(f"普通运行清单的 evaluation.{field} 与已校验的训练配置不一致")
    repeats = _positive_count(cv.get("n_repeats"), "evaluation.n_repeats")
    splits = _positive_count(cv.get("n_splits"), "evaluation.n_splits")
    expected = tuple((r, f) for r in range(1, repeats + 1) for f in range(1, splits + 1))
    if manifest.get("n_folds") != len(expected):
        _error("普通运行的 n_folds 与重复数和折数不一致")
    references = manifest.get("model_bundles") or []
    if not isinstance(references, list) or any(not isinstance(item, str) for item in references):
        _error("普通运行的模型包清单格式无效")
    final = (manifest.get("hpo") or {}).get("final_model")
    listed = Counter()
    invalid = []
    for reference in references:
        match = _FOLD_PATH.fullmatch(reference)
        if match:
            key = tuple(map(int, match.groups()))
            if key not in expected or reference != f"model_bundles/repeat-{key[0]:02d}-fold-{key[1]:02d}.yaml":
                invalid.append(reference)
            else:
                listed[key] += 1
        elif reference != _FINAL_PATH:
            invalid.append(reference)
    group_issue = "运行清单混入预期外模型包：" + ", ".join(invalid) if invalid else None
    target = _target_details(raw_config, src_path, manifest["label_column"])
    original_config = _ordinary_asset_config(source, effective)
    return expected, listed, group_issue, final, config, target, original_config, (src_path, effective)


def _ordinary_asset_config(source: PredictionSource, effective: Path) -> Path:
    # Training stores a byte-identical snapshot, plus the original filename;
    # find a repository configuration with the same hash for relative assets.
    name = source.manifest.get("source_config_filename")
    project = next((p for p in source.root.parents if (p / "config").is_dir() and (p / "result").is_dir()), None)
    if isinstance(name, str) and Path(name).name == name and project is not None:
        candidates = [project / name, *(project / "config").rglob(name)]
        matches = [path for path in candidates if path.is_file() and _sha256_file(path) == source.manifest["source_config_sha256"]]
        if len(matches) == 1:
            return matches[0]
    return effective


def _target_details(config: Mapping[str, Any], path: Path, target: str) -> tuple[str | None, str | None]:
    metadata = config.get("metadata") or {}
    unit = metadata.get("target_unit")
    scale = metadata.get("target_scale")
    # The teaching configuration records its label scale in a bound source
    # comment. Preserve that documented statement for already-created runs.
    if target == "yield" and "教学参考产率，0.10表示10%" in path.read_text(encoding="utf-8"):
        scale = scale or "0.10 represents 10%"
    return (unit if isinstance(unit, str) and unit else None, scale if isinstance(scale, str) and scale else None)


def _strict_context(source: PredictionSource):
    import pandas as pd

    from yonod.benchmark.config import _canonical_json, _slug
    manifest = source.manifest
    config = manifest["benchmark_config"]
    if sha256(_canonical_json(config).encode("utf-8")).hexdigest() != manifest.get("config_hash"):
        _error("严格源运行的 benchmark_config 与 config_hash 不一致")
    expected_id = f"{_slug(Path(config['dataset_path']).stem)}-{manifest['config_hash'][:12]}"
    if manifest["run_id"] != expected_id or manifest["dataset_sha256"] != config["dataset_sha256"]:
        _error("严格运行身份与数据、配置摘要不一致")
    layout = resolve_benchmark_output_layout(source.root)
    snapshot = None
    if source.historical:
        _check_source_policy(source, config)
        if "dataset_roles" in config or any("molecular_columns" in item for item in config["feature_sets"]):
            _error("历史严格配置含新版分子输入字段")
    else:
        _check_values(manifest, {key: config[key] for key in ("smiles_preprocessing", "source_config_sha256")},
                      "严格运行清单")
        snapshot = _checked(source.root, manifest["source_config_snapshot"], manifest["source_config_sha256"])
        dataset = _read(snapshot)["dataset"]
        _check_values(dataset, {"column_roles": config["dataset_roles"], "sample_id_col": config["sample_id_col"]},
                      "严格源配置")
        _check_source_policy(source, dataset)
    split_path = _within(source.root, str((layout.manifests / "split_manifest.parquet").relative_to(source.root)))
    from yonod.splits.manifest import validate_split_manifest

    splits = pd.read_parquet(split_path)
    cv = config["cv"]
    validate_split_manifest(
        splits, n_splits=_positive_count(cv.get("n_splits"), "benchmark_config.cv.n_splits"),
        n_repeats=_positive_count(cv.get("n_repeats"), "benchmark_config.cv.n_repeats"),
    )
    if (set(splits.run_id) != {manifest.get("run_id")} or
            set(splits.dataset_sha256) != {manifest["dataset_sha256"]} or
            splits.split_id.nunique(dropna=False) != 1 or
            not isinstance(splits.split_id.iloc[0], str) or not splits.split_id.iloc[0]):
        _error("严格拆分清单的运行或切分身份不唯一")
    # The split file has an independent row for every member and sample.
    # Check the actual populations against the saved bundles, including fixed
    # manifests whose repeat and fold identifiers need not start at one.
    split = {}
    for (repeat, fold), part in splits.groupby(["repeat", "fold"], sort=True):
        ordered = part.sort_values("source_row_index")
        if ordered.source_row_index.duplicated().any():
            _error("严格拆分清单含重复源行号")
        population = ordered.sample_id.astype(str)
        membership = {"split_id": splits.split_id.iloc[0]}
        for role in ("train", "valid"):
            selected = population[ordered.role.eq(role)].tolist()
            membership[f"n_{role}"] = len(selected)
            membership[f"{role}_sample_ids_hash"] = smiles.digest(selected)
        split[int(repeat), int(fold)] = membership
    expected = tuple(split)
    split[None, None] = {"train_sample_ids_sha256": smiles.digest(population.tolist()),
                         "n_development_rows": len(population)}
    final_status = source.root / "final_models" / "final_status.json"
    final_list = []
    final_issue = None
    if final_status.is_file():
        try:
            status = _read(_within(source.root, "final_models/final_status.json"))
            if status.get("schema") != "yonod-strict-final-status/v1":
                _error("严格最终模型状态版本无效")
            final_list = [item for item in status["completed"]
                          if item["combination"] == f"{source.descriptor}__{source.model}"]
            if len(final_list) > 1:
                _error("严格最终模型状态存在重复完成项")
        except (KeyError, TypeError, PredictionContractError) as exc:
            final_issue = str(exc)
    original = manifest.get("source_config_path")
    original_path = Path(original).resolve() if isinstance(original, str) and Path(original).is_file() else None
    target_details = (None, None)
    if snapshot:
        target_details = _target_details(_read(snapshot), snapshot, config["label_col"])
        if original_path and manifest["source_config_sha256"] != _sha256_file(original_path):
            original_path = None
    return expected, split, layout, final_list, final_issue, original_path, target_details, split_path


def _study_paths(root: Path, referenced: Mapping[str, Any], bundle: Mapping[str, Any]) -> tuple[Path, ...]:
    study = referenced["study"]
    audit = bundle["hpo"]
    if (referenced.get("purpose") != "final_model" or audit.get("purpose") != "final_model" or
            study.get("purpose") != "final_model" or not study.get("study_id") or study["study_id"] != audit.get("study_id")):
        _error("最终模型包缺少匹配的独立 final-purpose study")
    directory = _within(root, study["study_dir"], file=False)
    if directory.parent.parent != root / "hpo":
        _error("最终 study 目录越界")
    paths = tuple(_checked(root, str(Path(study["study_dir"]) / filename), study.get(key))
                  for filename, key in (("study_manifest.json", "study_manifest_sha256"), ("trials.json", "study_trials_sha256")))
    study_manifest = _read(paths[0])
    _check_values(study_manifest, {"study_id": study["study_id"]}, "最终 study")
    _check_values(study_manifest["identity"], {"purpose": "final_model"}, "最终 study")
    return paths


def _member_inputs(source, bundle, ohe, dataset, target_details) -> PredictionInputs:
    spec = bundle["feature_spec"]
    strict = source.strict
    id_column = dataset["sample_id_col"]
    target = dataset["label_col"] if strict else dataset["column_roles"]["label"]
    if strict:
        roles = bundle.get("dataset_roles") or {}
        if bundle.get("sample_id_col") != id_column or roles.get("sample_id_col", id_column) != id_column or roles.get("label", target) != target:
            _error("严格模型包的样本 ID 或目标列与源运行不一致")
        roles = {key: roles.get(key + "s", []) for key in ("reactant", "product", "other")}
        columns = spec.get("component_cols")
    else:
        roles = bundle.get("descriptor_roles") or {}
        columns = bundle.get("descriptor_source_columns") or (spec.get("columns") if ohe is not None else None)
    if ohe is not None:
        if ohe.get("columns") != columns and columns:
            _error("OHE 状态源列与已保存特征源列不一致")
        columns = ohe["columns"]
    if not isinstance(columns, list) or not columns or any(not isinstance(column, str) or not column for column in columns):
        _error("缺少可重放的原始输入列；不支持派生或外部预计算特征")
    training_roles = bundle["dataset_roles"] if strict else dataset["column_roles"]
    role_by_column = {name: role[:-1] for role, values in smiles.molecular_roles(training_roles).items() for name in values}
    if not source.historical:
        molecular = [name for name in columns if name in role_by_column]
        if strict:
            _check_values(bundle, {"dataset_roles": dataset["dataset_roles"]}, "严格模型包")
            _check_values(spec, {"molecular_columns": molecular}, "严格模型包")
            if ohe is not None:
                _check_values(ohe, {"molecular_columns": molecular}, "严格 OHE 状态")
        else:
            _check_values(source.manifest, {"feature_source_columns": columns, "molecular_columns": molecular}, "普通运行清单")
            _check_values(bundle, {"molecular_columns": molecular, "descriptor_source_columns": columns}, "普通模型包")
        if ohe is None and molecular != columns:
            _error("静态描述符含未声明的分子列")
        if ohe is not None and not set(columns).issubset(set(molecular) | set(training_roles.get("categoricals") or [])):
            _error("OHE 包含未声明的类别列")
    fields = [
        PredictionField(name, role_by_column.get(name, "categorical" if ohe is not None else "molecule"))
        for name in columns
    ]
    for item in (bundle.get("numeric_contract") or {}).get("columns", []):
        fields.append(PredictionField(item["source"], "numeric", item["unit"]["source"], item["missing"]["strategy"]))
    names = [field.name for field in fields]
    if len(names) != len(set(names)) or id_column in names or target in names or id_column == target:
        _error("输入角色重复，或样本标识/训练目标混入特征")
    return PredictionInputs(id_column, target, *target_details, tuple(fields))


def _verify_member(source, bundle_path, bundle, dataset, target_details, config_path, repeat, fold, extra_paths) -> SavedMember:
    spec = bundle.get("feature_spec")
    if not isinstance(spec, Mapping):
        _error("缺少可重放的描述符声明；不支持派生或外部预计算特征")
    if source.historical:
        if "smiles_preprocessing" in bundle or "molecular_columns" in bundle:
            _error("历史模型包混入新版预处理证据")
    else:
        _check_values(bundle, {"smiles_preprocessing": source.manifest["smiles_preprocessing"]}, "模型包")
    training_ids = bundle.get("train_sample_ids_sha256", bundle.get("train_sample_ids_hash"))
    if not source.historical and not re.fullmatch(r"[0-9a-f]{64}", str(training_ids)):
        _error("模型包缺少训练样本摘要")
    lifecycle = spec.get("kind") if source.strict else bundle.get("feature_lifecycle")
    accepted_lifecycles = {"fold_transform", "precomputed_descriptor" if source.strict else "static_descriptor"}
    if lifecycle not in accepted_lifecycles:
        _error(f"缺少可重放的原始输入链，特征生命周期为：{lifecycle}")
    algorithm = spec.get("algorithm") if source.strict else spec.get("descriptor")
    params = spec.get("params") or {}
    relative_asset = {"fisd": "model_dir", "molmetalm": "weight_path", "chemical_vae": "model_manifest"}.get(algorithm)
    if relative_asset and params.get(relative_asset) and not Path(params[relative_asset]).is_absolute():
        if config_path is None or config_path.name == "effective_config.yaml":
            _error(f"{algorithm} 的相对描述符资产缺少可核实的原始配置路径")
    _require_bundle_runtime(bundle, config_path)
    model = _checked(source.root, bundle["model_path"], bundle.get("model_sha256"))
    paths = [source.manifest_path, bundle_path, model, *extra_paths]
    ohe = None
    if lifecycle == "fold_transform":
        directory = _within(source.root, bundle["ohe_state_path"], file=False)
        reference = str(directory.relative_to(source.root) / "metadata.json")
        metadata_sha = bundle.get("ohe_state_metadata_sha256")
        if metadata_sha or not source.historical or source.strict or bundle.get("hpo"):
            metadata_path = _checked(source.root, reference, metadata_sha)
        else:
            metadata_path = _within(source.root, reference)
        ohe = _read(metadata_path)
        if training_ids and ohe.get("train_sample_ids_hash") != training_ids:
            _error("OHE 状态与模型包的训练样本不一致")
        if ohe.get("output_dim") != bundle.get("descriptor_dim"):
            _error("OHE 元数据维度与该成员的描述符维度不一致")
        if repeat is None:
            context = {"run_id": bundle["run_id"], "purpose": "final_model"}
        elif source.strict:
            context = {"run_id": bundle["run_id"], "descriptor": source.descriptor,
                       "model": source.model, "repeat": repeat, "fold": fold}
        else:
            context = {"repeat": repeat, "fold": fold}
        _check_values(ohe.get("context") or {}, context, "OHE 状态")
        state = _checked(directory, ohe["state_file"], ohe.get("state_sha256"))
        paths.extend([metadata_path, state])
    numeric = bundle.get("numeric_contract")
    count = len(numeric["columns"]) if numeric is not None else 0
    dim = _positive_count(bundle.get("descriptor_dim"), "descriptor_dim")
    if bundle.get("feature_dim") != dim + count:
        _error("模型包的描述符、数值列和入模维度不一致")
    if numeric is not None:
        path = _checked(source.root, bundle["numeric_state_path"], bundle.get("numeric_state_sha256"))
        state = _read(path)
        if training_ids and state.get("fit_sample_ids_sha256") != "sha256:" + training_ids:
            _error("数值状态与模型包的训练样本不一致")
        if state.get("contract") != numeric:
            _error("数值状态与模型包的源列和单位契约不一致")
        paths.append(path)
    inputs = _member_inputs(source, bundle, ohe, dataset, target_details)
    return SavedMember(repeat, fold, bundle_path, _sha256_file(bundle_path), model, bundle["model_sha256"],
                       inputs, config_path, tuple(dict.fromkeys(paths)))


def _ordinary_member(source, config, target, original, configs, repeat, fold, final=None):
    dataset = config["dataset"]
    reference = _FINAL_PATH if final is not None else f"model_bundles/repeat-{repeat:02d}-fold-{fold:02d}.yaml"
    manifest = source.manifest
    hashes = manifest.get("model_bundle_sha256")
    path = _checked(source.root, reference, (hashes or {}).get(reference)) if hashes is not None or manifest.get("hpo") else _within(source.root, reference)
    bundle = _read(path)
    version = "v1" if source.historical else "v2"
    _check_values(bundle, {
        "schema_version": f"yonod_final_model_bundle/{version}" if final is not None else f"yonod_model_bundle/{version}",
        "run_id": manifest["run_id"], "model": source.model, "feature_artifact_id": manifest["artifact_id"],
        "feature_content_identity": manifest["feature_content_identity"], "numeric_contract": manifest.get("numeric_contract"),
    }, "普通模型包")
    if not bundle.get("feature_spec"):
        _error("缺少可重放的描述符声明；不支持派生或外部预计算特征")
    if bundle["feature_spec"].get("id") != source.descriptor:
        _error("普通模型包的描述符身份与源运行组合不一致")
    _check_values(bundle, {"runtime_identity": manifest["runtime_identity"]}, "普通模型包")
    _check_run_id(source, config, bundle["feature_spec"], original)
    if not source.historical:
        from yonod.pipeline.features import _normalise_specs, _resolve_static_inputs
        specs = _normalise_specs(config if config.get("descriptors") else {
            "dataset": dataset, "descriptors": [bundle["feature_spec"]],
        })
        found = [item for item in specs if item.id == source.descriptor]
        if len(found) != 1 or found[0].to_dict() != bundle["feature_spec"]:
            _error("模型包特征声明与训练配置不一致")
        spec = found[0]
        if spec.lifecycle == "static_descriptor":
            columns, roles = _resolve_static_inputs(spec, dataset["column_roles"])
        else:
            columns, roles = list(spec.columns), None
        _check_values(bundle, {"descriptor_source_columns": columns, "descriptor_roles": roles,
                               "feature_lifecycle": spec.lifecycle}, "普通源列或角色")
    paths = configs
    if final is not None:
        _check_values(bundle, {"purpose": "final_model"}, "普通最终模型包")
        _check_values(final, {"bundle_path": reference, "bundle_sha256": _sha256_file(path),
                              "model_sha256": bundle["model_sha256"]}, "普通最终模型记录")
        paths += _study_paths(source.root.parent.parent, final, bundle)
    else:
        _check_values(bundle, {"repeat": repeat, "fold": fold, "split_identity": manifest["split_identity"]}, "普通折包")
    return _verify_member(source, path, bundle, dataset, target, original, repeat, fold, paths)


def _strict_member(source, split, layout, original, target, split_path, repeat, fold, final=None):
    manifest = source.manifest
    config = manifest["benchmark_config"]
    identity = {"run_id": manifest["run_id"], "config_hash": manifest["config_hash"],
                "descriptor": source.descriptor, "model": source.model}
    paths = (split_path,)
    if final is None:
        suffix = f"{source.descriptor}__{source.model}__r{repeat:02d}__f{fold:02d}.json"
        metadata_path = _within(source.root, str((layout.folds / suffix).relative_to(source.root)))
        metadata = _read(metadata_path)
        _check_values(metadata, {**identity, **split[repeat, fold], "repeat": repeat, "fold": fold}, "严格折元数据")
        if not source.historical:
            _check_values(metadata, {"smiles_preprocessing": manifest["smiles_preprocessing"]}, "严格折元数据")
        _verify_strict_fold_state(layout, metadata_path, metadata)
        adapter = metadata.get("model_adapter_metadata")
        if not isinstance(adapter, Mapping) or not adapter.get("bundle_path"):
            _error("严格折只有评估结果，未保存可重放的模型包")
        paths += (metadata_path, layout.state / "tasks.sqlite")
    else:
        adapter = final
        paths += (source.root / "final_models" / "final_status.json",)
    bundle_path = _checked(source.root, adapter["bundle_path"], adapter.get("bundle_sha256"))
    bundle = _read(bundle_path)
    version = "v1" if source.historical else "v2"
    prefix = "yonod_strict_model_bundle" if final is None else "yonod_strict_final_model_bundle"
    _check_values(bundle, {**identity, "schema_version": f"{prefix}/{version}"}, "严格模型包")
    feature = next(item for item in config["feature_sets"] if item["name"] == source.descriptor)
    _check_values(bundle, {"feature_spec": feature}, "严格模型包")
    numeric = config.get("numeric_contract") or {}
    expected_numeric = numeric if numeric.get("columns") else None
    _check_values(bundle, {"numeric_contract": expected_numeric}, "严格模型包")
    if final is None:
        _check_values(bundle, {"repeat": repeat, "fold": fold,
                               "train_sample_ids_hash": metadata["train_sample_ids_hash"]}, "严格折包")
    else:
        _check_values(bundle, {**split[None, None], "purpose": "final_model",
                               "model_sha256": adapter["model_sha256"]}, "严格最终模型包")
        paths += _study_paths(source.root, final, bundle)
    return _verify_member(source, bundle_path, bundle, config, target, original, repeat, fold, paths)


def inspect_members(source: PredictionSource) -> MemberAvailability:
    """Verify model files and state references, recording independent strategy availability."""
    if source.model == "autogluon":
        _error("首版不支持原生 AutoGluon 预测器目录")
    try:
        if source.strict:
            expected, split, layout, finals, final_issue, original, target, split_path = _strict_context(source)
            final_info = finals[0] if len(finals) == 1 else None
            prefix = f"{source.descriptor}__{source.model}__"
            names = {f"{prefix}r{r:02d}__f{f:02d}.json" for r, f in expected}
            extras = sorted(path.name for path in layout.folds.iterdir()
                            if path.name.startswith(prefix) and path.suffix == ".json" and path.name not in names) if layout.folds.is_dir() else []
            group_issue = "严格结果混入预期外折元数据：" + ", ".join(extras) if extras else None

            def inspect_member(repeat, fold, final=None):
                return _strict_member(source, split, layout, original, target, split_path, repeat, fold, final)
        else:
            expected, listed, group_issue, final_info, config, target, original, paths = _ordinary_context(source)
            final_issue = None

            def inspect_member(repeat, fold, final=None):
                if final is None and listed[(repeat, fold)] != 1:
                    _error("清单未列出折模型" if listed[(repeat, fold)] == 0 else "清单重复列出折模型")
                return _ordinary_member(source, config, target, original, paths, repeat, fold, final)
    except (KeyError, TypeError, ValueError, OSError, StopIteration) as exc:
        raise PredictionContractError(f"源运行契约不可用：{exc}") from exc
    folds = {}
    fold_issues = {}
    expected_errors = (KeyError, TypeError, ValueError, OSError, StopIteration)
    for repeat, fold in expected:
        try:
            folds[repeat, fold] = inspect_member(repeat, fold)
        except expected_errors as exc:
            fold_issues[repeat, fold] = str(exc)
    if len({member.inputs for member in folds.values()}) > 1:
        group_issue = "各折实际源列、角色、数值输入或目标契约不一致"
    final = None
    if final_info is not None:
        try:
            final = inspect_member(None, None, final_info)
        except expected_errors as exc:
            final_issue = str(exc)
    return MemberAvailability(source, expected, folds, fold_issues, group_issue, final,
                              final_issue or (None if final else "无显式发布的最终模型"))


def select_prediction_members(
    config: LoadedPredictionConfig,
) -> tuple[PredictionSource, str, tuple[SavedMember, ...], str]:
    """Match the YAML's exact combination, paths, member strategy, and units."""
    request = config.data["source"]
    manifest_hash = _sha256_file(config.source_manifest)
    sources = discover_sources(config.source_manifest)
    matches = [source for source in sources if (source.descriptor, source.model) ==
               (request["descriptor"], request["model"])]
    if len(matches) != 1:
        _error("source.descriptor 和 source.model 必须唯一匹配源运行中的组合")
    source = matches[0]
    output = config.output_root
    if output == source.task_root or output in source.task_root.parents or source.task_root in output.parents:
        _error("预测结果目录与源训练任务重合")
    strategy, members = inspect_members(source).select(
        request.get("strategy"), request.get("repeat"), request.get("fold"),
    )
    declared = config.data["input"].get("units") or {}
    expected = members[0].inputs.units
    for column, unit in expected.items():
        if (column in declared or unit != "dimensionless") and declared.get(column) != unit:
            _error(f"预测列 {column!r} 必须声明源输入单位 {unit!r}")
    if unknown := sorted(set(declared) - set(expected)):
        _error("input.units 声明了并非数值输入的列：" + ", ".join(unknown))
    if _sha256_file(config.source_manifest) != manifest_hash:
        _error("源训练清单在检查成员时发生变化")
    return source, strategy, members, manifest_hash
