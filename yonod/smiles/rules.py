"""Versioned rules shared by new artifacts, including explicit and implicit legacy runs."""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

MOLECULAR_ROLES = ("reactants", "products", "others")
RULE_SCHEMA = "yonod.smiles-rules/v1"


def digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@lru_cache(maxsize=65536)
def canonicalize(value: str) -> str:
    """Accept exactly one complete isomeric SMILES, including disconnected salts."""
    from rdkit import Chem

    text = value.strip()
    if not text or any(ch.isspace() or ch in ",;|\x00" for ch in text):
        raise ValueError("需要完整单元格 SMILES，不能包含名称、CXSMILES 或有歧义的分隔符")
    params = Chem.SmilesParserParams()
    params.parseName = False
    params.allowCXSMILES = False
    params.removeHs = False  # A mapped or labelled explicit H must survive rendering.
    try:
        molecule = Chem.MolFromSmiles(text, params)
        if molecule is None or not molecule.GetNumAtoms():
            raise ValueError("RDKit 无法解析完整 SMILES")
        output = Chem.MolToSmiles(molecule, canonical=True, isomericSmiles=True)
        restored = Chem.MolFromSmiles(output, params)
        if (not output or restored is None or
                Chem.MolToSmiles(restored, canonical=True, isomericSmiles=True) != output or
                molecule.GetNumAtoms() != restored.GetNumAtoms() or
                len(Chem.GetMolFrags(molecule)) != len(Chem.GetMolFrags(restored))):
            raise ValueError("无法无损、幂等地表示分子结构")
    except (RuntimeError, OverflowError) as exc:
        raise ValueError(f"RDKit 解析或输出失败：{exc}") from exc
    return output


def molecular_roles(roles: Mapping[str, Any]) -> dict[str, list[str]]:
    return {key: list(roles.get(key) or []) for key in MOLECULAR_ROLES}


def make_rules(mode: str, roles: Mapping[str, Any]) -> dict[str, Any]:
    """The training rule never includes file hashes, sample IDs or observed categories."""
    if mode not in ("canonical", "legacy"):
        raise ValueError("不支持的 SMILES 预处理模式")
    selected = molecular_roles(roles)
    columns = [c for group in selected.values() for c in group]
    if len(set(columns)) != len(columns) or any(not isinstance(c, str) or not c for c in columns):
        raise ValueError("分子角色列缺失或重复")
    runtime = None
    if columns:
        import rdkit
        from yonod.runtime_identity import _rdkit_namespace_identity

        runtime = {"version": rdkit.__version__, "content": _rdkit_namespace_identity()}
    return {
        "schema": RULE_SCHEMA,
        "mode": mode,
        "roles": selected,
        "input": "training_ready_columns_in_order",
        "missing": "empty_or_whitespace_only" if mode == "canonical" else "legacy_csv_and_encoder",
        "parser": {"name": "MolFromSmiles", "parseName": False, "allowCXSMILES": False,
                   "removeHs": False, "sanitize": True},
        "writer": {"name": "MolToSmiles", "canonical": True, "isomericSmiles": True},
        "application": "encoder_and_overlap" if mode == "canonical" else "overlap_only",
        "rdkit": runtime,
    }


def validate_record(record: Any) -> None:
    """Reject a downgraded, incomplete or incompatible record before reuse."""
    if not isinstance(record, Mapping) or not isinstance(record.get("rules"), Mapping):
        raise ValueError("缺少 smiles_preprocessing 规则，不能按历史包回退")
    rules = record["rules"]
    if (rules.get("schema") != RULE_SCHEMA or not isinstance(rules.get("roles"), Mapping)
            or record.get("rules_sha256") != digest(rules)
            or record.get("source") not in ("explicit", "implicit_legacy", "historical_legacy")
            or rules.get("mode") != "legacy" and record["source"] != "explicit"):
        raise ValueError("smiles_preprocessing 版本、来源或规则摘要无效")
    if rules != make_rules(rules.get("mode"), rules["roles"]):
        raise ValueError("smiles_preprocessing 处理规则或 RDKit 运行时身份不匹配")
    batch = record.get("batch")
    if (not isinstance(batch, Mapping) or not isinstance(batch.get("statistics"), Mapping)
            or digest(batch) != record.get("batch_sha256")):
        raise ValueError("smiles_preprocessing 样本或审计记录不完整")
    for field in ("source_sha256", "submitted_sha256", "audit_sha256", "input_sha256",
                  "raw_sha256", "alignment_sha256", "mapping_sha256"):
        if field == "mapping_sha256" and field in batch and batch[field] is None:
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", str(batch.get(field))):
            raise ValueError(f"smiles_preprocessing.batch.{field} 缺失或无效")
    columns = batch.get("columns")
    declared = {column for group in rules["roles"].values() for column in group}
    if (not isinstance(columns, Mapping) or not set(columns).issubset(declared)
            or (batch.get("trace_origin") != "prediction_input" and set(columns) != declared)
            or any(not re.fullmatch(r"[0-9a-f]{64}", str(value)) for value in columns.values())):
        raise ValueError("smiles_preprocessing.batch.columns 与分子输入契约不符")
    counts = batch["statistics"]
    if (any(type(n) is not int or n < 0 for n in counts.values()) or not counts.get("rows")
            or counts.get("cells") != counts["rows"] * len(columns)
            or counts["cells"] != sum(n for k, n in counts.items() if k not in {"excluded", "rows", "cells"})):
        raise ValueError("smiles_preprocessing.batch.statistics 统计不完整")
    if (not batch.get("source_file") or not batch.get("encoding") or not batch.get("trace_origin")
            or not batch.get("audit_file")):
        raise ValueError("smiles_preprocessing 缺少原文追溯信息")


def verify_audit(record: Mapping[str, Any], audit_dir: Path | str) -> None:
    batch = record["batch"]
    name = batch.get("audit_file")
    if not isinstance(name, str) or not name.endswith(".csv") or Path(name).name != name:
        raise ValueError("smiles_preprocessing.batch.audit_file 必须为 CSV 文件名")
    path = Path(audit_dir) / name
    if (not path.is_file() or path.is_symlink() or
            hashlib.sha256(path.read_bytes()).hexdigest() != batch.get("audit_sha256")):
        raise ValueError(f"分子输入审计缺失或 SHA-256 不匹配：{path}")


def feature_binding(record: Mapping[str, Any], columns=None) -> dict[str, str]:
    """The same chemistry may be reused after a change to labels or numeric conditions."""
    if columns is not None:
        hashes = record["batch"]["columns"]
        return {"rules_sha256": record["rules_sha256"],
                "columns_sha256": digest([(c, hashes.get(c)) for c in columns])}
    return {"rules_sha256": record["rules_sha256"], **{
        key: record["batch"][key] for key in ("input_sha256", "raw_sha256", "alignment_sha256")
    }}
