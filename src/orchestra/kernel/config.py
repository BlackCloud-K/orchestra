"""Configuration loading, default creation, and model whitelist enforcement (QTA-07, NFR-20)."""

import fnmatch
import hashlib
import os
import sys
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path
from typing import cast

import yaml
from pydantic import BaseModel, ValidationError

from orchestra.schemas.common import FrozenModel, Vendor
from orchestra.schemas.config import GlobalConfig, LadderRung, ModelRef, RoutingConfig, VendorConfig
from orchestra.schemas.personal import AskDefaults

_CONFIG_FILES = ("config.yaml", "routing.yaml")


class ConfigIssue(FrozenModel):
    """One validation or syntax problem found while loading configuration (NFR-20)."""

    file: str
    path: str
    reason: str
    suggestion: str
    line: int | None = None

    def format_line(self) -> str:
        """Render this issue as a single human-readable line."""
        location = f"{self.file}:{self.line}" if self.line is not None else self.file
        return f"[{location}] {self.path}: {self.reason}. 建议: {self.suggestion}"


class ConfigError(Exception):
    """Raised when configuration files are missing, malformed, or violate policy."""

    def __init__(self, issues: Sequence[ConfigIssue]) -> None:
        self.issues: tuple[ConfigIssue, ...] = tuple(issues)
        summary = "\n".join(f"  - {issue.format_line()}" for issue in self.issues)
        super().__init__(f"配置校验失败 (共 {len(self.issues)} 项问题):\n{summary}")


class LoadedConfigs(FrozenModel):
    """Validated global and routing configurations."""

    global_config: GlobalConfig
    routing: RoutingConfig


