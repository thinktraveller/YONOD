"""Run a saved schema-2 prediction configuration against a new CSV."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Predict new samples using the saved models selected by a schema-2 prediction YAML.",
    )
    parser.add_argument("--config", type=Path, help="saved prediction YAML")
    arguments = parser.parse_args(argv)
    try:
        config_path = arguments.config
        if config_path is None:
            print("YONOD 预测入口。请使用 generate_yaml_config.py 准备模板与预测 YAML。")
            supplied = input("请输入已保存的预测 YAML 路径: ").strip()
            if not supplied:
                raise ValueError("请提供已保存的 .yaml 或 .yml 配置路径")
            config_path = Path(supplied)

        from yonod.config.loader import load_prediction_config

        config = load_prediction_config(config_path)

        from yonod.pipeline.prediction_output import prediction_destination, publish_prediction
        from yonod.pipeline.prediction_service import predict_rows

        prediction_destination(config)
        result = predict_rows(config)
        published = publish_prediction(config, result)
        print(f"[predict] status=complete rows={len(result.table)} strategy={result.strategy} output={published}")
        return 0
    except KeyboardInterrupt:
        print("\n[error] 预测运行已中断。", file=sys.stderr)
        return 130
    except (EOFError, ImportError, OSError, ValueError) as exc:
        print(f"[error] 预测运行失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
