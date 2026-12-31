// ── Shared data types ──

export interface JsonRpcResponse {
  jsonrpc: string;
  id: string;
  result?: Record<string, unknown>;
  error?: { code: number; message: string };
}

// ── Agent entry ──

export interface AgentEntry {
  id: string;       // `${host}:${port}`
  name: string;     // agent display name (from connect RPC agent_name)
  description?: string;
  host: string;
  port: number;
  token: string;
  source?: "manual" | "local";
  localAgentId?: string;
}

export interface BrainMetric {
  key: string;
  label: string;
  value: number;
  description?: string;
}

export interface BrainBodySnapshot {
  energy: number;
  energy_description?: string;
  mood_summary?: string;
  emotions: BrainMetric[];
  desires: BrainMetric[];
  hormones: BrainMetric[];
  somatic?: string;
  contradictions?: string[];
}

export interface BrainActivitySnapshot {
  id: string;
  category: "work" | "cognition" | "sleep" | "communication";
  kind: string;
  title: string;
  status: "queued" | "running" | "paused" | "completed" | "failed" | "cancelled";
  progress_summary?: string;
  current_step?: string;
  completed_steps?: number | null;
  total_steps?: number | null;
  pause_reason?: string;
  result_summary?: string;
  error_message?: string;
  person_id?: string | null;
  origin_session_id?: string;
  created_at: number;
  started_at?: number | null;
  updated_at: number;
  completed_at?: number | null;
}

export interface BrainIntentSnapshot {
  id: string;
  type: string;
  content: string;
  priority: number;
  source: string;
  scope_type: string;
  person_id: string;
  session_id: string;
  trigger_time: number;
  created_at: number;
  status: "pending";
}

export interface BrainSnapshot {
  revision: number;
  observed_at: number;
  living: {
    living?: string;
    living_since?: number;
    focus?: string;
    focus_summary?: string;
    focus_since?: number;
    last_intent?: { type?: string; summary?: string; actionable?: boolean; decided_at?: number } | null;
  };
  body: BrainBodySnapshot | null;
  relationship?: Record<string, unknown> | null;
  current_activity: BrainActivitySnapshot | null;
  active_activities: BrainActivitySnapshot[];
  pending_intents: BrainIntentSnapshot[];
  recent_activities: BrainActivitySnapshot[];
}

export interface ChatAttachment {
  id: string;
  name: string;
  mimeType: string;
  size: number;
  kind: "image" | "text" | "document" | "video" | "file";
  file: File;
  status: "uploading" | "ready" | "failed";
  progress: number;
  attachmentId?: string;
  error?: string;
}

export interface ArtifactTextSelection {
  kind: "text";
  page?: number;
  selectedText: string;
  contextBefore?: string;
  contextAfter?: string;
}

export interface ArtifactSpreadsheetSelection {
  kind: "spreadsheet";
  sheet: string;
  range: string;
  selectedText: string;
}

export interface ArtifactHtmlSelection {
  kind: "html";
  selector: string;
  tag: string;
  selectedText: string;
  outerHtml: string;
  contextBefore?: string;
  contextAfter?: string;
}

export interface ArtifactPresentationSelection {
  kind: "presentation";
  slide: number;
  elementId: string;
  elementType: "slide" | "text" | "shape" | "image" | "table" | "chart" | "line" | "formula" | "media" | "smartart";
  selectedText: string;
  sourceRevision: string;
  row?: number;
  column?: number;
}

export type ArtifactSelection = ArtifactTextSelection | ArtifactSpreadsheetSelection | ArtifactHtmlSelection | ArtifactPresentationSelection;

export interface ChatArtifactReference {
  artifactId: string;
  sessionId: string;
  selection?: ArtifactSelection;
  presentationMode?: "visualization_fullscreen" | "presentation_stage";
  // Renderer-only display fields are omitted by Electron; presentationMode is
  // the explicit exception used to preserve the fullscreen editing context.
  name?: string;
  mimeType?: string;
  size?: number;
  kind?: "image" | "audio" | "video" | "text" | "document" | "file" | "visualization";
  description?: string;
}


export interface LocalAgentInfo {
  agentId: string;
  name: string;
  description?: string;
  host: string;
  port: number;
  online: boolean;
  pid?: number;
  startedAt?: string;
}

export interface PersonBiometricStatus {
  person_id: string;
  display_name: string;
  voiceprint_enrolled: boolean;
  face_enrolled: boolean;
}

export type AgentLifecycleAction = "start" | "stop" | "restart";

export interface AgentLifecycleResult {
  ok: boolean;
  action: AgentLifecycleAction;
  agentId: string;
  message: string;
  runtimeSource?: "environment" | "config" | "virtualenv" | "bundled" | "path";
}

export interface AgentCreationResult {
  ok: boolean;
  name: string;
  description: string;
  message: string;
  agentId?: string;
  port?: number;
  runtimeSource?: "environment" | "config" | "virtualenv" | "bundled" | "path";
}

// ── Session (conversation) entry ──

export interface SessionEntry {
  id: string;       // unique session id
  name: string;     // user-given name or auto date-based
  createdAt: number; // timestamp ms
  updatedAt?: number;
  messageCount?: number;
  channel?: "desktop" | "ws" | "feishu" | "dingtalk" | string;
}

export interface ModelDefinition {
  id: string;
  name: string;
  context_window: number;
  max_tokens: number;
  reasoning: boolean;
  thinking_toggle: boolean;
  thinking_efforts: ThinkingEffort[];
  thinking_default_enabled: boolean;
  thinking_default_effort: ThinkingEffort;
  requires_reasoning_content_for_tools: boolean;
  supports_tools: boolean;
  input_modes: string[];
  supports_vision: boolean;
}

export type ThinkingEffort = "default" | "low" | "medium" | "high" | "max";

export interface ModelThinkingSelection {
  enabled: boolean;
  effort: ThinkingEffort;
}

export interface ModelProviderConfig {
  id: string;
  base_url: string;
  api_mode: string;
  secret_configured: boolean;
  secret_hint: string;
  models: ModelDefinition[];
}

