"""JSON Schema registry and deterministic exporter (NFR-19)."""

import json
from pathlib import Path

from pydantic import BaseModel

from orchestra.schemas.api import ApiError, KernelInfo, Receipt, StatusView, TaskDetail
from orchestra.schemas.checks import CheckSpec, ChecksReport
from orchestra.schemas.config import GlobalConfig, ProjectConfig, RoutingConfig
from orchestra.schemas.decision import DecisionRecord
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.mission import MissionSpec
from orchestra.schemas.report import WorkerReport
from orchestra.schemas.spec import TaskSpec

SCHEMA_REGISTRY: dict[str, type[BaseModel]] = {
    "api_error": ApiError,
    "check_spec": CheckSpec,
    "checks_report": ChecksReport,
    "decision_record": DecisionRecord,
    "event": Event,
    "event_draft": EventDraft,
    "global_config": GlobalConfig,
    "kernel_info": KernelInfo,
    "mission_spec": MissionSpec,
    "project_config": ProjectConfig,
    "receipt": Receipt,
    "routing_config": RoutingConfig,
    "status_view": StatusView,
    "task_detail": TaskDetail,
    "task_spec": TaskSpec,
    "worker_report": WorkerReport,
}
"""Public contract models exported as JSON Schema files."""


def export_schemas(output_dir: Path) -> list[Path]:
    """Write ``<name>.schema.json`` for every registered model into ``output_dir``.

    Output is deterministic: sorted keys, UTF-8 encoding, LF line endings, trailing newline.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, model_cls in sorted(SCHEMA_REGISTRY.items()):
        schema = model_cls.model_json_schema()
        content = json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        target = output_dir / f"{name}.schema.json"
        target.write_text(content, encoding="utf-8", newline="\n")
        written.append(target)
    return written
