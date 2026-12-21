"""CSV and audit boundaries shared by strict CV and frozen external tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from .. import smiles


def read_table(
    path: Path, policy: Mapping[str, str], *, text_columns: Iterable[str],
    usecols: Sequence[str] | None = None, categoricals: Iterable[str] = (),
) -> tuple[smiles.SourceCSV, pd.DataFrame]:
    """Capture original cells before pandas inference, even for legacy runs.

    The external-test caller supplies an explicit projection excluding labels.
    A group key and a sample ID are opaque text, including leading zeroes.
    """
    source = smiles.read_source(path, usecols=usecols, skip_blank=policy["mode"] == "legacy")
    if policy["mode"] == "canonical":
        return source, source.frame.copy()
    frame = pd.read_csv(path, usecols=usecols, dtype={name: str for name in categoricals})
    if len(frame) != len(source.frame):
        raise ValueError(f"{path} 的原文记录和读取行数不一致，请检查空行或 CSV 格式")
    for name in text_columns:
        if name in source.frame:
            frame[name] = source.frame[name].tolist()
    return source, frame


def descriptor_roles(roles: Mapping[str, Any], columns: Sequence[str]) -> dict[str, list[str]]:
    """Use only selected columns in descriptor order on each reaction side."""
    return {
        role: [column for column in columns if column in (roles.get(role + "s") or [])]
        for role in ("reactant", "product", "other")
    }


def write_config_snapshot(source: Path, destination: Path, digest: str, *, resume: bool) -> None:
    """Audit the original declaration without editing it or an existing copy."""
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"配置在读取后发生变化，请重新核对 {source}")
    if destination.exists() or resume:
        if not destination.is_file() or destination.read_bytes() != data:
            raise ValueError(f"缺少匹配的原始配置快照，请核对 {destination}")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as stream:
        stream.write(data)


def contains_only_failed_inputs(directory: Path) -> bool:
    """Permit a corrected input after a failed preflight, never an existing run."""
    docs = directory / "docs"
    if (directory.is_symlink() or not directory.is_dir() or docs.is_symlink()
            or not docs.is_dir() or set(directory.iterdir()) != {docs}):
        return False
    files = list(docs.iterdir())
    return bool(files) and all(
        path.name.startswith("smiles_failed_") and path.suffix == ".csv"
        and not path.is_symlink() and path.is_file()
        and path.name == f"smiles_failed_{hashlib.sha256(path.read_bytes()).hexdigest()}.csv"
        for path in files
    )


def record_failed_input(root: Path, batch: smiles.SmilesBatch) -> None:
    """Preserve parser diagnostics without overwriting an earlier success."""
    if root.exists() and any(
        entry.is_symlink() or not (
            (entry.name == ".gitkeep" and entry.is_file() and not entry.stat().st_size)
            or (entry.name == "feature" and contains_only_failed_inputs(entry))
        ) for entry in root.iterdir()
    ):
        return
    docs = root / "feature" / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    path = docs / f"smiles_failed_{batch.record['batch']['audit_sha256']}.csv"
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(batch.audit)


def fold_overlaps(contract, manifest: pd.DataFrame) -> list[dict[str, Any]]:
    """Report only the ordered columns actually visible in each outer fold."""
    config = contract.config
    numeric = [entry["source"] for entry in config.raw["numeric_contract"]["columns"]]
    output = []
    for (repeat, fold), part in manifest.groupby(["repeat", "fold"], sort=True):
        train = part.loc[part["role"].eq("train"), "sample_id"]
        valid = part.loc[part["role"].eq("valid"), "sample_id"]
        for spec in config.feature_sets:
            columns = [*spec["component_cols"], *numeric]
            output.append({
                "descriptor": spec["name"], "models": list(config.models),
                "split_id": str(part["split_id"].iloc[0]), "partition": "valid",
                "repeat": int(repeat), "fold": int(fold),
                **contract.smiles_batch.overlap(train, valid, columns),
            })
    return output
