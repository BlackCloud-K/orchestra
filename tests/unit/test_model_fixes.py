"""Fixes after the model trial (T-077): the packaged models stay choosable, a pinned name is
checked against the real model list, a work order can name the thinking effort, the brain bar
redraws after a choice and the checklist fold is remembered."""

import shutil
import subprocess
from pathlib import Path

import pytest
from test_cautious_models import dispatch
from test_model_directory import AGY_TEXT, CODEX_TEXT, runner_of

from effects_support import load_policy
from orchestra.kernel.cautious import auto_ladder, resolve_submission
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.schemas.common import Vendor
from orchestra.schemas.spec import RoutingHint

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")
WORDS = "the user asked for Astra"


@pytest.fixture
def configs(tmp_path: Path) -> LoadedConfigs:
    return load_policy(tmp_path / "config")


def without_fable(configs: LoadedConfigs) -> LoadedConfigs:
    """A configuration written before ``fable`` was added to the package's defaults."""
    vendors = dict(configs.global_config.vendors)
    claude = vendors[Vendor.CLAUDE]
    models = {a: e for a, e in claude.models.items() if a != "fable"}
    vendors[Vendor.CLAUDE] = claude.model_copy(update={"models": models})
    return configs.model_copy(
        update={"global_config": configs.global_config.model_copy(update={"vendors": vendors})}
    )


async def read_directory(configs: LoadedConfigs) -> ModelDirectory:
    directory = ModelDirectory(
        configs.global_config, runner_of({Vendor.CODEX: CODEX_TEXT, Vendor.AGY: AGY_TEXT})
    )
    await directory.refresh()
    return directory


# ---------------------------------------------------------------------------- 3. packaged models


def test_a_model_the_package_names_is_listed_though_the_user_config_lacks_it(
    configs: LoadedConfigs,
) -> None:
    old = without_fable(configs)
    assert "fable" not in old.global_config.vendors[Vendor.CLAUDE].models
    directory = ModelDirectory(old.global_config)
    keys = [m.key for m in directory.listing(Vendor.CLAUDE).models]
    assert keys == ["opus", "sonnet", "haiku", "fable"]
    assert directory.option(Vendor.CLAUDE, "fable") is not None
    assert [m.key for m in directory.listing(Vendor.CLAUDE).models if m.cautious] == ["fable"]
    # the user's file is not touched and the router never gets the model
    assert "fable" not in old.global_config.vendors[Vendor.CLAUDE].models
    ladder = old.routing.ladders[Vendor.CLAUDE]
    assert auto_ladder(ladder, old, Vendor.CLAUDE) == ladder
    assert all("fable" not in rung for rung in ladder)


def test_the_user_entry_wins_when_both_name_a_model(configs: LoadedConfigs) -> None:
    vendors = dict(configs.global_config.vendors)
    claude = vendors[Vendor.CLAUDE]
    mine = claude.models["fable"].model_copy(update={"id": "my-fable"})
    vendors[Vendor.CLAUDE] = claude.model_copy(update={"models": {**claude.models, "fable": mine}})
    tuned = configs.global_config.model_copy(update={"vendors": vendors})
    option = ModelDirectory(tuned).option(Vendor.CLAUDE, "fable")
    assert option is not None and option.id == "my-fable"


def test_a_user_allow_only_list_also_limits_the_packaged_models(configs: LoadedConfigs) -> None:
    vendors = dict(configs.global_config.vendors)
    claude = vendors[Vendor.CLAUDE]
    vendors[Vendor.CLAUDE] = claude.model_copy(update={"allow_only": ("opus",)})
    tuned = configs.global_config.model_copy(update={"vendors": vendors})
    keys = [m.key for m in ModelDirectory(tuned).listing(Vendor.CLAUDE).models]
    assert keys == ["opus"]


# ---------------------------------------------------------------------------- 4. pinned names


async def test_a_wrong_name_is_refused_with_the_models_the_cli_lists(
    configs: LoadedConfigs,
) -> None:
    directory = await read_directory(configs)
    for name in ("6.2sol", "Astra6.3"):
        verdict = resolve_submission(
            RoutingHint(pin_vendor=Vendor.CODEX, pin_model=name), configs, directory
        )
        assert isinstance(verdict, str)
        assert f"{name!r} is not in codex's model list" in verdict
        assert "gpt-6.2-sol" in verdict and "gpt-6.2-astra (cautious)" in verdict


async def test_a_display_name_is_stored_as_the_id_with_its_vendor_and_default_effort(
    configs: LoadedConfigs,
) -> None:
    directory = await read_directory(configs)
    mixed = resolve_submission(RoutingHint(pin_model="gpt-6.2 SOL"), configs, directory)
    assert isinstance(mixed, RoutingHint) and mixed.pin_model == "gpt-6.2-sol"  # ignoring case
    for name, effort in (("GPT-6.2 Sol", "medium"), ("gpt-6-luna", "low"), ("codex/Luna", "low")):
        stored = resolve_submission(RoutingHint(pin_model=name), configs, directory)
        assert isinstance(stored, RoutingHint), (name, stored)
        assert stored.pin_vendor is Vendor.CODEX and stored.effort == effort
    sol = resolve_submission(RoutingHint(pin_model="GPT-6.2 Sol"), configs, directory)
    assert isinstance(sol, RoutingHint) and sol.pin_model == "gpt-6.2-sol"
    (sent,) = dispatch(configs, sol)
    assert (sent.vendor, sent.model, sent.effort) == (Vendor.CODEX, "gpt-6.2-sol", "medium")


