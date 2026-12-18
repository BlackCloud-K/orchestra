export type Vendor = "claude" | "codex" | "agy";

export type RoundMode = "single" | "ordered" | "random" | "blind";

export type TurnOutcome =
  | "completed"
  | "failed"
  | "stopped"
  | "unconfirmed"
  | "interrupted";

export type TurnPhase = "dispatched" | "started" | "ended";

export type TurnEndReason =
  | "answered"
  | "rate_limited"
  | "send_failed"
  | "resume_failed"
  | "open_failed"
  | "delivery_unknown"
  | "crashed"
  | "stopped"
  | "stop_unconfirmed"
  | "restart"
  | "failed";

export type SteerResult = "injected" | "queued" | "unknown";

export type ApprovalKind = "command" | "file" | "mcp" | "other";

export type ApprovalOutcome = "allowed" | "denied" | "expired" | "cancelled";

export type MemberStatus =
  | "idle"
  | "queued"
  | "running"
  | "awaiting_approval"
  | "stopping"
  | "paused"
  | "unavailable";

export type DelegationStatus =
  | "dispatched"
  | "running"
  | "done_unclaimed"
  | "handed_back"
  | "cancelled"
  | "failed";

export type Capability = "available" | "unavailable" | "unverified";

export interface Quote {
  message: string;
  author: string;
  round: number;
  start: number | null;
  end: number | null;
  excerpt: string;
}

export interface MessageBody {
  client_key: string;
  text: string;
  recipients: string[];
  mode: RoundMode;
  quotes?: Quote[];
  attachments?: string[];
}

export interface MemberView {
  id: string;
  vendor: Vendor;
  model: string | null;
  effort: string | null;
  name: string | null;
  status: MemberStatus;
  reason: string | null;
  resets_at: string | null;
  generation: number;
  delegate: Capability;
  /** The user removed this member (T-179): only its history remains. */
  removed?: boolean;
}

export interface MessageView {
  id: string;
  seq: number;
  author: string;
  round: number;
  at?: string | null;
  text: string;
  chars: number | null;
  quotes: Quote[];
  attachments: string[];
  recipients: string[];
  mode: RoundMode | null;
  turn: string | null;
  sealed: boolean;
  revealed_seq: number | null;
  /** Delegation notices (author "orchestra", T-181): who is handed which requests. */
  notice?: NoticeView | null;
}

export interface NoticeItem {
  ask: string;
  target: Vendor;
  status: string;
}

export interface NoticeView {
  member: string;
  items: NoticeItem[];
}

export interface TurnView {
  turn: string;
  member: string;
  round: number;
  phase: TurnPhase;
  outcome: TurnOutcome | null;
  reason_code: TurnEndReason | null;
  resets_at: string | null;
  stopping: boolean;
  partial_text: string | null;
  partial_offset: number | null;
  steps: number | null;
  omitted: string[];
  message: string | null;
}

export interface AskParent {
  member: string;
  turn: string | null;
}

export interface DelegationView {
  ask_id: string;
  parent: AskParent;
  target: Vendor;
  status: DelegationStatus;
  model: string | null;
  /** T-171: the fields below are absent in older data; the graph reads each as unknown. */
  effort?: string | null;
  accepted_seq?: number | null;
  request_key?: string | null;
  accepted_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  delivered_at?: string | null;
  delivered_seq?: number | null;
  continue_from?: string | null;
  denied_count?: number;
  denied?: string[];
  reason?: string | null;
}

export interface ApprovalOption {
  id: string;
  label: string;
  allow: boolean;
}

export interface ApprovalPrompt {
  kind: ApprovalKind;
  title: string;
  detail: string;
  options: ApprovalOption[];
}

export interface ApprovalBinding {
  conversation: string;
  member: string;
  generation: number;
  turn: string;
}

export interface ApprovalView {
  approval: string;
  binding: ApprovalBinding;
  prompt: ApprovalPrompt;
  opened_at: string;
  expires_at: string;
}

/** How members are approved (T-158): manual asks item by item, auto follows the delegate grant. */
export type ApprovalMode = "manual" | "auto";

export interface ConsoleSettings {
  approval_default: ApprovalMode;
}

export interface ConversationSummary {
  id: string;
  title: string;
  project: string | null;
  hidden: boolean;
  busy: boolean;
  latest_seq: number;
  /** The conversation's own setting; null/absent follows the global default. */
  approval?: ApprovalMode | null;
  approval_effective?: ApprovalMode;
}

export interface ProjectView {
  id: string;
  title: string;
  path: string;
}

export interface ConversationView {
  conversation: ConversationSummary;
  project: ProjectView | null;
  members: MemberView[];
  messages: MessageView[];
  turns: TurnView[];
  delegations: DelegationView[];
  approvals: ApprovalView[];
  latest_seq: number;
}

