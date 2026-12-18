<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import ApprovalTray from "./components/ApprovalTray.vue";
import ChatTimeline from "./components/ChatTimeline.vue";
import ComposerDock from "./components/ComposerDock.vue";
import QuotaModal from "./components/QuotaModal.vue";
import RightContextPanel from "./components/RightContextPanel.vue";
import SidebarNav from "./components/SidebarNav.vue";
import TopHeader from "./components/TopHeader.vue";
import type { DisabledNotice } from "./composables/useConsoleController";
import { usePrefs } from "./composables/usePrefs";
import type {
  ComposerSubmitPayload,
  ConnectionState,
  ConversationActions,
  ConversationSummary,
  ConversationView,
  MemberPatchPayload,
  ModelDirectoryView,
  MessageView,
  PendingAttachment,
  ProjectView,
  Quote,
  ResolveApprovalPayload,
  RoundMode,
  SteerNotice,
  Vendor,
  VendorQuotaInfo,
} from "./types/console";
import { transferHasFiles } from "./utils/attachments";
import type { StreamingBuffer } from "./utils/timeline";
import { messageTimeOrRound, useMinuteNow } from "./utils/time";

const props = withDefaults(
  defineProps<{
    projects?: readonly ProjectView[];
    conversations?: readonly ConversationSummary[];
    activeConversation?: ConversationView | null;
    quotas?: readonly VendorQuotaInfo[];
    connection?: ConnectionState;
    latestSeq?: number;
    errorBanner?: string | null;
    steerNotice?: SteerNotice | null;
    consoleDisabled?: DisabledNotice | null;
    externalAttachments?: readonly PendingAttachment[];
    externalQuotes?: readonly Quote[];
    externalDraftText?: string;
    externalRecipients?: readonly string[] | null;
    externalOrder?: readonly string[] | null;
    externalMode?: Exclude<RoundMode, "single">;
    composerDisabled?: boolean;
    composerSending?: boolean;
    streamingByTurn?: ReadonlyMap<string, StreamingBuffer>;
    fetchImageBlob?: (path: string) => Promise<Blob>;
    modelDirectory?: ModelDirectoryView | null;
    conversationActions?: ConversationActions;
    defaultModelBusy?: Vendor | null;
    defaultModelError?: string | null;
    attachmentError?: string | null;
    uploadingCount?: number;
    focusTarget?: { id: string; n: number } | null;
  }>(),
  {
    projects: () => [],
    conversations: () => [],
    activeConversation: null,
    quotas: () => [],
    connection: "disconnected",
    latestSeq: 0,
    errorBanner: null,
    streamingByTurn: () => new Map(),
  },
);

const emit = defineEmits<{
  selectConversation: [conversationId: string];
  newConversation: [projectId: string | null];
  addProject: [];
  openSearch: [];
  openSettings: [];
  openMore: [];
  submitMessage: [payload: ComposerSubmitPayload];
  stopTurn: [turnId: string];
  stopAll: [];
  attach: [];
  uploadFiles: [files: FileList | File[]];
  dismissAttachmentError: [];
  removeAttachment: [index: number];
  resolveApproval: [payload: ResolveApprovalPayload];
  resendHistory: [memberId: string];
  updateMember: [payload: MemberPatchPayload];
  addMember: [];
  editMember: [memberId: string];
  selectDelegation: [askId: string];
  refreshQuotas: [];
  setDefaultModel: [
    vendor: Vendor,
    model: string | null,
    confirmCautious: boolean,
    effort: string | null,
  ];
  dismissError: [];
  dismissSteer: [];
  updateDraftText: [value: string];
  updateRecipients: [recipients: string[]];
  updateOrder: [order: string[]];
  updateMode: [mode: Exclude<RoundMode, "single">];
  addQuote: [quote: Quote];
  removeQuote: [index: number];
}>();

const {
  theme,
  showSide,
  hideNav,
  collapsedProjects,
  collapsedMessages,
  toggleTheme,
  toggleSide,
  setShowSide,
  toggleNav,
  toggleProjectCollapsed,
  setMessageCollapsed,
} = usePrefs();

const mobileNavOpen = ref(false);
const quotaModalOpen = ref(false);
const pendingQuotes = ref<Quote[]>([]);
const pendingAttachments = ref<string[]>([]);