export interface ModelConfigSnapshot {
  agent_id: string;
  selection: {
    primary: string;
    vision: string;
    thinking: Partial<ModelThinkingSelection>;
  };
  active: {
    primary: string;
    vision: string;
    thinking: Partial<ModelThinkingSelection>;
  };
  providers: ModelProviderConfig[];
  hashes: { global: string; agent: string };
}

export type ExecutionBackend = "protected_host" | "docker";

export interface ExecutionEnvironmentConfiguration {
  backend: ExecutionBackend;
  network: "enabled" | "disabled";
  resources: {
    cpu: number;
    memory_mb: number;
    pids: number;
  };
  docker: {
    image: string;
  };
}

export interface ExecutionEnvironmentRuntime {
  backend: ExecutionBackend | "unknown";
  display_name: string;
  strong_isolation: boolean;
  state: "ready" | "not_created" | "running" | "stopped" | "unavailable" | string;
  shell?: string;
  shell_runtime?: string;
  workspace_root?: string;
  docker_version?: string;
  image?: string;
  container_name?: string;
  network?: "enabled" | "disabled";
  error?: string;
}

export type MediaCapability = "image" | "tts" | "music" | "video";

export interface MediaServiceField {
  key: string;
  label: string;
  type: "secret" | "text" | "number" | "boolean" | "select";
  required: boolean;
  advanced: boolean;
  default?: string | number | boolean;
  options?: string[];
  minimum?: number;
  maximum?: number;
  step?: number;
}

export interface MediaServiceConfig {
  id: string;
  name: string;
  plugin: string;
  capability: MediaCapability;
  vendor: string;
  configured: boolean;
  enabled: boolean;
  secret_configured: boolean;
  secret_hint: string;
  restart_required: boolean;
  connection_kind: "remote" | "local" | "hybrid";
  fields: MediaServiceField[];
  values: Record<string, string | number | boolean | null>;
}

export interface MediaRuntimeToolStatus {
  id: "ffmpeg" | "ffprobe";
  name: string;
  available: boolean;
  version: string;
  path: string;
  error: string;
}

export interface MediaRuntimeStatus {
  ready: boolean;
  tools: MediaRuntimeToolStatus[];
}

export type ToolServiceCapability = "web_search";

export interface ToolServiceConfig {
  id: string;
  name: string;
  plugin: string;
  capability: ToolServiceCapability;
  vendor: string;
  configured: boolean;
  enabled: boolean;
  secret_configured: boolean;
  secret_hint: string;
  restart_required: boolean;
  fields: MediaServiceField[];
  values: Record<string, string | number | boolean | null>;
}

export type CapabilityStatus =
  | "not_acquired"
  | "disabled"
  | "preparing"
  | "needs_setup"
  | "ready"
  | "degraded"
  | "unavailable"
  | "error";

export interface CapabilityOutcome {
  id: string;
  name: string;
  description: string;
  available: boolean;
  limitations: string[];
}

export interface AgentCapability {
  id: string;
  name: string;
  summary: string;
  category: string;
  status: CapabilityStatus;
  enabled: boolean;
  outcomes: CapabilityOutcome[];
  examples: string[];
  issues: Array<{
    code: string;
    message: string;
    action?: {
      type: "open_settings";
      section: string;
      target: string;
      label: string;
    };
  }>;
  actions: Array<{
    type: "open_settings";
    section: string;
    target: string;
    label: string;
  }>;
  version: string;
  source: string;
  runtime_setup?: boolean;
}

export interface CapabilityRuntimeStatus {
  available: boolean;
  code: string;
  message: string;
  details: {
    executable_installed?: boolean;
    skills_installed?: boolean;
    skill_count?: number;
    authenticated?: boolean;
    configured?: boolean;
    name?: string;
    email?: string;
    tenant_name?: string;
    profile?: string;
    scopes?: string[];
    documentation_url?: string;
    setup_forms?: CapabilitySetupForm[];
  };
  actions: Array<"install" | "configure" | "authorize" | "disconnect">;
}

export type CapabilitySetupAction = "install" | "configure" | "authorize" | "disconnect";

export interface CapabilitySetupField {
  key: string;
  label: string;
  type: "text" | "secret" | "number" | "boolean" | "select";
  required?: boolean;
  value?: string | number | boolean;
  configured?: boolean;
  placeholder?: string;
  help?: string;
  options?: Array<{ value: string; label: string }>;
}

export interface CapabilitySetupForm {
  action: CapabilitySetupAction;
  scope: "agent" | "person";
  action_label?: string;
  title: string;
  description?: string;
  submit_label?: string;
  fields: CapabilitySetupField[];
}

export interface CapabilitySetupJob {
  id: string;
  action: string;
  state: "running" | "completed" | "failed";
  output: string;
  error: string;
  urls: string[];
  callback_mode?: "desktop" | "";
  started_at: number;
  completed_at?: number | null;
}

export interface CapabilityPackageInspection {
  valid: boolean;
  file_name: string;
  archive_size: number;
  sha256: string;
  entry_count?: number;
  uncompressed_size?: number;
  errors: string[];
  warnings: string[];
  manifest?: {
    schema_version: number;
    package: {
      id: string;
      name: string;
      version: string;
      description: string;
      publisher: string;
      license: string;
    };
    capabilities: Array<{ id: string; name: string; summary: string }>;
    permissions: Array<{ category: string; value: string }>;
    requirements: {
      xiaomei_brain: string;
      python: string;
      python_packages: string[];
      node_packages: string[];
      executables: string[];
    };
    runtimes?: Array<{
      id: string;
      kind: string;
      version: string;
      source: string;
      probe: string;
    }>;
    contents: Record<string, string[]>;
  };
}

