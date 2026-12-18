const IMAGE_EXTENSIONS = new Set(["png", "jpg", "jpeg", "gif", "webp", "bmp", "avif"]);

export function fileExtension(name: string): string {
  const dot = name.lastIndexOf(".");
  if (dot <= 0 || dot === name.length - 1) return "";
  return name.slice(dot + 1).toLowerCase();
}

export function isImageName(name: string): boolean {
  return IMAGE_EXTENSIONS.has(fileExtension(name));
}

/** Shorten a long file name in the middle, always keeping the extension visible. */
export function compactFileName(name: string, max = 20): string {
  if (name.length <= max) return name;
  const ext = fileExtension(name);
  const suffix = ext ? `.${ext}` : "";
  const stem = ext ? name.slice(0, name.length - suffix.length) : name;
  const room = Math.max(max - suffix.length - 1, 4);
  const head = Math.ceil(room * 0.7);
  const tail = ext ? Math.max(room - head, 0) : room - head;
  return `${stem.slice(0, head)}…${tail > 0 ? stem.slice(stem.length - tail) : ""}${suffix}`;
}

/** Files from a drop or paste event; empty when the clipboard only carries text. */
export function filesFromTransfer(data: DataTransfer | null | undefined): File[] {
  if (!data) return [];
  const direct = Array.from(data.files ?? []);
  if (direct.length > 0) return direct;
  const result: File[] = [];
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file) result.push(file);
  }
  return result;
}

export function transferHasFiles(data: DataTransfer | null | undefined): boolean {
  if (!data) return false;
  return Array.from(data.types ?? []).includes("Files");
}