export interface PostResult {
  message: string;
  round: number;
  order: string[];
  steer: SteerResult | null;
  duplicate: boolean;
}

export interface StreamFrame {
  turn: string;
  offset: number;
  text: string;
  seq: number;
}

export interface ApiErrorPayload {
  code: string;
  reason: string;
  hint?: string;
}

export type ConsoleTheme = "porcelain" | "warm";

export type ConnectionState = "live" | "syncing" | "disconnected";

export interface VendorQuotaInfo {
  vendor: Vendor;
  displayName: string;
  defaultModel: string | null;
  availableModels: string[];
  capability: Capability;
  fiveHourUsedPct: number | null;
  fiveHourResetsAt: string | null;
  weeklyUsedPct: number | null;
  weeklyResetsAt: string | null;
  estimated: boolean;
  reason?: string | null;
}

export interface ComposerSubmitPayload {
  text: string;
  recipients: string[];
  mode: RoundMode;
  quotes: Quote[];
  attachments: string[];
}

export interface ResolveApprovalPayload {
  approval: string;
  optionId: string;
}

export interface MemberPatchPayload {
  memberId: string;
  model?: string | null;
  effort?: string | null;
  name?: string | null;
}

export interface ProjectBody {
  path: string;
  title?: string | null;
}

export interface ConversationBody {
  title?: string | null;
  project?: string | null;
}

export interface ConversationPatch {
  title?: string | null;
  project?: string | null;
  hidden?: boolean | null;
}

/** Sidebar conversation menu actions; each resolves to a failure text, or `null` on success. */
export interface ConversationActions {
  rename: (conversationId: string, title: string) => Promise<string | null>;
  suggestTitle: (conversationId: string) => Promise<string | null>;
  remove: (conversationId: string) => Promise<string | null>;
}

export interface MemberBody {
  vendor: Vendor;
  model?: string | null;
  effort?: string | null;
  name?: string | null;
}

export interface MemberPatch {
  model?: string | null;
  effort?: string | null;
  name?: string | null;
}

export interface ResolveBody {
  option_id: string;
}

export interface ResolveResult {
  approval: string;
  outcome: ApprovalOutcome;
}

export interface PendingAttachment {
  id: string;
  name: string;
  size?: number;
}

export interface SteerNotice {
  round: number;
  steer: SteerResult | null;
  duplicate: boolean;
  messageId: string;
  order: string[];
}

export interface ModelReport {
  requested: string | null;
  resolved: string | null;
  observed: string | null;
}

export interface DeniedAction {
  action: string;
  reason: string | null;
  kind: "no_approval" | "policy" | null;
}

export interface AskItem {
  id: string;
  target: Vendor;
  status: string;
  model: ModelReport;
  effort: string | null;
  answer: string | null;
  path: string | null;
  denied_actions: DeniedAction[];
  reason: string | null;
  hint: string | null;
}

export interface AskSummary {
  id: string;
  target: Vendor;
  status: string;
  requested_model: string | null;
  resolved_model: string | null;
  observed_model: string | null;
  created_at: string;
  finished_at: string | null;
  cancel_requested: boolean;
}

export interface AskDetail {
  summary: AskSummary;
  item: AskItem;
  prompt: string | null;
  cwd: string | null;
  started_at: string | null;
  cancel_requested: boolean;
}

export interface AskCancelResponse {
  item: AskItem;
  cancelled: boolean;
  note: string | null;
}

export interface DirectoryModelInfo {
  key: string;
  id: string;
  name: string;
  traits: string | null;
  efforts: string[];
  default_effort: string | null;
  is_default: boolean;
  cautious: boolean;
  availability: string;
}

export interface VendorDirectoryInfo {
  vendor: Vendor;
  default_model: string | null;
  /** The default thinking effort of the vendor; null leaves the model's or the CLI's own. */
  default_effort?: string | null;
  default_problem: string | null;
  list_error: string | null;
  models: DirectoryModelInfo[];
}

export interface ModelDirectoryView {
  generated_at: string;
  vendors: VendorDirectoryInfo[];
  pools: Array<{
    vendor: Vendor;
    state: "fresh" | "stale" | "exhausted" | "paused" | "unknown";
    estimated: boolean;
    windows: Array<{
      name: string;
      used_percent: number;
      resets_at: string | null;
    }>;
  }>;
}

/** T-176: `GET /console/search`. The snippet is `before + match + after`. */
export interface SearchConversationHit {
  id: string;
  title: string;
  project: string | null;
}

export interface SearchMessageHit {
  conversation: string;
  conversation_title: string;
  message: string;
  seq: number;
  round: number;
  at?: string | null;
  author: string;
  author_label: string;
  before: string;
  match: string;
  after: string;
}

export interface SearchResult {
  query: string;
  conversations: SearchConversationHit[];
  messages: SearchMessageHit[];
  more_messages: boolean;
}
