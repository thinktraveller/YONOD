"""Standalone HTML/Markdown reports for an already completed benchmark run."""

from __future__ import annotations

import html
import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from .metrics import (
    COMBINATION_TIME_SUMMARY_COLUMNS,
    DIMENSION_TIME_SUMMARY_COLUMNS,
    summarize_combination_times,
    write_combination_time_summary,
    write_dimension_time_summaries,
)
from .layout import BenchmarkOutputLayout, resolve_benchmark_output_layout
from .molecular_report import molecular_report
from yonod.universal.report import _b64_png, _configure_chinese_matplotlib, _markdown_hpo, _section_hpo
from yonod.universal.report_text import (
    chart_time_unit, evaluation_rows, format_duration, metric_explanation_html,
    metric_explanation_markdown, population_sd_note,
)


class BenchmarkReportError(RuntimeError):
    """Raised when a report cannot be regenerated from auditable artefacts."""


@dataclass(frozen=True)
class BenchmarkReportResult:
    html_path: Path
    markdown_path: Path
    figures: tuple[Path, ...]


_REQUIRED_TABLES = (
    "fold_metrics", "metric_exclusions", "completeness", "combination_summary",
    "model_comparisons", "descriptor_comparisons", "comparison_exclusions",
    "model_tukey_hsd", "descriptor_tukey_hsd",
)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkReportError("无法读取报告输入 JSON：{0}".format(path)) from exc
    if not isinstance(value, dict):
        raise BenchmarkReportError("报告输入 JSON 根节点必须是对象：{0}".format(path))
    return value


