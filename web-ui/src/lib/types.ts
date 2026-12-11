export type Role = 'user' | 'agent';

export interface ChatListItem {
  id: string;
  title: string;
  updatedAt: string;
  preview?: string;
  previewRole?: Role;
}

export type ToolStatus = 'pending' | 'in_progress' | 'completed' | 'failed';

export interface UserMessage {
  id: string;
  kind: 'user';
  text: string;
  /** Backend message id (DB row), for search + deep links. */
  mid?: number;
  /** True for agent-generated handover prompts (gets a dedicated label). */
  handover?: boolean;
}

export interface AgentMessage {
  id: string;
  kind: 'agent';
  text: string;
  /** Backend message id (DB row), for search + deep links. */
  mid?: number;
}

export interface ThoughtMessage {
  id: string;
  kind: 'thought';
  text: string;
}

/** Command-handler output surfaced from the backend (e.g. /help, /skills). */
export interface NoticeMessage {
  id: string;
  kind: 'notice';
  text: string;
}

export interface ToolMessage {
  id: string;
  kind: 'tool';
  toolCallId: string;
  title: string;
  status: ToolStatus;
  /** Pretty JSON of the tool call parameters. */
  input?: string;
  output?: string;
}

/** One piece of live work shown inside a subagent block (tool call or thought). */
export interface ToolChild {
  id: string;
  kind: 'tool';
  toolCallId: string;
  title: string;
  status?: ToolStatus;
  input?: string;
  output?: string;
}

export interface ThoughtChild {
  id: string;
  kind: 'thought';
  text?: string;
}

/** Children of a subagent block: tool rows, thought rows, or nested
 * subagent blocks (a subagent that dispatched its own subagent). */
export type SubagentChild = ToolChild | ThoughtChild | SubagentMessage;

/** Streaming block for a DispatchSubagent run (one per subagent session). */
export interface SubagentMessage {
  id: string;
  kind: 'subagent';
  subagentSessionId: string;
  /** Nesting level: 1 = dispatched by the main agent, 2 = a subagent's subagent. */
  depth: number;
  role?: string;
  /** The prompt handed to the subagent (shown right-aligned). */
  prompt?: string;
  resumed?: boolean;
  done: boolean;
  errored: boolean;
  /** Accumulated subagent response (markdown), streamed live. */
  text: string;
  children: SubagentChild[];
}

/** Backend frame for one subagent event (method session/subagent_update). */
export interface SubagentUpdate {
  sessionId?: string;
  phase: 'start' | 'chunk' | 'thought' | 'tool_call' | 'tool_result' | 'error' | 'end';
  subagentSessionId: string;
  depth?: number;
  role?: string;
  prompt?: string;
  resumed?: boolean;
  text?: string;
  title?: string;
  toolCallId?: string;
  status?: ToolStatus;
  input?: string;
  output?: string;
  errored?: boolean;
}

export type Message =
  | UserMessage
  | AgentMessage
  | ThoughtMessage
  | NoticeMessage
  | ToolMessage
  | SubagentMessage;

/**
 * A "reply" the user attaches to a specific message (user message, agent
 * response, or tool call). The marker lives in the composer and is embedded
 * into the outgoing prompt as a quotation block with surrounding context.
 */
export interface Reply {
  id: string;
  /** Client id of the message/tool call being replied to. */
  targetId: string;
  /** Short label shown on the composer chip (e.g. "you", "agent", "tool · WriteFile"). */
  label: string;
  /** The exact text the user selected to reply to. */
  quoteText: string;
  /** Up to 3 lines of text before the selection, within the same message/tool block. */
  contextAbove: string;
  /** Up to 3 lines of text after the selection, within the same message/tool block. */
  contextBelow: string;
  /** The user's reply/opinion, edited in the reply modal. */
  content: string;
}

export interface PermissionOption {
  optionId: string;
  name: string;
  kind: string;
}

/** Predefined answer choice for an AskUser question. */
export interface AskOption {
  label: string;
  description?: string;
}

export type Pending =
  | { kind: 'perm'; requestId: string; title: string; detail?: string; options: PermissionOption[] }
  | {
      kind: 'ask';
      requestId: string;
      question: string;
      /** Predefined options (label/description) shown as clickable choices. */
      options?: AskOption[];
      /** Whether several options may be selected together. */
      allowMultiple?: boolean;
    };

export interface TextBlock {
  type: string;
  text?: string;
}

/** Raw ACP session-update payload (one frame of the SSE stream). */
export interface SessionUpdate {
  sessionUpdate: string;
  toolCallId?: string;
  title?: string;
  status?: ToolStatus;
  content?: TextBlock | TextBlock[] | null;
  rawOutput?: unknown;
  rawInput?: unknown;
}

export interface CommandInfo {
  name: string;
  description: string;
  usage?: string;
  choices?: string[] | null;
  kind?: 'action' | 'choices' | 'input';
}

export interface HealthStatFunction {
  name: string;
  file: string;
  line: number;
  score: number;
  severity: string;
}

export interface HealthStatObject {
  name: string;
  file: string;
  line: number;
  severity: string;
  score: number;
  methods: number;
  attributes: number;
  lines: number;
}

export interface HealthStats {
  healthy: boolean;
  functions: HealthStatFunction[];
  objects: HealthStatObject[];
}

export interface TodoTask {
  id: number;
  goal: string;
  requirements?: string | null;
  notes?: string | null;
  context?: string | null;
  status: 'pending' | 'in_progress' | 'completed' | 'failed' | 'cancelled';
  orderIndex: number;
}

export interface TodoList {
  id: number;
  status: 'pending' | 'approved';
  tasks: TodoTask[];
}

export interface SetupKey {
  id: string;
  provider: string;
  baseUrl: string;
  masked: string;
}

