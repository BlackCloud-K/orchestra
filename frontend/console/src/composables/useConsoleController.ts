import { computed, getCurrentScope, onScopeDispose, ref, watch } from "vue";
import {
  consoleApi,
  isConsoleApiError,
  onServiceReachable,
  type SseStreamHandle,
} from "../api/consoleApi";
import type {
  ApprovalMode,
  AskDetail,
  ComposerSubmitPayload,
  ConnectionState,
  ConsoleSettings,
  ConversationBody,
  ConversationPatch,
  ConversationSummary,
  ConversationView,
  MemberBody,
  MemberPatchPayload,
  ModelDirectoryView,
  PendingAttachment,
  ProjectBody,
  ProjectView,
  Quote,
  ResolveApprovalPayload,
  RoundMode,
  SteerNotice,
  StreamFrame,
  Vendor,
  VendorQuotaInfo,
} from "../types/console";
import { loadStoredRecipients, saveStoredRecipients } from "../utils/recipients";
import {
  applyStreamFrame,
  mergeConversationView,
  type StreamingBuffer,
} from "../utils/timeline";

export type AuthState = "checking" | "needs_token" | "ready";

export interface DisabledNotice {
  reason: string;
  hint: string;
}

export interface ConversationDraft {
  text: string;
  /** Selected recipients in speaking order; ``null`` means the default (first member only). */
  recipients: string[] | null;
  /** Display order of all member chips; ``null`` follows the member list. */
  order: string[] | null;
  mode: Exclude<RoundMode, "single">;
  quotes: Quote[];
  attachments: PendingAttachment[];
  version: number;
}

function createEmptyDraft(conversationId?: string): ConversationDraft {
  // Each conversation remembers its own recipient choice across reloads.
  const stored = conversationId ? loadStoredRecipients(conversationId) : null;
  return {
    text: "",
    recipients: stored ? stored.selected : null,
    order: stored ? stored.order : null,
    mode: "ordered",
    quotes: [],
    attachments: [],
    version: 0,
  };
}

function makeClientKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `web-${crypto.randomUUID()}`;
  }
  return `web-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function formatError(err: unknown): string {
  if (isConsoleApiError(err)) {
    return err.message;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return String(err);
}

export function useConsoleController() {
  const authState = ref<AuthState>("checking");
  const consoleDisabled = ref<DisabledNotice | null>(null);

  const projects = ref<ProjectView[]>([]);
  const conversations = ref<ConversationSummary[]>([]);
  const activeConversation = ref<ConversationView | null>(null);
  const quotas = ref<VendorQuotaInfo[]>([]);
  const modelDirectory = ref<ModelDirectoryView | null>(null);
  const defaultModelError = ref<string | null>(null);
  const defaultModelBusy = ref<Vendor | null>(null);
  const settings = ref<ConsoleSettings>({ approval_default: "auto" });

  const connection = ref<ConnectionState>("disconnected");
  const latestSeq = ref(0);
  const errorBanner = ref<string | null>(null);
  // The banner says the service was unreachable; it is taken down once a stream is live again.
  let bannerFromNetwork = false;
  watch(connection, (state) => {
    if (state === "live" && bannerFromNetwork) clearError();
  });
  // Any answer from the service, or data on the event stream, proves it is reachable.
  function noteReachable(): void {
    if (bannerFromNetwork) clearError();
  }
  const stopReachable = onServiceReachable(noteReachable);
  if (getCurrentScope()) onScopeDispose(stopReachable);
  const streamingByTurn = ref<Map<string, StreamingBuffer>>(new Map());
  const draftsByConv = ref<Map<string, ConversationDraft>>(new Map());
  const steerNoticeByConv = ref<Map<string, SteerNotice>>(new Map());
  const sendingByConv = ref<Set<string>>(new Set());
  const targetConversationId = ref<string | null>(null);
  const isSwitchingConversation = ref(false);
  const attachmentError = ref<string | null>(null);
  const uploadingCount = ref(0);

  const selectedDelegation = ref<AskDetail | null>(null);
  const delegationLoading = ref(false);
  const delegationError = ref<string | null>(null);

  let globalEventSeq = 0;
  let selectionSeq = 0;
  let convStream: SseStreamHandle | null = null;
  let globalStream: SseStreamHandle | null = null;
  const syncStates = new Map<
    string,
    { pending: boolean; pendingForceFull: boolean; promise: Promise<void> }
  >();
  const lastFailedKeyByConv = new Map<string, { signature: string; key: string }>();

  const activeConversationId = computed(
    () => activeConversation.value?.conversation.id ?? null,
  );

  function getDraft(convId: string): ConversationDraft {
    return draftsByConv.value.get(convId) ?? createEmptyDraft(convId);
  }

  function updateDraft(
    convId: string,
    updater: (draft: ConversationDraft) => ConversationDraft,
  ): void {
    const next = new Map(draftsByConv.value);
    const current = next.get(convId) ?? createEmptyDraft(convId);
    next.set(convId, updater(current));
    draftsByConv.value = next;
  }

  const activeDraft = computed<ConversationDraft>(() => {
    const id = activeConversationId.value;
    return id ? getDraft(id) : createEmptyDraft();
  });

  const draftText = computed(() => activeDraft.value.text);
  const draftRecipients = computed(() => activeDraft.value.recipients);
  const draftOrder = computed(() => activeDraft.value.order);
  const draftMode = computed(() => activeDraft.value.mode);
  const pendingQuotes = computed(() => activeDraft.value.quotes);
  const pendingAttachments = computed(() => activeDraft.value.attachments);
  const steerNotice = computed<SteerNotice | null>(() => {
    const id = activeConversationId.value;
    return id ? (steerNoticeByConv.value.get(id) ?? null) : null;
  });
  const isSendingActive = computed(() => {
    const id = activeConversationId.value;
    return id ? sendingByConv.value.has(id) : false;
  });

  function clearError(): void {
    errorBanner.value = null;
    bannerFromNetwork = false;
  }

  function clearAttachmentError(): void {
    attachmentError.value = null;
  }

  function clearSteerNotice(): void {
    const id = activeConversationId.value;
    if (!id || !steerNoticeByConv.value.has(id)) return;
    const next = new Map(steerNoticeByConv.value);
    next.delete(id);
    steerNoticeByConv.value = next;
  }

  function setDraftText(value: string): void {
    const id = activeConversationId.value;
    if (!id || isSwitchingConversation.value) return;
    updateDraft(id, (d) => ({ ...d, text: value, version: d.version + 1 }));
  }

  function persistRecipients(convId: string): void {
    const draft = getDraft(convId);
    if (draft.recipients && draft.order) {
      saveStoredRecipients(convId, { order: draft.order, selected: draft.recipients });
    }
  }

  function setDraftRecipients(recipients: string[]): void {
    const id = activeConversationId.value;
    if (!id || isSwitchingConversation.value) return;
    updateDraft(id, (d) => ({ ...d, recipients: [...recipients], version: d.version + 1 }));
    persistRecipients(id);
  }

  function setDraftOrder(order: string[]): void {
    const id = activeConversationId.value;
    if (!id || isSwitchingConversation.value) return;
    updateDraft(id, (d) => ({ ...d, order: [...order], version: d.version + 1 }));
    persistRecipients(id);
  }

  function setDraftMode(mode: Exclude<RoundMode, "single">): void {
    const id = activeConversationId.value;
    if (!id || isSwitchingConversation.value) return;
    updateDraft(id, (d) => ({ ...d, mode, version: d.version + 1 }));
  }

  function addQuote(quote: Quote): void {
    const id = activeConversationId.value;
    if (!id || isSwitchingConversation.value) return;
    updateDraft(id, (d) => ({
      ...d,
      quotes: [...d.quotes, quote],
      version: d.version + 1,
    }));
  }

  function removeQuote(index: number): void {
    const id = activeConversationId.value;
    if (!id || isSwitchingConversation.value) return;
    updateDraft(id, (d) => ({
      ...d,
      quotes: d.quotes.filter((_, idx) => idx !== index),
      version: d.version + 1,
    }));
  }

  function handleApiError(err: unknown): boolean {
    if (isConsoleApiError(err)) {
      if (err.status === 401) {
        authState.value = "needs_token";
        connection.value = "disconnected";
        stopStreams();
        void consoleApi.forgetToken();
        errorBanner.value = err.message;
        bannerFromNetwork = false;
        return true;
      }
      if (err.status === 404 && err.code === "not_found" && err.message.includes("console")) {
        consoleDisabled.value = {
          reason: err.message,
          hint: err.hint,
        };
      }
    }
    errorBanner.value = formatError(err);
    bannerFromNetwork = isConsoleApiError(err) && err.code === "network";
    return false;
  }

  function stopStreams(): void {
    convStream?.stop();
    convStream = null;
    globalStream?.stop();
    globalStream = null;
  }

  function startGlobalStream(): void {
    globalStream?.stop();
    globalStream = consoleApi.openGlobalStream({
      getAfter: () => globalEventSeq,
      onState(state, err) {
        if (state === "open") {
          connection.value = "live";
        } else if (state === "connecting") {
          if (connection.value !== "live") connection.value = "syncing";
        } else {
          connection.value = "disconnected";
          if (isConsoleApiError(err) && err.status === 401) handleApiError(err);
        }
      },
      onEvent(envelope) {
        noteReachable();
        const seq = typeof envelope.seq === "number" ? envelope.seq : 0;
        globalEventSeq = Math.max(globalEventSeq, seq);
        latestSeq.value = Math.max(latestSeq.value, seq);
        const kind = typeof envelope.type === "string" ? envelope.type : "";
        if (kind.startsWith("console.") || kind.startsWith("ask.")) {
          void refreshSidebarAndActive();
        }
      },
    });
  }

  function startConversationStream(conversationId: string): void {
    convStream?.stop();
    convStream = consoleApi.openConversationStream(conversationId, {
      onReady() {
        if (activeConversationId.value !== conversationId || isSwitchingConversation.value) return;
        void syncActiveConversation();
      },
      onState(state, err) {
        if (activeConversationId.value !== conversationId) {
          if (state === "down" && err && isConsoleApiError(err) && err.status === 401) {
            handleApiError(err);
          }
          return;
        }
        if (state === "open") {
          connection.value = "live";
        } else if (state === "connecting") {
          connection.value = "syncing";
        } else {
          connection.value = "disconnected";
          if (err && isConsoleApiError(err) && err.status === 401) {
            handleApiError(err);
          }
        }
      },
      onFrame(frame: StreamFrame) {
        if (activeConversationId.value !== conversationId || isSwitchingConversation.value) return;
        const turn = activeConversation.value?.turns.find((t) => t.turn === frame.turn);
        const currentBuf = streamingByTurn.value.get(frame.turn);
        const nextBuf = applyStreamFrame(
          currentBuf,
          frame,
          turn?.partial_text ?? null,
          turn?.partial_offset ?? null,
        );
        const nextMap = new Map(streamingByTurn.value);
        nextMap.set(frame.turn, nextBuf);
        streamingByTurn.value = nextMap;
        if (frame.seq > latestSeq.value) {
          latestSeq.value = frame.seq;
        }
      },
    });
  }

  async function loadQuotas(): Promise<void> {
    try {
      const { quotas: q, directory } = await consoleApi.fetchQuotasAndModels();
      quotas.value = q;
      modelDirectory.value = directory;
    } catch {
      // Non-fatal: quotas may be unavailable in minimal test servers
    }
  }

  async function loadSettings(): Promise<void> {
    try {
      const loaded = await consoleApi.getSettings();
      if (loaded.approval_default === "manual" || loaded.approval_default === "auto") {
        settings.value = loaded;
      }
    } catch {
      // Non-fatal: an older service has no settings route; the default stays "auto".
    }
  }

  /** Global default approval mode; applies from each member's next turn. */
  async function setApprovalDefault(mode: ApprovalMode): Promise<boolean> {
    clearError();
    try {
      await consoleApi.putSettings({ approval_default: mode });
      settings.value = { approval_default: mode };
      await loadSidebar();
      if (activeConversationId.value) {
        await syncActiveConversation(true);
      }
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  /** One conversation's approval mode; ``null`` follows the global default. */
  async function setConversationApproval(
    conversationId: string,
    mode: ApprovalMode | null,
  ): Promise<boolean> {
    clearError();
    try {
      await consoleApi.setConversationApproval(conversationId, mode);
      await loadSidebar();
      if (activeConversationId.value === conversationId) {
        await syncActiveConversation(true);
      }
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  async function refreshQuotas(): Promise<void> {
    try {
      quotas.value = await consoleApi.refreshQuotas();
    } catch (err) {
      handleApiError(err);
    }
  }

  async function loadSidebar(): Promise<void> {
    const [projList, convList] = await Promise.all([
      consoleApi.listProjects(),
      consoleApi.listConversations(),
    ]);
    projects.value = projList;
    conversations.value = convList;
    consoleDisabled.value = null;
  }

  // At most one refresh round runs at a time; events arriving meanwhile queue exactly one more.
  let refreshRunning = false;
  let refreshQueued = false;

  async function refreshSidebarAndActive(): Promise<void> {
    if (refreshRunning) {
      refreshQueued = true;
      return;
    }
    refreshRunning = true;
    try {
      do {
        refreshQueued = false;
        try {
          await loadSidebar();
          if (activeConversationId.value) {
            await syncActiveConversation();
          }
        } catch (err) {
          handleApiError(err);
        }
      } while (refreshQueued);
    } finally {
      refreshRunning = false;
    }
  }

  async function syncActiveConversation(forceFull = false): Promise<void> {
    const id = activeConversationId.value;
    if (!id) return;

    const existing = syncStates.get(id);
    if (existing) {
      existing.pending = true;
      existing.pendingForceFull = existing.pendingForceFull || forceFull;
      await existing.promise;
      return;
    }

    const state = {
      pending: true,
      pendingForceFull: forceFull,
      promise: Promise.resolve(),
    };

    const run = async () => {
      try {
        while (state.pending) {
          if (activeConversationId.value !== id) break;
          const useForceFull = state.pendingForceFull;
          state.pending = false;
          state.pendingForceFull = false;

          const afterSeq = useForceFull ? 0 : (activeConversation.value?.latest_seq ?? 0);
          const delta = await consoleApi.getConversation(id, afterSeq);
          if (activeConversationId.value !== id) break;

          const merged = mergeConversationView(activeConversation.value, delta, afterSeq === 0);
          activeConversation.value = merged;
          if (merged.latest_seq > latestSeq.value) {
            latestSeq.value = merged.latest_seq;
          }
          // Clean up streaming buffers for ended turns
          const endedTurnIds = new Set(
            merged.turns.filter((t) => t.phase === "ended").map((t) => t.turn),
          );
          if (endedTurnIds.size > 0 && streamingByTurn.value.size > 0) {
            const nextMap = new Map(streamingByTurn.value);
            let changed = false;
            for (const tid of endedTurnIds) {
              if (nextMap.delete(tid)) changed = true;
            }
            if (changed) streamingByTurn.value = nextMap;
          }
        }
      } catch (err) {
        if (activeConversationId.value === id || (isConsoleApiError(err) && err.status === 401)) {
          handleApiError(err);
        }
      } finally {
        syncStates.delete(id);
      }
    };

    state.promise = run();
    syncStates.set(id, state);
    await state.promise;
  }

  async function selectConversation(conversationId: string): Promise<void> {
    const mySeq = ++selectionSeq;
    targetConversationId.value = conversationId;
    isSwitchingConversation.value = true;
    convStream?.stop();
    convStream = null;
    clearError();
    attachmentError.value = null;
    streamingByTurn.value = new Map();
    try {
      const view = await consoleApi.getConversation(conversationId, 0);
      if (mySeq !== selectionSeq) return;
      activeConversation.value = view;
      if (view.latest_seq > latestSeq.value) {
        latestSeq.value = view.latest_seq;
      }
      isSwitchingConversation.value = false;
      startConversationStream(conversationId);
    } catch (err) {
      if (mySeq !== selectionSeq) return;
      targetConversationId.value = activeConversation.value?.conversation.id ?? null;
      isSwitchingConversation.value = false;
      handleApiError(err);
    }
  }

  async function init(): Promise<void> {
    authState.value = "checking";
    clearError();
    try {
      const signedIn = await consoleApi.establishSession();
      if (!signedIn) {
        authState.value = "needs_token";
        connection.value = "disconnected";
        return;
      }
      authState.value = "ready";
      await loadSidebar();
      void loadQuotas();
      void loadSettings();
      startGlobalStream();
      const firstVisible = conversations.value.find((c) => !c.hidden);
      if (firstVisible) {
        await selectConversation(firstVisible.id);
      } else {
        connection.value = "live";
      }
    } catch (err) {
      handleApiError(err);
    }
  }

  async function submitToken(tokenValue: string): Promise<void> {
    const trimmed = tokenValue.trim();
    if (!trimmed) {
      errorBanner.value = "请输入访问令牌";
      bannerFromNetwork = false;
      return;
    }
    await consoleApi.setToken(trimmed);
    await init();
  }

  async function createProject(body: ProjectBody): Promise<ProjectView | null> {
    clearError();
    try {
      const proj = await consoleApi.createProject(body);
      await loadSidebar();
      return proj;
    } catch (err) {
      handleApiError(err);
      return null;
    }
  }

  async function createConversation(
    body: ConversationBody,
    initialMembers: MemberBody[] = [],
  ): Promise<ConversationSummary | null> {
    clearError();
    try {
      const conv = await consoleApi.createConversation(body);
      for (const m of initialMembers) {
        await consoleApi.addMember(conv.id, m);
      }
      await loadSidebar();
      await selectConversation(conv.id);
      return conv;
    } catch (err) {
      handleApiError(err);
      return null;
    }
  }

  /** Sends a conversation patch and refreshes what the patch changed; throws on failure. */
  async function applyConversationPatch(
    conversationId: string,
    patch: ConversationPatch,
  ): Promise<void> {
    await consoleApi.patchConversation(conversationId, patch);
    await loadSidebar();
    if (patch.hidden && activeConversationId.value === conversationId) {
      // Deleting the open conversation returns to the empty workbench.
      selectionSeq += 1;
      targetConversationId.value = null;
      isSwitchingConversation.value = false;
      convStream?.stop();
      convStream = null;
      activeConversation.value = null;
    } else if (activeConversationId.value === conversationId) {
      await syncActiveConversation(true);
    }
  }

  async function patchConversation(
    conversationId: string,
    patch: ConversationPatch,
  ): Promise<boolean> {
    clearError();
    try {
      await applyConversationPatch(conversationId, patch);
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  /**
   * Runs one sidebar action and reports its failure as text for the menu to show in place.
   * A 401 still sends the user to the token prompt.
   */
  async function inlineAction(run: () => Promise<void>): Promise<string | null> {
    try {
      await run();
      return null;
    } catch (err) {
      if (isConsoleApiError(err) && err.status === 401) handleApiError(err);
      return formatError(err);
    }
  }

  function renameConversation(conversationId: string, title: string): Promise<string | null> {
    return inlineAction(() => applyConversationPatch(conversationId, { title }));
  }

  /** Delete = hide. The backend answers 409 while a member is still working. */
  function deleteConversation(conversationId: string): Promise<string | null> {
    return inlineAction(() => applyConversationPatch(conversationId, { hidden: true }));
  }

  /** Ask the service to name the conversation; the title is stored before it answers. */
  function suggestConversationTitle(conversationId: string): Promise<string | null> {
    return inlineAction(async () => {
      await consoleApi.suggestConversationTitle(conversationId);
      await loadSidebar();
      if (activeConversationId.value === conversationId) {
        await syncActiveConversation(true);
      }
    });
  }

  /** Set (`model` given) or clear (`null`) one vendor's default model and thinking effort. */
  async function changeDefaultModel(
    vendor: Vendor,
    model: string | null,
    confirmCautious = false,
    effort: string | null = null,
  ): Promise<boolean> {
    defaultModelError.value = null;
    defaultModelBusy.value = vendor;
    try {
      if (model) await consoleApi.setDefaultModel(vendor, model, confirmCautious, effort);
      else await consoleApi.resetDefaultModel(vendor);
      await loadQuotas();
      return true;
    } catch (err) {
      if (isConsoleApiError(err) && err.status === 401) handleApiError(err);
      defaultModelError.value = formatError(err);
      return false;
    } finally {
      defaultModelBusy.value = null;
    }
  }

  async function addMember(conversationId: string, body: MemberBody): Promise<boolean> {
    clearError();
    try {
      await consoleApi.addMember(conversationId, body);
      await syncActiveConversation(true);
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  async function updateMember(payload: MemberPatchPayload): Promise<boolean> {
    clearError();
    try {
      await consoleApi.patchMember(payload.memberId, {
        model: payload.model,
        effort: payload.effort,
        name: payload.name,
      });
      await syncActiveConversation(true);
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  async function removeMember(memberId: string): Promise<boolean> {
    clearError();
    try {
      await consoleApi.removeMember(memberId);
      await syncActiveConversation(true);
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  async function resendHistory(memberId: string): Promise<void> {
    clearError();
    try {
      await consoleApi.resendHistory(memberId);
      await syncActiveConversation(true);
    } catch (err) {
      handleApiError(err);
    }
  }

  async function submitMessage(payload: ComposerSubmitPayload): Promise<void> {
    if (isSwitchingConversation.value) return;
    const convId = activeConversationId.value;
    if (!convId || convId !== targetConversationId.value) return;
    if (sendingByConv.value.has(convId)) return;

    clearError();
    if (steerNoticeByConv.value.has(convId)) {
      const nextNotices = new Map(steerNoticeByConv.value);
      nextNotices.delete(convId);
      steerNoticeByConv.value = nextNotices;
    }

    const sentVersion = getDraft(convId).version;
    const nextSending = new Set(sendingByConv.value);
    nextSending.add(convId);
    sendingByConv.value = nextSending;

    const sig = JSON.stringify({
      convId,
      text: payload.text,
      recipients: payload.recipients,
      mode: payload.mode,
      quotes: payload.quotes,
      attachments: payload.attachments,
    });
    const prevFailed = lastFailedKeyByConv.get(convId);
    const clientKey =
      prevFailed && prevFailed.signature === sig ? prevFailed.key : makeClientKey();

    try {
      const result = await consoleApi.postMessage(convId, {
        client_key: clientKey,
        text: payload.text,
        recipients: payload.recipients,
        mode: payload.mode,
        quotes: payload.quotes,
        attachments: payload.attachments,
      });
      lastFailedKeyByConv.delete(convId);

      const currentDraft = getDraft(convId);
      if (currentDraft.version === sentVersion) {
        updateDraft(convId, (d) => ({
          ...d,
          text: "",
          quotes: [],
          attachments: [],
          version: d.version + 1,
        }));
      }

      if (result.steer !== null || result.duplicate) {
        const nextNotices = new Map(steerNoticeByConv.value);
        nextNotices.set(convId, {
          round: result.round,
          steer: result.steer,
          duplicate: result.duplicate,
          messageId: result.message,
          order: result.order,
        });
        steerNoticeByConv.value = nextNotices;
      }

      await Promise.all([
        loadSidebar(),
        activeConversationId.value === convId ? syncActiveConversation() : Promise.resolve(),
      ]);
    } catch (err) {
      if (isConsoleApiError(err) && err.code === "network") {
        lastFailedKeyByConv.set(convId, { signature: sig, key: clientKey });
      }
      if (activeConversationId.value === convId || (isConsoleApiError(err) && err.status === 401)) {
        handleApiError(err);
      }
    } finally {
      const next = new Set(sendingByConv.value);
      next.delete(convId);
      sendingByConv.value = next;
    }
  }

  async function stopTurn(turnId: string): Promise<void> {
    clearError();
    try {
      await consoleApi.stopTurn(turnId);
      await syncActiveConversation();
    } catch (err) {
      handleApiError(err);
    }
  }

  async function stopAllTurns(): Promise<void> {
    const turns = activeConversation.value?.turns ?? [];
    const active = turns.filter((t) => t.phase !== "ended" && !t.stopping);
    if (active.length === 0) return;
    clearError();
    try {
      await Promise.all(active.map((t) => consoleApi.stopTurn(t.turn)));
      await syncActiveConversation();
    } catch (err) {
      handleApiError(err);
    }
  }

  async function resolveApproval(payload: ResolveApprovalPayload): Promise<void> {
    clearError();
    try {
      await consoleApi.resolveApproval(payload.approval, payload.optionId);
      await syncActiveConversation();
    } catch (err) {
      handleApiError(err);
      await syncActiveConversation();
    }
  }

  async function uploadFiles(files: FileList | File[]): Promise<void> {
    if (isSwitchingConversation.value) return;
    const convId = activeConversationId.value;
    if (!convId || convId !== targetConversationId.value) return;
    clearError();
    attachmentError.value = null;
    const list = Array.from(files);
    uploadingCount.value += list.length;
    for (const file of list) {
      try {
        const uploaded = await consoleApi.uploadFile(file);
        if (uploaded.id) {
          updateDraft(convId, (d) => ({
            ...d,
            attachments: [...d.attachments, uploaded],
            version: d.version + 1,
          }));
        }
      } catch (err) {
        if (isConsoleApiError(err) && err.status === 401) {
          handleApiError(err);
        } else if (activeConversationId.value === convId) {
          // Show the reason next to the attachments instead of in the global banner.
          const label = file.name || "文件";
          const hint = isConsoleApiError(err) && err.hint ? ` ${err.hint}` : "";
          attachmentError.value = `「${label}」上传失败：${formatError(err)}${hint}`;
        }
      } finally {
        uploadingCount.value = Math.max(uploadingCount.value - 1, 0);
      }
    }
  }

  function removeAttachment(index: number): void {
    const convId = activeConversationId.value;
    if (!convId || isSwitchingConversation.value) return;
    updateDraft(convId, (d) => ({
      ...d,
      attachments: d.attachments.filter((_, idx) => idx !== index),
      version: d.version + 1,
    }));
  }

  async function openDelegationDetail(askId: string): Promise<void> {
    delegationLoading.value = true;
    delegationError.value = null;
    selectedDelegation.value = null;
    try {
      selectedDelegation.value = await consoleApi.getAskDetail(askId);
    } catch (err) {
      delegationError.value = formatError(err);
    } finally {
      delegationLoading.value = false;
    }
  }

  function closeDelegationDetail(): void {
    selectedDelegation.value = null;
    delegationError.value = null;
  }

  async function cancelDelegation(askId: string): Promise<void> {
    delegationError.value = null;
    try {
      await consoleApi.cancelAsk(askId);
      await Promise.all([
        openDelegationDetail(askId),
        syncActiveConversation(),
      ]);
    } catch (err) {
      delegationError.value = formatError(err);
    }
  }

  return {
    authState,
    consoleDisabled,
    projects,
    conversations,
    activeConversation,
    quotas,
    modelDirectory,
    defaultModelError,
    defaultModelBusy,
    settings,
    connection,
    latestSeq,
    errorBanner,
    steerNotice,
    streamingByTurn,
    draftText,
    draftRecipients,
    draftOrder,
    draftMode,
    pendingQuotes,
    pendingAttachments,
    isSwitchingConversation,
    isSendingActive,
    attachmentError,
    uploadingCount,
    selectedDelegation,
    delegationLoading,
    delegationError,
    init,
    submitToken,
    clearError,
    clearSteerNotice,
    clearAttachmentError,
    setDraftText,
    setDraftRecipients,
    setDraftOrder,
    setDraftMode,
    addQuote,
    removeQuote,
    stopStreams,
    selectConversation,
    syncActiveConversation,
    createProject,
    createConversation,
    patchConversation,
    renameConversation,
    deleteConversation,
    suggestConversationTitle,
    changeDefaultModel,
    setApprovalDefault,
    setConversationApproval,
    addMember,
    updateMember,
    removeMember,
    resendHistory,
    submitMessage,
    stopTurn,
    stopAllTurns,
    resolveApproval,
    uploadFiles,
    removeAttachment,
    openDelegationDetail,
    closeDelegationDetail,
    cancelDelegation,
    refreshQuotas,
    fetchImageBlob: consoleApi.fetchFileBlob,
  };
}