def _strict_hpo_report_rows(layout: BenchmarkOutputLayout, config: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Read fold and study exports only; never open the Optuna database."""
    hpo = config.get("hpo") if isinstance(config, Mapping) else None
    if not isinstance(hpo, Mapping) or not hpo.get("enabled"):
        return None
    from scipy.stats import kendalltau
    from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

    final_enabled = bool((hpo.get("final_model") or {}).get("enabled"))
    report: Dict[str, Any] = {"studies": [], "trials": [], "outer": [], "final": [],
                              "final_enabled": final_enabled}
    root = layout.run_dir.resolve()
    objective = (hpo.get("objective") or {}).get("metric", "rmse")
    direction = (hpo.get("objective") or {}).get("direction", "minimize")
    referenced_studies: set[Path] = set()
    for path in sorted(layout.folds.glob("*.json")):
        metadata = _read_json(path)
        audit = metadata.get("hpo")
        if not isinstance(audit, Mapping):
            continue
        study_dir = (root / str(audit["study_dir"])).resolve()
        if study_dir.parent.parent != root / "hpo":
            raise BenchmarkReportError("strict HPO study 路径越界")
        manifest_path, trials_path = study_dir / "study_manifest.json", study_dir / "trials.json"
        if not manifest_path.is_file() or not trials_path.is_file():
            raise BenchmarkReportError("strict HPO study 证据缺失")
        if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != audit.get("study_manifest_sha256") or hashlib.sha256(trials_path.read_bytes()).hexdigest() != audit.get("study_trials_sha256"):
            raise BenchmarkReportError("strict HPO study 证据哈希不匹配")
        study_manifest = _read_json(manifest_path)
        if study_manifest.get("study_id") != audit.get("study_id"):
            raise BenchmarkReportError("strict HPO study 身份不匹配")
        referenced_studies.add(study_dir)
        try:
            snapshots = json.loads(trials_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BenchmarkReportError("strict HPO trial 导出无法读取") from exc
        if not isinstance(snapshots, list) or len(snapshots) != int(audit["attempted_trials"]):
            raise BenchmarkReportError("strict HPO trial 尝试数与折审计不一致")
        complete = [trial for trial in snapshots if trial.get("state") == "COMPLETE"]
        failed = [trial for trial in snapshots if trial.get("state") == "FAIL"]
        if len(complete) != int(audit["complete_trials"]) or len(failed) != int(audit["failed_trials"]):
            raise BenchmarkReportError("strict HPO trial 状态与折审计不一致")
        best = next((trial for trial in complete if trial.get("number") == audit["best_trial_number"]), None)
        if best is None or not math.isclose(float(best["value"]), float(audit["best_value"]), rel_tol=1e-10, abs_tol=1e-12):
            raise BenchmarkReportError("strict HPO 最佳 trial 与折审计不一致")
        repeat, fold = int(metadata["repeat"]), int(metadata["fold"])
        label = f"{metadata['descriptor']} × {metadata['model']}"
        report["studies"].append({
            "combination": label, "repeat": repeat, "fold": fold,
            "study_id": audit["study_id"], "status": "complete", "objective": objective,
            "attempted": len(snapshots), "complete": len(complete), "failed": len(failed),
            "best_trial": audit["best_trial_number"], "best_inner": float(audit["best_value"]),
            "stop_reason": audit["stop_reason"], "search_time_s": float(audit["active_search_time_s"]),
            "best_parameters": audit["effective_estimator_parameters"],
            "parameter_sources": audit["parameter_sources"],
            "trial_export": (Path("hpo") / study_dir.parent.name / study_dir.name / "trials.json").as_posix(),
        })
        best_so_far: Optional[float] = None
        for trial in snapshots:
            attrs = trial.get("user_attrs") or {}
            value = trial.get("value") if trial.get("state") == "COMPLETE" else None
            if value is not None:
                best_so_far = float(value) if best_so_far is None else (
                    min(best_so_far, float(value)) if direction == "minimize" else max(best_so_far, float(value))
                )
            report["trials"].append({
                "combination": label, "repeat": repeat, "fold": fold,
                "trial": trial.get("number"), "state": trial.get("state"),
                "objective": value, "best_so_far": best_so_far,
                "inner_fold_scores": [item.get("score") for item in attrs.get("folds", [])],
                "parameters": trial.get("params", {}),
                "failure": (attrs.get("failure") or {}).get("reason", ""),
            })
        prediction_path = layout.predictions / (path.stem + ".parquet")
        if not prediction_path.is_file():
            raise BenchmarkReportError("strict HPO 折缺少外层预测")
        points = pd.read_parquet(prediction_path)
        truth, predicted = points["y_true"].to_numpy(dtype=float), points["y_pred"].to_numpy(dtype=float)
        tau = float("nan")
        tau_reason = ""
        if len(truth) < 2 or np.unique(truth).size < 2 or np.unique(predicted).size < 2:
            tau_reason = "样本不足或真实/预测值为常量"
        else:
            tau = float(kendalltau(truth, predicted).statistic)
            if not math.isfinite(tau):
                tau_reason = "Kendall τ 不可定义"
        report["outer"].append({
            "combination": label, "repeat": repeat, "fold": fold,
            "n_valid": len(points),
            "r2": float(r2_score(truth, predicted)) if len(truth) >= 2 and np.unique(truth).size > 1 else float("nan"),
            "rmse": float(np.sqrt(mean_squared_error(truth, predicted))),
            "mae": float(mean_absolute_error(truth, predicted)),
            "kendall_tau": tau, "kendall_tau_reason": tau_reason,
            "outer_train_time_s": float(metadata.get("train_time_s", float("nan"))),
            "outer_predict_time_s": float(metadata.get("predict_time_s", float("nan"))),
        })
    # A search may have finished before outer refit or metadata publication.
    # Show it as unpublished; never add it to outer OOF or complete-fold counts.
    for manifest_path in sorted((root / "hpo").glob("*/*/study_manifest.json")):
        study_dir = manifest_path.parent.resolve()
        if study_dir in referenced_studies:
            continue
        try:
            study_manifest = _read_json(manifest_path)
        except BenchmarkReportError:
            report["studies"].append({"combination": study_dir.parent.name,
                                       "status": "corrupt: study_manifest.json 无法读取"})
            continue
        identity = study_manifest.get("identity") or {}
        if identity.get("purpose") != "outer_fold":
            continue
        fold_identity = identity.get("outer_fold") or {}
        trials_path = study_dir / "trials.json"
        try:
            snapshots = json.loads(trials_path.read_text(encoding="utf-8"))
            if not isinstance(snapshots, list):
                raise ValueError("trial export root is not a list")
        except (OSError, ValueError):
            report["studies"].append({
                "combination": study_dir.parent.name,
                "repeat": fold_identity.get("repeat"), "fold": fold_identity.get("fold"),
                "study_id": study_manifest.get("study_id"),
                "status": "corrupt: trials.json 无法读取；外层折未发布",
            })
            continue
        complete = [trial for trial in snapshots if trial.get("state") == "COMPLETE"]
        failed = [trial for trial in snapshots if trial.get("state") == "FAIL"]
        report["studies"].append({
            "combination": study_dir.parent.name,
            "repeat": fold_identity.get("repeat"), "fold": fold_identity.get("fold"),
            "study_id": study_manifest.get("study_id"),
            "status": "unpublished: 无完整外层折元数据",
            "objective": identity.get("objective", {}).get("metric", objective),
            "attempted": len(snapshots), "complete": len(complete), "failed": len(failed),
            "trial_export": (Path("hpo") / study_dir.parent.name / study_dir.name / "trials.json").as_posix(),
        })
    if final_enabled:
        status_path = root / "final_models" / "final_status.json"
        if not status_path.is_file():
            report["final"].append({"combination": "N/A", "status": "pending: final_status.json 缺失"})
        else:
            final_status = _read_json(status_path)
            if final_status.get("schema") != "yonod-strict-final-status/v1":
                raise BenchmarkReportError("strict 最终模型状态 schema 无效")
            for combination in final_status.get("pending", []):
                report["final"].append({"combination": combination, "status": "pending"})
            for failure in final_status.get("failed", []):
                report["final"].append({"combination": failure.get("combination"),
                                        "status": "failed: " + str(failure.get("reason", ""))})
            for completed in final_status.get("completed", []):
                study = completed.get("study")
                if completed.get("purpose") != "final_model" or not isinstance(study, Mapping) or study.get("purpose") != "final_model":
                    raise BenchmarkReportError("strict 最终模型完成记录缺少 final-purpose study")
                study_dir = (root / str(study["study_dir"])).resolve()
                if study_dir.parent.parent != root / "hpo":
                    raise BenchmarkReportError("strict 最终模型 study 路径越界")
                for filename, key in (("study_manifest.json", "study_manifest_sha256"), ("trials.json", "study_trials_sha256")):
                    evidence = study_dir / filename
                    if not evidence.is_file() or hashlib.sha256(evidence.read_bytes()).hexdigest() != study.get(key):
                        raise BenchmarkReportError("strict 最终模型 study 证据哈希不匹配")
                bundle_path = (root / str(completed["bundle_path"])).resolve()
                if root not in bundle_path.parents or not bundle_path.is_file() or hashlib.sha256(bundle_path.read_bytes()).hexdigest() != completed.get("bundle_sha256"):
                    raise BenchmarkReportError("strict 最终模型包缺失或哈希不匹配")
                report["final"].append({
                    "combination": completed["combination"], "status": "complete",
                    "study_id": study["study_id"],
                    "n_development_rows": completed["n_development_rows"],
                    "attempted": study["attempted_trials"],
                    "best_trial": study["best_trial_number"],
                    "best_inner": study["best_value"],
                    "best_parameters": study["effective_estimator_parameters"],
                    "search_time_s": study["active_search_time_s"],
                    "full_refit_time_s": completed["train_time_s"],
                    "independent_test_score": completed.get("independent_test_score"),
                    "bundle_path": completed["bundle_path"],
                })
    return report


def _load_tables(layout: BenchmarkOutputLayout) -> Dict[str, pd.DataFrame]:
    tables: Dict[str, pd.DataFrame] = {}
    for name in _REQUIRED_TABLES:
        path = layout.metrics / (name + ".parquet")
        if not path.is_file():
            raise BenchmarkReportError(
                "缺少派生指标表 {0}。请先从预测库运行指标重建，而不是重新训练模型。".format(path)
            )
        tables[name] = pd.read_parquet(path)
    return tables


def _load_or_rebuild_time_summaries(
    layout: BenchmarkOutputLayout,
    tables: Mapping[str, pd.DataFrame],
) -> Dict[str, pd.DataFrame]:
    """Load all timing tables, deriving them from saved fold artefacts if needed.

    Runs generated before the timing feature did not have this derived table.
    Rebuilding it here is intentionally a metrics-only operation: it reads
    existing fold metrics and completeness records and never invokes model
    fitting.
    """
    path = layout.metrics / "combination_time_summary.parquet"
    combination_summary: Optional[pd.DataFrame] = None
    combination_rebuilt = False
    if path.is_file():
        try:
            summary = pd.read_parquet(path)
        except (OSError, ValueError) as exc:
            raise BenchmarkReportError("无法读取组合耗时汇总表：{0}".format(path)) from exc
        if set(COMBINATION_TIME_SUMMARY_COLUMNS).issubset(summary.columns):
            combination_summary = summary.loc[:, COMBINATION_TIME_SUMMARY_COLUMNS]
    if combination_summary is None:
        combination_summary = summarize_combination_times(tables["fold_metrics"], tables["completeness"])
        write_combination_time_summary(layout.run_dir, combination_summary)
        combination_rebuilt = True

    result = {"combination_time_summary": combination_summary}
    expected_columns = set(DIMENSION_TIME_SUMMARY_COLUMNS)
    need_rebuild = combination_rebuilt
    for table_name in ("descriptor_time_summary", "model_time_summary"):
        table_path = layout.metrics / (table_name + ".parquet")
        if not table_path.is_file():
            need_rebuild = True
            continue
        try:
            table = pd.read_parquet(table_path)
        except (OSError, ValueError) as exc:
            raise BenchmarkReportError("无法读取维度耗时汇总表：{0}".format(table_path)) from exc
        if expected_columns.issubset(table.columns):
            result[table_name] = table.loc[:, DIMENSION_TIME_SUMMARY_COLUMNS]
        else:
            need_rebuild = True
    if need_rebuild:
        write_dimension_time_summaries(layout.run_dir, combination_summary)
        for table_name in ("descriptor_time_summary", "model_time_summary"):
            result[table_name] = pd.read_parquet(layout.metrics / (table_name + ".parquet"))
    return result


def _split_audit(split_manifest: pd.DataFrame) -> pd.DataFrame:
    required = {"split_id", "repeat", "fold", "role", "sample_id", "group_id"}
    if missing := required.difference(split_manifest.columns):
        raise BenchmarkReportError("split manifest 缺少字段：{0}".format(sorted(missing)))
    rows = []
    for (split_id, repeat, fold), part in split_manifest.groupby(["split_id", "repeat", "fold"], sort=True):
        train = part[part["role"] == "train"]
        valid = part[part["role"] == "valid"]
        train_groups, valid_groups = set(train["group_id"].astype(str)), set(valid["group_id"].astype(str))
        group_sizes = part.groupby("group_id").size()
        rows.append({
            "split_id": str(split_id), "repeat": int(repeat), "fold": int(fold),
            "n_train": int(len(train)), "n_valid": int(len(valid)),
            "n_train_groups": int(len(train_groups)), "n_valid_groups": int(len(valid_groups)),
            "max_group_size": int(group_sizes.max()) if len(group_sizes) else 0,
            "group_leakage": bool(train_groups.intersection(valid_groups)),
        })
    return pd.DataFrame.from_records(rows)


def _format(value: Any, digits: int = 4) -> str:
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return "—"
    if isinstance(value, (float, np.floating)):
        return "{0:.{1}f}".format(float(value), digits)
    return str(value)


def _public_table(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep display tables focused on the run details and measured results."""
    omitted = [
        column for column in frame.columns
        if column == "config_hash" or "sha256" in str(column).lower() or "audit_manifest" in str(column).lower()
    ]
    display = frame.drop(columns=omitted)
    time_columns = [column for column in display.columns if str(column).endswith("_time_s")]
    for column in time_columns:
        display[column] = display[column].map(format_duration)
    return display.rename(columns={column: column[:-2] for column in time_columns})


def _table_html(frame: pd.DataFrame, *, max_rows: int = 150) -> str:
    frame = _public_table(frame)
    if frame.empty:
        return "<p class='empty'>无可展示记录；请查看相应排除/完整性表。</p>"
    shown = frame.head(max_rows).copy()
    for column in shown.columns:
        if pd.api.types.is_float_dtype(shown[column]):
            shown[column] = shown[column].map(_format)
    note = ""
    if len(frame) > max_rows:
        note = "<p class='note'>表共有 {0} 行；此处显示前 {1} 行，完整输入表位于 metrics/。</p>".format(len(frame), max_rows)
    return shown.to_html(index=False, escape=True, classes="data-table") + note


def _table_markdown(frame: pd.DataFrame, *, max_rows: int = 150) -> str:
    frame = _public_table(frame)
    if frame.empty:
        return "无可展示记录；请查看相应排除/完整性表。"
    shown = frame.head(max_rows).copy()
    for column in shown.columns:
        if pd.api.types.is_float_dtype(shown[column]):
            shown[column] = shown[column].map(_format)
    def cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")
    headers = [cell(column) for column in shown.columns]
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for values in shown.itertuples(index=False, name=None):
        lines.append("| " + " | ".join(cell(value) for value in values) + " |")
    text = "\n".join(lines)
    if len(frame) > max_rows:
        text += "\n\n> 表共有 {0} 行；此处显示前 {1} 行，完整输入表位于 `metrics/`。".format(len(frame), max_rows)
    return text


def _with_protocol(frame: pd.DataFrame, default: str = "legacy_untracked") -> pd.DataFrame:
    copy = frame.copy()
    if "evaluation_protocol" not in copy.columns:
        copy["evaluation_protocol"] = default
    else:
        copy["evaluation_protocol"] = copy["evaluation_protocol"].fillna(default).astype(str)
    return copy


def _performance_matrix(summary: pd.DataFrame, completeness: pd.DataFrame) -> pd.DataFrame:
    columns = [
        "split_id", "evaluation_protocol", "descriptor", "model",
        "r2", "r2_std", "rmse", "rmse_std", "mae", "mae_std",
        "complete", "expected_folds", "valid_metric_folds",
    ]
    if summary.empty:
        return pd.DataFrame(columns=columns)
    summary = _with_protocol(summary)
    completeness = _with_protocol(completeness)
    index = ["split_id", "evaluation_protocol", "descriptor", "model"]
    means = summary.pivot_table(index=index, columns="metric", values="mean", aggfunc="first").reset_index()
    stds = summary.pivot_table(index=index, columns="metric", values="std", aggfunc="first").reset_index()
    stds = stds.rename(columns={"r2": "r2_std", "rmse": "rmse_std", "mae": "mae_std"})
    values = means.merge(stds, on=index, how="left")
    complete = completeness[index + ["is_complete", "expected_folds", "valid_metric_folds"]].copy()
    complete = complete.rename(columns={"is_complete": "complete"})
    result = values.merge(complete, on=index, how="left")
    return result.loc[:, [column for column in columns if column in result.columns]].sort_values(index)


def _model_protocol_inventory(
    layout: BenchmarkOutputLayout,
    fold_metrics: pd.DataFrame,
    completeness: pd.DataFrame,
) -> pd.DataFrame:
    """Show protocol, fold completeness, and AutoGluon adapter settings."""
    columns = [
        "split_id", "descriptor", "model", "evaluation_protocol",
        "expected_folds", "valid_metric_folds", "is_complete",
        "strict_rank_eligible", "strict_rank_exclusion_reason",
        "autogluon_time_limit", "autogluon_presets", "autogluon_num_cpus",
        "autogluon_seed_policy", "autogluon_version", "model_artifact_cleanup",
    ]
    if completeness.empty:
        return pd.DataFrame(columns=columns)
    completeness = _with_protocol(completeness)
    fold_metrics = _with_protocol(fold_metrics) if not fold_metrics.empty else fold_metrics

    records: list[Dict[str, Any]] = []
    for _, row in completeness.iterrows():
        protocol = str(row.get("evaluation_protocol", "legacy_untracked"))
        mask = pd.Series([False] * len(fold_metrics))
        if not fold_metrics.empty:
            mask = (
                fold_metrics["split_id"].astype(str).eq(str(row.get("split_id")))
                & fold_metrics["evaluation_protocol"].astype(str).eq(protocol)
                & fold_metrics["descriptor"].astype(str).eq(str(row.get("descriptor")))
                & fold_metrics["model"].astype(str).eq(str(row.get("model")))
            )
        metadata_values: Dict[str, Any] = {}
        if not fold_metrics.empty and mask.any():
            for metadata_path in fold_metrics.loc[mask, "metadata_path"].dropna().astype(str).unique():
                try:
                    candidate = Path(metadata_path)
                    if not candidate.is_absolute():
                        candidate = layout.run_dir / metadata_path
                    payload = _read_json(candidate)
                except Exception:
                    continue
                for key in (
                    "autogluon_time_limit", "autogluon_presets", "autogluon_num_cpus",
                    "autogluon_seed_policy", "autogluon_version", "model_artifact_cleanup",
                ):
                    value = payload.get(key)
                    if value is not None and str(value) != "":
                        metadata_values.setdefault(key, value)
        is_complete = bool(row.get("is_complete", False))
        eligible = bool(is_complete and protocol == "manifest_outer_cv")
        reasons = []
        if protocol != "manifest_outer_cv":
            reasons.append("协议不是 manifest_outer_cv")
        if not is_complete:
            reasons.append(str(row.get("missing_or_excluded_reason", "折级结果不完整")) or "折级结果不完整")
        records.append({
            "split_id": row.get("split_id"),
            "descriptor": row.get("descriptor"),
            "model": row.get("model"),
            "evaluation_protocol": protocol,
            "expected_folds": row.get("expected_folds"),
            "valid_metric_folds": row.get("valid_metric_folds"),
            "is_complete": is_complete,
            "strict_rank_eligible": eligible,
            "strict_rank_exclusion_reason": "可进入 strict benchmark 比较/排名" if eligible else "; ".join(reasons),
            **metadata_values,
        })
    return pd.DataFrame.from_records(records, columns=columns).sort_values(["split_id", "descriptor", "model", "evaluation_protocol"])


def _protocol_alignment_table(
    config: Mapping[str, Any], split_manifest: pd.DataFrame
) -> pd.DataFrame:
    """Render auditable protocol facts without claiming numerical reproduction."""
    protocol = config.get("reproduction_protocol", {})
    if not isinstance(protocol, Mapping) or not protocol:
        return pd.DataFrame([{
            "protocol": "未声明论文协议",
            "status": "通用 benchmark；不可据此宣称论文流程对齐",
        }])
    grouping = config.get("grouping", {})
    cv = config.get("cv", {})
    feature_sets = config.get("feature_sets", [])
    seeds = sorted(pd.to_numeric(split_manifest.get("seed", pd.Series(dtype=float)), errors="coerce").dropna().astype(int).unique().tolist())
    return pd.DataFrame([{
        "protocol": protocol.get("name", "未命名"),
        "literature_doi": protocol.get("literature_doi", "未声明"),
        "split_strategy": grouping.get("strategy", "未声明"),
        "cv": json.dumps(cv, ensure_ascii=False, sort_keys=True),
        "manifest_seeds": ", ".join(str(seed) for seed in seeds),
        "source_row_index_recorded": "source_row_index" in split_manifest.columns,
        "feature_sets": json.dumps(feature_sets, ensure_ascii=False, sort_keys=True),
        "status": "流程参数证据；不等同于论文数值复现",
    }])


def _comparison_conclusions(frame: pd.DataFrame, dimension_label: str) -> list[str]:
    if frame.empty:
        return ["没有可比较的完整组合；这不是性能排名结论。"]
    lines = []
    for _, row in frame.head(30).iterrows():
        lines.append(
            "固定{0} `{1}`、指标 {2}（{3}）时，`{4}` 相对 `{5}` 的折级均值差为 {6}，"
            "95% CI [{7}, {8}]，Holm 校正 p={9}；结论：`{10}`。".format(
                dimension_label, row.get("fixed_value", "—"), row.get("metric", "—"),
                row.get("metric_direction", "—"), row.get("left", "—"), row.get("right", "—"),
                _format(row.get("effect_mean_difference")), _format(row.get("difference_ci_low")),
                _format(row.get("difference_ci_high")), _format(row.get("p_value_adjusted")),
                row.get("conclusion", "—"),
            )
        )
    return lines


def _state_summary(layout: BenchmarkOutputLayout) -> pd.DataFrame:
    state_path = layout.state / "tasks.sqlite"
    if not state_path.is_file():
        return pd.DataFrame([{"state_store": "not_created", "count": 0}])
    try:
        with sqlite3.connect(str(state_path)) as connection:
            return pd.read_sql_query("SELECT status AS state_store, COUNT(*) AS count FROM tasks GROUP BY status", connection)
    except sqlite3.Error as exc:
        return pd.DataFrame([{"state_store": "unreadable", "count": 0, "detail": str(exc)}])


def _disk_usage_bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _boxplot_with_label_compat(axis: Any, data: Sequence[Any], labels: Sequence[str]) -> Any:
    """Use the Matplotlib 3.9 keyword, with a narrow legacy fallback.

    Matplotlib renamed ``labels`` to ``tick_labels``.  The latter is preferred
    for current installs; an older supported environment raises a TypeError
    naming that exact keyword.  No other plotting TypeError is hidden.
    """
    try:
        return axis.boxplot(data, tick_labels=labels, showmeans=True)
    except TypeError as exc:
        if "tick_labels" not in str(exc):
            raise
        return axis.boxplot(data, labels=labels, showmeans=True)


def _write_figures(layout: BenchmarkOutputLayout, fold_metrics: pd.DataFrame) -> tuple[Path, ...]:
    """Generate stability/OOF figures from saved tables and shards only."""
    try:
        import matplotlib.pyplot as plt
    except ImportError as exc:  # pragma: no cover - environment dependency
        raise BenchmarkReportError("需要 matplotlib 才能生成 benchmark 稳定性图") from exc
    pictures_dir = layout.pictures
    pictures_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    if not fold_metrics.empty:
        labels = (fold_metrics["descriptor"].astype(str) + " × " + fold_metrics["model"].astype(str)).unique().tolist()
        figure, axes = plt.subplots(1, 3, figsize=(max(9, len(labels) * 1.6), 4.8), constrained_layout=True)
        for axis, metric in zip(axes, ("r2", "rmse", "mae")):
            data = [fold_metrics.loc[(fold_metrics["descriptor"].astype(str) + " × " + fold_metrics["model"].astype(str)) == label, metric].to_numpy() for label in labels]
            _boxplot_with_label_compat(axis, data, labels)
            axis.set_title(metric.upper() + " across folds")
            axis.tick_params(axis="x", rotation=45, labelsize=8)
        stability = pictures_dir / "fold_metric_stability.png"
        figure.savefig(stability, dpi=150)
        plt.close(figure)
        paths.append(stability)

    prediction_frames = []
    for path_text in fold_metrics.get("prediction_path", pd.Series(dtype=str)).dropna().unique():
        path = Path(str(path_text))
        if path.is_file():
            frame = pd.read_parquet(path)
            prediction_frames.append(frame[["descriptor", "model", "y_true", "y_pred"]])
    if prediction_frames:
        predictions = pd.concat(prediction_frames, ignore_index=True)
        figure, axes = plt.subplots(1, 2, figsize=(10, 4.5), constrained_layout=True)
        axes[0].scatter(predictions["y_true"], predictions["y_pred"], s=12, alpha=0.65)
        lower = float(min(predictions["y_true"].min(), predictions["y_pred"].min()))
        upper = float(max(predictions["y_true"].max(), predictions["y_pred"].max()))
        axes[0].plot([lower, upper], [lower, upper], "--", color="black", linewidth=1)
        axes[0].set(xlabel="y_true", ylabel="y_pred", title="Saved fold predictions")
        residuals = predictions["y_pred"] - predictions["y_true"]
        axes[1].hist(residuals, bins=min(30, max(5, int(np.sqrt(len(residuals))))), color="#2563eb", alpha=0.8)
        axes[1].axvline(0, color="black", linestyle="--", linewidth=1)
        axes[1].set(xlabel="y_pred - y_true", ylabel="count", title="Residual distribution")
        scatter = pictures_dir / "prediction_residuals.png"
        figure.savefig(scatter, dpi=150)
        plt.close(figure)
        paths.append(scatter)
    return tuple(paths)


def _write_time_figure(
    layout: BenchmarkOutputLayout,
    summary: pd.DataFrame,
    run_id: str,
    *,
    filename: str,
    title: str,
    label_for_row: Any,
    coverage_for_row: Any,
) -> Path:
    """Render one non-overlapping view of the auditable timing summaries."""
    try:
        import matplotlib.pyplot as plt
    except ImportError as exc:  # pragma: no cover - environment dependency
        raise BenchmarkReportError("需要 matplotlib 才能生成组合建模耗时柱状图") from exc

    cjk_font = _configure_chinese_matplotlib(plt)

    pictures_dir = layout.pictures
    pictures_dir.mkdir(parents=True, exist_ok=True)
    figure_path = pictures_dir / filename
    comparable_mask = summary["is_time_comparable"].fillna(False).astype(bool)
    comparable = summary.loc[comparable_mask].copy()
    noncomparable = summary.loc[~comparable_mask].copy()
    comparable = comparable.sort_values("total_model_time_s", ascending=False, kind="stable")
    display = pd.concat([comparable, noncomparable], ignore_index=True)
    max_total = float(comparable["total_model_time_s"].max()) if not comparable.empty else 0.0
    scale, cjk_unit, ascii_unit = chart_time_unit(max_total)
    height = max(3.8, 0.62 * max(1, len(display)) + 1.1)
    # Reserve a footer band for the run/CV comparability note.  Letting the
    # automatic layout use the full canvas makes that note collide with the
    # x-axis label on short smoke charts.
    figure, axis = plt.subplots(figsize=(10.5, height))

    if display.empty:
        axis.set_axis_off()
        axis.text(0.5, 0.5, "没有可用的组合级建模耗时记录", ha="center", va="center", color="#56657a")
    else:
        positions = np.arange(len(display))
        labels = [str(label_for_row(row)) for _, row in display.iterrows()]
        for position, (_, row) in zip(positions, display.iterrows()):
            if bool(row["is_time_comparable"]):
                train = float(row["total_train_time_s"]) * scale
                predict = float(row["total_predict_time_s"]) * scale
                total = float(row["total_model_time_s"])
                axis.barh(position, train, color="#2563eb", label="累计 CV 训练" if position == 0 else None)
                axis.barh(position, predict, left=train, color="#f59e0b", label="累计 CV 预测" if position == 0 else None)
                axis.annotate(
                    format_duration(total), xy=(total * scale, position), xytext=(5, 0), textcoords="offset points",
                    va="center", fontsize=8,
                )
            else:
                status = str(row.get("time_status", "时间不可比较"))
                detail = str(row.get("time_status_detail", "")).strip()
                completed = str(coverage_for_row(row))
                text = ("不可比较（{0}; {1}{2}）" if cjk_font else "Not comparable ({0}; {1}{2})").format(
                    completed, status, "; " + detail if detail else "",
                )
                axis.text(0.01, position, text, transform=axis.get_yaxis_transform(), va="center", color="#6b7280", fontsize=8)
        axis.set_xlim(0.0, max_total * scale * 1.20 if max_total > 0.0 else 1.0)
        axis.set_yticks(positions, labels)
        axis.invert_yaxis()
        axis.set_xlabel(
            f"累计 CV 建模时间（{cjk_unit}，训练 + 预测）"
            if cjk_font else f"Cumulative CV model time ({ascii_unit}, train + predict)"
        )
        ascii_titles = {
            "combination_modeling_time.png": "Descriptor x model: combination modeling time",
            "descriptor_modeling_time.png": "Descriptor: cumulative modeling time",
            "model_modeling_time.png": "Model: cumulative modeling time",
        }
        axis.set_title(title if cjk_font else ascii_titles.get(filename, "Modeling time"))
        axis.grid(axis="x", alpha=0.2)
        if not comparable.empty:
            axis.legend(loc="lower right")
    figure.text(
        0.01, 0.01,
        ("run_id={0}；仅可在相同硬件、线程设置与 CV 配置下横向比较。" if cjk_font
         else "run_id={0}; compare only under identical hardware, thread settings, and CV configuration.").format(run_id),
        fontsize=7, color="#56657a",
    )
    figure.subplots_adjust(left=0.14, right=0.98, top=0.90, bottom=0.16)
    figure.savefig(figure_path, dpi=160)
    plt.close(figure)
    return figure_path


def _write_combination_time_figure(layout: BenchmarkOutputLayout, summary: pd.DataFrame, run_id: str) -> Path:
    """Render the descriptor × model comparison chart."""
    return _write_time_figure(
        layout, summary, run_id,
        filename="combination_modeling_time.png",
        title="描述符 × 模型：组合级建模耗时",
        label_for_row=lambda row: "{0} × {1}".format(row["descriptor"], row["model"]),
        coverage_for_row=lambda row: "{0}/{1} folds".format(
            row.get("completed_folds", "—"), row.get("expected_folds", "—"),
        ),
    )


def _write_dimension_time_figure(
    layout: BenchmarkOutputLayout,
    summary: pd.DataFrame,
    run_id: str,
    dimension: str,
) -> Path:
    """Render descriptor or model totals from complete combination costs only."""
    if dimension == "descriptor":
        filename = "descriptor_modeling_time.png"
        title = "描述符：各模型组合累计建模耗时"
    elif dimension == "model":
        filename = "model_modeling_time.png"
        title = "建模方法：各描述符组合累计建模耗时"
    else:  # pragma: no cover - internal callers use the two fixed dimensions
        raise BenchmarkReportError("未知的耗时图维度：{0}".format(dimension))
    return _write_time_figure(
        layout, summary, run_id,
        filename=filename,
        title=title,
        label_for_row=lambda row: row["item"],
        coverage_for_row=lambda row: "{0}/{1} combinations".format(
            row.get("comparable_combinations", "—"), row.get("expected_combinations", "—"),
        ),
    )


def _sum_valid_fold_times(fold_metrics: pd.DataFrame, column: str) -> float:
    values = pd.to_numeric(fold_metrics.get(column, pd.Series(dtype=float)), errors="coerce").to_numpy(dtype=float)
    valid = np.isfinite(values) & (values >= 0.0)
    return float(np.sum(values[valid])) if valid.any() else 0.0


def _atomic_write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    # ``Path.write_text(newline=...)`` is only available in newer Python
    # releases; YONOD's supported Python 3.9 needs the explicit file handle.
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    temporary.replace(path)
    return path


def _strict_diagnostic_table(layout: BenchmarkOutputLayout, split_manifest: pd.DataFrame) -> pd.DataFrame:
    from yonod.diagnostics import diagnostic_table_row, read_diagnostic

    rows: list[dict[str, Any]] = []
    for path in sorted(layout.folds.glob("*.json")):
        metadata = _read_json(path)
        if not {"run_id", "descriptor", "model", "repeat", "fold"}.issubset(metadata):
            continue
        repeat, fold = int(metadata["repeat"]), int(metadata["fold"])
        record = read_diagnostic(layout.run_dir, metadata.get("diagnostic"), identity={
            "run_id": metadata["run_id"], "descriptor": metadata["descriptor"],
            "model": metadata["model"], "repeat": repeat, "fold": fold,
        })
        row = diagnostic_table_row(record, feature=str(metadata["descriptor"]),
                                   model=str(metadata["model"]), repeat=repeat, fold=fold)
        shard = layout.predictions / path.with_suffix(".parquet").name
        if shard.is_file():
            points = pd.read_parquet(shard)
            if not points.empty and {"sample_id", "y_true", "y_pred"}.issubset(points):
                residual = points["y_true"].to_numpy(dtype=float) - points["y_pred"].to_numpy(dtype=float)
                worst = int(np.argmax(np.abs(residual)))
                sample_id = str(points.iloc[worst]["sample_id"])
                row.update({"worst_sample_id": sample_id,
                            "worst_residual_y_true_minus_pred": float(residual[worst]),
                            "heldout_target_min": float(points["y_true"].min()),
                            "heldout_target_max": float(points["y_true"].max())})
                matching = split_manifest.loc[(split_manifest["repeat"] == repeat) &
                                              (split_manifest["fold"] == fold) &
                                              (split_manifest["role"] == "valid") &
                                              (split_manifest["sample_id"].astype(str) == sample_id)]
                if len(matching) == 1:
                    row["worst_group_id"] = str(matching.iloc[0]["group_id"])
                    if "source_row_index" in matching:
                        row["worst_source_row_index"] = int(matching.iloc[0]["source_row_index"])
                else:
                    row["trace_reason"] = "split manifest 的样本身份无法唯一关联"
        rows.append(row)
    return pd.DataFrame(rows)


def _strict_diagnostic_trace_tables(
    layout: BenchmarkOutputLayout, split_manifest: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Trace every saved heldout prediction to its declared split row and group."""
    samples: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    required = {"repeat", "fold", "role", "sample_id"}
    has_split = required <= set(split_manifest.columns)
    for path in sorted(layout.folds.glob("*.json")):
        metadata = _read_json(path)
        if not {"descriptor", "model", "repeat", "fold"} <= set(metadata):
            continue
        descriptor, model = str(metadata["descriptor"]), str(metadata["model"])
        repeat, fold = int(metadata["repeat"]), int(metadata["fold"])
        shard = layout.predictions / path.with_suffix(".parquet").name
        if not shard.is_file():
            groups.append({"feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                           "status": "unavailable", "reason": "外层预测分片缺失"})
            continue
        points = pd.read_parquet(shard)
        if not {"sample_id", "y_true", "y_pred"} <= set(points.columns) or points.empty:
            groups.append({"feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                           "status": "unavailable", "reason": "外层预测分片无有效行"})
            continue
        points = points.copy()
        points["sample_id"] = points["sample_id"].astype(str)
        if points["sample_id"].duplicated().any() or not has_split:
            reason = "外层预测 sample_id 重复" if has_split else "split manifest 缺少身份列"
            groups.append({"feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                           "status": "unavailable", "reason": reason})
            continue
        part = split_manifest.loc[(split_manifest["repeat"] == repeat) &
                                  (split_manifest["fold"] == fold)].copy()
        valid = part.loc[part["role"] == "valid"].copy()
        train = part.loc[part["role"] == "train"].copy()
        valid["sample_id"] = valid["sample_id"].astype(str)
        if valid["sample_id"].duplicated().any() or set(valid["sample_id"]) != set(points["sample_id"]):
            groups.append({"feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                           "status": "unavailable", "reason": "split manifest 与预测 sample_id 无法一对一关联"})
            continue
        if "group_id" in points.columns and "group_id" in valid.columns:
            shard_groups = points.set_index("sample_id")["group_id"].astype(str)
            manifest_groups = valid.set_index("sample_id").loc[shard_groups.index, "group_id"].astype(str)
            if not shard_groups.equals(manifest_groups):
                groups.append({"feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                               "status": "unavailable", "reason": "预测分片 group_id 与 split manifest 不一致"})
                continue
            points = points.drop(columns="group_id")
        detail = points.merge(valid, on="sample_id", validate="one_to_one", sort=False)
        detail["residual_y_true_minus_pred"] = detail["y_true"].astype(float) - detail["y_pred"].astype(float)
        detail["absolute_error"] = detail["residual_y_true_minus_pred"].abs()
        group_available = "group_id" in detail and detail["group_id"].notna().all()
        source_available = "source_row_index" in detail and detail["source_row_index"].notna().all()
        for row in detail.to_dict(orient="records"):
            samples.append({
                "feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                "sample_id": row["sample_id"], "y_true": float(row["y_true"]),
                "y_pred": float(row["y_pred"]),
                "residual_y_true_minus_pred": float(row["residual_y_true_minus_pred"]),
                "absolute_error": float(row["absolute_error"]),
                "group_id": str(row["group_id"]) if group_available else None,
                "source_row_index": int(row["source_row_index"]) if source_available else None,
                "trace_status": "complete" if group_available and source_available else "metadata_unavailable",
            })
        if not group_available:
            groups.append({"feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                           "status": "unavailable", "reason": "split manifest 缺少可用 group_id"})
            continue
        for group_id, subset in detail.groupby("group_id", sort=True, dropna=False):
            train_count = int((train["group_id"].astype(str) == str(group_id)).sum())
            worst = subset.loc[subset["absolute_error"].idxmax()]
            groups.append({
                "feature": descriptor, "model": model, "repeat": repeat, "fold": fold,
                "group_id": str(group_id), "group_kind": "component" if str(group_id).startswith("component:") else "opaque",
                "n_train": train_count, "n_heldout": len(subset),
                "target_min": float(subset["y_true"].min()), "target_max": float(subset["y_true"].max()),
                "mean_absolute_error": float(subset["absolute_error"].mean()),
                "max_absolute_error": float(subset["absolute_error"].max()),
                "worst_sample_id": str(worst["sample_id"]),
                "small_group": len(subset) < 2, "status": "complete",
                "reason": "少于 2 个留出样本，组误差不稳定" if len(subset) < 2 else "",
            })
    sample_columns = ("feature", "model", "repeat", "fold", "sample_id", "y_true", "y_pred",
                      "residual_y_true_minus_pred", "absolute_error", "group_id",
                      "source_row_index", "trace_status")
    group_columns = ("feature", "model", "repeat", "fold", "group_id", "group_kind",
                     "n_train", "n_heldout", "target_min", "target_max", "mean_absolute_error",
                     "max_absolute_error", "worst_sample_id", "small_group", "status", "reason")
    return pd.DataFrame(samples, columns=sample_columns), pd.DataFrame(groups, columns=group_columns)


def generate_benchmark_report(run_dir: Path | str) -> BenchmarkReportResult:
    """Rebuild benchmark HTML and Markdown reports without any model fitting."""
    root = Path(run_dir)
    layout = resolve_benchmark_output_layout(root)
    run_manifest = _read_json(layout.manifests / "run_manifest.json")
    if run_manifest.get("schema_version") == 3:
        from .. import smiles

        record = run_manifest.get("smiles_preprocessing")
        config = run_manifest.get("benchmark_config", {})
        if (not record or record != config.get("smiles_preprocessing")
                or smiles.digest(config) != run_manifest.get("config_hash")
                or smiles.digest(record.get("batch")) != record.get("batch_sha256")
                or smiles.digest(record.get("rules")) != record.get("rules_sha256")):
            raise BenchmarkReportError("严格运行清单的分子输入证据不完整或与配置摘要不一致")
        smiles.verify_audit(record, layout.descriptors / "docs")
    molecular_html, molecular_markdown = molecular_report(run_manifest)
    split_manifest = pd.read_parquet(layout.manifests / "split_manifest.parquet")
    tables = _load_tables(layout)
    tables.update(_load_or_rebuild_time_summaries(layout, tables))
    split_audit = _split_audit(split_manifest)
    performance = _performance_matrix(tables["combination_summary"], tables["completeness"])
    protocol_inventory = _model_protocol_inventory(layout, tables["fold_metrics"], tables["completeness"])
    state = _state_summary(layout)
    descriptor_status_path = layout.docs / "descriptor_status.csv"
    descriptor_status = (
        pd.read_csv(descriptor_status_path)
        if descriptor_status_path.is_file()
        else pd.DataFrame(columns=[
            "descriptor", "status", "stage", "artifact_path", "n_total",
            "n_valid", "feature_dim", "skipped_model_count", "reason",
        ])
    )
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_id = str(run_manifest.get("run_id", "—"))
    stability_figures = _write_figures(layout, tables["fold_metrics"])
    combination_time_figure = _write_combination_time_figure(layout, tables["combination_time_summary"], run_id)
    descriptor_time_figure = _write_dimension_time_figure(layout, tables["descriptor_time_summary"], run_id, "descriptor")
    model_time_figure = _write_dimension_time_figure(layout, tables["model_time_summary"], run_id, "model")
    time_figures = (combination_time_figure, descriptor_time_figure, model_time_figure)
    figures = stability_figures + time_figures
    config = run_manifest.get("benchmark_config", {})
    evaluation = {
        **config.get("cv", {}),
        "protocol": config.get("evaluation_protocol", "manifest_outer_cv"),
        "grouping": config.get("grouping", {}),
    }
    split_source = run_manifest.get("external_split_manifest", {}).get("source_path")
    if split_source:
        evaluation["split_manifest"] = split_source
    evaluation_table = pd.DataFrame(evaluation_rows({"evaluation": evaluation}), columns=["参数", "值"])
    hpo_report = _strict_hpo_report_rows(layout, config)
    diagnostic_table = _strict_diagnostic_table(layout, split_manifest)
    diagnostic_samples, diagnostic_groups = _strict_diagnostic_trace_tables(layout, split_manifest)
    traceability = pd.DataFrame([{
        "run_id": run_id, "code_git_commit": run_manifest.get("code_git_commit"),
        "dataset_path": run_manifest.get("dataset_path"), "grouping": json.dumps(config.get("grouping", {}), ensure_ascii=False),
        "cv": json.dumps(config.get("cv", {}), ensure_ascii=False),
        "derived_from": ", ".join(
            layout.artifact_reference(name) + "/" for name in ("manifests", "predictions", "folds", "metrics")
        ),
    }])
    protocol_alignment = _protocol_alignment_table(config, split_manifest)
    costs = pd.DataFrame([{
        "run_dir": str(root), "disk_bytes": _disk_usage_bytes(root),
        "all_valid_fold_cumulative_train_time_s": _sum_valid_fold_times(tables["fold_metrics"], "train_time_s"),
        "all_valid_fold_cumulative_predict_time_s": _sum_valid_fold_times(tables["fold_metrics"], "predict_time_s"),
        "all_valid_fold_cumulative_model_time_s": _sum_valid_fold_times(tables["fold_metrics"], "train_time_s") + _sum_valid_fold_times(tables["fold_metrics"], "predict_time_s"),
        "time_comparable_combinations": int(tables["combination_time_summary"]["is_time_comparable"].fillna(False).astype(bool).sum()),
        "time_noncomparable_combinations": int((~tables["combination_time_summary"]["is_time_comparable"].fillna(False).astype(bool)).sum()),
        "metric_exclusions": int(len(tables["metric_exclusions"])),
        "comparison_exclusions": int(len(tables["comparison_exclusions"])),
    }])
    model_conclusions = _comparison_conclusions(tables["model_comparisons"], "描述符")
    descriptor_conclusions = _comparison_conclusions(tables["descriptor_comparisons"], "模型")
    css = """
<style>body{font-family:Segoe UI,Arial,sans-serif;max-width:1280px;margin:auto;padding:24px;color:#172033;background:#f7f9fc}section{background:white;margin:16px 0;padding:18px;border-radius:8px;box-shadow:0 1px 3px #0002}h1{color:#123b66}h2{border-left:4px solid #2563eb;padding-left:9px}.data-table{border-collapse:collapse;width:100%;font-size:.85rem}.data-table th,.data-table td{border:1px solid #d9e1ec;padding:6px;text-align:left}.data-table th{background:#123b66;color:#fff}.note,.empty{color:#56657a}img{max-width:100%;border:1px solid #d9e1ec;border-radius:5px;margin:8px 0}code{word-break:break-all}</style>
"""
    def section(title: str, body: str) -> str:
        return "<section><h2>{0}</h2>{1}</section>".format(html.escape(title), body)
    def figure_html(path: Path, caption: str, note: str = "") -> str:
        # The HTML can be shared alone. Markdown still references the PNG files.
        image = _b64_png(path)
        if not image:
            raise BenchmarkReportError(f"无法嵌入 benchmark 图表：{path.name}")
        return "<figure><img src='data:image/png;base64,{0}' alt='{1}'/><figcaption>{1}{2}</figcaption></figure>".format(
            image, html.escape(caption), html.escape(note),
        )
    figures_html = "".join(figure_html(path, path.name) for path in stability_figures)

    def time_figure_html(path: Path, caption: str) -> str:
        return figure_html(path, caption, "（训练与预测堆叠）。")
    time_note_html = (
        "<p>累计建模耗时是该组合全部有效外部交叉验证折中的训练和预测耗时之和。"
        "表格按每项耗时选用单位。描述符特征化与 CLI 端到端墙钟时间不计入柱状图。"
        "柱状图统计完整且时间可比较的模型组合。描述符图和建模方法图用不同方式汇总同一组耗时。</p>"
    )
    time_section_html = (
        time_note_html
        + "<h3>描述符 × 建模方法组合</h3>" + _table_html(tables["combination_time_summary"])
        + time_figure_html(combination_time_figure, "组合级建模耗时柱状图")
        + "<h3>按描述符汇总</h3><p class='note'>每根柱为该描述符下所有完整且时间可比较模型组合的累计时间。</p>"
        + _table_html(tables["descriptor_time_summary"])
        + time_figure_html(descriptor_time_figure, "描述符累计建模耗时柱状图")
        + "<h3>按建模方法汇总</h3><p class='note'>每根柱为该建模方法在所有描述符下完整且时间可比较组合的累计时间。</p>"
        + _table_html(tables["model_time_summary"])
        + time_figure_html(model_time_figure, "建模方法累计建模耗时柱状图")
    )
    conclusion_html = "<ul>" + "".join("<li>{0}</li>".format(html.escape(line)) for line in model_conclusions + descriptor_conclusions) + "</ul>"
    html_content = """<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>YONOD Benchmark {run}</title>{css}</head><body>
<h1>YONOD 严谨模型比较报告</h1><p>生成时间：{now}；本报告只读取已保存 artefacts，不会重新训练模型。</p>
 {trace}{evaluation}{protocol}{descriptors}{split}{protocol_guard}{performance}{metric_explanation}{hpo}{diagnostics}{time}{figures}{statistics}{tukey}{costs}{limits}
</body></html>""".format(
        run=html.escape(run_id), css=css, now=html.escape(now),
        trace=section("实验可追溯性", _table_html(traceability)),
        evaluation=section("评估方法", _table_html(evaluation_table)),
        protocol=section(
            "论文协议对齐状态",
            "<p>此处记录特征、切分与随机种子的运行证据；即使参数匹配，仍需另行核对数据、RDKit/sklearn 版本与指标后才能讨论数值复现。</p>"
            + _table_html(protocol_alignment),
        ),
        descriptors=section(
            "描述符预计算状态",
            "<p>静态描述符使用特征缓存。OHE 在各自训练折内拟合。描述符计算失败会跳过对应的模型任务。</p>"
            + _table_html(descriptor_status),
        ),
        split=section("切分审计", _table_html(split_audit) + molecular_html),
        protocol_guard=section(
            "模型协议与严格排名守卫",
            "<p>strict benchmark 的比较/排名只纳入 <code>evaluation_protocol=manifest_outer_cv</code> 且 expected/valid fold 完整的组合；旧 <code>autogluon_internal_holdout</code> 只展示并明确排除。</p>"
            + _table_html(protocol_inventory),
        ),
        performance=section("性能矩阵与完成度",
            "<p>先计算各留出折的指标，再跨折汇总。" + population_sd_note(html=True) + "</p>"
            + _table_html(performance) + _table_html(tables["completeness"])),
        metric_explanation=section("指标怎么算", metric_explanation_html()),
        hpo=_section_hpo({"hpo_report": hpo_report}) if hpo_report is not None else "",
        diagnostics=section("训练与外层评估诊断",
            "<p>训练分数是已见样本上的拟合诊断；基线为每折 outer-train 标签均值。R² 差距为训练减外层，RMSE/MAE 差距为外层减训练。缺失状态不参与外层排名。</p>"
            + _table_html(diagnostic_table)
            + "<h3>全量外层留出样本与组追溯</h3><p>逐样本残差为 y_true − y_pred；组表保留全部组与折。少于 2 个留出样本的组不宜解释为稳定规律；opaque 组键不能推断反应类型。完整数据见 <a href='diagnostic_sample_trace.csv'>逐样本 CSV</a> 与 <a href='diagnostic_group_trace.csv'>逐组 CSV</a>。</p>"
            + _table_html(diagnostic_groups) + _table_html(diagnostic_samples)),
        time=section("建模耗时与成本对比", time_section_html),
        figures=section("预测与稳定性", figures_html or "<p class='empty'>没有可用预测图；请检查 fold_metrics 中的预测路径。</p>"),
        statistics=section("双维统计比较", conclusion_html + "<h3>固定描述符比较模型</h3>" + _table_html(tables["model_comparisons"]) + "<h3>固定模型比较描述符</h3>" + _table_html(tables["descriptor_comparisons"]) + "<h3>不可比较记录</h3>" + _table_html(tables["comparison_exclusions"])),
        tukey=section("Tukey HSD 多重比较", "<h3>模型维度</h3>" + _table_html(tables["model_tukey_hsd"]) + "<h3>描述符维度</h3>" + _table_html(tables["descriptor_tukey_hsd"])),
        costs=section("成本、任务状态与失败", _table_html(costs) + _table_html(state) + "<h3>预测/指标排除记录</h3>" + _table_html(tables["metric_exclusions"])),
        limits=section("统计限制", "<p>比较单位是 CV fold。交叉验证折并非完全独立，因此 p 值不是唯一证据；应结合折级差值、bootstrap CI、稳定性图和任务缺失情况解读。`no_significant_difference` 仅表示当前数据和统计功效下未检出充分证据，不代表两种方法完全相同。Tukey HSD 表基于 fold 值的多重比较，和配对 t 检验并列呈现，不能任选更有利的结果。</p>"),
    )
    markdown = [
        "# YONOD 严谨模型比较报告", "", "生成时间：`{0}`  ".format(now), "run_id：`{0}`".format(run_id),
        "", "> 本报告使用已保存的分子审计与 `{0}/`、`{1}/`、`{2}/` 和 `{3}/` 中的结果，不重新训练模型。".format(
            *(layout.artifact_reference(name) for name in ("manifests", "predictions", "folds", "metrics"))
        ), "",
        "## 实验可追溯性", "", _table_markdown(traceability), "",
        "## 评估方法", "", _table_markdown(evaluation_table), "", "## 论文协议对齐状态", "",
        "此处记录特征、切分与随机种子的运行证据；流程对齐不等同于论文数值复现，仍需核对数据和软件版本。", "",
        _table_markdown(protocol_alignment), "", "## 切分审计", "", _table_markdown(split_audit),
        "", molecular_markdown,
        "", "## 描述符预计算状态", "",
        "静态描述符使用特征缓存。OHE 在各自训练折内拟合。描述符计算失败会跳过对应的模型任务。", "",
        _table_markdown(descriptor_status),
        "", "## 模型协议与严格排名守卫", "",
        "strict benchmark 的比较/排名只纳入 `evaluation_protocol=manifest_outer_cv` 且 expected/valid fold 完整的组合；旧 `autogluon_internal_holdout` 只展示并明确排除。", "",
        _table_markdown(protocol_inventory),
        "", "## 性能矩阵与完成度", "", "先计算各留出折的指标，再跨折汇总。" + population_sd_note(),
        "", _table_markdown(performance), "", _table_markdown(tables["completeness"]),
        "", "## 指标怎么算", "", metric_explanation_markdown(),
        "", *_markdown_hpo({"hpo_report": hpo_report}),
        "", "## 训练与外层评估诊断", "",
        "训练分数是已见样本上的拟合诊断；基线为每折 outer-train 标签均值。R² 差距为训练减外层，RMSE/MAE 差距为外层减训练。缺失状态不参与外层排名。", "",
        _table_markdown(diagnostic_table), "",
        "### 全量外层留出样本与组追溯", "",
        "逐样本残差为 y_true − y_pred；组表保留全部组与折。少于 2 个留出样本的组不宜解释为稳定规律；opaque 组键不能推断反应类型。完整数据：[逐样本 CSV](diagnostic_sample_trace.csv)、[逐组 CSV](diagnostic_group_trace.csv)。", "",
        _table_markdown(diagnostic_groups), "", _table_markdown(diagnostic_samples), "",
        "", "## 建模耗时与成本对比", "",
        "累计建模耗时是该组合全部有效外部交叉验证折中的训练和预测耗时之和。表格按每项耗时选用单位。描述符特征化与 CLI 端到端墙钟时间不计入柱状图。柱状图统计完整且时间可比较的模型组合。描述符图和建模方法图用不同方式汇总同一组耗时。",
        "", "### 描述符 × 建模方法组合", "", _table_markdown(tables["combination_time_summary"]),
        "", "![组合级建模耗时柱状图]({0}/{1})".format(layout.picture_relative_to_report, combination_time_figure.name),
        "", "### 按描述符汇总", "", "每根柱为该描述符下所有完整且时间可比较模型组合的累计时间。",
        "", _table_markdown(tables["descriptor_time_summary"]),
        "", "![描述符累计建模耗时柱状图]({0}/{1})".format(layout.picture_relative_to_report, descriptor_time_figure.name),
        "", "### 按建模方法汇总", "", "每根柱为该建模方法在所有描述符下完整且时间可比较组合的累计时间。",
        "", _table_markdown(tables["model_time_summary"]),
        "", "![建模方法累计建模耗时柱状图]({0}/{1})".format(layout.picture_relative_to_report, model_time_figure.name),
        "", "## 预测与稳定性", "",
    ]
    markdown.extend([
        "![{0}]({1}/{0})".format(path.name, layout.picture_relative_to_report)
        for path in stability_figures
    ] or ["没有可用预测图。"])
    markdown += [
        "", "## 双维统计比较", "", "### 模型维度统计比较（固定描述符）", "", *["- " + line for line in model_conclusions], "", _table_markdown(tables["model_comparisons"]),
        "", "## 描述符维度统计比较（固定模型）", "", *["- " + line for line in descriptor_conclusions], "", _table_markdown(tables["descriptor_comparisons"]),
        "", "## Tukey HSD 多重比较", "", "### 模型维度", "", _table_markdown(tables["model_tukey_hsd"]), "", "### 描述符维度", "", _table_markdown(tables["descriptor_tukey_hsd"]),
        "", "## 成本、任务状态与失败", "", _table_markdown(costs), "", _table_markdown(state), "", _table_markdown(tables["metric_exclusions"]),
        "", "## 统计限制", "", "比较单位是 CV fold。折之间并非完全独立，p 值不是唯一证据；必须结合差值、bootstrap CI、稳定性图和缺失任务解读。`no_significant_difference` 不代表性能完全相同。Tukey HSD 与配对检验并列呈现，不可任选有利结果。", "",
    ]
    reports_dir = layout.report
    _atomic_write(reports_dir / "diagnostic_sample_trace.csv", diagnostic_samples.to_csv(index=False))
    _atomic_write(reports_dir / "diagnostic_group_trace.csv", diagnostic_groups.to_csv(index=False))
    return BenchmarkReportResult(
        html_path=_atomic_write(reports_dir / "benchmark_report.html", html_content),
        markdown_path=_atomic_write(reports_dir / "benchmark_report.md", "\n".join(markdown)),
        figures=figures,
    )