export interface InstalledCapabilityPackage {
  id: string;
  name: string;
  version: string;
  sha256: string;
  publisher: string;
  description: string;
  installed_at: number;
  active: boolean;
  runtime_valid: boolean;
  issue: string;
  loaded: boolean;
  capabilities: Array<{ id: string; name: string; summary: string }>;
  permissions: Array<{ category: string; value: string }>;
  requirements: Record<string, unknown>;
  runtime: CapabilityPackageRuntimeStatus;
}

export interface CapabilityPackageRuntimeStatus {
  state: "not_prepared" | "preparing" | "ready" | "needs_setup";
  phase: string;
  progress: number;
  error: string;
  items: Array<{
    id: string;
    kind: string;
    version: string;
    state: string;
    phase: string;
    progress: number;
    error: string;
    path: string;
  }>;
}

export type ChatInvocationKind = "capability" | "skill" | "execution";

export interface InvocationProcessOption {
  id: string;
  name: string;
  description: string;
  stage_count: number;
}

export interface ComposerInvocationOption {
  id: string;
  name: string;
  description: string;
  kind: ChatInvocationKind;
  status?: string;
  tags?: string[];
  processes?: InvocationProcessOption[];
}

export interface ComposerInvocationCatalog {
  capabilities: ComposerInvocationOption[];
  skills: ComposerInvocationOption[];
  execution_modes: ComposerInvocationOption[];
}

export interface ChatInvocationSelection {
  kind: ChatInvocationKind;
  id: string;
  name: string;
  processTemplateId?: string;
  processName?: string;
}

// ── Bridge API ──

export interface TokenUsageTotals {
  input_tokens: number;
  output_tokens: number;
  cached_input_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  calls: number;
  exact_calls: number;
  estimated_calls: number;
  latency_ms: number;
  message_input_tokens: number;
  system_input_tokens: number;
  tool_input_tokens: number;
  skill_input_tokens: number;
  workspace_input_tokens: number;
}

export interface TokenUsageTurn extends TokenUsageTotals {
  turn_id: string;
  updated_at: number;
}

export interface TokenUsageBreakdown {
  provider?: string;
  model?: string;
  category?: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  calls: number;
}

export interface ContextTokenPressure {
  available: boolean;
  session_id: string;
  message_tokens: number;
  message_count: number;
  turn_count: number;
  max_tokens: number;
  trigger_tokens: number;
  target_tokens: number;
  pressure_ratio: number;
  reached: boolean;
}

export interface TokenUsageSummary {
  periods: {
    today: TokenUsageTotals;
    seven_days: TokenUsageTotals;
    month: TokenUsageTotals;
  };
  breakdowns: Record<"today" | "seven_days" | "month", {
    models: TokenUsageBreakdown[];
    categories: TokenUsageBreakdown[];
  }>;
  current_session: TokenUsageTotals;
  models: TokenUsageBreakdown[];
  categories: TokenUsageBreakdown[];
  turns: TokenUsageTurn[];
  first_recorded_at: number | null;
  context_pressure: ContextTokenPressure | null;
}

export interface ModelTraceSummary {
  id: string;
  request_at?: number;
  first_text_at?: number;
  last_text_at?: number;
  created_at: number;
  updated_at: number;
  provider: string;
  model: string;
  stream: boolean;
  status: "running" | "completed" | "failed";
  person_id: string;
  session_id: string;
  turn_id: string;
  category: string;
  message_count: number;
  tool_count: number;
  tool_call_count: number;
  tool_call_names: string[];
  prompt_preview: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  latency_ms: number;
  error: string;
  execution_selection?: ExecutionSelection | null;
}

export interface ExecutionSelection {
  query?: string;
  step?: number;
  capability?: {
    capabilities?: Array<{ id: string; name: string; status?: string }>;
    tools?: string[];
    skills?: string[];
  };
  skills?: Array<{
    name: string;
    description?: string;
    source?: "capability" | "semantic" | string;
  }>;
  discovery?: {
    prefetch?: {
      capabilities?: Array<Record<string, unknown>>;
      skills?: Array<Record<string, unknown>>;
    };
    active?: {
      query?: string;
      capabilities?: Array<Record<string, unknown>>;
      nearby_capabilities?: Array<Record<string, unknown>>;
      skills?: Array<Record<string, unknown>>;
      nearby_skills?: Array<Record<string, unknown>>;
      loaded_skill?: Record<string, unknown> | null;
      activated_tools?: Array<Record<string, unknown>>;
      missing_tools?: string[];
    } | null;
  };
  tools?: {
    step?: number;
    query?: string;
    core?: string[];
    required?: string[];
    discovered?: string[];
    semantic?: string[];
  };
}

export interface VectorTraceCandidate {
  id?: string;
  name?: string;
  score?: number | null;
  similarity?: number | null;
  distance?: number | null;
  selected?: boolean;
  source?: string;
  outcome_id?: string;
}

export interface VectorTraceRecord {
  id: string;
  created_at: number;
  source: string;
  phase: "embedding" | "retrieval" | string;
  person_id: string;
  session_id: string;
  turn_id: string;
  query: string;
  candidates: VectorTraceCandidate[];
  selected: string[];
  threshold?: number | null;
  status: string;
  error: string;
  metadata: Record<string, unknown>;
}

export interface ModelTraceRecord extends ModelTraceSummary {
  request: Record<string, unknown>;
  response?: Record<string, unknown> | null;
  prompt_analysis?: PromptAnalysis;
}

export interface PromptAnalysisSection {
  key: string;
  text: string;
  previous_text: string;
  tokens: number;
  previous_tokens: number;
  delta_tokens: number;
  percentage: number;
  source: string;
  symbol: string;
  injection: "always" | "conditional" | "mixed";
  reason: string;
  present: boolean;
  change: "added" | "removed" | "changed" | "unchanged";
}

export interface PromptAnalysis {
  system_tokens: number;
  previous_system_tokens: number;
  delta_tokens: number;
  previous_trace_id: string;
  estimated: boolean;
  sections: PromptAnalysisSection[];
}

