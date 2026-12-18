import { describe, expect, it } from "vitest";
import streamFrames from "../../../tests/fixtures/console/stream_frames.json";
import type { MessageView, StreamFrame } from "../src/types/console";
import {
  applyStreamFrame,
  computeFoldScrollAdjustment,
  isCollapsibleMessage,
  type StreamingBuffer,
} from "../src/utils/timeline";

describe("timeline & streaming helpers", () => {
  it("deduplicates stream frames by offset", () => {
    const frames = streamFrames as StreamFrame[];
    let buf: StreamingBuffer | undefined;

    for (const frame of frames) {
      buf = applyStreamFrame(buf, frame);
    }
    expect(buf?.text).toBe("正在检查仓库……发现两个问题。");
    expect(buf?.offset).toBe(15);
    expect(buf?.lastSeq).toBe(45);

    // Re-applying duplicate frame does not duplicate text
    const dup = applyStreamFrame(buf, frames[1]!);
    expect(dup.text).toBe("正在检查仓库……发现两个问题。");
    expect(dup.offset).toBe(15);
  });

  it("handles partial_offset overlap on reconnect", () => {
    const frame: StreamFrame = {
      turn: "C-0001.t5",
      offset: 4,
      text: "仓库……新内容",
      seq: 46,
    };
    const buf = applyStreamFrame(undefined, frame, "正在检查仓库……", 8);
    expect(buf.text).toBe("正在检查仓库……新内容");
    expect(buf.offset).toBe(11);
  });

  it("adjusts scrollTop only when article top is above container top", () => {
    expect(computeFoldScrollAdjustment(-120, 40, 500)).toBe(340);
    expect(computeFoldScrollAdjustment(100, 40, 500)).toBe(500);
    expect(computeFoldScrollAdjustment(-200, 40, 100)).toBe(0);
  });

  it("marks only non-sealed long member messages as collapsible", () => {
    const base: MessageView = {
      id: "C-0001.n2",
      seq: 21,
      author: "C-0001.m1",
      round: 1,
      text: "短回复",
      chars: 3,
      quotes: [],
      attachments: [],
      recipients: [],
      mode: null,
      turn: "C-0001.t1",
      sealed: false,
      revealed_seq: null,
    };
    expect(isCollapsibleMessage(base)).toBe(false);
    expect(isCollapsibleMessage({ ...base, text: "a\nb\nc\nd" })).toBe(true);
    expect(isCollapsibleMessage({ ...base, author: "user", text: "a\nb\nc\nd" })).toBe(false);
    expect(isCollapsibleMessage({ ...base, sealed: true, text: "" })).toBe(false);
  });

  it("uses Unicode codepoint offsets matching Python for surrogate-pair emoji", () => {
    let buf = applyStreamFrame(undefined, {
      turn: "C-0001.t1",
      offset: 0,
      text: "👋",
      seq: 1,
    });
    expect(buf.text).toBe("👋");
    expect(buf.offset).toBe(1);

    buf = applyStreamFrame(buf, {
      turn: "C-0001.t1",
      offset: 1,
      text: "好",
      seq: 2,
    });
    expect(buf.text).toBe("👋好");
    expect(buf.offset).toBe(2);

    const overlapped = applyStreamFrame(
      undefined,
      {
        turn: "C-0001.t2",
        offset: 0,
        text: "👋你好世界",
        seq: 3,
      },
      "👋你好",
      null,
    );
    expect(overlapped.text).toBe("👋你好世界");
    expect(overlapped.offset).toBe(5);
  });
});