export interface SetupRole {
  name: string;
  model: string;
  baseUrl: string;
  provider: string;
  contextWindow: number | string;
  reasoningEffort: string;
  userAgent: string;
  /** Model the role's subagents run on; blank = provider default / same model. */
  subagentModel: string;
  /** "manual" (ask before risky tool calls) or "auto" (Claude Code auto mode). */
  permissionMode?: string;
}

export interface CodexStatus {
  version: string;
  signedIn: boolean;
  models: ProviderModel[];
  message: string;
  restartNeeded: boolean;
}

export interface CodexLoginStatus {
  state: 'idle' | 'starting' | 'pending' | 'signedIn' | 'failed';
  url: string;
  code: string;
  message: string;
}

/** The Claude Code CLI the claude-code provider would run. */
export interface ClaudeCodeCli {
  installed: boolean;
  /** "system": the user's own `claude`; "bundled": the copy in the SDK. */
  source: 'system' | 'bundled' | '';
  /** null when the CLI could not report it (older CLI); the turn will try. */
  loggedIn: boolean | null;
  authMethod: string;
  cliPath: string;
  message: string;
}

/** Result of setup/claude_code_status. */
export interface ClaudeCodeStatus {
  sdk: {
    installed: boolean;
    version: string;
    /** Newest compatible version on PyPI; "" when PyPI was unreachable. */
    latest: string;
    updateAvailable: boolean;
    checkedForUpdates: boolean;
    downloadSize: string;
  };
  cli: ClaudeCodeCli;
  /** An update replaced an SDK this server already loaded. */
  restartNeeded: boolean;
  /** Empty when Claude Code is ready to use. */
  message: string;
}

/** Result of setup/claude_code_install. */
export interface ClaudeCodeInstallResult {
  ok: boolean;
  version: string;
  previousVersion: string;
  restartNeeded: boolean;
  message: string;
  /** Tail of pip's output, shown when the install fails. */
  output: string;
}

export interface SetupProvider {
  name: string;
  baseUrl: string;
  reasoningEffortValues: string[];
  /** False for providers that sign in on their own (claude-code). */
  requiresApiKey?: boolean;
  /** Known models, offered as a selector. Empty: the model is typed in. */
  models?: ProviderModel[];
  /** Model used when a role's model is blank ("" = none). */
  defaultModel?: string;
  /** Model subagents use when a role's subagent model is blank. */
  defaultSubagentModel?: string;
  /** Approval modes a role can pick ([] = provider has no such switch). */
  permissionModes?: string[];
}

export interface ProviderModel {
  /** Model id sent to the provider, e.g. "claude-opus-5-5". */
  id: string;
  /** Human name, e.g. "Opus 5.5". */
  label: string;
  /** One-line summary from Claude Code, e.g. "Fastest for quick answers". */
  description?: string;
  /** An older model Claude Code lists under "more models". */
  more?: boolean;
}

/** Claude Code sign-in started from the setup page (setup/claude_code_login*). */
export interface ClaudeLoginStatus {
  /** idle | waiting | succeeded | failed | cancelled */
  state: string;
  /** claude.ai sign-in link the CLI printed ("" until it does). */
  url: string;
  message: string;
  /** Last lines the CLI printed, for troubleshooting. */
  output: string;
}

/** setup/claude_code_models: the models the user's Claude plan offers. */
export interface ClaudeModelList {
  models: ProviderModel[];
  /** "claude-code" for the live list, "builtin" for the fallback. */
  source: string;
  /** Why the fallback is shown ("" otherwise). */
  message: string;
}

/** Result of setup/antigravity_status. */
export interface AntigravityStatus {
  cli: {
    installed: boolean;
    version: string;
    loggedIn: boolean | null;
    cliPath: string;
    message: string;
  };
  message: string;
}

/** setup/antigravity_models: models available to the user's Antigravity account. */
export interface AntigravityModelList {
  models: ProviderModel[];
  /** "antigravity" for the live list, "builtin" for the fallback. */
  source: string;
  message: string;
}

/** A single validation problem found in a config file. */
export interface ConfigIssue {
  /** Dotted/bracketed location inside the file, e.g. "code.model". */
  path: string;
  message: string;
}

/**
 * Structured signal emitted by the server when a config file cannot be used.
 * The web UI reacts by forcing the setup page open and rendering `issues`.
 */
export interface ConfigError {
  kind: string;
  path: string;
  message: string;
  issues: ConfigIssue[];
  instructions: string[];
}

export interface SetupStatus {
  setupComplete: boolean;
  setupRequired?: boolean;
  configError?: ConfigError | null;
  keys: SetupKey[] | null;
  roles: SetupRole[] | null;
  providers?: SetupProvider[] | null;
  /** Role name this agent instance runs as (used to show model + effort). */
  activeRole?: string;
}

/** One configured MCP server (mcp/list). */
export interface McpServer {
  name: string;
  kind: 'stdio' | 'http' | 'unknown';
  command: string;
  args: string[];
  env: Record<string, string>;
  url: string;
  trust: boolean;
}

/** mcp/list payload: config file path + the configured servers. */
export interface McpStatus {
  path: string;
  servers: McpServer[];
}

/** Result of a live MCP connection test (mcp/test). */
export interface McpTestResult {
  ok: boolean;
  tools: string[];
  error?: string;
}

/** A full-text search hit over user messages. */
export interface MessageSearchResult {
  chatId: number;
  title: string;
  messageId: number;
  snippet: string;
  updatedAt: string;
}

/** SSE frame: either a notification (method+params) or the final response. */
export interface Frame {
  method?: string;
  params?: any;
  id?: number | string;
  result?: any;
  error?: any;
}