export interface GatewayBridge {
  connect(args: { host: string; port: number; token: string; agentId: string; sessionId?: string }): Promise<JsonRpcResponse>;
  switchSession(args: { agentId: string; sessionId: string }): Promise<JsonRpcResponse>;
  disconnect(args: { agentId: string }): Promise<void>;
  sendMessage(args: {
    content: string;
    agentId: string;
    sessionId: string;
    clientRequestId: string;
    attachmentRefs: string[];
    artifactReferences?: ChatArtifactReference[];
    invocation?: ChatInvocationSelection;
  }): Promise<JsonRpcResponse>;
  getInteractionCatalog(args: { agentId: string }): Promise<JsonRpcResponse>;
  compactSession(args: { agentId: string; sessionId: string }): Promise<JsonRpcResponse>;
  sendVoice(args: {
    agentId: string;
    dataBase64: string;
    mimeType: string;
    size: number;
    clientRequestId: string;
    continuous?: boolean;
    verifyIdentity?: boolean;
  }): Promise<JsonRpcResponse>;
  setContinuousHearing(args: {
    agentId: string;
    enabled: boolean;
  }): Promise<JsonRpcResponse>;
  setCameraCapture(args: {
    agentId: string;
    enabled: boolean;
  }): Promise<JsonRpcResponse>;
  beginUpload(args: {
    agentId: string; sessionId: string; name: string; mimeType: string; size: number;
  }): Promise<{ url: string; token: string; attachmentId: string }>;
  cancelUpload(args: { agentId: string; sessionId: string; attachmentId: string }): Promise<JsonRpcResponse>;
  getAttachment(args: { agentId: string; sessionId: string; attachmentId: string }): Promise<JsonRpcResponse>;
  openAttachment(args: { agentId: string; sessionId: string; attachmentId: string }): Promise<{ ok: boolean; error?: string }>;
  getArtifact(args: { agentId: string; sessionId: string; artifactId: string }): Promise<JsonRpcResponse>;
  getArtifactPresentation(args: { agentId: string; sessionId: string; artifactId: string }): Promise<JsonRpcResponse>;
  authorizeArtifactMedia(args: { agentId: string; sessionId: string; artifactId: string }): Promise<JsonRpcResponse>;
  listMediaLibrary(args: { agentId: string; limit?: number; offset?: number }): Promise<JsonRpcResponse>;
  authorizeMediaTrack(args: {
    agentId: string;
    sourceType: "artifact";
    sourceId: string;
    sessionId: string;
  }): Promise<JsonRpcResponse>;
  listArtifacts(args: { agentId: string; limit?: number; offset?: number }): Promise<JsonRpcResponse>;
  listMemories(args: { agentId: string; limit?: number; offset?: number }): Promise<JsonRpcResponse>;
  openArtifact(args: { agentId: string; sessionId: string; artifactId: string }): Promise<{ ok: boolean; error?: string }>;
  downloadArtifact(args: { agentId: string; sessionId: string; artifactId: string }): Promise<{ ok: boolean; canceled?: boolean; filePath?: string; error?: string }>;
  respondEmbodimentCommand(args: {
    agentId: string;
    commandId: string;
    status: "completed" | "failed" | "rejected";
    result?: Record<string, unknown>;
    error?: string;
  }): Promise<JsonRpcResponse>;
  abortMessage(args: { agentId: string; sessionId: string; turnId: string }): Promise<JsonRpcResponse>;
  continueMessage(args: { agentId: string; sessionId: string; interruptedTurnId: string; clientRequestId: string }): Promise<JsonRpcResponse>;
  retryMessage(args: { agentId: string; sessionId: string; messageId: number; clientRequestId: string }): Promise<JsonRpcResponse>;
  respondInteraction(args: { agentId: string; requestId: string; turnId: string; response: string }): Promise<JsonRpcResponse>;
  respondAction(args: { agentId: string; actionId: string; turnId: string; decision: "allow" | "deny" }): Promise<JsonRpcResponse>;
  getHistory(args: { sessionId?: string; limit?: number; beforeId?: number; agentId: string }): Promise<JsonRpcResponse>;
  listSessions(args: { limit?: number; offset?: number; query?: string; agentId: string }): Promise<JsonRpcResponse>;
  deleteSession(args: { agentId: string; sessionId: string }): Promise<JsonRpcResponse>;
  unifiedSearch(args: { agentId: string; query: string; limit?: number }): Promise<JsonRpcResponse>;
  listAssignments(args: { agentId: string; status?: string; limit?: number }): Promise<JsonRpcResponse>;
  getAssignment(args: { agentId: string; assignmentId: string; eventLimit?: number }): Promise<JsonRpcResponse>;
  listProjects(args: { agentId: string; status?: string; limit?: number }): Promise<JsonRpcResponse>;
  getProject(args: { agentId: string; projectId: string; eventLimit?: number }): Promise<JsonRpcResponse>;
  getCurrentProject(args: { agentId: string; sessionId: string }): Promise<JsonRpcResponse>;
  listWorkspaces(args: { agentId: string; limit?: number }): Promise<JsonRpcResponse>;
  getWorkspace(args: { agentId: string; workspaceId: string }): Promise<JsonRpcResponse>;
  focusWorkspace(args: { agentId: string; workspaceId: string; sessionId: string }): Promise<JsonRpcResponse>;
  listActivities(args: {
    agentId: string;
    status?: string;
    category?: string;
    limit?: number;
    offset?: number;
  }): Promise<JsonRpcResponse>;
  getActivity(args: { agentId: string; activityId: string }): Promise<JsonRpcResponse>;
  getAgentState(args: { agentId: string }): Promise<JsonRpcResponse>;
  getBrain(args: { agentId: string }): Promise<JsonRpcResponse>;
  watchBrain(args: { agentId: string }): Promise<JsonRpcResponse>;
  unwatchBrain(args: { agentId: string }): Promise<JsonRpcResponse>;
  getUsageSummary(args: { agentId: string; sessionId?: string; turnLimit?: number }): Promise<JsonRpcResponse>;
  listUsage(args: {
    agentId: string;
    sessionId?: string;
    category?: string;
    model?: string;
    since?: number;
    limit?: number;
    offset?: number;
  }): Promise<JsonRpcResponse>;
  memoryAnalysis(args: {
    agentId: string; view: string; ref?: string; query?: string; page?: number;
  }): Promise<JsonRpcResponse>;
  turnAnalysis(args: {
    agentId: string;
    action: "turn" | "trace" | "mark.save" | "mark.list" | "mark.delete";
    sessionId?: string; turnId?: string; traceId?: string; markId?: string; note?: string;
  }): Promise<JsonRpcResponse>;
  listModelTraces(args: {
    agentId: string;
    sessionId?: string;
    category?: string;
    limit?: number;
    offset?: number;
  }): Promise<JsonRpcResponse>;
  getModelTrace(args: { agentId: string; traceId: string }): Promise<JsonRpcResponse>;
  clearModelTraces(args: { agentId: string }): Promise<JsonRpcResponse>;
  listVectorTraces(args: {
    agentId: string; sessionId?: string; source?: string; phase?: string;
    limit?: number; offset?: number;
  }): Promise<JsonRpcResponse>;
  clearVectorTraces(args: { agentId: string }): Promise<JsonRpcResponse>;
  listCapabilities(args: { agentId: string }): Promise<JsonRpcResponse>;
  getCapability(args: { agentId: string; capabilityId: string }): Promise<JsonRpcResponse>;
  setCapabilityEnabled(args: {
    agentId: string;
    capabilityId: string;
    enabled: boolean;
  }): Promise<JsonRpcResponse>;
  getCapabilitySetupStatus(args: {
    agentId: string;
    capabilityId: string;
    jobId?: string;
  }): Promise<JsonRpcResponse>;
  startCapabilitySetup(args: {
    agentId: string;
    capabilityId: string;
    action: "install" | "configure" | "authorize" | "disconnect";
    input?: Record<string, string>;
  }): Promise<JsonRpcResponse>;
  cancelCapabilitySetup(args: {
    agentId: string;
    capabilityId: string;
    jobId?: string;
  }): Promise<JsonRpcResponse>;
  runCapabilityOAuth(args: {
    agentId: string;
    capabilityId: string;
    jobId: string;
    authorizationUrl: string;
  }): Promise<JsonRpcResponse>;
  inspectCapabilityPackage(args: { agentId: string }): Promise<JsonRpcResponse>;
  inspectCapabilityArtifact(args: {
    agentId: string;
    sessionId: string;
    artifactId: string;
  }): Promise<JsonRpcResponse>;
  listCapabilityPackages(args: { agentId: string }): Promise<JsonRpcResponse>;
  installCapabilityPackage(args: { agentId: string; sha256: string }): Promise<JsonRpcResponse>;
  prepareCapabilityPackage(args: {
    agentId: string;
    packageId: string;
    version: string;
  }): Promise<JsonRpcResponse>;
  setCapabilityPackageActive(args: {
    agentId: string;
    packageId: string;
    version: string;
    sha256: string;
    active: boolean;
  }): Promise<JsonRpcResponse>;
  uninstallCapabilityPackage(args: {
    agentId: string;
    packageId: string;
  }): Promise<JsonRpcResponse>;
  openAssignmentArtifact(args: {
    agentId: string;
    assignmentId: string;
    artifactId: string;
  }): Promise<{ ok: boolean; error?: string }>;
  requestAssignmentCancel(args: {
    agentId: string;
    assignmentId: string;
    reason?: string;
    expectedRevision?: number;
  }): Promise<JsonRpcResponse>;
  requestAssignmentResume(args: {
    agentId: string;
    assignmentId: string;
    response?: string;
    decision?: "approve" | "deny";
    expectedRevision?: number;
  }): Promise<JsonRpcResponse>;
  listIdentities(args: { agentId: string }): Promise<JsonRpcResponse>;
  getPersonBiometrics(args: { agentId: string }): Promise<JsonRpcResponse>;
  enrollPersonBiometric(args: {
    agentId: string;
    kind: "voiceprint" | "face";
    dataBase64: string;
    mimeType: "audio/webm" | "audio/ogg" | "audio/wav" | "image/jpeg" | "image/png";
    size: number;
  }): Promise<JsonRpcResponse>;
  verifyPersonBiometric(args: {
    agentId: string;
    kind: "voiceprint" | "face";
    dataBase64: string;
    mimeType: "audio/webm" | "audio/ogg" | "audio/wav" | "image/jpeg" | "image/png";
    size: number;
  }): Promise<JsonRpcResponse>;
  listLegacySessions(args: { agentId: string }): Promise<JsonRpcResponse>;
  claimLegacySession(args: { agentId: string; sessionId: string }): Promise<JsonRpcResponse>;
  getChannelConfig(args: { agentId: string; channel: "feishu" | "dingtalk" }): Promise<JsonRpcResponse>;
  testChannel(args: { agentId: string; channel: "feishu" | "dingtalk"; appId: string; appSecret: string }): Promise<JsonRpcResponse>;
  configureChannel(args: {
    agentId: string;
    channel: "feishu" | "dingtalk";
    appId: string;
    appSecret: string;
    displayName: string;
    accountId?: string;
  }): Promise<JsonRpcResponse>;
  getChannelStatus(args: { agentId: string; channel: "feishu" | "dingtalk" }): Promise<JsonRpcResponse>;
  removeChannel(args: { agentId: string; channel: "feishu" | "dingtalk" }): Promise<JsonRpcResponse>;
  beginIdentityLink(args: { agentId: string; provider: "feishu" | "dingtalk" }): Promise<JsonRpcResponse>;
  getIdentityLinkStatus(args: { agentId: string; requestId: string }): Promise<JsonRpcResponse>;
  cancelIdentityLink(args: { agentId: string; requestId: string }): Promise<JsonRpcResponse>;
  listIdentityLinks(args: { agentId: string; provider: "feishu" | "dingtalk" }): Promise<JsonRpcResponse>;
  revokeIdentityLink(args: {
    agentId: string;
    provider: "feishu" | "dingtalk";
    bindingId: string;
  }): Promise<JsonRpcResponse>;
  getAgentConfig(args: {
    agentId: string;
    section: string;
  }): Promise<JsonRpcResponse>;
  updateAgentConfig(args: {
    agentId: string;
    section: string;
    values: Record<string, unknown>;
    revision?: string;
  }): Promise<JsonRpcResponse>;
  resetAgentConfig(args: {
    agentId: string;
    section: string;
    revision?: string;
  }): Promise<JsonRpcResponse>;
  getModelConfig(args: { agentId: string }): Promise<JsonRpcResponse>;
  getModelCatalog(args: { agentId: string; providerId?: string }): Promise<JsonRpcResponse>;
  testModelProvider(args: {
    agentId: string;
    providerId: string;
    baseUrl: string;
    apiKey: string;
    apiMode: string;
    modelId: string;
  }): Promise<JsonRpcResponse>;
  configureModelProvider(args: {
    agentId: string;
    providerId: string;
    baseUrl: string;
    apiKey: string;
    apiMode: string;
    models: ModelDefinition[];
    baseHash?: string;
  }): Promise<JsonRpcResponse>;
  removeModelProvider(args: {
    agentId: string;
    providerId: string;
    baseHash?: string;
  }): Promise<JsonRpcResponse>;
  setModelSelection(args: {
    agentId: string;
    primary: string;
    vision?: string;
    thinking?: ModelThinkingSelection;
    baseHash?: string;
  }): Promise<JsonRpcResponse>;
  listMediaServices(args: {
    agentId: string;
    capability?: MediaCapability;
  }): Promise<JsonRpcResponse>;
  getMediaRuntimeStatus(args: {
    agentId: string;
  }): Promise<JsonRpcResponse>;
  getMediaService(args: {
    agentId: string;
    serviceId: string;
  }): Promise<JsonRpcResponse>;
  testMediaService(args: {
    agentId: string;
    serviceId: string;
    config: Record<string, unknown>;
  }): Promise<JsonRpcResponse>;
  configureMediaService(args: {
    agentId: string;
    serviceId: string;
    config: Record<string, unknown>;
    enabled?: boolean;
  }): Promise<JsonRpcResponse>;
  removeMediaService(args: {
    agentId: string;
    serviceId: string;
  }): Promise<JsonRpcResponse>;
  listToolServices(args: {
    agentId: string;
    capability?: ToolServiceCapability;
  }): Promise<JsonRpcResponse>;
  getToolService(args: {
    agentId: string;
    serviceId: string;
  }): Promise<JsonRpcResponse>;
  testToolService(args: {
    agentId: string;
    serviceId: string;
    config: Record<string, unknown>;
  }): Promise<JsonRpcResponse>;
  configureToolService(args: {
    agentId: string;
    serviceId: string;
    config: Record<string, unknown>;
    enabled?: boolean;
  }): Promise<JsonRpcResponse>;
  removeToolService(args: {
    agentId: string;
    serviceId: string;
  }): Promise<JsonRpcResponse>;
  getExecutionEnvironment(args: { agentId: string }): Promise<JsonRpcResponse>;
  getExecutionEnvironmentStatus(args: { agentId: string }): Promise<JsonRpcResponse>;
  testExecutionEnvironment(args: {
    agentId: string;
    configuration: ExecutionEnvironmentConfiguration;
  }): Promise<JsonRpcResponse>;
  saveExecutionEnvironment(args: {
    agentId: string;
    configuration: ExecutionEnvironmentConfiguration;
  }): Promise<JsonRpcResponse>;
  getConfig(key: string): Promise<string | null>;

