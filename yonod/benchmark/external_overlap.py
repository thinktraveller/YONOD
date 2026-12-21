"""Verify the separately declared amine, acid and product in a frozen test.

The audit CSV may contain a product that the model must never see. Its
columns are projected into separate batches and never concatenated with X.
"""

from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .. import smiles


_ROLES = ("amine", "acid", "product")
_PARTITIONS = ("train", "external")


@dataclass(frozen=True)
class StructureAudit:
    summary: dict[str, Any]
    batches: tuple[smiles.SmilesBatch, ...] = ()
    sidecars: tuple[tuple[Path, str], ...] = ()

    def verify_sources(self) -> None:
        for path, digest in self.sidecars:
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"完整结构审计表 SHA-256 不匹配：{path}")


def _columns(config, audit: Mapping[str, Any]) -> Mapping[str, Mapping[str, str]]:
    mapping = audit.get("structure_columns")
    if not isinstance(mapping, Mapping) or set(mapping) != set(_PARTITIONS):
        raise ValueError("canonical 外测需在审计清单 structure_columns 中分别声明 train 和 external 的结构列")
    for part in _PARTITIONS:
        names = mapping[part]
        if (not isinstance(names, Mapping) or set(names) != set(_ROLES)
                or any(not isinstance(n, str) or not n.strip() for n in names.values())
                or len(set(names.values())) != len(_ROLES)):
            raise ValueError(f"structure_columns.{part} 必须为 amine、acid、product 指定三个不同列名")

    train, external = mapping["train"], mapping["external"]
    roles = config.raw["dataset"]["column_roles"]
    active = {c for spec in config.feature_sets for c in spec.columns}
    for key, allowed in (("reactants", {train["amine"], train["acid"]}), ("products", {train["product"]})):
        if (active & set(roles.get(key) or ())) - allowed:
            raise ValueError(f"structure_columns.train 未对应模型实际选择的 {key} 结构列")
    for role in _ROLES:
        if (train[role] in {config.sample_id_col, config.label_col}
                or external[role] in {config.external_sample_id_col, config.external_label_col,
                                      config.external_source_id_col, config.external_group_col}):
            raise ValueError(f"structure_columns 的 {role} 不得引用标签、ID 或分组键")
        for source, target in config.external_column_map.items():
            if (source == train[role]) != (target == external[role]):
                raise ValueError(f"structure_columns 的 {role} 与外测 column_map 不一致")
    return mapping


