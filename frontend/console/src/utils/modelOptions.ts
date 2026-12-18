import type {
  DirectoryModelInfo,
  ModelDirectoryView,
  Vendor,
  VendorDirectoryInfo,
} from "../types/console";

export interface SelectOption {
  value: string;
  label: string;
  hint?: string;
}

export const FOLLOW_DEFAULT_LABEL = "跟随默认";
/** Shown when Orchestra does not know the value the vendor CLI will pick on its own. */
export const CLI_DEFAULT_LABEL = "CLI 自带默认";

export function vendorDirectory(
  directory: ModelDirectoryView | null | undefined,
  vendor: Vendor,
): VendorDirectoryInfo | undefined {
  return directory?.vendors.find((item) => item.vendor === vendor);
}

export function findModel(
  info: VendorDirectoryInfo | undefined,
  model: string | null,
): DirectoryModelInfo | undefined {
  if (!info || !model) return undefined;
  return info.models.find((m) => m.id === model || m.key === model);
}

/** The model a "follow default" member actually uses, when the catalog says so. */
export function defaultModelOf(info: VendorDirectoryInfo | undefined): DirectoryModelInfo | undefined {
  if (!info) return undefined;
  return (
    findModel(info, info.default_model) ?? info.models.find((m) => m.is_default) ?? undefined
  );
}

/**
 * What a member without its own model uses: the model Orchestra set as default, else the
 * catalog's default entry, else nothing Orchestra knows about.
 */
export function defaultModelLabel(info: VendorDirectoryInfo | undefined): string {
  const found = defaultModelOf(info);
  if (found) return found.name || found.id;
  return info?.default_model || CLI_DEFAULT_LABEL;
}

/** Effort a member without its own effort uses, given the model it runs on. */
export function defaultEffortLabel(
  info: VendorDirectoryInfo | undefined,
  model: string | null,
): string {
  const picked = model ? findModel(info, model) : defaultModelOf(info);
  // The vendor's default effort only counts where the model lists it (else silently ignored).
  const chosen = info?.default_effort;
  if (chosen && picked?.efforts.includes(chosen)) return chosen;
  return picked?.default_effort || CLI_DEFAULT_LABEL;
}

export function followDefaultLabel(value: string): string {
  return `${FOLLOW_DEFAULT_LABEL} · ${value}`;
}

/** The model and effort a member really runs with, for display only. */
export function resolveMemberSettings(
  info: VendorDirectoryInfo | undefined,
  member: { model: string | null; effort: string | null },
): { model: string; effort: string } {
  const own = member.model ? findModel(info, member.model) : undefined;
  return {
    model: member.model ? (own?.name || own?.id || member.model) : defaultModelLabel(info),
    effort: member.effort || defaultEffortLabel(info, member.model),
  };
}

/** Model options for one vendor only; a current value missing from the catalog stays visible. */
export function modelOptions(
  info: VendorDirectoryInfo | undefined,
  current: string | null,
): SelectOption[] {
  const options: SelectOption[] = [
    { value: "", label: followDefaultLabel(defaultModelLabel(info)) },
  ];
  for (const m of info?.models ?? []) {
    options.push({ value: m.id, label: m.name || m.id, hint: m.traits ?? undefined });
  }
  if (current && !findModel(info, current)) {
    options.push({ value: current, label: current });
  }
  return options;
}

/** Value used by the model menu for the member's stored model (native id when known). */
export function modelValue(info: VendorDirectoryInfo | undefined, current: string | null): string {
  if (!current) return "";
  return findModel(info, current)?.id ?? current;
}

export function effortChoices(
  info: VendorDirectoryInfo | undefined,
  model: string | null,
): string[] {
  const picked = findModel(info, model) ?? (model ? undefined : defaultModelOf(info));
  return picked?.efforts ?? [];
}

export function effortOptions(
  info: VendorDirectoryInfo | undefined,
  model: string | null,
  current: string | null,
): SelectOption[] {
  const options: SelectOption[] = [
    { value: "", label: followDefaultLabel(defaultEffortLabel(info, model)) },
  ];
  const choices = effortChoices(info, model);
  for (const eff of choices) options.push({ value: eff, label: eff });
  if (current && !choices.includes(current)) options.push({ value: current, label: current });
  return options;
}
