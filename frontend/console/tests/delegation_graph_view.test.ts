import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import DelegationGraph from "../src/components/DelegationGraph.vue";
import RightContextPanel from "../src/components/RightContextPanel.vue";
import type { DelegationView, MemberView } from "../src/types/console";

const MEMBER: MemberView = {
  id: "C-1.m1", vendor: "claude", model: null, effort: null, name: null, status: "idle",
  reason: null, resets_at: null, generation: 1, delegate: "unverified",
};

function ask(id: string, extra: Partial<DelegationView> = {}): DelegationView {
  return {
    ask_id: id, parent: { member: "C-1.m1", turn: "T-1" }, target: "codex",
    status: "done_unclaimed", model: "gpt-6", effort: "high",
    accepted_seq: 5, accepted_at: "2026-12-15T08:00:00Z", finished_at: "2026-12-15T08:02:00Z",
    ...extra,
  };
}

describe("delegation graph view", () => {
  it("draws one svg path per segment and one caption line per delegation of a row", () => {
    const wrapper = mount(DelegationGraph, {
      props: {
        members: [MEMBER],
        delegations: [ask("Q-1"), ask("Q-2", { target: "agy" })],
      },
    });
    // One fork row naming both, then a finish row each.
    expect(wrapper.findAll(".dg-line")).toHaveLength(4);
    expect(wrapper.findAll(".dg-line")[0]?.text()).toContain("Q-1 → Codex");
    expect(wrapper.findAll(".dg-line")[1]?.text()).toContain("Q-2 → Gemini");
    expect(wrapper.findAll("svg path.dg-path").length).toBeGreaterThanOrEqual(5);
    expect(wrapper.findAll("svg path.dg-faint").length).toBe(2);
  });

  it("shows a refusal and a failure in red and says how many actions were refused", () => {
    const wrapper = mount(DelegationGraph, {
      props: {
        members: [MEMBER],
        delegations: [
          ask("Q-1", { denied_count: 2, denied: ["rm -rf x"] }),
          ask("Q-2", { accepted_seq: 6, status: "failed", reason: "boom" }),
        ],
      },
    });
    expect(wrapper.findAll("circle.dg-red")).toHaveLength(2);
    expect(wrapper.text()).toContain("被拒 2 条：rm -rf x");
    expect(wrapper.text()).toContain("Q-2 失败：boom");
  });

  it("emits the ask of the clicked caption or node", async () => {
    const wrapper = mount(DelegationGraph, {
      props: { members: [MEMBER], delegations: [ask("Q-1")] },
    });
    await wrapper.findAll(".dg-line")[1]?.trigger("click");
    await wrapper.find("g.dg-hit").trigger("click");
    expect(wrapper.emitted("select")).toEqual([["Q-1"], ["Q-1"]]);
  });

  it("opens the full graph from the panel's expand button and passes clicks on", async () => {
    const wrapper = mount(RightContextPanel, {
      props: { show: true, members: [MEMBER], delegations: [ask("Q-1")], project: null },
    });
    expect(wrapper.find(".dg-full").exists()).toBe(false);
    const expand = wrapper.findAll("button").find((b) => b.text() === "展开");
    await expand?.trigger("click");
    expect(wrapper.find(".dg-full").exists()).toBe(true);
    expect(wrapper.find("[role=dialog]").text()).toContain("gpt-6 · high");
    await wrapper.find(".dg-full .dg-line").trigger("click");
    expect(wrapper.emitted("selectDelegation")).toEqual([["Q-1"]]);
    await wrapper.find("[role=dialog] button[aria-label=关闭]").trigger("click");
    expect(wrapper.find(".dg-full").exists()).toBe(false);
  });

  it("shows records from before the new fields without breaking", () => {
    const wrapper = mount(DelegationGraph, {
      props: {
        members: [],
        delegations: [
          { ask_id: "Q-3", parent: { member: "C-9.m1", turn: null }, target: "claude",
            status: "running", model: null },
        ],
      },
    });
    expect(wrapper.text()).toContain("Q-3 → Claude");
  });
});