  /**
   * Subscribe to gateway push events. Callback receives { event, data, agentId }.
   */
  onEvent(callback: (raw: {
    event: string;
    data: unknown;
    agentId: string;
    sequence?: number;
    timestamp?: number;
  }) => void): () => void;
}

export interface IdentityAccountSummary {
  displayName: string;
  issuer: string;
  subject: string;
  active: boolean;
  unlocked: boolean;
}

export interface IdentityStatus {
  exists: boolean;
  unlocked: boolean;
  displayName?: string;
  issuer?: string;
  subject?: string;
  activeSubject?: string;
  accounts: IdentityAccountSummary[];
  error?: string;
}

export interface IdentityOperationResult {
  ok: boolean;
  status?: IdentityStatus;
  error?: string;
  canceled?: boolean;
}

export interface IdentityBridge {
  status(): Promise<IdentityStatus>;
  create(args: { displayName: string; password: string }): Promise<IdentityOperationResult>;
  unlock(args: { password: string; subject?: string }): Promise<IdentityOperationResult>;
  verifyPassword(args: { password: string; subject?: string }): Promise<{ ok: boolean }>;
  select(args: { subject: string }): Promise<IdentityOperationResult>;
  remove(args: { subject: string; password: string }): Promise<IdentityOperationResult>;
  lock(): Promise<IdentityStatus>;
  changePassword(args: {
    currentPassword: string;
    newPassword: string;
    subject?: string;
  }): Promise<IdentityOperationResult>;
  exportBackup(args?: { subject?: string }): Promise<IdentityOperationResult>;
  importBackup(args: { password: string }): Promise<IdentityOperationResult>;
}

