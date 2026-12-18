import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConsoleApiFailure, consoleApi } from "../src/api/consoleApi";
import ProjectModal from "../src/components/ProjectModal.vue";

describe("project folder browse (T-164)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  function open() {
    return mount(ProjectModal, { props: { open: true } });
  }

  it("fills the path box with the chosen folder and keeps it editable", async () => {
    vi.spyOn(consoleApi, "browseProjectFolder").mockResolvedValue({ path: "D:\\work\\app" });
    const wrapper = open();
    await wrapper.get("[data-testid='project-browse']").trigger("click");
    await flushPromises();
    const input = wrapper.get<HTMLInputElement>("#project-path-input");
    expect(input.element.value).toBe("D:\\work\\app");
    await input.setValue("D:\\work\\other");
    expect(input.element.value).toBe("D:\\work\\other");
  });

  it("changes nothing when the dialog is cancelled", async () => {
    vi.spyOn(consoleApi, "browseProjectFolder").mockResolvedValue({ path: null });
    const wrapper = open();
    await wrapper.get<HTMLInputElement>("#project-path-input").setValue("D:\\typed");
    await wrapper.get("[data-testid='project-browse']").trigger("click");
    await flushPromises();
    expect(wrapper.get<HTMLInputElement>("#project-path-input").element.value).toBe("D:\\typed");
    expect(wrapper.find("[role='alert']").exists()).toBe(false);
  });

  it("shows the error in place and disables the button when no dialog is available", async () => {
    vi.spyOn(consoleApi, "browseProjectFolder").mockRejectedValue(
      new ConsoleApiFailure("the folder dialog needs tkinter", {
        status: 503,
        code: "folder_picker_unavailable",
      }),
    );
    const wrapper = open();
    await wrapper.get("[data-testid='project-browse']").trigger("click");
    await flushPromises();
    expect(wrapper.get("[role='alert']").text()).toContain("tkinter");
    expect(wrapper.get<HTMLButtonElement>("[data-testid='project-browse']").element.disabled).toBe(
      true,
    );
  });

  it("keeps the button usable after another kind of error", async () => {
    vi.spyOn(consoleApi, "browseProjectFolder").mockRejectedValue(
      new ConsoleApiFailure("a folder dialog is already open", { status: 409 }),
    );
    const wrapper = open();
    await wrapper.get("[data-testid='project-browse']").trigger("click");
    await flushPromises();
    expect(wrapper.get("[role='alert']").text()).toContain("already open");
    expect(wrapper.get<HTMLButtonElement>("[data-testid='project-browse']").element.disabled).toBe(
      false,
    );
  });
});