def default_config_dir() -> Path:
    """Return the per-user Orchestra config directory (architecture.md 4.1)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "Orchestra"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    root = Path(xdg) if xdg else Path.home() / ".config"
    return root / "orchestra"


def project_hash(project: Path) -> str:
    """Stable 16-char hex hash of the resolved project root path."""
    resolved = str(project.resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


def kernel_info_path(config_dir: Path, project: Path) -> Path:
    """Per-project kernel info file under ``<config_dir>/kernels/<hash>.json`` (CON-11)."""
    return config_dir / "kernels" / f"{project_hash(project)}.json"


PERSONAL_DIR_NAME = "personal"


def personal_state_dir(config_dir: Path | None = None) -> Path:
    """The personal kernel's state directory (COOP-10): ``<config_dir>/personal``.

    Its token, ``kernel.json``, logs and event log live here and nowhere under
    ``<config_dir>/kernels/``, so the personal kernel never takes part in the project clients'
    "the only running kernel" inference.
    """
    return (config_dir if config_dir is not None else default_config_dir()) / PERSONAL_DIR_NAME


ASK_DEFAULTS_FILE = "ask-defaults.json"
"""The per-vendor default models of personal requests (COOP-19), in the personal state dir."""


class AskDefaultsError(Exception):
    """``ask-defaults.json`` cannot be read or written; the text says why and what to do."""

    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


def ask_defaults_path(state_dir: Path) -> Path:
    """``<state_dir>/ask-defaults.json``."""
    return state_dir / ASK_DEFAULTS_FILE


def load_ask_defaults(state_dir: Path) -> AskDefaults:
    """The saved default models; none saved yet is an empty :class:`AskDefaults`."""
    path = ask_defaults_path(state_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return AskDefaults()
    except OSError as exc:
        raise AskDefaultsError(
            f"无法读取默认型号文件 {path}: {exc}", "检查该文件的权限后重试"
        ) from exc
    try:
        return AskDefaults.model_validate_json(text)
    except ValidationError as exc:
        raise AskDefaultsError(
            f"默认型号文件 {path} 格式不对: {exc.errors()[0]['msg']}",
            "删除该文件, 再用 `orchestra models set-default` 重新设置",
        ) from exc


def save_ask_defaults(state_dir: Path, defaults: AskDefaults) -> Path:
    """Write ``defaults`` atomically (a whole new file, then a rename)."""
    path = ask_defaults_path(state_dir)
    tmp = path.with_name(path.name + ".tmp")
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(defaults.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
        tmp.replace(path)
    except OSError as exc:
        raise AskDefaultsError(
            f"无法写入默认型号文件 {path}: {exc}", "检查个人状态目录是否可写后重试"
        ) from exc
    return path


PROJECT_ENV = "ORCHESTRA_PROJECT"
"""Set by the kernel in a work order's session: the project that issued the work order, so
``orchestra job start`` and the like find the right kernel from a worktree outside the project."""


def find_cwd_project(start: Path | None = None) -> Path | None:
    """Walk upward from ``start`` (default: cwd) to find a directory containing ``.orchestra``."""
    cur = (start if start is not None else Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".orchestra").is_dir():
            return candidate
    return None


def ensure_default_configs(config_dir: Path) -> list[Path]:
    """Write default ``config.yaml`` / ``routing.yaml`` when missing; never overwrite existing."""
    config_dir.mkdir(parents=True, exist_ok=True)
    defaults_root = files("orchestra.defaults")
    created: list[Path] = []
    for name in _CONFIG_FILES:
        target = config_dir / name
        if target.exists():
            continue
        content = defaults_root.joinpath(name).read_text(encoding="utf-8")
        target.write_text(content, encoding="utf-8", newline="\n")
        created.append(target)
    return created


def load_configs(config_dir: Path | None = None) -> LoadedConfigs:
    """Load and validate ``config.yaml`` and ``routing.yaml`` from ``config_dir``.

    Collects all syntax, schema, and whitelist issues before raising :class:`ConfigError`.
    """
    target_dir = config_dir if config_dir is not None else default_config_dir()
    issues: list[ConfigIssue] = []

    raw_global = _load_yaml_mapping(target_dir / "config.yaml", "config.yaml", issues)
    raw_routing = _load_yaml_mapping(target_dir / "routing.yaml", "routing.yaml", issues)

    global_cfg = (
        _validate_schema(GlobalConfig, raw_global, "config.yaml", issues)
        if raw_global is not None
        else None
    )
    routing_cfg = (
        _validate_schema(RoutingConfig, raw_routing, "routing.yaml", issues)
        if raw_routing is not None
        else None
    )

    if global_cfg is not None:
        valid_models = _check_vendors_and_limits(global_cfg, issues)
        _check_chat(global_cfg, issues)
        if routing_cfg is not None:
            _check_routing(global_cfg, routing_cfg, valid_models, issues)
    elif routing_cfg is not None:
        _check_routing_percentages(routing_cfg, issues)

    if issues or global_cfg is None or routing_cfg is None:
        raise ConfigError(issues)

    return LoadedConfigs(global_config=global_cfg, routing=routing_cfg)


def validate_configs(global_cfg: GlobalConfig, routing_cfg: RoutingConfig) -> list[ConfigIssue]:
    """Run all cross-field and whitelist checks on already-parsed config models."""
    issues: list[ConfigIssue] = []
    valid_models = _check_vendors_and_limits(global_cfg, issues)
    _check_routing(global_cfg, routing_cfg, valid_models, issues)
    _check_chat(global_cfg, issues)
    return issues


def allowed_models(vcfg: VendorConfig) -> tuple[str, ...]:
    """The model aliases a vendor block lets a user choose: the configured ones that the user's
    own ``deny`` and ``allow_only`` lines leave in. No model is banned by the kernel and the
    tier ceiling does not limit a choice made by hand (T-076); cautious models are listed (the
    router never picks them by itself)."""
    deny_patterns = tuple(p.lower() for p in vcfg.deny)
    found: list[str] = []
    for alias, entry in vcfg.models.items():
        lower_id = entry.id.lower()
        if any(fnmatch.fnmatchcase(lower_id, p) for p in deny_patterns):
            continue
        if vcfg.allow_only is not None and alias not in vcfg.allow_only:
            continue
        found.append(alias)
    return tuple(found)


# ---------------------------------------------------------------------------- internal helpers


def _load_yaml_mapping(path: Path, filename: str, issues: list[ConfigIssue]) -> object | None:
    if not path.is_file():
        issues.append(
            ConfigIssue(
                file=filename,
                path="<file>",
                reason=f"配置文件不存在: {path}",
                suggestion=f"请创建 {path}, 或先写入默认配置.",
            )
        )
        return None
    try:
        text = path.read_text(encoding="utf-8")
        data: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        line: int | None = None
        if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
            line = exc.problem_mark.line + 1
        issues.append(
            ConfigIssue(
                file=filename,
                line=line,
                path="<yaml>",
                reason=f"YAML 语法错误: {exc}",
                suggestion="请检查该行附近的缩进, 冒号和引号.",
            )
        )
        return None
    if not isinstance(data, dict):
        issues.append(
            ConfigIssue(
                file=filename,
                path="<root>",
                reason="配置文件根节点必须是 YAML 映射 (键值对)",
                suggestion=f"请确保 {filename} 顶层为有效的 YAML 对象.",
            )
        )
        return None
    return cast("dict[str, object]", data)


def _validate_schema[ModelT: BaseModel](
    model_cls: type[ModelT],
    data: object,
    filename: str,
    issues: list[ConfigIssue],
) -> ModelT | None:
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(part) for part in err["loc"]) or "<root>"
            issues.append(
                ConfigIssue(
                    file=filename,
                    path=loc,
                    reason=err["msg"],
                    suggestion=f"请检查 {filename} 中 {loc} 的字段名, 取值或类型.",
                )
            )
        return None


def _check_vendors_and_limits(
    global_cfg: GlobalConfig, issues: list[ConfigIssue]
) -> set[tuple[Vendor, str]]:
    valid_models: set[tuple[Vendor, str]] = set()
    for vendor in Vendor:
        if vendor not in global_cfg.vendors:
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"vendors.{vendor.value}",
                    reason=f"缺少厂商 {vendor.value!r} 的配置",
                    suggestion=f"在 vendors 下补充 {vendor.value} 配置块.",
                )
            )
            continue
        _check_one_vendor(vendor, global_cfg.vendors[vendor], valid_models, issues)

    _check_limits(global_cfg, issues)
    return valid_models


def _check_one_vendor(
    vendor: Vendor,
    vcfg: VendorConfig,
    valid_models: set[tuple[Vendor, str]],
    issues: list[ConfigIssue],
) -> None:
    deny_patterns = tuple(p.lower() for p in vcfg.deny)
    for alias, entry in vcfg.models.items():
        model_ok = True
        lower_id = entry.id.lower()

        # The kernel bans no model (12-11): a model is valid unless the user's own ``deny`` or
        # ``allow_only`` lines say otherwise. Cautious models are handled by the router.
        if any(fnmatch.fnmatchcase(lower_id, pat) for pat in deny_patterns):
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"vendors.{vendor.value}.models.{alias}.id",
                    reason=f"模型 id {entry.id!r} 命中了 deny 规则",
                    suggestion="移除该模型, 或从 deny 中删掉对应规则.",
                )
            )
            model_ok = False
        if vcfg.allow_only is not None and alias not in vcfg.allow_only:
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"vendors.{vendor.value}.models.{alias}",
                    reason=f"模型别名 {alias!r} 不在 allow_only 白名单 {list(vcfg.allow_only)} 中",
                    suggestion=f"移除 {alias!r} 或将其加入 allow_only.",
                )
            )
            model_ok = False

        if model_ok:
            valid_models.add((vendor, alias))

    # Rule 3: ceiling must be a configured model alias, and no model may exceed its tier.
    if vcfg.ceiling is not None:
        if vcfg.ceiling not in vcfg.models:
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"vendors.{vendor.value}.ceiling",
                    reason=f"上限模型 {vcfg.ceiling!r} 未在 vendors.{vendor.value}.models 中配置",
                    suggestion=f"将 ceiling 设为 {vendor.value}.models 中的已配置别名.",
                )
            )
        else:
            ceiling_tier = vcfg.models[vcfg.ceiling].tier
            for alias, entry in vcfg.models.items():
                if entry.tier > ceiling_tier:
                    issues.append(
                        ConfigIssue(
                            file="config.yaml",
                            path=f"vendors.{vendor.value}.models.{alias}.tier",
                            reason=(
                                f"模型 {alias!r} 的 tier ({entry.tier}) 高于上限 "
                                f"{vcfg.ceiling!r} 的 tier ({ceiling_tier})"
                            ),
                            suggestion=(
                                f"降低 {alias!r} 的 tier 至不超过 {ceiling_tier}, 或移除该模型."
                            ),
                        )
                    )


def _check_chat(global_cfg: GlobalConfig, issues: list[ConfigIssue]) -> None:
    """The brains' starting model and effort must be on their vendor's whitelist (CON-06)."""
    chat = global_cfg.chat
    for name, vendor, default in (
        ("claude", Vendor.CLAUDE, chat.claude),
        ("gemini", Vendor.AGY, chat.gemini),
        ("codex", Vendor.CODEX, chat.codex),
    ):
        vcfg = global_cfg.vendors.get(vendor)
        if vcfg is None:
            continue  # reported by the vendor checks
        allowed = allowed_models(vcfg)
        ids = {alias: vcfg.models[alias].id for alias in allowed}
        if default.model not in allowed and default.model not in ids.values():
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"chat.{name}.model",
                    reason=(
                        f"模型 {default.model!r} 不在 vendors.{vendor.value} 的可选范围 "
                        f"{list(allowed)} 内"
                    ),
                    suggestion=f"把 chat.{name}.model 改成 {list(allowed)} 中的一个.",
                )
            )
        if default.effort not in vcfg.efforts:
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"chat.{name}.effort",
                    reason=(
                        f"强度 {default.effort!r} 不在 vendors.{vendor.value}.efforts "
                        f"{list(vcfg.efforts)} 内"
                    ),
                    suggestion=f"把 chat.{name}.effort 改成 {list(vcfg.efforts)} 中的一个.",
                )
            )


def _check_limits(global_cfg: GlobalConfig, issues: list[ConfigIssue]) -> None:
    # Rule 5: per-vendor concurrency <= total; percentages in [0, 100].
    total = global_cfg.concurrency.total
    for vendor_key in ("codex", "claude", "agy"):
        val = int(getattr(global_cfg.concurrency, vendor_key))
        if val > total:
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"concurrency.{vendor_key}",
                    reason=f"{vendor_key} 并发上限 ({val}) 超过了 total ({total})",
                    suggestion=(
                        f"将 concurrency.{vendor_key} 设为 <= {total}, 或提高 concurrency.total."
                    ),
                )
            )

    for field in ("weekly", "five_hour"):
        pct = float(getattr(global_cfg.reserve_pct, field))
        if not 0 <= pct <= 100:
            issues.append(
                ConfigIssue(
                    file="config.yaml",
                    path=f"reserve_pct.{field}",
                    reason=f"余量百分比 {pct} 超出 0-100 范围",
                    suggestion=f"将 reserve_pct.{field} 调整为 0 到 100 之间的数值.",
                )
            )

    if not 0 <= global_cfg.night.budget_pct <= 100:
        issues.append(
            ConfigIssue(
                file="config.yaml",
                path="night.budget_pct",
                reason=f"夜间预算百分比 {global_cfg.night.budget_pct} 超出 0-100 范围",
                suggestion="将 night.budget_pct 调整为 0 到 100 之间的数值.",
            )
        )


def _check_routing_percentages(routing_cfg: RoutingConfig, issues: list[ConfigIssue]) -> None:
    if not 0 <= routing_cfg.exploration_pct <= 100:
        issues.append(
            ConfigIssue(
                file="routing.yaml",
                path="exploration_pct",
                reason=f"探索比例 {routing_cfg.exploration_pct} 超出 0-100 范围",
                suggestion="将 exploration_pct 调整为 0 到 100 之间的数值.",
            )
        )


def _check_routing(
    global_cfg: GlobalConfig,
    routing_cfg: RoutingConfig,
    valid_models: set[tuple[Vendor, str]],
    issues: list[ConfigIssue],
) -> None:
    _check_routing_percentages(routing_cfg, issues)

    # Rule 4: all role references must point to configured, whitelisted models.
    role_refs: list[tuple[str, str]] = [
        ("roles.execute.primary", routing_cfg.roles.execute.primary),
        *[
            (f"roles.execute.fallback[{i}]", ref)
            for i, ref in enumerate(routing_cfg.roles.execute.fallback)
        ],
        ("roles.research.primary", routing_cfg.roles.research.primary),
        *[
            (f"roles.research.fallback[{i}]", ref)
            for i, ref in enumerate(routing_cfg.roles.research.fallback)
        ],
        *[
            (f"roles.review.candidates[{i}]", ref)
            for i, ref in enumerate(routing_cfg.roles.review.candidates)
        ],
        ("roles.plan.primary", routing_cfg.roles.plan.primary),
    ]
    for path, raw_ref in role_refs:
        _check_model_ref(raw_ref, path, global_cfg, valid_models, issues)

    # Rule 4: ladder rungs must reference valid model+effort and never decrease in tier/effort.
    for vendor, rungs in routing_cfg.ladders.items():
        if vendor not in global_cfg.vendors:
            issues.append(
                ConfigIssue(
                    file="routing.yaml",
                    path=f"ladders.{vendor.value}",
                    reason=f"厂商 {vendor.value!r} 未在 config.yaml 中配置",
                    suggestion=f"在 config.yaml 的 vendors 中配置 {vendor.value}, 或移除该 ladder.",
                )
            )
            continue
        _check_vendor_ladder(vendor, rungs, global_cfg.vendors[vendor], valid_models, issues)


def _check_model_ref(
    raw_ref: str,
    path: str,
    global_cfg: GlobalConfig,
    valid_models: set[tuple[Vendor, str]],
    issues: list[ConfigIssue],
) -> None:
    try:
        ref = ModelRef.parse(raw_ref)
    except ValueError as exc:
        issues.append(
            ConfigIssue(
                file="routing.yaml",
                path=path,
                reason=f"无效的模型引用 {raw_ref!r}: {exc}",
                suggestion="使用 '<vendor>/<model>' 格式, 且 vendor 为 claude, codex 或 agy.",
            )
        )
        return

    vcfg = global_cfg.vendors.get(ref.vendor)
    if vcfg is None or ref.model not in vcfg.models:
        issues.append(
            ConfigIssue(
                file="routing.yaml",
                path=path,
                reason=f"模型引用 {raw_ref!r} 未在 config.yaml 中配置",
                suggestion=(
                    f"在 config.yaml 的 vendors.{ref.vendor.value}.models 中定义 {ref.model!r}, "
                    "或改用已配置模型."
                ),
            )
        )
    elif (ref.vendor, ref.model) not in valid_models:
        issues.append(
            ConfigIssue(
                file="routing.yaml",
                path=path,
                reason=f"模型引用 {raw_ref!r} 指向未通过白名单校验的模型",
                suggestion="更换为通过白名单校验的模型.",
            )
        )


def _check_vendor_ladder(
    vendor: Vendor,
    rungs: tuple[str, ...],
    vcfg: VendorConfig,
    valid_models: set[tuple[Vendor, str]],
    issues: list[ConfigIssue],
) -> None:
    prev_rank: tuple[int, int] | None = None
    for idx, raw_rung in enumerate(rungs):
        path = f"ladders.{vendor.value}[{idx}]"
        try:
            rung = LadderRung.parse(raw_rung)
        except ValueError as exc:
            issues.append(
                ConfigIssue(
                    file="routing.yaml",
                    path=path,
                    reason=f"无效的阶梯条目 {raw_rung!r}: {exc}",
                    suggestion="使用 '<model>/<effort>' 格式.",
                )
            )
            continue

        entry = vcfg.models.get(rung.model)
        if entry is None:
            issues.append(
                ConfigIssue(
                    file="routing.yaml",
                    path=path,
                    reason=f"阶梯条目 {raw_rung!r} 中的模型 {rung.model!r} 未在 config.yaml 中配置",
                    suggestion=(
                        f"在 config.yaml 的 vendors.{vendor.value}.models 中配置 {rung.model!r}, "
                        "或更换模型."
                    ),
                )
            )
            continue
        if (vendor, rung.model) not in valid_models:
            issues.append(
                ConfigIssue(
                    file="routing.yaml",
                    path=path,
                    reason=f"阶梯条目 {raw_rung!r} 使用了未通过白名单校验的模型",
                    suggestion="更换为通过白名单校验的模型.",
                )
            )
            continue
        if rung.effort not in vcfg.efforts:
            issues.append(
                ConfigIssue(
                    file="routing.yaml",
                    path=path,
                    reason=(
                        f"思考强度 {rung.effort!r} 不在 {vendor.value} 允许的 efforts "
                        f"{list(vcfg.efforts)} 中"
                    ),
                    suggestion=f"将强度改为 {list(vcfg.efforts)} 之一.",
                )
            )
            continue

        rank = (entry.tier, vcfg.efforts.index(rung.effort))
        if prev_rank is not None and rank < prev_rank:
            issues.append(
                ConfigIssue(
                    file="routing.yaml",
                    path=path,
                    reason=f"阶梯条目 {raw_rung!r} 的档位低于前一项, ladder 必须从低到高不下降",
                    suggestion="调整阶梯顺序, 确保模型 tier 与思考强度从低到高排列.",
                )
            )
        prev_rank = rank