export interface LocalAgentsBridge {
  discover(): Promise<LocalAgentInfo[]>;
  create(args: { name: string; description: string }): Promise<AgentCreationResult>;
  control(args: { agentId: string; connectionId: string; action: AgentLifecycleAction }): Promise<AgentLifecycleResult>;
}

export type LocalAIServiceState =
  | "online"
  | "starting"
  | "downloading"
  | "not_installed"
  | "download_error"
  | "stopped"
  | "unavailable"
  | "available"
  | "error";

export interface LocalAIServiceStatus {
  id: "embedding" | "stt" | "tts_voxcpm" | "voiceprint" | "face";
  name: string;
  description: string;
  model: string;
  selected_model_id: string;
  models: LocalAIModelOption[];
  selection_locked: boolean;
  selection_lock_reason: string;
  selected_device: "auto" | "cpu" | "cuda";
  supported_devices: Array<"auto" | "cpu" | "cuda">;
  expected_size: string;
  endpoint: string;
  required: boolean;
  controllable: boolean;
  downloadable: boolean;
  installed: boolean;
  missing_dependencies: string[];
  model_present: boolean;
  model_path: string;
  expected_size_bytes: number;
  downloaded_bytes: number;
  download_progress: number;
  state: LocalAIServiceState;
  pid?: number | null;
  started_at: string;
  device: string;
  health: Record<string, unknown>;
  memory_bytes: number;
  system_memory_total_bytes: number;
  gpu_memory_bytes: number;
  gpu_memory_total_bytes: number;
  error: string;
  log_path: string;
  download_log_path: string;
}