async def test_a_model_only_the_cli_lists_is_dispatched_on_its_id_after_the_check(
    configs: LoadedConfigs,
) -> None:
    directory = await read_directory(configs)
    plain = RoutingHint(pin_vendor=Vendor.AGY, pin_model="Gemini 4 Neon")
    stored = resolve_submission(plain, configs, directory)
    assert isinstance(stored, RoutingHint) and stored.pin_model == "gemini-4-neon"
    (sent,) = dispatch(configs, stored)
    assert sent.model == "gemini-4-neon" and "model_list_unchecked" in sent.reason
    # the scheduler told the list was read: no such note
    from test_cautious_models import ready_state, spec_of  # noqa: PLC0415

    from orchestra.kernel.scheduler import schedule  # noqa: PLC0415

    drafts = schedule(ready_state(spec_of(stored)), configs, models=directory)
    assert "model_list_unchecked" not in str(drafts[0].payload["reason"])


async def test_a_cautious_model_still_needs_the_users_words(configs: LoadedConfigs) -> None:
    directory = await read_directory(configs)
    bare = RoutingHint(pin_model="GPT-6.2 Astra")
    verdict = resolve_submission(bare, configs, directory)
    assert isinstance(verdict, str) and "is a cautious model" in verdict
    ok = resolve_submission(
        bare.model_copy(update={"confirm_cautious": True, "cautious_reason": WORDS}),
        configs,
        directory,
    )
    assert isinstance(ok, RoutingHint) and ok.pin_model == "gpt-6.2-astra"
    assert ok.effort == "high"


def test_when_the_list_was_not_read_the_name_goes_on_unchecked_and_the_reason_says_so(
    configs: LoadedConfigs,
) -> None:
    directory = ModelDirectory(configs.global_config)  # no runner: the configuration only
    odd = RoutingHint(pin_vendor=Vendor.CODEX, pin_model="gpt-7-mystery")
    stored = resolve_submission(odd, configs, directory)
    assert isinstance(stored, RoutingHint) and stored.pin_model == "gpt-7-mystery"
    (sent,) = dispatch(configs, stored)
    assert sent.model == "gpt-7-mystery" and "tier unknown" in sent.reason
    assert "model_list_unchecked" in sent.reason and sent.effort == "medium"
    nowhere = resolve_submission(RoutingHint(pin_model="mystery-1"), configs, directory)
    assert isinstance(nowhere, str) and "pin_vendor" in nowhere


# ---------------------------------------------------------------------------- 5. effort


async def test_an_effort_the_model_does_not_support_is_refused_with_the_supported_ones(
    configs: LoadedConfigs,
) -> None:
    directory = await read_directory(configs)
    no = resolve_submission(
        RoutingHint(pin_model="gpt-6.2-sol", effort="xhigh"), configs, directory
    )
    assert isinstance(no, str) and "low, medium, high" in no and "xhigh" in no
    yes = resolve_submission(
        RoutingHint(
            pin_model="gpt-6.2-astra", effort="XHigh", confirm_cautious=True, cautious_reason=WORDS
        ),
        configs,
        directory,
    )
    assert isinstance(yes, RoutingHint) and yes.effort == "xhigh"
    (sent,) = dispatch(configs, yes)
    assert sent.effort == "xhigh" and "gpt-6.2-astra/xhigh" in sent.reason


def test_an_effort_without_a_pinned_model_is_checked_against_the_vendor(
    configs: LoadedConfigs,
) -> None:
    directory = ModelDirectory(configs.global_config)
    assert isinstance(resolve_submission(RoutingHint(effort="turbo"), configs, directory), str)
    fine = RoutingHint(pin_vendor=Vendor.CODEX, effort="high")
    assert resolve_submission(fine, configs, directory) is fine
    (sent,) = dispatch(configs, fine)
    assert sent.effort == "high" and sent.model != ""
    (own,) = dispatch(configs, RoutingHint(pin_vendor=Vendor.CODEX))
    assert own.effort in ("low", "medium", "high")  # the ladder's, unchanged


def test_a_pinned_configured_model_without_an_effort_runs_on_the_default(
    configs: LoadedConfigs,
) -> None:
    (sent,) = dispatch(configs, RoutingHint(pin_model="sonnet"))
    assert sent.effort == "medium"


def test_an_older_routing_without_effort_still_loads() -> None:
    routing = RoutingHint.model_validate({"role": "execute", "pin_model": "sonnet"})
    assert routing.effort is None
    assert RoutingHint.model_validate_json(routing.model_dump_json()) == routing


# ---------------------------------------------------------------------------- the console

