// Server-sent-events frame parsing, kept free of DOM and network so it can be tested alone.

/**
 * Incremental SSE parser. `push(text)` returns the frames completed by that chunk:
 * `{ id, event, data }` for events and `{ comment }` for `: ...` lines such as pings.
 */
export function createSseParser() {
  let buffer = "";
  return {
    push(chunk) {
      buffer += chunk;
      const frames = [];
      for (;;) {
        const match = /\r\n\r\n|\n\n|\r\r/.exec(buffer);
        if (!match) break;
        const block = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index + match[0].length);
        const frame = parseBlock(block);
        if (frame) frames.push(frame);
      }
      return frames;
    },
  };
}

function parseBlock(block) {
  let id = null;
  let event = "message";
  const data = [];
  const comments = [];
  for (const line of block.split(/\r\n|\n|\r/)) {
    if (line === "") continue;
    if (line.startsWith(":")) {
      comments.push(line.slice(1).trim());
      continue;
    }
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "id") id = value;
    else if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  if (data.length === 0 && id === null) {
    return comments.length ? { comment: comments.join(" ") } : null;
  }
  return { id, event, data: data.join("\n") };
}