def _read_structures(
    config, part: str, names: Mapping[str, str], sidecar: Mapping[str, Any] | None,
    primary: smiles.SourceCSV, model_inputs: smiles.SmilesBatch,
) -> tuple[smiles.SmilesBatch, Path | None]:
    external = part == "external"
    sample = config.external_sample_id_col if external else config.sample_id_col
    source_id = config.external_source_id_col if external else None
    sample_col, source_col = sample, source_id
    path, expected = primary.path, primary.sha256
    if sidecar is not None:
        keys = {"path", "sha256", "sample_id_col", "dataset_sha256"}
        if external:
            keys.add("source_id_col")
        if (not isinstance(sidecar, Mapping) or set(sidecar) != keys
                or not all(isinstance(v, str) and v.strip() for v in sidecar.values())):
            raise ValueError(f"structure_sources.{part} 要求字段 {sorted(keys)}")
        if sidecar["dataset_sha256"] != primary.sha256:
            raise ValueError(f"structure_sources.{part}.dataset_sha256 与对应的任务输入表不匹配")
        path = (config.audit_manifest_path.parent / sidecar["path"]).resolve()
        if path in {config.dataset_path, config.external_path} or path.suffix.lower() != ".csv":
            raise ValueError(f"structure_sources.{part}.path 应指向独立的完整结构 CSV")
        sample_col, source_col = sidecar["sample_id_col"], sidecar.get("source_id_col")
        if (config.external_label_col if external else config.label_col) in {sample_col, source_col}:
            raise ValueError(f"structure_sources.{part} 的样本或来源 ID 不能引用标签")
        expected = sidecar["sha256"]

    wanted = [sample_col, *names.values()]
    if external:
        wanted.append(source_col)
    if len(set(wanted)) != len(wanted):
        raise ValueError(f"structure_sources.{part} 的 ID、来源和结构列不能互相复用")
    # The main external input is projected once more so that ablated columns
    # remain available for the audit without ever materializing the target.
    source = smiles.read_source(path, usecols=wanted)
    if source.sha256 != expected:
        raise ValueError(f"完整结构审计表 SHA-256 不匹配：{path}")
    ids = source.frame[sample_col]
    if ids.duplicated().any() or set(ids) != set(primary.frame[sample]):
        raise ValueError(f"{path} 与 {part} 样本 ID 不一一对应")
    if external:
        original = primary.frame.set_index(sample)[source_id]
        if original.loc[ids].tolist() != source.frame[source_col].tolist():
            raise ValueError(f"{path} 的来源 ID 与外测原表不匹配")

    column_map = {"sample_id": sample_col, **names}
    audit_table = source.frame[list(column_map.values())].rename(columns={value: key for key, value in column_map.items()})
    batch = smiles.prepare_smiles(
        source, audit_table, id_col="sample_id", roles={"reactants": ["amine", "acid"], "products": ["product"]},
        policy=config.smiles_policy, audit_dir=None, column_map=column_map,
        audit_name=f"smiles_audit_structures_{part}.csv", trace_origin="frozen_structure_audit",
    )
    # Pin the audit to the projected model inputs by ID, including reordered
    # sidecars. A file with the right IDs but substituted reactants must fail.
    original_structures = None
    if sidecar is not None:
        # A sidecar may fill genuinely absent columns. It cannot override a
        # column already present in the primary file, even for an ablation.
        with primary.path.open("r", encoding="utf-8-sig", newline="") as stream:
            header = next(csv.reader(stream))
        projection = [sample, *(column for column in names.values() if column in header)]
        original = smiles.read_source(primary.path, usecols=projection)
        if original.sha256 != primary.sha256:
            raise ValueError(f"{primary.path} 在读取完整结构审计表时发生变化")
        original_structures = original.frame.set_index(sample)
    for role, column in names.items():
        training_column = column
        if external:
            training_column = next((c for c, other in config.external_column_map.items() if other == column), None)
        for i, (identifier, value) in enumerate(zip(ids, batch.frame[role])):
            if not value:
                raise ValueError(f"{path} CSV 第 {source.lines[i]} 行 ID {identifier!r} 的 {column!r} 缺少结构")
            matched = model_inputs.cells.get((identifier, training_column))
            if matched is not None and matched[1] != value:
                raise ValueError(f"{path} CSV 第 {source.lines[i]} 行 ID {identifier!r} 的 {role} 与入模结构不一致")
            if matched is None and original_structures is not None and column in original_structures:
                if smiles.canonicalize(original_structures.at[identifier, column]) != value:
                    raise ValueError(f"{path} CSV 第 {source.lines[i]} 行 ID {identifier!r} 的 {role} 与原表结构不一致")
    return batch, path if sidecar is not None else None


def check_structures(
    config, audit: Mapping[str, Any], train: smiles.SourceCSV, external: smiles.SourceCSV,
    train_batch: smiles.SmilesBatch, external_batch: smiles.SmilesBatch,
) -> StructureAudit:
    declared = audit.get("exact_canonical_overlap")
    if not isinstance(declared, Mapping) or any(
        isinstance(declared.get(name), bool) or declared.get(name) not in (0, "0") for name in _ROLES
    ):
        raise ValueError("外部审计清单未证明 A/B/P canonical overlap 均为零")
    if config.smiles_policy["mode"] == "legacy":
        return StructureAudit({"status": "declaration_only", "declared": dict(declared), "computed": None})

    columns = _columns(config, audit)
    sources = audit.get("structure_sources", {})
    if (not isinstance(sources, Mapping) or set(sources) - set(_PARTITIONS)
            or any(not isinstance(item, Mapping) for item in sources.values())):
        raise ValueError("structure_sources 只能按 train 和 external 声明独立完整审计表")
    batches, sidecars = {}, []
    for part, primary, model_inputs in (("train", train, train_batch), ("external", external, external_batch)):
        batch, sidecar = _read_structures(config, part, columns[part], sources.get(part), primary, model_inputs)
        batches[part] = batch
        if sidecar is not None:
            sidecars.append((sidecar, batch.record["batch"]["source_sha256"]))
    comparison = batches["train"].overlap(
        train.frame[config.sample_id_col], external.frame[config.external_sample_id_col],
        _ROLES, other=batches["external"],
    )
    computed = {item["columns"][0]: item["canonical_intersection"] for item in comparison["comparisons"]
                if len(item["columns"]) == 1}
    if computed != {name: 0 for name in _ROLES}:
        raise ValueError(f"冻结外测要求 A/B/P canonical overlap 为零，审计声明 {dict(declared)}，实算 {computed}")
    return StructureAudit({
        "status": "recomputed", "declared": dict(declared), "computed": computed,
        "columns": columns, "comparison": comparison,
        "input_audits": {part: batch.record for part, batch in batches.items()},
    }, tuple(batches.values()), tuple(sidecars))