export interface LocalAIModelOption {
  id: string;
  name: string;
  source: string;
  expected_size: string;
  expected_size_bytes: number;
  downloaded_bytes: number;
  model_present: boolean;
  recommended_device: string;
  supported_devices: string[];
}

export interface LocalAISystemStatus {
  cpu_percent: number;
  memory_percent: number;
  memory_used_bytes: number;
  memory_total_bytes: number;
  gpus: Array<{
    name: string;
    utilization_percent: number;
    memory_used_bytes: number;
    memory_total_bytes: number;
  }>;
}

export interface LocalAIDownloadProgress {
  serviceId: string;
  modelId: string;
  progress: number;
  completed: boolean;
  failed: boolean;
  error: string;
}

export interface LocalAIStartupState {
  serviceId: string;
  online: boolean;
  running: boolean;
  pid: number | null;
  failed: boolean;
  error: string;
}

export interface LocalAIBridge {
  cachedList(): Promise<{
    ok: boolean;
    services: LocalAIServiceStatus[];
    system?: LocalAISystemStatus;
    error?: string;
  }>;
  list(): Promise<{
    ok: boolean;
    services: LocalAIServiceStatus[];
    system?: LocalAISystemStatus;
    error?: string;
  }>;
  control(args: {
    serviceId: string;
    action: "start" | "stop" | "restart" | "download" | "cancel-download";
    device?: "auto" | "cpu" | "cuda";
  }): Promise<{ ok: boolean; service?: LocalAIServiceStatus; error?: string }>;
  selectModel(args: { serviceId: string; modelId: string }): Promise<{
    ok: boolean;
    service?: LocalAIServiceStatus;
    error?: string;
  }>;
  selectDevice(args: {
    serviceId: string;
    device: "auto" | "cpu" | "cuda";
  }): Promise<{ ok: boolean; service?: LocalAIServiceStatus; error?: string }>;
  downloadProgress(args: { serviceId: string; modelId: string }): Promise<{
    ok: boolean;
    progress?: LocalAIDownloadProgress;
    error?: string;
  }>;
  startupState(args: { serviceId: string }): Promise<{
    ok: boolean;
    state?: LocalAIStartupState;
    error?: string;
  }>;
  readLog(args: { serviceId: string }): Promise<{ ok: boolean; content: string; error?: string }>;
  openDirectory(): Promise<DirectoryOpenResult>;
}

export interface FirstRunSetupStatus {
  requiredReady: boolean;
  inference: {
    ready: boolean;
    variant: "cpu" | "cuda" | "unknown";
    torchVersion: string;
    cudaAvailable: boolean;
  };
  ffmpeg: { ready: boolean; path: string };
  gpu: { detected: boolean; name: string };
}

export interface SetupProgress {
  component: string;
  state: "downloading" | "installing" | "retrying" | "complete";
  percent: number;
  message: string;
  attempt?: number;
  maxAttempts?: number;
}

export interface SetupBridge {
  status(): Promise<{ ok: boolean; status?: FirstRunSetupStatus; error?: string }>;
  installInference(args: { variant: "cpu" | "cuda" }): Promise<{ ok: boolean; status?: FirstRunSetupStatus; error?: string }>;
  installFfmpeg(): Promise<{ ok: boolean; status?: FirstRunSetupStatus; error?: string }>;
  installOptionalService(args: { serviceId: string }): Promise<{ ok: boolean; error?: string }>;
  onProgress(callback: (progress: SetupProgress) => void): () => void;
}

export type BootstrapPhase =
  | "first_run"
  | "setup_incomplete"
  | "repair_required"
  | "ready_locked"
  | "ready";

export type BootstrapStep =
  | "welcome"
  | "identity"
  | "runtime"
  | "inference"
  | "embedding"
  | "optional_services"
  | "agent"
  | "model"
  | "complete";

export interface BootstrapStatus {
  phase: BootstrapPhase;
  step: BootstrapStep;
  managedSetup: boolean;
  legacyReady: boolean;
  identity: IdentityStatus;
  runtime: {
    ready: boolean;
    source?: "environment" | "config" | "virtualenv" | "bundled" | "path";
    error?: string;
  };
  setup: FirstRunSetupStatus;
  embedding?: LocalAIServiceStatus;
  agents: LocalAgentInfo[];
  initialAgentId: string;
  startedAt: string;
  completedAt: string;
  preview: boolean;
  setupMode: "quick" | "custom" | "";
  optionalServices: string[];
}

export interface BootstrapBridge {
  status(): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  begin(): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  prepareRuntime(): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  selectMode(args: { mode: "quick" | "custom" }): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  prepareQuick(): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  completeOptionalServices(args: { services: string[] }): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  rememberOptions(args: {
    variant: "cpu" | "cuda";
  }): Promise<{ ok: boolean; error?: string }>;
  provisionInitialAgent(args?: { name?: string; description?: string }): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  advancePreview(): Promise<{ ok: boolean; status?: BootstrapStatus; error?: string }>;
  complete(args: { initialAgentId?: string }): Promise<{
    ok: boolean;
    status?: BootstrapStatus;
    error?: string;
  }>;
}

