<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import App from "./App.vue";
import ConsoleSettingsModal from "./components/ConsoleSettingsModal.vue";
import ConversationSettingsModal from "./components/ConversationSettingsModal.vue";
import DelegationModal from "./components/DelegationModal.vue";
import MemberModal from "./components/MemberModal.vue";
import NewConversationModal from "./components/NewConversationModal.vue";
import ProjectModal from "./components/ProjectModal.vue";
import SearchModal from "./components/SearchModal.vue";
import TokenGateModal from "./components/TokenGateModal.vue";
import { useConsoleController } from "./composables/useConsoleController";
import type {
  ApprovalMode,
  ConversationActions,
  ConversationBody,
  ConversationPatch,
  MemberBody,
  MemberPatchPayload,
  ProjectBody,
  Vendor,
} from "./types/console";

const ctrl = useConsoleController();

const projectModalOpen = ref(false);
const newConvModalOpen = ref(false);
const newConvDefaultProject = ref<string | null>(null);
const searchModalOpen = ref(false);
const focusTarget = ref<{ id: string; n: number } | null>(null);
let focusCount = 0;

async function openSearchedMessage(conversationId: string, messageId: string): Promise<void> {
  await ctrl.selectConversation(conversationId);
  focusTarget.value = { id: messageId, n: ++focusCount };
}
const convSettingsOpen = ref(false);
const globalSettingsOpen = ref(false);
const memberModalOpen = ref(false);
const delegationModalOpen = ref(false);
const editingMemberId = ref<string | null>(null);
const newConvError = ref<string | null>(null);
const newConvBusy = ref(false);
/** A project this dialog already registered, so a retry after a failed create reuses it. */
let registeredProject: { path: string; id: string } | null = null;

const editingMember = computed(() =>
  editingMemberId.value
    ? (ctrl.activeConversation.value?.members.find((m) => m.id === editingMemberId.value) ?? null)
    : null,
);

const conversationActions: ConversationActions = {
  rename: (id, title) => ctrl.renameConversation(id, title),
  suggestTitle: (id) => ctrl.suggestConversationTitle(id),
  remove: (id) => ctrl.deleteConversation(id),
};

function openNewConversation(projectId: string | null): void {
  newConvDefaultProject.value = projectId;
  newConvError.value = null;
  registeredProject = null;
  newConvModalOpen.value = true;
}

function openAddMember(): void {
  editingMemberId.value = null;
  memberModalOpen.value = true;
}

function openEditMember(memberId: string): void {
  editingMemberId.value = memberId;
  memberModalOpen.value = true;
}

function closeMemberModal(): void {
  memberModalOpen.value = false;
  editingMemberId.value = null;
}

function handleSetDefaultModel(
  vendor: Vendor,
  model: string | null,
  confirmCautious: boolean,
  effort: string | null,
): void {
  void ctrl.changeDefaultModel(vendor, model, confirmCautious, effort);
}

async function handleCreateProject(body: ProjectBody): Promise<void> {
  const proj = await ctrl.createProject(body);
  if (proj) {
    projectModalOpen.value = false;
  }
}

async function handleCreateConversation(
  body: ConversationBody,
  initialMembers: MemberBody[],
  newProject?: ProjectBody,
): Promise<void> {
  if (newConvBusy.value) return;
  newConvBusy.value = true;
  newConvError.value = null;
  try {
    let target = body;
    if (newProject) {
      // Register the project first; if that fails no conversation is created.
      let projectId =
        registeredProject?.path === newProject.path ? registeredProject.id : null;
      if (!projectId) {
        const proj = await ctrl.createProject(newProject);
        if (!proj) {
          newConvError.value = ctrl.errorBanner.value ?? "创建项目失败";
          return;
        }
        registeredProject = { path: newProject.path, id: proj.id };
        projectId = proj.id;
      }
      target = { ...body, project: projectId };
    }
    const conv = await ctrl.createConversation(target, initialMembers);
    if (conv) {
      newConvModalOpen.value = false;
    } else {
      newConvError.value = ctrl.errorBanner.value ?? "创建对话失败";
    }
  } finally {
    newConvBusy.value = false;
  }
}

async function handleSaveConvSettings(
  conversationId: string,
  patch: ConversationPatch,
): Promise<void> {
  const ok = await ctrl.patchConversation(conversationId, patch);
  if (ok) {
    convSettingsOpen.value = false;
  }
}

async function handleSaveGlobalSettings(mode: ApprovalMode): Promise<void> {
  const ok = await ctrl.setApprovalDefault(mode);
  if (ok) {
    globalSettingsOpen.value = false;
  }
}

function handleOpenInNewDirectory(projectId: string | null): void {
  convSettingsOpen.value = false;
  openNewConversation(projectId);
}

async function handleAddMember(body: MemberBody): Promise<void> {
  const convId = ctrl.activeConversation.value?.conversation.id;
  if (!convId) return;
  const ok = await ctrl.addMember(convId, body);
  if (ok) {
    memberModalOpen.value = false;
  }
}

async function handleUpdateMember(payload: MemberPatchPayload): Promise<void> {
  const ok = await ctrl.updateMember(payload);
  if (ok) {
    closeMemberModal();
  }
}

async function handleRemoveMember(memberId: string): Promise<void> {
  const ok = await ctrl.removeMember(memberId);
  if (ok) {
    closeMemberModal();
  }
}

function handleSelectDelegation(askId: string): void {
  delegationModalOpen.value = true;
  void ctrl.openDelegationDetail(askId);
}

function handleCloseDelegation(): void {
  delegationModalOpen.value = false;
  ctrl.closeDelegationDetail();
}

function handleGlobalKeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    searchModalOpen.value = !searchModalOpen.value;
  } else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "n") {
    event.preventDefault();
    openNewConversation(null);
  } else if (event.key === "Escape") {
    projectModalOpen.value = false;
    newConvModalOpen.value = false;
    searchModalOpen.value = false;
    convSettingsOpen.value = false;
    closeMemberModal();
    handleCloseDelegation();
  }
}

onMounted(() => {
  window.addEventListener("keydown", handleGlobalKeydown);
  void ctrl.init();
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleGlobalKeydown);
  ctrl.stopStreams();
});
</script>

<template>
  <App
    :projects="ctrl.projects.value"
    :conversations="ctrl.conversations.value"
    :active-conversation="ctrl.activeConversation.value"
    :quotas="ctrl.quotas.value"
    :connection="ctrl.connection.value"
    :latest-seq="ctrl.latestSeq.value"
    :error-banner="ctrl.errorBanner.value"
    :steer-notice="ctrl.steerNotice.value"
    :console-disabled="ctrl.consoleDisabled.value"
    :external-attachments="ctrl.pendingAttachments.value"
    :external-quotes="ctrl.pendingQuotes.value"
    :external-draft-text="ctrl.draftText.value"
    :external-recipients="ctrl.draftRecipients.value"
    :external-order="ctrl.draftOrder.value"
    :external-mode="ctrl.draftMode.value"
    :composer-disabled="ctrl.isSwitchingConversation.value"
    :composer-sending="ctrl.isSendingActive.value"
    :streaming-by-turn="ctrl.streamingByTurn.value"
    :fetch-image-blob="ctrl.fetchImageBlob"
    :model-directory="ctrl.modelDirectory.value"
    :conversation-actions="conversationActions"
    :default-model-busy="ctrl.defaultModelBusy.value"
    :default-model-error="ctrl.defaultModelError.value"
    :attachment-error="ctrl.attachmentError.value"
    :uploading-count="ctrl.uploadingCount.value"
    :focus-target="focusTarget"
    @select-conversation="ctrl.selectConversation"
    @new-conversation="openNewConversation"
    @add-project="projectModalOpen = true"
    @open-search="searchModalOpen = true"
    @open-settings="globalSettingsOpen = true"
    @open-more="convSettingsOpen = Boolean(ctrl.activeConversation.value)"
    @submit-message="ctrl.submitMessage"
    @stop-turn="ctrl.stopTurn"
    @stop-all="ctrl.stopAllTurns"
    @upload-files="ctrl.uploadFiles"
    @remove-attachment="ctrl.removeAttachment"
    @resolve-approval="ctrl.resolveApproval"
    @resend-history="ctrl.resendHistory"
    @dismiss-attachment-error="ctrl.clearAttachmentError"
    @update-member="ctrl.updateMember"
    @add-member="openAddMember"
    @edit-member="openEditMember"
    @set-default-model="handleSetDefaultModel"
    @select-delegation="handleSelectDelegation"
    @refresh-quotas="ctrl.refreshQuotas"
    @dismiss-error="ctrl.clearError"
    @dismiss-steer="ctrl.clearSteerNotice"
    @update-draft-text="ctrl.setDraftText"
    @update-recipients="ctrl.setDraftRecipients"
    @update-order="ctrl.setDraftOrder"
    @update-mode="ctrl.setDraftMode"
    @add-quote="ctrl.addQuote"
    @remove-quote="ctrl.removeQuote"
  />

  <TokenGateModal
    :open="ctrl.authState.value === 'needs_token'"
    :error-message="ctrl.errorBanner.value"
    @submit="ctrl.submitToken"
  />

  <ProjectModal
    :open="projectModalOpen"
    @close="projectModalOpen = false"
    @submit="handleCreateProject"
  />

  <NewConversationModal
    :open="newConvModalOpen"
    :projects="ctrl.projects.value"
    :default-project-id="newConvDefaultProject"
    :error="newConvError"
    :busy="newConvBusy"
    @close="newConvModalOpen = false"
    @submit="handleCreateConversation"
  />

  <SearchModal
    :open="searchModalOpen"
    :conversations="ctrl.conversations.value"
    :projects="ctrl.projects.value"
    @close="searchModalOpen = false"
    @select="ctrl.selectConversation"
    @select-message="openSearchedMessage"
  />

  <ConversationSettingsModal
    :open="convSettingsOpen"
    :conversation="ctrl.activeConversation.value"
    :projects="ctrl.projects.value"
    :approval-default="ctrl.settings.value.approval_default"
    @close="convSettingsOpen = false"
    @save="handleSaveConvSettings"
    @set-approval="ctrl.setConversationApproval"
    @open-in-new-directory="handleOpenInNewDirectory"
  />

  <ConsoleSettingsModal
    :open="globalSettingsOpen"
    :approval-default="ctrl.settings.value.approval_default"
    @close="globalSettingsOpen = false"
    @save="handleSaveGlobalSettings"
  />

  <MemberModal
    :open="memberModalOpen"
    :editing-member="editingMember"
    :directory="ctrl.modelDirectory.value"
    @close="closeMemberModal"
    @add="handleAddMember"
    @update="handleUpdateMember"
    @remove="handleRemoveMember"
  />

  <DelegationModal
    :open="delegationModalOpen"
    :detail="ctrl.selectedDelegation.value"
    :loading="ctrl.delegationLoading.value"
    :error-message="ctrl.delegationError.value"
    @close="handleCloseDelegation"
    @cancel="ctrl.cancelDelegation"
  />
</template>
