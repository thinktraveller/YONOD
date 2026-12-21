"""分组重复交叉验证的 split manifest 生成、审计与落盘。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Tuple

import numpy as np
import pandas as pd
from sklearn.model_selection import KFold

from ..benchmark.config import BenchmarkConfigError, BenchmarkContract
from ..benchmark.layout import resolve_benchmark_output_layout
from .grouping import build_group_ids


class SplitManifestError(BenchmarkConfigError):
    """Raised when a group split is infeasible or fails leakage checks."""


MANIFEST_COLUMNS = [
    "run_id", "split_id", "sample_id", "group_id", "group_strategy",
    "repeat", "fold", "role", "seed", "source_row_index", "dataset_sha256",
    "grouping_params_json",
]

# Newer paper-exact workflows need these columns, but they remain optional for
# legacy manifests already written by earlier strict benchmark runs.
OPTIONAL_MANIFEST_COLUMNS = ["population_id", "split_hash"]
MANIFEST_WRITE_COLUMNS = MANIFEST_COLUMNS + OPTIONAL_MANIFEST_COLUMNS


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _population_id_for_contract(contract: BenchmarkContract) -> str:
    raw = contract.config.raw
    paper_exact = raw.get("paper_exact", {})
    if isinstance(paper_exact, Mapping) and paper_exact.get("population_id"):
        return str(paper_exact["population_id"])
    if raw.get("population_id"):
        return str(raw["population_id"])
    return contract.run_id


def _split_hash(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _assign_groups_to_folds(group_sizes: pd.Series, n_splits: int, seed: int) -> Dict[str, int]:
    """Greedily balance complete groups while retaining deterministic seeded repeats."""
    rng = np.random.default_rng(seed)
    order = pd.DataFrame({"group_id": group_sizes.index.astype(str), "size": group_sizes.values})
    order["tie"] = rng.random(len(order))
    order = order.sort_values(["size", "tie", "group_id"], ascending=[False, True, True], kind="mergesort")
    fold_sizes = np.zeros(n_splits, dtype=np.int64)
    assignments: Dict[str, int] = {}
    for _, row in order.iterrows():
        fold = int(np.argmin(fold_sizes))
        assignments[str(row["group_id"])] = fold + 1
        fold_sizes[fold] += int(row["size"])
    return assignments


def create_split_manifest(contract: BenchmarkContract) -> pd.DataFrame:
    """Create the sole reusable split plan for every candidate in one run."""
    config = contract.config
    # Precomputed keys and the established grouping protocols operate on the
    # original table, independently of any model's molecular preprocessing.
    frame = getattr(contract, "split_frame", None)
    if frame is None:
        frame = config.validate_dataset()
    n_samples = len(frame)
    n_splits = int(config.cv["n_splits"])
    n_repeats = int(config.cv["n_repeats"])
    seed_start = int(config.cv["seed"])
    strategy = str(config.grouping["strategy"])
    population_id = _population_id_for_contract(contract)
    sample_ids = frame[config.sample_id_col].astype(str).reset_index(drop=True)
    source_row_indices = np.arange(n_samples, dtype=np.int64)
    if n_samples < n_splits:
        raise SplitManifestError(
            "样本数不足：只有 {0} 行，但 n_splits={1}".format(n_samples, n_splits)
        )

    # The paper's random-CV protocol is deliberately *not* a group split.  It
    # must consume the raw CSV row order directly, so it lives in an isolated
    # branch before any grouping construction or balancing validation.
    if strategy == "repeated_kfold":
        group_ids = sample_ids.copy()
        grouping_params_json = _canonical_json(config.grouping)
        split_payload = {
            "run_id": contract.run_id,
            "population_id": population_id,
            "dataset_sha256": contract.dataset_sha256,
            "grouping": config.grouping,
            "cv": config.cv,
            "source_rows": [
                {"source_row_index": int(row), "sample_id": sample_id}
                for row, sample_id in zip(source_row_indices, sample_ids)
            ],
        }
        full_split_hash = _split_hash(split_payload)
        split_id = "split-" + full_split_hash[:12]
        records: List[Dict[str, Any]] = []
        for repeat in range(1, n_repeats + 1):
            seed = seed_start + repeat - 1
            splitter = KFold(n_splits=n_splits, shuffle=True, random_state=seed)
            for fold, (train_idx, valid_idx) in enumerate(splitter.split(frame), start=1):
                valid_rows = set(int(index) for index in valid_idx)
                for source_row_index, sample_id in zip(source_row_indices, sample_ids):
                    records.append({
                        "run_id": contract.run_id,
                        "split_id": split_id,
                        "sample_id": sample_id,
                        "group_id": sample_id,
                        "group_strategy": strategy,
                        "repeat": repeat,
                        "fold": fold,
                        "role": "valid" if int(source_row_index) in valid_rows else "train",
                        "seed": seed,
                        "source_row_index": int(source_row_index),
                        "dataset_sha256": contract.dataset_sha256,
                        "grouping_params_json": grouping_params_json,
                        "population_id": population_id,
                        "split_hash": full_split_hash,
                    })
        manifest = pd.DataFrame.from_records(records, columns=MANIFEST_WRITE_COLUMNS)
        validate_split_manifest(manifest, n_splits=n_splits, n_repeats=n_repeats)
        return manifest.sort_values(
            ["repeat", "fold", "role", "sample_id"], kind="mergesort"
        ).reset_index(drop=True)

    group_ids = build_group_ids(frame, config.sample_id_col, config.grouping, config.smiles_cols)
    sizes = group_ids.value_counts(sort=False)
    if len(sizes) < n_splits:
        raise SplitManifestError(
            "分组数量不足：只有 {0} 个 group，但 n_splits={1}。请降低折数或调整分组参数。"
            .format(len(sizes), n_splits)
        )
    max_fraction = float(config.grouping.get("max_group_fraction", 0.8))
    largest = int(sizes.max())
    if not 0 < max_fraction <= 1:
        raise SplitManifestError("grouping.max_group_fraction 必须处于 (0, 1]")
    if largest / max(n_samples, 1) > max_fraction:
        raise SplitManifestError(
            "最大 group 有 {0}/{1} 个样本（{2:.1%}），超过 max_group_fraction={3:.1%}；"
            "请调整分组阈值、选择其他策略或降低分组粒度。"
            .format(largest, n_samples, largest / max(n_samples, 1), max_fraction)
        )

    grouping_params_json = _canonical_json(config.grouping)
    split_payload = {
        "run_id": contract.run_id,
        "population_id": population_id,
        "dataset_sha256": contract.dataset_sha256,
        "grouping": config.grouping,
        "cv": config.cv,
        "sample_group_pairs": sorted(
            zip(frame[config.sample_id_col].astype(str).tolist(), group_ids.astype(str).tolist())
        ),
        "source_rows": [
            {"source_row_index": int(row), "sample_id": sample_id}
            for row, sample_id in zip(source_row_indices, sample_ids)
        ],
    }
    full_split_hash = _split_hash(split_payload)
    split_id = "split-" + full_split_hash[:12]
    records: List[Dict[str, Any]] = []
    for repeat in range(1, n_repeats + 1):
        seed = seed_start + repeat - 1
        assignments = _assign_groups_to_folds(sizes, n_splits, seed)
        fold_for_row = group_ids.astype(str).map(assignments)
        for fold in range(1, n_splits + 1):
            valid_mask = fold_for_row.eq(fold)
            for source_row_index, sample_id, group_id, is_valid in zip(
                source_row_indices, sample_ids, group_ids, valid_mask
            ):
                records.append({
                    "run_id": contract.run_id,
                    "split_id": split_id,
                    "sample_id": sample_id,
                    "group_id": group_id,
                    "group_strategy": strategy,
                    "repeat": repeat,
                    "fold": fold,
                    "role": "valid" if bool(is_valid) else "train",
                    "seed": seed,
                    "source_row_index": int(source_row_index),
                    "dataset_sha256": contract.dataset_sha256,
                    "grouping_params_json": grouping_params_json,
                    "population_id": population_id,
                    "split_hash": full_split_hash,
                })
    manifest = pd.DataFrame.from_records(records, columns=MANIFEST_WRITE_COLUMNS)
    validate_split_manifest(manifest, n_splits=n_splits, n_repeats=n_repeats)
    return manifest.sort_values(["repeat", "fold", "role", "sample_id"], kind="mergesort").reset_index(drop=True)


def validate_split_manifest(manifest: pd.DataFrame, n_splits: int, n_repeats: int) -> None:
    """Fail loudly if the manifest would leak a group or omit validation samples."""
    missing = [column for column in MANIFEST_COLUMNS if column not in manifest.columns]
    if missing:
        raise SplitManifestError("split manifest 缺少列：{0}".format(", ".join(missing)))
    if manifest.empty:
        raise SplitManifestError("split manifest 不能为空")
    for column in ("sample_id", "group_id", "run_id", "split_id", "dataset_sha256"):
        if manifest[column].isna().any() or manifest[column].astype(str).str.strip().eq("").any():
            raise SplitManifestError(f"split manifest 的 {column} 不能为空")
    if not manifest["role"].isin(["train", "valid"]).all():
        raise SplitManifestError("split manifest 的 role 必须为 train 或 valid")
    for column in ("repeat", "fold", "source_row_index"):
        if manifest[column].isna().any() or not pd.api.types.is_integer_dtype(manifest[column]):
            raise SplitManifestError(f"split manifest 的 {column} 必须为整数")
    expected_pairs = n_splits * n_repeats
    actual_pairs = manifest[["repeat", "fold"]].drop_duplicates()
    if len(actual_pairs) != expected_pairs or not actual_pairs.groupby("repeat").size().eq(n_splits).all():
        raise SplitManifestError("split manifest 的 repeat/fold 数量错误：{0}，预期 {1}".format(len(actual_pairs), expected_pairs))
    population_size = manifest["sample_id"].nunique()
    if manifest.groupby("sample_id")[["group_id", "source_row_index"]].nunique().gt(1).any().any():
        raise SplitManifestError("split manifest 的同一 sample_id 对应不同组或源行号")
    for (repeat, fold), part in manifest.groupby(["repeat", "fold"], sort=True):
        valid = part[part["role"] == "valid"]
        train = part[part["role"] == "train"]
        if len(valid) == 0 or len(train) == 0:
            raise SplitManifestError("repeat={0}, fold={1} 出现空训练集或验证集".format(repeat, fold))
        if len(part) != population_size or part["sample_id"].duplicated().any():
            raise SplitManifestError("repeat={0}, fold={1} 中 sample_id 重复或缺失".format(repeat, fold))
        leaked = set(valid["group_id"]).intersection(train["group_id"])
        if leaked:
            raise SplitManifestError(
                "repeat={0}, fold={1} 检测到 group 泄漏，示例：{2}".format(repeat, fold, sorted(leaked)[:3])
            )
    for repeat, part in manifest.groupby("repeat", sort=True):
        valid_counts = part.loc[part["role"] == "valid", "sample_id"].value_counts()
        all_ids = part["sample_id"].drop_duplicates()
        if not valid_counts.reindex(all_ids, fill_value=0).eq(1).all():
            raise SplitManifestError("repeat={0} 中每个 sample_id 必须恰好一次进入验证集".format(repeat))


def write_split_manifest(contract: BenchmarkContract, manifest: pd.DataFrame) -> Path:
    """Write a checked Parquet manifest atomically and reject incompatible reuse."""
    if manifest.empty:
        raise SplitManifestError("不能写入空 split manifest")
    split_ids = manifest["split_id"].drop_duplicates().tolist()
    if len(split_ids) != 1:
        raise SplitManifestError("一个运行只能写入一个 split_id")
    path = resolve_benchmark_output_layout(contract.run_dir).manifests / "split_manifest.parquet"
    if path.exists():
        previous = pd.read_parquet(path)
        if previous.equals(manifest):
            return path
        raise SplitManifestError("已有 split manifest 与当前内容不同，拒绝覆盖：{0}".format(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".parquet.tmp")
    manifest.to_parquet(temporary, index=False)
    checked = pd.read_parquet(temporary)
    if len(checked) != len(manifest) or list(checked.columns) != list(manifest.columns):
        temporary.unlink(missing_ok=True)
        raise SplitManifestError("split manifest 临时文件校验失败")
    temporary.replace(path)
    return path


def load_external_split_manifest(
    path: Path | str,
    *,
    sample_ids: Iterable[str],
    dataset_sha256: str,
    n_splits: int,
    n_repeats: int,
    run_id: str,
) -> pd.DataFrame:
    """Import one already-audited split plan for a new task identity.

    Paired ablations must share *actual* train/test members, rather than only
    reuse a seed and hope that independent split generation remains identical.
    The source plan is treated as immutable: this function checks its complete
    membership and leakage properties, then changes only its task-local
    ``run_id`` in the copy written under the new result directory.  The source
    run ID remains in ``source_run_id`` for provenance.
    """
    source = Path(path).resolve()
    if not source.is_file():
        raise SplitManifestError(f"外部 split manifest 不存在：{source}")
    try:
        if source.suffix.lower() == ".parquet":
            manifest = pd.read_parquet(source)
        elif source.suffix.lower() == ".csv":
            # No NA or number inference for opaque fixed-list identities.
            text = {key: str for key in MANIFEST_WRITE_COLUMNS
                    if key not in {"repeat", "fold", "source_row_index", "seed"}}
            manifest = pd.read_csv(source, dtype=text, keep_default_na=False)
        else:
            raise SplitManifestError("外部 split manifest 仅支持 .parquet 或 .csv")
    except SplitManifestError:
        raise
    except Exception as exc:
        raise SplitManifestError(f"无法读取外部 split manifest：{exc}") from exc

    expected_id_list = [str(value) for value in sample_ids]
    expected_ids = set(expected_id_list)
    if not expected_ids or len(expected_ids) != len(expected_id_list):
        # The caller supplies a materialized sequence in production; retaining
        # this explicit check prevents a generator or duplicate IDs from
        # weakening the comparison identity in future callers.
        raise SplitManifestError("外部 split 导入需要唯一、非空的 sample_ids")
    if "dataset_sha256" not in manifest.columns:
        raise SplitManifestError("外部 split manifest 缺少 dataset_sha256")
    observed_hashes = set(manifest["dataset_sha256"].astype(str))
    if observed_hashes != {str(dataset_sha256)}:
        raise SplitManifestError("外部 split manifest 的 dataset_sha256 与当前数据不一致")
    if "run_id" not in manifest.columns or manifest["run_id"].isna().any():
        raise SplitManifestError("外部 split manifest 缺少有效 run_id")
    source_run_ids = manifest["run_id"].astype(str).unique().tolist()
    if len(source_run_ids) != 1:
        raise SplitManifestError("外部 split manifest 必须只包含一个 source run_id")
    if "split_id" not in manifest.columns or manifest["split_id"].dropna().astype(str).nunique() != 1:
        raise SplitManifestError("外部 split manifest 必须只包含一个有效 split_id")

    validate_split_manifest(manifest, n_splits=n_splits, n_repeats=n_repeats)
    positions = {identifier: i for i, identifier in enumerate(expected_id_list)}
    for (repeat, fold), part in manifest.groupby(["repeat", "fold"], sort=True):
        members = set(part["sample_id"].astype(str))
        if members != expected_ids:
            missing = sorted(expected_ids.difference(members))[:3]
            unexpected = sorted(members.difference(expected_ids))[:3]
            raise SplitManifestError(
                "外部 split 的 sample_id population 与当前任务不一致 "
                f"(repeat={repeat}, fold={fold}, missing={missing}, unexpected={unexpected})"
            )
        if not part["sample_id"].astype(str).map(positions).eq(part["source_row_index"]).all():
            raise SplitManifestError(f"外部 split 的 sample_id 与 source_row_index 不一致 (repeat={repeat}, fold={fold})")

    imported = manifest.copy()
    imported["source_run_id"] = source_run_ids[0]
    imported["run_id"] = str(run_id)
    return imported.sort_values(["repeat", "fold", "role", "sample_id"], kind="mergesort").reset_index(drop=True)