export interface NotificationsBridge {
  show(args: { title: string; body: string; agentId: string; sessionId: string }): Promise<{ shown: boolean }>;
  onSelect(callback: (target: { agentId: string; sessionId: string }) => void): () => void;
}

export interface DesktopInfo {
  version: string;
  environment: "development" | "production";
  platform: string;
  arch: string;
  electronVersion: string;
  nodeVersion: string;
  configDirectory: string;
  agentDirectory: string;
  logDirectory: string;
  logFile: string;
}

export interface DirectoryOpenResult {
  ok: boolean;
  error?: string;
}

export interface DesktopSettings {
  openAtLogin: boolean;
  openAtLoginAvailable: boolean;
  closeBehavior: "exit" | "minimize";
  notificationsEnabled: boolean;
  messageSound: "none" | "soft" | "crisp" | "bubble";
  messageFont: "default" | "pianpian" | "wanweiwei" | "honglei" | "ozcaramel";
  musicPlayerSkin: "default" | "vinyl" | "visualization";
  language: "zh-CN" | "en-US";
  theme: "system" | "light" | "dark";
  openRightSidebarByDefault: boolean;
  automaticUpdatesEnabled: boolean;
}

export interface DesktopSettingsResult {
  ok: boolean;
  settings?: DesktopSettings;
  error?: string;
}

export interface DesktopBridge {
  getInfo(): Promise<DesktopInfo>;
  getSettings(): Promise<DesktopSettings>;
  updateSettings(
    patch: Partial<Pick<
      DesktopSettings,
      | "openAtLogin"
      | "closeBehavior"
      | "notificationsEnabled"
      | "messageSound"
      | "messageFont"
      | "musicPlayerSkin"
      | "language"
      | "theme"
      | "openRightSidebarByDefault"
      | "automaticUpdatesEnabled"
    >>,
  ): Promise<DesktopSettingsResult>;
  readLog(): Promise<{ content: string }>;
  openLogDirectory(): Promise<DirectoryOpenResult>;
  openConfigDirectory(): Promise<DirectoryOpenResult>;
  openExternal(url: string): Promise<DirectoryOpenResult>;
  reportRendererError(payload: {
    type: string;
    message: string;
    stack?: string;
    componentStack?: string;
  }): void;
}

export type DesktopUpdatePhase =
  | "disabled"
  | "idle"
  | "checking"
  | "available"
  | "not_available"
  | "downloading"
  | "downloaded"
  | "error";

export interface DesktopUpdateState {
  phase: DesktopUpdatePhase;
  currentVersion: string;
  availableVersion?: string;
  checkedAt?: number;
  releaseNotes?: string;
  error?: string;
  progress?: {
    percent: number;
    transferred: number;
    total: number;
    bytesPerSecond: number;
  };
}

export interface DesktopUpdateBridge {
  getState(): Promise<DesktopUpdateState>;
  check(): Promise<DesktopUpdateState>;
  download(): Promise<DesktopUpdateState>;
  install(): Promise<DesktopUpdateState>;
  onState(callback: (state: DesktopUpdateState) => void): () => void;
}

export interface WinBridge {
  minimize(): void;
  maximize(): void;
  close(): void;
  quit(): void;
  isMaximized(): Promise<boolean>;
  setFullScreen(enabled: boolean): Promise<boolean>;
  onMaximizeChange(callback: (maximized: boolean) => void): void;
}

export interface TerminalBridge {
  spawn(args: {
    cols: number;
    rows: number;
    mode?: "shell" | "agent-logs";
    agentId?: string;
  }): Promise<{ id?: string; shell?: string; cwd?: string; error?: string }>;
  write(data: string): Promise<void>;
  resize(args: { cols: number; rows: number }): Promise<void>;
  dispose(): Promise<void>;
  onData(callback: (data: string) => void): () => void;
  onExit(callback: (code: number) => void): () => void;
}

export interface DesktopBrowserState {
  open: boolean;
  visible: boolean;
  loading: boolean;
  url: string;
  title: string;
  canGoBack: boolean;
  canGoForward: boolean;
  transfer?: {
    direction: "download" | "upload";
    status: "starting" | "transferring" | "completed" | "failed";
    name: string;
    receivedBytes: number;
    totalBytes: number;
    percent: number;
  };
  error?: string;
}

export interface DesktopBrowserCommand {
  action: "open" | "navigate" | "snapshot" | "click" | "type" | "select" | "press" | "scroll" | "download" | "upload" | "wait_for" | "back" | "forward" | "reload" | "get_state" | "close";
  agentId?: string;
  commandId?: string;
  url?: string;
  ref?: string;
  text?: string;
  value?: string;
  clear?: boolean;
  direction?: "up" | "down";
  amount?: number;
  interactiveOnly?: boolean;
  maxElements?: number;
  key?: "Enter" | "Tab" | "Escape";
  name?: string;
  mimeType?: string;
  dataBase64?: string;
  condition?: string;
  timeoutMs?: number;
}

export interface DesktopBrowserBridge {
  command(command: DesktopBrowserCommand): Promise<Record<string, unknown>>;
  cancel(args: { commandId: string }): Promise<{ cancelled: boolean }>;
  setBounds(bounds: { x: number; y: number; width: number; height: number }): Promise<DesktopBrowserState>;
  setVisible(args: { visible: boolean }): Promise<DesktopBrowserState>;
  getState(): Promise<DesktopBrowserState>;
  onState(callback: (state: DesktopBrowserState) => void): () => void;
}

declare global {
  interface Window {
    gateway: GatewayBridge;
    identity: IdentityBridge;
    localAgents: LocalAgentsBridge;
    localAI: LocalAIBridge;
    setup: SetupBridge;
    bootstrap: BootstrapBridge;
    notifications: NotificationsBridge;
    desktop: DesktopBridge;
    desktopUpdate: DesktopUpdateBridge;
    win: WinBridge;
    terminal: TerminalBridge;
    desktopBrowser: DesktopBrowserBridge;
  }
}
