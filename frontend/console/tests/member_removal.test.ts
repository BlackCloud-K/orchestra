import { mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { consoleApi, setConsoleApiDeps, type LegacyApiModule } from "../src/api/consoleApi";
import ComposerDock from "../src/components/ComposerDock.vue";
import DelegationGraph from "../src/components/DelegationGraph.vue";
import MemberModal from "../src/components/MemberModal.vue";
import MessageItem from "../src/components/MessageItem.vue";
import RightContextPanel from "../src/components/RightContextPanel.vue";
import TopHeader from "../src/components/TopHeader.vue";
import type { MemberView, MessageView } from "../src/types/console";
import { defaultSelection, resolveOrder } from "../src/utils/recipients";
import { memberDisplayName, removalBlockedReason } from "../src/utils/timeline";

function member(id: string, extra: Partial<MemberView> = {}): MemberView {
  return {
    id, vendor: "claude", model: null, effort: null, name: null, status: "idle", reason: null,
    resets_at: null, generation: 1, delegate: "unverified", removed: false, ...extra,
  };
}

const LIVE = member("C.m1", { name: "审阅者" });
const GONE = member("C.m2", { name: "旧顾问", removed: true });

describe("a removed member in the history", () => {
  it("is named with a marker where it is referenced", () => {
    expect(memberDisplayName(GONE, "C.m2")).toBe("旧顾问（已移除）");
    expect(memberDisplayName(LIVE, "C.m1")).toBe("审阅者");
    expect(memberDisplayName(member("C.m3", { removed: true }), "C.m3")).toBe("Claude（已移除）");
  });

  it("keeps its earlier answer with the marker after the author name", () => {
    const message: MessageView = {
      id: "C.n2", seq: 3, author: "C.m2", round: 1, text: "以前的回答", chars: 5,
      quotes: [], attachments: [], recipients: [],
    } as unknown as MessageView;
    const wrapper = mount(MessageItem, { props: { message, members: [LIVE, GONE] } });
    expect(wrapper.text()).toContain("旧顾问（已移除）");
    expect(wrapper.text()).toContain("以前的回答");
  });

  it("is hidden from the members list and the header faces but not from the graph names", () => {
    const panel = mount(RightContextPanel, {
      props: { show: true, members: [LIVE, GONE], delegations: [], project: null },
    });
    expect(panel.findAll(".person")).toHaveLength(1);
    expect(panel.find('[data-section="members"]').text()).not.toContain("旧顾问");

    const header = mount(TopHeader, {
      props: { project: null, conversationTitle: "t", members: [LIVE, GONE], showSide: true, theme: "warm" },
    });
    expect(header.findAll(".face-set > *")).toHaveLength(1);

    const graph = mount(DelegationGraph, {
      props: {
        mode: "full",
        members: [LIVE, GONE],
        delegations: [
          {
            ask_id: "Q-1", parent: { member: "C.m2", turn: null }, target: "codex",
            status: "running", model: null, accepted_seq: 2,
          },
        ],
      },
    });
    expect(graph.text()).toContain("旧顾问（已移除）");
  });
});

describe("addressing", () => {
  it("never picks, orders or defaults to a removed member", () => {
    expect(defaultSelection([GONE, LIVE])).toEqual(["C.m1"]);
    expect(defaultSelection([GONE])).toEqual([]);
    expect(resolveOrder([GONE, LIVE], ["C.m2", "C.m1"], ["C.m2"])).toEqual(["C.m1"]);
  });

  it("offers no chip for it and drops it from stored recipients", () => {
    const dock = mount(ComposerDock, {
      attachTo: document.body,
      props: {
        members: [GONE, LIVE], busy: false, pendingQuotes: [], pendingAttachments: [],
        externalRecipients: ["C.m2", "C.m1"], externalOrder: ["C.m2", "C.m1"],
      },
    });
    const chips = dock.findAll(".chip[data-member-id]");
    expect(chips.map((c) => c.attributes("data-member-id"))).toEqual(["C.m1"]);
    dock.unmount();
  });

  it("shows the add-member prompt when only removed members are left", () => {
    const dock = mount(ComposerDock, {
      props: { members: [GONE], busy: false, pendingQuotes: [], pendingAttachments: [] },
    });
    expect(dock.text()).toContain("当前对话还没有成员");
  });
});

describe("the remove button of the member dialog", () => {
  function mountModal(editing: MemberView) {
    return mount(MemberModal, { props: { open: true, editingMember: editing } });
  }
  const removeButton = (w: ReturnType<typeof mountModal>) =>
    w.findAll("button").find((b) => b.text() === "移除成员");

  it("asks for confirmation with the promised wording, then emits remove", async () => {
    const wrapper = mountModal(LIVE);
    await removeButton(wrapper)!.trigger("click");
    expect(wrapper.emitted("remove")).toBeUndefined();
    expect(wrapper.text()).toContain("它以前的回答会保留；移除后不能恢复，需要时可重新添加");
    await wrapper.findAll("button").find((b) => b.text() === "确认移除")!.trigger("click");
    expect(wrapper.emitted("remove")).toEqual([["C.m1"]]);
  });

  it("can be cancelled", async () => {
    const wrapper = mountModal(LIVE);
    await removeButton(wrapper)!.trigger("click");
    await wrapper.findAll("button").find((b) => b.text() === "取消" && b.element.closest(".member-remove"))!
      .trigger("click");
    expect(removeButton(wrapper)).toBeDefined();
    expect(wrapper.emitted("remove")).toBeUndefined();
  });

  it.each(["running", "queued", "awaiting_approval", "stopping"] as const)(
    "is disabled with the reason while the member is %s",
    async (status) => {
      const wrapper = mountModal(member("C.m1", { status }));
      const button = removeButton(wrapper)!;
      expect(button.attributes("disabled")).toBeDefined();
      expect(wrapper.text()).toContain("请先停止当前回合");
      expect(removalBlockedReason(member("C.m1", { status }))).toContain("请先停止当前回合");
      await button.trigger("click");
      expect(wrapper.text()).not.toContain("移除后不能恢复");
      expect(wrapper.emitted("remove")).toBeUndefined();
    },
  );

  it("is not offered when adding a member", () => {
    const wrapper = mount(MemberModal, { props: { open: true } });
    expect(removeButton(wrapper as never)).toBeUndefined();
  });
});

describe("consoleApi.removeMember", () => {
  afterEach(() => setConsoleApiDeps(null));

  it("sends DELETE and accepts the empty answer", async () => {
    const fetchFn = vi.fn(async () => new Response(null, { status: 204 }));
    const legacyApi = {
      headers: (extra?: Record<string, string>) => ({
        Authorization: "Bearer test-token", "X-Orchestra-Entry": "console", ...(extra ?? {}),
      }),
    } as unknown as LegacyApiModule;
    setConsoleApiDeps({ legacyApi, fetchFn });
    await expect(consoleApi.removeMember("C-0001.m2")).resolves.toBeUndefined();
    expect(fetchFn).toHaveBeenCalledWith(
      "/api/v1/console/members/C-0001.m2",
      expect.objectContaining({ method: "DELETE" }),
    );
  });
});