STUB = r"""
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.attrs = {}; this.dataset = {}; this.value = ""; this.hidden = false; this.textContent = ""; this.className = ""; }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "value") this.value = v; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  contains(n) { return n === globalThis.document.activeElement && n !== null; }
  blur() { if (globalThis.document.activeElement === this) globalThis.document.activeElement = null; }
  find(pred, out = []) { if (pred(this)) out.push(this); for (const c of this.children) if (c.find) c.find(pred, out); return out; }
}
globalThis.document = {
  createElement: (t) => new Node(t),
  createTextNode: (t) => { const n = new Node("#text"); n.textContent = t; return n; },
  activeElement: null,
};
const assert = (c, m) => { if (!c) throw new Error(m); };
"""  # noqa: E501 - embedded JavaScript

BAR = (
    STUB
    + r"""
const { createBrainBar } = await import("__BAR__");
const brain = (over) => ({
  member: "claude", vendor: "claude", model: "opus", effort: "high", models: ["opus", "sonnet"],
  efforts: ["low", "high"], model_options: [], models_source: "config", models_error: null,
  status: "idle", running: null, error: null, cache_warning: false, overridden: false, ...over,
});
let current = { brains: [brain()] };
const root = new Node("span");
const bar = createBrainBar(root, {
  load: async () => current,
  choose: async (member, choice) => { current = { brains: [brain({ model: choice.model, overridden: true })] }; },
  confirm: () => true,
  onFailure: (e) => { throw e; },
  restore: async () => {},
  makeDefault: async () => {},
});
await bar.refresh();
assert(root.find((n) => n.className === "brain-default").length === 0, "nothing to make default yet");
const select = root.find((n) => n.tag === "select")[0];
globalThis.document.activeElement = select; // the list the user just used keeps the focus
select.value = "sonnet";
for (const f of select.listeners.change) await f();
assert(root.find((n) => n.className === "brain-default").length === 1, "the button is there at once");
assert(root.find((n) => n.className === "brain-restore").length === 1, "and the restore mark");
"""  # noqa: E501 - embedded JavaScript
)

FOLD = (
    STUB
    + r"""
const model = await import("__MODEL__");
const panel = await import("__PANEL__");
assert(model.foldKey("D:/a") !== model.foldKey("D:/b"), "kept per project");
assert(model.cleanFolded(null).length === 0 && model.cleanFolded("x").length === 0, "malformed");
assert(model.cleanFolded(["M-1", 3, "", "M-1", null, "M-2"]).join() === "M-1,M-2", "cleaned");
assert(model.withFolded([], "M-1", true).join() === "M-1", "fold");
assert(model.withFolded(["M-1", "M-2"], "M-1", false).join() === "M-2", "unfold");

const mission = {
  id: "M-0001", title: "t", status: "active", mode: "x", task_counts: {},
  scoreboard: { done_count: 1, total: 2, items: [{ id: "s1", title: "a", done: true }, { id: "s2", title: "b", done: false }] },
};
let ids = ["M-0001", "M-9999"]; // a task that is gone leaves a harmless record
const ctx = {
  dir: "desc", selected: null, threads: [], select() {}, jump() {},
  isFolded: (id) => ids.includes(id),
  setFolded: (id, fold) => { ids = model.withFolded(ids, id, fold); },
};
const draw = () => {
  const body = new Node("div");
  panel.renderMissions(body, new Node("span"), new Node("button"), [mission], ctx);
  return body;
};
let body = draw();
let list = body.find((n) => n.className === "scoreboard-list")[0];
assert(list.hidden === true, "a stored fold is still folded after a reload");
const toggle = () => body.find((n) => n.className === "scoreboard-toggle")[0];
for (const f of toggle().listeners.click) f({ stopPropagation() {} });
assert(!ids.includes("M-0001"), "opening is remembered");
body = draw();
assert(body.find((n) => n.className === "scoreboard-list")[0].hidden === false, "open now");
ids = [];
body = draw();
assert(body.find((n) => n.className === "scoreboard-list")[0].hidden === false, "new tasks are open");
for (const f of toggle().listeners.click) f({ stopPropagation() {} });
assert(ids.join() === "M-0001", "folding is remembered");
"""  # noqa: E501 - embedded JavaScript
)


def run_node(tmp_path: Path, source: str) -> None:
    assert NODE is not None
    script = tmp_path / "check.mjs"
    script.write_text(source, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_default_button_shows_at_once_after_a_choice(tmp_path: Path) -> None:
    run_node(tmp_path, BAR.replace("__BAR__", (JS_DIR / "brains.js").as_uri()))


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_checklist_fold_is_remembered_per_task(tmp_path: Path) -> None:
    source = FOLD.replace("__MODEL__", (JS_DIR / "scoreboard_model.js").as_uri()).replace(
        "__PANEL__", (JS_DIR / "mission_panel.js").as_uri()
    )
    run_node(tmp_path, source)


def test_the_page_keeps_the_fold_in_the_prefs_per_project() -> None:
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "foldKey(project)" in app and "isFolded" in app and "setFolded" in app