const activeMembers = computed(() => props.activeConversation?.members ?? []);
const activeMessages = computed(() => props.activeConversation?.messages ?? []);
const now = useMinuteNow();

/** A pending quote's label: the quoted message's time, or its round when it has none. */
function quoteTime(q: { message: string; round: number }): string {
  const quoted = activeMessages.value.find((m) => m.id === q.message);
  return messageTimeOrRound(quoted?.at, q.round, now.value);
}
/** The member whose delegation notice a quote points at (T-186), or null. */
function noticeOwner(q: { message: string }): string | null {
  return activeMessages.value.find((m) => m.id === q.message)?.notice?.member ?? null;
}
const activeTurns = computed(() => props.activeConversation?.turns ?? []);
const activeDelegations = computed(() => props.activeConversation?.delegations ?? []);
const activeApprovals = computed(() => props.activeConversation?.approvals ?? []);
const activeProject = computed(() => props.activeConversation?.project ?? null);
const activeSummary = computed(() => props.activeConversation?.conversation ?? null);
const resolvedAttachments = computed<readonly (string | PendingAttachment)[]>(
  () => props.externalAttachments ?? pendingAttachments.value,
);
const resolvedQuotes = computed<readonly Quote[]>(
  () => props.externalQuotes ?? pendingQuotes.value,
);

function handleToggleNav(): void {
  if (typeof window !== "undefined" && window.innerWidth <= 840) {
    mobileNavOpen.value = !mobileNavOpen.value;
  } else {
    toggleNav();
  }
}

function handleSelectConversation(id: string): void {
  mobileNavOpen.value = false;
  if (!props.externalQuotes) {
    pendingQuotes.value = [];
  }
  emit("selectConversation", id);
}

function handleToggleFold(messageId: string): void {
  const next = !collapsedMessages.value.has(messageId);
  setMessageCollapsed(messageId, next);
}

function handleQuoteMessage(msg: MessageView): void {
  const excerpt = msg.text.slice(0, 60).replace(/\s+/g, " ").trim();
  const quote: Quote = {
    message: msg.id,
    author: msg.author,
    round: msg.round,
    start: null,
    end: null,
    excerpt,
  };
  if (props.externalQuotes) {
    emit("addQuote", quote);
  } else {
    pendingQuotes.value = [...pendingQuotes.value, quote];
  }
}

function handleRemoveQuote(index: number): void {
  if (props.externalQuotes) {
    emit("removeQuote", index);
  } else {
    pendingQuotes.value = pendingQuotes.value.filter((_, idx) => idx !== index);
  }
}

function handleRemoveAttachment(index: number): void {
  if (props.externalAttachments) {
    emit("removeAttachment", index);
  } else {
    pendingAttachments.value = pendingAttachments.value.filter((_, idx) => idx !== index);
  }
}

function handleSubmit(payload: ComposerSubmitPayload): void {
  emit("submitMessage", payload);
  if (!props.externalQuotes) {
    pendingQuotes.value = [];
  }
  if (!props.externalAttachments) {
    pendingAttachments.value = [];
  }
}

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    mobileNavOpen.value = false;
    quotaModalOpen.value = false;
    setShowSide(false);
  }
}

// A file dropped outside the composer must not make the browser navigate to it.
function preventStrayFileDrop(event: DragEvent): void {
  if (transferHasFiles(event.dataTransfer)) event.preventDefault();
}

onMounted(() => {
  window.addEventListener("keydown", handleKeydown);
  window.addEventListener("dragover", preventStrayFileDrop);
  window.addEventListener("drop", preventStrayFileDrop);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleKeydown);
  window.removeEventListener("dragover", preventStrayFileDrop);
  window.removeEventListener("drop", preventStrayFileDrop);
});
</script>

<template>
  <div
    class="console-shell"
    :class="{
      'hide-nav': hideNav,
      'show-side': showSide,
      'mobile-nav-open': mobileNavOpen,
    }"
  >
    <SidebarNav
      :projects="projects"
      :conversations="conversations"
      :active-conversation-id="activeSummary?.id ?? null"
      :collapsed-projects="collapsedProjects"
      :connection="connection"
      :latest-seq="activeConversation?.latest_seq ?? latestSeq"
      :theme="theme"
      :conversation-actions="conversationActions"
      @select-conversation="handleSelectConversation"
      @new-conversation="emit('newConversation', $event)"
      @add-project="emit('addProject')"
      @open-search="emit('openSearch')"
      @open-quota="quotaModalOpen = true"
      @open-settings="emit('openSettings')"
      @toggle-theme="toggleTheme"
      @toggle-nav="handleToggleNav"
      @toggle-project="toggleProjectCollapsed"
    />

    <main class="main-stage">
      <TopHeader
        :project="activeProject"
        :conversation-title="activeSummary?.title ?? ''"
        :members="activeMembers"
        :show-side="showSide"
        :theme="theme"
        @toggle-nav="handleToggleNav"
        @toggle-side="toggleSide"
        @toggle-theme="toggleTheme"
        @open-more="emit('openMore')"
      />

      <div class="workspace-body">
        <div class="chat-pane">
          <ChatTimeline
            :has-conversation="Boolean(activeConversation)"
            :members="activeMembers"
            :messages="activeMessages"
            :turns="activeTurns"
            :collapsed-messages="collapsedMessages"
            :streaming-by-turn="streamingByTurn"
            :error-message="errorBanner"
            :console-disabled="consoleDisabled"
            :fetch-image-blob="fetchImageBlob"
            :focus-target="focusTarget"
            @toggle-fold="handleToggleFold"
            @stop-turn="emit('stopTurn', $event)"
            @resend-history="emit('resendHistory', $event)"
            @quote-message="handleQuoteMessage"
            @dismiss-error="emit('dismissError')"
            @new-conversation="emit('newConversation', $event)"
            @add-project="emit('addProject')"
            @add-member="emit('addMember')"
          />

          <ApprovalTray
            :approvals="activeApprovals"
            :members="activeMembers"
            @resolve="emit('resolveApproval', $event)"
          />

          <ComposerDock
            :members="activeMembers"
            :busy="Boolean(activeSummary?.busy)"
            :disabled="!activeConversation || composerDisabled"
            :sending="composerSending"
            :external-draft-text="externalDraftText"
            :external-recipients="externalRecipients"
            :external-order="externalOrder"
            :external-mode="externalMode"
            :pending-quotes="resolvedQuotes"
            :quote-time="quoteTime"
            :notice-owner="noticeOwner"
            :pending-attachments="resolvedAttachments"
            :fetch-image-blob="fetchImageBlob"
            :steer-notice="steerNotice"
            :model-directory="modelDirectory"
            :attachment-error="attachmentError"
            :uploading-count="uploadingCount"
            @submit="handleSubmit"
            @stop-all="emit('stopAll')"
            @attach="emit('attach')"
            @upload-files="emit('uploadFiles', $event)"
            @remove-quote="handleRemoveQuote"
            @remove-attachment="handleRemoveAttachment"
            @dismiss-steer="emit('dismissSteer')"
            @dismiss-attachment-error="emit('dismissAttachmentError')"
            @add-member="emit('addMember')"
            @update-member="emit('updateMember', $event)"
            @update-draft-text="emit('updateDraftText', $event)"
            @update-recipients="emit('updateRecipients', $event)"
            @update-order="emit('updateOrder', $event)"
            @update-mode="emit('updateMode', $event)"
          />
        </div>

        <RightContextPanel
          :show="showSide"
          :members="activeMembers"
          :delegations="activeDelegations"
          :project="activeProject"
          :directory="modelDirectory"
          @close="setShowSide(false)"
          @add-member="emit('addMember')"
          @edit-member="emit('editMember', $event)"
          @select-delegation="emit('selectDelegation', $event)"
        />
      </div>
    </main>

    <QuotaModal
      :open="quotaModalOpen"
      :quotas="quotas"
      :directory="modelDirectory"
      :busy-vendor="defaultModelBusy"
      :default-error="defaultModelError"
      @close="quotaModalOpen = false"
      @refresh="emit('refreshQuotas')"
      @set-default="
        (vendor, model, confirm, effort) => emit('setDefaultModel', vendor, model, confirm, effort)
      "
    />
  </div>
</template>
