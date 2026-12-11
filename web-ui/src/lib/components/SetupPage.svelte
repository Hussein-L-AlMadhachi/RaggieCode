<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { friendlyError } from '../api';
import { chatStore, mcpAdd, mcpList, mcpRemove, mcpTest, setupAddKey, setupAntigravityLogin, setupAntigravityLoginCancel, setupAntigravityLoginCode, setupAntigravityLoginStatus, setupAntigravityStatus, setupClaudeCodeInstall, setupClaudeCodeLogin, setupClaudeCodeLoginCancel, setupClaudeCodeLoginCode, setupClaudeCodeLoginStatus, setupClaudeCodeStatus, setupRemoveKey, setupSetPermissionMode, setupUpdateRole, setupUpdateKey } from '../store.svelte';
  import { toast } from '../toast.svelte';
  import type { AntigravityStatus, ClaudeCodeInstallResult, ClaudeCodeStatus, ClaudeLoginStatus, McpServer, McpTestResult, ProviderModel, SetupProvider, SetupRole } from '../types';
  import { setupCodexInstall, setupCodexLogin, setupCodexStatus } from '../store.svelte';
  import type { CodexLoginStatus, CodexStatus } from '../types';
  import BusyButton from './BusyButton.svelte';

  let provider = $state('');
  let baseUrl = $state('');
  let apiKey = $state('');
  let actionError = $state('');
  let saving = $state(false);
  let providerSuggestions = $state<Record<string, string>>({});

  /** key id currently being edited (new secret typed into a password field). */
  let editingKeyId = $state('');
  let editKeyValue = $state('');

  // Per-role editable drafts: name -> full role settings.
  type RoleDraft = {
    model: string;
    baseUrl: string;
    provider: string;
    contextWindow: string;
    reasoningEffort: string;
    userAgent: string;
    subagentModel: string;
    permissionMode: string;
  };
  let roleDrafts = $state<Record<string, RoleDraft>>({});

  // -- MCP servers ------------------------------------------------------
  let mcpPath = $state('');
  let mcpServers = $state<McpServer[]>([]);
  let mcpName = $state('');
  let mcpKind = $state('stdio');
  let mcpUrl = $state('');
  let mcpCommand = $state('');
  let mcpArgs = $state('');
  let mcpEnv = $state('');
  let mcpTrust = $state(false);
  let mcpFormError = $state('');
  let mcpTesting = $state('');
  let mcpResults = $state<Record<string, McpTestResult>>({});
  /** The add-server form stays folded away until asked for. */
  let mcpFormOpen = $state(false);

  onMount(() => {
    loadMcp();
    void checkClaudeCode();
    void resumeLogin();
    void checkAntigravity();
    void checkCodex();
    void codexLoginAction('login_status');
    void resumeAgyLogin();
  });

  function draftFromRole(role: SetupRole): RoleDraft {
    return {
      model: role.model,
      baseUrl: role.baseUrl,
      provider: role.provider,
      contextWindow: String(role.contextWindow ?? ''),
      reasoningEffort: role.reasoningEffort || 'auto',
      userAgent: role.userAgent ?? '',
      subagentModel: role.subagentModel ?? '',
      permissionMode: role.permissionMode || 'manual',
    };
  }

  function syncRoleDrafts() {
    const next: Record<string, RoleDraft> = {};
    for (const role of chatStore.setupData?.roles ?? []) {
      next[role.name] = draftFromRole(role);
    }
    roleDrafts = next;
  }

  /** True when a role's form differs from what is saved. */
  function roleDirty(name: string): boolean {
    const draft = roleDrafts[name];
    const saved = chatStore.setupData?.roles?.find((r) => r.name === name);
    if (!draft || !saved) return false;
    const base = draftFromRole(saved);
    return (Object.keys(base) as (keyof RoleDraft)[]).some(
      (k) => (draft[k] ?? '').trim() !== (base[k] ?? '').trim(),
    );
  }

  function discardRole(name: string) {
    const saved = chatStore.setupData?.roles?.find((r) => r.name === name);
    if (saved) roleDrafts[name] = draftFromRole(saved);
  }

  /** claude-code and other keyless providers run their own client: base
   * URL, context window and user agent mean nothing there. */
  function roleIsKeyless(name: string): boolean {
    return keylessProviders.includes(roleDrafts[name]?.provider ?? '');
  }

  $effect(() => {
    // Re-sync drafts + provider suggestions whenever status reloads.
    chatStore.setupData?.roles;
    chatStore.setupData?.providers;
    syncRoleDrafts();
    syncProviderSuggestions();
  });

  async function refresh() {
    await chatStore.loadSetupStatus();
    syncProviderSuggestions();
  }

  /** provider name -> suggested base URL, for autofill on select. */
  function syncProviderSuggestions() {
    const next: Record<string, string> = {};
    for (const p of chatStore.setupData?.providers ?? []) {
      if (p.baseUrl) next[p.name] = p.baseUrl;
    }
    providerSuggestions = next;
  }

  /** Provider select change: auto-fill the base URL with the provider's
   * default (kept editable so users can point at self-hosted endpoints). */
  function providerChanged() {
    const suggested = providerSuggestions[provider];
    if (suggested) {
      baseUrl = suggested;
    }
  }

  /** Known providers for the role dropdown   only providers the user has
   * keys for (matching the CLI, which only suggests what it can actually
   * authenticate with). */
  const keyProviders = $derived.by(() => {
    const names: string[] = [];
    for (const k of chatStore.setupData?.keys ?? []) {
      if (k.provider && !names.includes(k.provider)) names.push(k.provider);
    }
    return names;
  });

  /** Providers that sign in on their own (claude-code) and need no key. */
  const keylessProviders = $derived(
    (chatStore.setupData?.providers ?? [])
      .filter((p) => p.requiresApiKey === false)
      .map((p) => p.name),
  );

  /** Claude Code support state for the Claude Code section and the
   * claude-code notes. Problems are only styled as warnings once claude-code
   * is picked somewhere on this page; otherwise they are plain information. */
  let claudeStatus = $state<ClaudeCodeStatus | null>(null);
  let claudeChecking = $state(false);
  let claudeInstalling = $state(false);
  let claudeInstallResult = $state<ClaudeCodeInstallResult | null>(null);

  let agyStatus = $state<AntigravityStatus | null>(null);
  let agyChecking = $state(false);

  const claudeCodePicked = $derived(
    provider === 'claude-code' ||
      Object.values(roleDrafts).some((d) => d?.provider === 'claude-code'),
  );
  const antigravityPicked = $derived(
    provider === 'antigravity' ||
      Object.values(roleDrafts).some((d) => d?.provider === 'antigravity'),
  );

  // Fetch the plan's model list once a role uses claude-code (it needs the
  // SDK; until then the selectors show the built-in list).
  $effect(() => {
    if (claudeCodePicked && claudeStatus?.sdk.installed && !chatStore.claudeModels) {
      void chatStore.loadClaudeModels();
    }
  });

  $effect(() => {
    if (antigravityPicked && agyStatus?.cli.installed && !chatStore.antigravityModels) {
      void chatStore.loadAntigravityModels();
    }
  });

  let codexStatus = $state<CodexStatus | null>(null);
  let codexLogin = $state<CodexLoginStatus | null>(null);
  let codexChecking = $state(false);
  let codexInstalling = $state(false);
  let codexError = $state('');
  let codexInstallOutput = $state('');
  let codexLoginPoll: ReturnType<typeof setTimeout> | undefined;
  let codexSetupClosed = false;
  const codexLoginPending = $derived(codexLogin?.state === 'starting' || codexLogin?.state === 'pending');

  onDestroy(() => {
    codexSetupClosed = true;
    clearTimeout(codexLoginPoll);
  });

  async function checkCodex() {
    codexChecking = true;
    try {
      codexStatus = await setupCodexStatus();
      const defaultModel = providerInfo('codex')?.models?.find((model) => model.id === 'default')
        ?? { id: 'default', label: 'Codex default' };
      chatStore.codexModels = [
        defaultModel, ...codexStatus.models.filter((model) => model.id !== defaultModel.id),
      ];
    } catch (err) {
      codexError = friendlyError(err);
    } finally {
      codexChecking = false;
    }
  }

  async function installCodex() {
    codexInstalling = true;
    codexError = '';
    codexInstallOutput = '';
    try {
      const result = await setupCodexInstall();
      if (result.ok) toast(result.message, 'success');
      else {
        codexError = result.message;
        codexInstallOutput = result.output;
      }
      await checkCodex();
    } catch (err) {
      codexError = friendlyError(err);
    } finally {
      codexInstalling = false;
    }
  }

  async function codexLoginAction(action: 'login' | 'login_status' | 'login_cancel') {
    clearTimeout(codexLoginPoll);
    if (action === 'login') {
      codexError = '';
      codexLogin = { state: 'starting', url: '', code: '', message: '' };
    }
    const wasPending = codexLoginPending;
    try {
      codexLogin = await setupCodexLogin(action);
      if (codexLogin.state === 'signedIn' && wasPending) await checkCodex();
    } catch (err) {
      if (action !== 'login_status' || wasPending) codexError = friendlyError(err);
      codexLogin = null;
    }
    if (codexLoginPending && !codexSetupClosed) {
      codexLoginPoll = setTimeout(() => void codexLoginAction('login_status'), 1500);
    }
  }

  async function checkAntigravity() {
    agyChecking = true;
    try {
      agyStatus = await setupAntigravityStatus();
    } catch (err) {
      agyStatus = {
        cli: {
          installed: false, version: '', loggedIn: null, cliPath: '', message: '',
        },
        message: `Could not check Antigravity: ${friendlyError(err)}`,
      };
    } finally {
      agyChecking = false;
    }
  }

  async function checkClaudeCode() {
    claudeChecking = true;
    try {
      claudeStatus = await setupClaudeCodeStatus();
    } catch (err) {
      claudeStatus = {
        sdk: {
          installed: false, version: '', latest: '', updateAvailable: false,
          checkedForUpdates: false, downloadSize: '',
        },
        cli: {
          installed: false, source: '', loggedIn: null, authMethod: '', cliPath: '',
          message: '',
        },
        restartNeeded: false,
        message: `Could not check Claude Code: ${friendlyError(err)}`,
      };
    } finally {
      claudeChecking = false;
    }
  }

  async function installClaudeCode() {
    claudeInstalling = true;
    claudeInstallResult = null;
    try {
      claudeInstallResult = await setupClaudeCodeInstall();
      toast(claudeInstallResult.message, claudeInstallResult.ok ? 'success' : 'error');
    } catch (err) {
      const message = `Installing Claude Code support failed: ${friendlyError(err)}`;
      claudeInstallResult = {
        ok: false, version: '', previousVersion: '', restartNeeded: false, message, output: '',
      };
      toast(message, 'error');
    } finally {
      claudeInstalling = false;
    }
    await checkClaudeCode();
  }

  /** Point every role at a keyless provider (claude-code). Keeps a role's
   * models when it already uses a keyless provider; otherwise they become
   * the provider's defaults (Opus for the main agent, Sonnet for subagents),
   * since other providers' model names mean nothing here. */
  async function useKeylessForRoles(chosen: string) {
    actionError = '';
    saving = true;
    try {
      for (const role of chatStore.setupData?.roles ?? []) {
        const keepModel = role.provider === chosen && role.model;
        await setupUpdateRole(
          role.name,
          keepModel ? role.model : (providerInfo(chosen)?.defaultModel ?? ''),
          providerSuggestions[chosen] ?? '',
          chosen,
          String(role.contextWindow ?? ''),
          'auto',
          role.userAgent ?? '',
          keepModel ? (role.subagentModel ?? '') : (providerInfo(chosen)?.defaultSubagentModel ?? ''),
        );
      }
      await refresh();
      toast(`All roles now use ${chosen}`, 'success');
      tab = 'roles';
    } catch (err) {
      if (!chatStore.absorbConfigError(err)) {
        actionError = friendlyError(err);
        toast(actionError, 'error');
      }
    } finally {
      saving = false;
    }
  }

  /** Available providers for a role: providers the user has keys for,
   * keyless providers, plus the role's current provider so it can never
   * become unselectable. */
  function roleProviderOptions(roleName: string): string[] {
    const role = chatStore.setupData?.roles?.find((r) => r.name === roleName);
    const names = [...keyProviders];
    for (const name of keylessProviders) {
      if (!names.includes(name)) names.push(name);
    }
    if (role?.provider && !names.includes(role.provider)) {
      names.unshift(role.provider);
    }
    return names;
  }

  /** Reasoning effort options for a role, based on its *currently
   * selected* provider (from the draft, not the saved role). */
  function roleEffortValues(roleName: string): string[] {
    const draft = roleDrafts[roleName];
    const provider = (chatStore.setupData?.providers ?? []).find(
      (p) => p.name === draft?.provider,
    );
    return provider?.reasoningEffortValues ?? ['auto'];
  }

  function providerInfo(name: string | undefined): SetupProvider | undefined {
    return (chatStore.setupData?.providers ?? []).find((p) => p.name === name);
  }

  /** Model choices for a role's selected provider; [] means free text.
   * A saved value that isn't in the list (an alias such as "sonnet", or an
   * older id) is kept as an extra choice so opening the page never changes it. */
  function roleModelChoices(roleName: string, field: 'model' | 'subagentModel'): ProviderModel[] {
    const draft = roleDrafts[roleName];
    const models = chatStore.modelsFor(draft?.provider);
    if (models.length === 0) return [];
    const current = (draft?.[field] ?? '').trim();
    if (current && !models.some((m) => m.id === current)) {
      return [...models, { id: current, label: current }];
    }
    return models;
  }

  /** Label for a model id, from the provider's list when it is known. */
  function modelLabel(provider: string | undefined, id: string): string {
    const models = chatStore.modelsFor(provider);
    const known = models.find((m) => m.id === id);
    if (known) return known.label;
    // An alias such as "opus": name the current model it points to.
    const aliased = models.find((m) => !m.more && m.id.startsWith(`claude-${id}-`));
    return aliased ? `${aliased.label} (${id})` : id;
  }

  /** What a blank subagent model means for a role's current provider. */
  function subagentDefaultLabel(name: string): string {
    const draft = roleDrafts[name];
    const fallback = providerInfo(draft?.provider)?.defaultSubagentModel;
    if (fallback) return `default: ${modelLabel(draft?.provider, fallback)}`;
    return 'default: same as model';
  }

  /** On a provider change, swap model ids the new provider doesn't offer
   * for its defaults (other providers' model names mean nothing there). */
  function adoptProviderModels(d: RoleDraft, previous: string) {
    const info = providerInfo(d.provider);
    const ids = chatStore.modelsFor(d.provider).map((m) => m.id);
    if (ids.length === 0) {
      // Leaving a provider with its own model list (claude-code): its model
      // names mean nothing here, so ask for a new one instead.
      if (chatStore.modelsFor(previous).length > 0) {
        d.model = '';
        d.subagentModel = '';
      }
      return;
    }
    if (!ids.includes(d.model.trim())) d.model = info?.defaultModel || ids[0];
    if (d.subagentModel.trim() && !ids.includes(d.subagentModel.trim())) d.subagentModel = '';
  }

  /** Base URL options for a role, mirroring the CLI chooser: URLs from
   * your stored keys for the *currently selected* provider (from the
   * draft, not the saved role), plus the provider default. */
  function roleBaseUrlOptions(roleName: string): string[] {
    const draft = roleDrafts[roleName];
    if (!draft) return [];
    const providerName = draft.provider;
    const urls: string[] = [];
    const seen = new Set<string>();
    for (const k of chatStore.setupData?.keys ?? []) {
      if (k.provider === providerName && k.baseUrl && !seen.has(k.baseUrl)) {
        seen.add(k.baseUrl);
        urls.push(k.baseUrl);
      }
    }
    const providerDefault = providerSuggestions[providerName];
    if (providerDefault && !seen.has(providerDefault)) {
      seen.add(providerDefault);
      urls.push(providerDefault);
    }
    // Keep the role's saved endpoint selectable too (even if its key was
    // removed meanwhile), so saving doesn't silently change it.
    const savedUrl = chatStore.setupData?.roles?.find((r) => r.name === roleName)?.baseUrl ?? '';
    if (savedUrl && !seen.has(savedUrl)) {
      urls.unshift(savedUrl);
    }
    return urls;
  }

  /** Correct base URL for a provider: the matching key's URL if one
   * exists, otherwise the provider default. */
  function providerBaseUrl(providerName: string): string {
    if (keyBaseUrlAvailable(providerName)) return keyBaseUrl(providerName);
    return providerSuggestions[providerName] ?? '';
  }

  function keyBaseUrl(providerName: string): string {
    return (chatStore.setupData?.keys ?? []).find(
      (k) => k.provider === providerName,
    )?.baseUrl ?? '';
  }

  function keyBaseUrlAvailable(providerName: string): boolean {
    return (chatStore.setupData?.keys ?? []).some(
      (k) => k.provider === providerName && !!k.baseUrl,
    );
  }

  async function addKey(e: SubmitEvent) {
    e.preventDefault();
    actionError = '';
    if (!provider.trim() || !baseUrl.trim() || !apiKey.trim()) {
      actionError = 'Provider, base URL and API key are all required.';
      return;
    }
    saving = true;
    try {
      const added = provider.trim();
      const addedUrl = baseUrl.trim();
      await setupAddKey(added, addedUrl, apiKey.trim());
      provider = '';
      baseUrl = '';
      apiKey = '';
      keyFormOpen = false;
      await refresh();
      if (pointStrandedRoles(added, addedUrl)) {
        tab = 'roles';
        toast('API key added. Pick a model for each open role, then save.', 'success');
      } else {
        toast('API key added', 'success');
      }
    } catch (err) {
      actionError = friendlyError(err);
      toast(actionError, 'error');
    } finally {
      saving = false;
    }
  }

  async function removeKey(keyId: string) {
    actionError = '';
    try {
      await setupRemoveKey(keyId);
      await refresh();
      toast('API key removed', 'success');
    } catch (err) {
      actionError = friendlyError(err);
      toast(actionError, 'error');
    }
  }

  function startKeyEdit(keyId: string) {
    editingKeyId = keyId;
    editKeyValue = '';
  }

  function cancelKeyEdit() {
    editingKeyId = '';
    editKeyValue = '';
  }

  async function confirmKeyEdit() {
    actionError = '';
    if (!editKeyValue.trim()) {
      actionError = 'Enter a new key value first.';
      return;
    }
    saving = true;
    try {
      await setupUpdateKey(editingKeyId, editKeyValue.trim());
      cancelKeyEdit();
      await refresh();
      toast('API key updated', 'success');
    } catch (err) {
      actionError = friendlyError(err);
      toast(actionError, 'error');
    } finally {
      saving = false;
    }
  }

  async function saveRole(name: string) {
    actionError = '';
    const draft = roleDrafts[name];
    // Base URL comes from the dropdown (key URLs + provider default).
    if (!draft?.model.trim() || !draft?.baseUrl.trim()) {
      actionError = `Role '${name}' needs both a model and base URL.`;
      return;
    }
    saving = true;
    try {
      await setupUpdateRole(
        name,
        draft.model.trim(),
        draft.baseUrl.trim(),
        draft.provider.trim(),
        draft.contextWindow.trim(),
        draft.reasoningEffort.trim() || 'auto',
        draft.userAgent.trim(),
        draft.subagentModel.trim(),
        providerInfo(draft.provider)?.permissionModes?.length ? draft.permissionMode : undefined,
      );
      await refresh();
      toast(`Role '${name}' updated`, 'success');
    } catch (err) {
      // A failed save usually means roles.json is structurally broken;
      // absorb the signal so the repair instructions stay on screen.
      if (!chatStore.absorbConfigError(err)) {
        actionError = friendlyError(err);
        toast(actionError, 'error');
      }
    } finally {
      saving = false;
    }
  }

  async function continueToApp() {
    await refresh();
    if (chatStore.setupComplete) {
      chatStore.closeSetup();
      await chatStore.loadChats();
      await chatStore.loadCommands();
    }
  }

  /** Load the MCP server list + config path (refreshed after each edit). */
  async function loadMcp() {
    try {
      const result = await mcpList();
      mcpPath = result?.path ?? '';
      mcpServers = result?.servers ?? [];
    } catch (err) {
      mcpFormError = friendlyError(err);
    }
  }

  /** Parse a textarea of `KEY=VALUE` lines into an env map (blank lines and
   * lines without a key are ignored). */
  function parseMcpEnv(text: string): Record<string, string> {
    const env: Record<string, string> = {};
    for (const raw of text.split('\n')) {
      const line = raw.trim();
      if (!line) continue;
      const eq = line.indexOf('=');
      if (eq <= 0) continue;
      const key = line.slice(0, eq).trim();
      const value = line.slice(eq + 1).trim();
      if (key) env[key] = value;
    }
    return env;
  }

  /** One-line target for a server: the URL, or `command arg1 arg2`. */
  function mcpTarget(server: McpServer): string {
    if (server.kind === 'http') return server.url;
    return [server.command, ...(server.args ?? [])].filter(Boolean).join(' ');
  }

  async function addMcp(e: SubmitEvent) {
    e.preventDefault();
    mcpFormError = '';
    const name = mcpName.trim();
    if (!name) {
      mcpFormError = 'Name is required.';
      return;
    }
    if (mcpKind === 'http' && !mcpUrl.trim()) {
      mcpFormError = 'A URL is required for an HTTP server.';
      return;
    }
    if (mcpKind === 'stdio' && !mcpCommand.trim()) {
      mcpFormError = 'A command is required for a stdio server.';
      return;
    }

    const payload: {
      name: string;
      command?: string;
      args?: string[];
      env?: Record<string, string>;
      url?: string;
      trust: boolean;
    } = { name, trust: mcpTrust };
    if (mcpKind === 'http') {
      payload.url = mcpUrl.trim();
    } else {
      payload.command = mcpCommand.trim();
      const args = mcpArgs.trim().split(/\s+/).filter(Boolean);
      if (args.length) payload.args = args;
      const env = parseMcpEnv(mcpEnv);
      if (Object.keys(env).length) payload.env = env;
    }

    saving = true;
    try {
      await mcpAdd(payload);
      mcpName = '';
      mcpKind = 'stdio';
      mcpUrl = '';
      mcpCommand = '';
      mcpArgs = '';
      mcpEnv = '';
      mcpTrust = false;
      mcpFormOpen = false;
      await loadMcp();
      toast('MCP server added', 'success');
    } catch (err) {
      mcpFormError = friendlyError(err);
      toast(mcpFormError, 'error');
    } finally {
      saving = false;
    }
  }

  async function removeMcp(name: string) {
    mcpFormError = '';
    try {
      await mcpRemove(name);
      const next = { ...mcpResults };
      delete next[name];
      mcpResults = next;
      await loadMcp();
      toast('MCP server removed', 'success');
    } catch (err) {
      mcpFormError = friendlyError(err);
      toast(mcpFormError, 'error');
    }
  }

  async function testMcp(name: string) {
    mcpFormError = '';
    mcpTesting = name;
    try {
      const result = await mcpTest(name);
      mcpResults = { ...mcpResults, [name]: result as McpTestResult };
    } catch (err) {
      mcpResults = {
        ...mcpResults,
        [name]: { ok: false, tools: [], error: friendlyError(err) },
      };
    } finally {
      mcpTesting = '';
    }
  }

  // -- Page structure -----------------------------------------------------
  type Tab = 'roles' | 'providers' | 'mcp';
  let tab = $state<Tab>('roles');
  /** Roles whose editor is open. */
  let openRoles = $state<Record<string, boolean>>({});
  let keyFormOpen = $state(false);
  /** First run: the "how should Raggie reach a model?" chooser. */
  let chooserDismissed = $state(false);
  let chooserPick = $state<'' | 'claude' | 'antigravity' | 'codex'>('');

  const showChooser = $derived(
    !!chatStore.setupData && !chatStore.setupComplete && !chatStore.configError && !chooserDismissed,
  );

  /** Providers offered in the API key form (claude-code needs no key). */
  const keyedProviders = $derived(
    (chatStore.setupData?.providers ?? []).filter((p) => p.requiresApiKey !== false),
  );

  const roleCount = $derived((chatStore.setupData?.roles ?? []).length);

  /** Every role already runs on claude-code: nothing for "apply" to do. */
  const allRolesOnClaude = $derived(
    roleCount > 0 && (chatStore.setupData?.roles ?? []).every((r) => r.provider === 'claude-code'),
  );
  const permissionModeLabels: Record<string, string> = { manual: 'manual', auto: 'auto mode' };

  /** Roles running on claude-code, for the provider-wide approvals switch. */
  const claudeRoles = $derived(
    (chatStore.setupData?.roles ?? []).filter((r) => r.provider === 'claude-code'),
  );
  /** Their shared approval mode, or '' when they differ. */
  const claudeApprovalMode = $derived.by(() => {
    const modes = new Set(claudeRoles.map((r) => r.permissionMode || 'manual'));
    return modes.size === 1 ? [...modes][0] : '';
  });

  /** Set the approval mode of every claude-code role. */
  async function setClaudeApprovalMode(mode: string) {
    if (mode === claudeApprovalMode) return;
    actionError = '';
    saving = true;
    try {
      for (const role of claudeRoles) {
        await setupSetPermissionMode(role.name, mode);
      }
      await refresh();
      toast(mode === 'auto' ? 'Claude Code now runs in auto mode' : 'Claude Code now asks before risky actions', 'success');
    } catch (err) {
      if (!chatStore.absorbConfigError(err)) {
        actionError = friendlyError(err);
        toast(actionError, 'error');
      }
    } finally {
      saving = false;
    }
  }

  const allRolesOnCodex = $derived(
    roleCount > 0 && (chatStore.setupData?.roles ?? []).every((role) => role.provider === 'codex'),
  );
  const allRolesOnAntigravity = $derived(
    roleCount > 0 && (chatStore.setupData?.roles ?? []).every((r) => r.provider === 'antigravity'),
  );

  function toggleRole(name: string) {
    openRoles = { ...openRoles, [name]: !openRoles[name] };
  }

  /** After adding a key: roles on a provider with no key (and not keyless)
   * can't run, so switch their drafts to the new provider and open them.
   * Returns true when any role was changed this way. */
  function pointStrandedRoles(newProvider: string, newUrl: string): boolean {
    const keyed = new Set((chatStore.setupData?.keys ?? []).map((k) => k.provider));
    let changed = false;
    const opened = { ...openRoles };
    for (const role of chatStore.setupData?.roles ?? []) {
      if (keylessProviders.includes(role.provider) || keyed.has(role.provider)) continue;
      const d = roleDrafts[role.name];
      if (!d) continue;
      const previous = d.provider;
      d.provider = newProvider;
      d.baseUrl = newUrl;
      if (previous !== newProvider) d.model = '';
      opened[role.name] = true;
      changed = true;
    }
    openRoles = opened;
    return changed;
  }

  // -- Claude Code sign-in ------------------------------------------------
  // Runs Claude Code's own `auth login` on this machine: it opens claude.ai
  // in the browser and saves the login in ~/.claude. Raggie never sees it.
  let login = $state<ClaudeLoginStatus | null>(null);
  let loginCode = $state('');
  let loginTimer: ReturnType<typeof setInterval> | null = null;

  /** Signed out, or signed in with something other than a Claude account. */
  const needsSignIn = $derived(
    !!claudeStatus?.cli.installed &&
      (claudeStatus.cli.loggedIn === false ||
        (claudeStatus.cli.loggedIn === true &&
          !!claudeStatus.cli.authMethod &&
          claudeStatus.cli.authMethod !== 'claude.ai')),
  );

  function stopLoginPoll() {
    if (loginTimer) clearInterval(loginTimer);
    loginTimer = null;
  }

  onDestroy(() => {
    stopLoginPoll();
    stopAgyLoginPoll();
  });

  async function startLogin() {
    loginCode = '';
    try {
      login = await setupClaudeCodeLogin();
    } catch (err) {
      login = { state: 'failed', url: '', message: friendlyError(err), output: '' };
    }
    watchLogin();
  }

  /** Poll while the CLI waits for the browser, then react to the outcome. */
  function watchLogin() {
    stopLoginPoll();
    if (login?.state !== 'waiting') {
      void loginEnded();
      return;
    }
    loginTimer = setInterval(async () => {
      try {
        login = await setupClaudeCodeLoginStatus();
      } catch {
        return; // server hiccup: keep waiting
      }
      if (login.state !== 'waiting') {
        stopLoginPoll();
        await loginEnded();
      }
    }, 1500);
  }

  async function loginEnded() {
    if (login?.state === 'succeeded') {
      toast('Signed in to Claude Code', 'success');
      login = null;
      chatStore.claudeModels = null;
      await checkClaudeCode();
      void chatStore.loadClaudeModels();
    } else if (login?.state === 'cancelled' || login?.state === 'idle') {
      login = null;
    }
  }

  /** The page was reloaded mid sign-in: pick the waiting one back up. */
  async function resumeLogin() {
    try {
      const current = await setupClaudeCodeLoginStatus();
      if (current.state === 'waiting') {
        login = current;
        watchLogin();
      }
    } catch {
      // older server without sign-in support: nothing to resume
    }
  }

  async function sendLoginCode() {
    if (!loginCode.trim()) return;
    login = await setupClaudeCodeLoginCode(loginCode.trim());
    loginCode = '';
  }

  async function cancelLogin() {
    stopLoginPoll();
    await setupClaudeCodeLoginCancel();
    login = null;
  }

  // -- Antigravity sign-in ------------------------------------------------
  let agyLogin = $state<ClaudeLoginStatus | null>(null);
  let agyLoginCode = $state('');
  let agyLoginTimer: ReturnType<typeof setInterval> | null = null;

  const agyNeedsSignIn = $derived(
    !!agyStatus?.cli.installed && agyStatus.cli.loggedIn === false,
  );

  function stopAgyLoginPoll() {
    if (agyLoginTimer) clearInterval(agyLoginTimer);
    agyLoginTimer = null;
  }

  async function startAgyLogin() {
    agyLoginCode = '';
    try {
      agyLogin = await setupAntigravityLogin();
    } catch (err) {
      agyLogin = { state: 'failed', url: '', message: friendlyError(err), output: '' };
    }
    watchAgyLogin();
  }

  function watchAgyLogin() {
    stopAgyLoginPoll();
    if (agyLogin?.state !== 'waiting') {
      void agyLoginEnded();
      return;
    }
    agyLoginTimer = setInterval(async () => {
      try {
        agyLogin = await setupAntigravityLoginStatus();
      } catch {
        return;
      }
      if (agyLogin.state !== 'waiting') {
        stopAgyLoginPoll();
        await agyLoginEnded();
      }
    }, 1500);
  }

  async function agyLoginEnded() {
    if (agyLogin?.state === 'succeeded') {
      toast('Signed in to Antigravity', 'success');
      agyLogin = null;
      chatStore.antigravityModels = null;
      await checkAntigravity();
      void chatStore.loadAntigravityModels();
    } else if (agyLogin?.state === 'cancelled' || agyLogin?.state === 'idle') {
      agyLogin = null;
    }
  }

  async function resumeAgyLogin() {
    try {
      const current = await setupAntigravityLoginStatus();
      if (current.state === 'waiting') {
        agyLogin = current;
        watchAgyLogin();
      }
    } catch {
      // older server without Antigravity sign-in support
    }
  }

  async function sendAgyLoginCode() {
    if (!agyLoginCode.trim()) return;
    agyLogin = await setupAntigravityLoginCode(agyLoginCode.trim());
    agyLoginCode = '';
  }

  async function cancelAgyLogin() {
    stopAgyLoginPoll();
    await setupAntigravityLoginCancel();
    agyLogin = null;
  }

  /** Bring a just-opened form into view and put the cursor in it. */
  function reveal(node: HTMLElement) {
    const still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    node.scrollIntoView({ block: 'center', behavior: still ? 'auto' : 'smooth' });
    node.focus({ preventScroll: true });
  }

  function chooseClaude() {
    chooserPick = 'claude';
    if (!claudeStatus && !claudeChecking) void checkClaudeCode();
  }

  function chooseAntigravity() {
    chooserPick = 'antigravity';
    if (!agyStatus && !agyChecking) void checkAntigravity();
  }

  function chooseApiKey() {
    chooserDismissed = true;
    tab = 'providers';
    keyFormOpen = true;
  }

  /** Model name for a role summary: the plan's label when known. */
  function summaryModel(role: SetupRole): string {
    return role.model ? modelLabel(role.provider, role.model) : 'not set';
  }

  function summarySubagents(role: SetupRole): string {
    if (role.subagentModel) return modelLabel(role.provider, role.subagentModel);
    const fallback = providerInfo(role.provider)?.defaultSubagentModel;
    if (fallback) return `${modelLabel(role.provider, fallback)} (default)`;
    return 'same as model';
  }
</script>

{#snippet modelOptions(models: ProviderModel[])}
  {#each models.filter((m) => !m.more) as m (m.id)}
    <option value={m.id} title={m.description ?? ''}>
      {m.label === m.id ? m.id : `${m.label} (${m.id})`}
    </option>
  {/each}
  {#if models.some((m) => m.more)}
    <optgroup label="More models">
      {#each models.filter((m) => m.more) as m (m.id)}
        <option value={m.id} title={m.description ?? ''}>
          {m.label === m.id ? m.id : `${m.label} (${m.id})`}
        </option>
      {/each}
    </optgroup>
  {/if}
{/snippet}

{#snippet richText(text: string)}
  {#each text.split('`') as part, i (i)}{#if i % 2}<code>{part}</code>{:else}{part}{/if}{/each}
{/snippet}

{#snippet claudeStatusLine()}
  <p class="status-line" aria-live="polite">
    {#if claudeChecking || claudeStatus === null}
      <span class="muted">Checking Claude Code...</span>
    {:else if needsSignIn && claudeStatus.cli.loggedIn === false}
      <span class="problem">Claude Code isn't signed in.</span>
    {:else if claudeStatus.message}
      <span class="problem">{@render richText(claudeStatus.message)}</span>
      {#if !claudeStatus.sdk.installed}
        <button type="button" class="text-button" disabled={claudeInstalling} onclick={installClaudeCode}>
          {claudeInstalling ? 'installing...' : 'install now'}
        </button>
      {:else if !needsSignIn}
        <button type="button" class="text-button" onclick={checkClaudeCode}>check again</button>
      {/if}
    {:else if claudeStatus.cli.loggedIn}
      <span class="ok">Claude Code is installed and signed in.</span>
    {:else}
      <span class="muted">Claude Code is installed. Its sign-in couldn't be checked; the first message will say if it fails.</span>
    {/if}
  </p>
  {#if needsSignIn && !claudeChecking}{@render signIn()}{/if}
{/snippet}

{#snippet signIn()}
  {#if !login || login.state === 'failed'}
    <div class="actions">
      <BusyButton class="primary" onclick={startLogin}>sign in with Claude</BusyButton>
      <button type="button" class="text-button" onclick={checkClaudeCode}>check again</button>
    </div>
    {#if login?.state === 'failed'}
      <p class="note problem">{login.message}</p>
    {/if}
  {:else}
    <div class="sign-in" aria-live="polite">
      <p class="note">
        Finish signing in on the claude.ai page that opened in your browser. This page updates
        by itself when you're done.
      </p>
      {#if login.url}
        <p class="note">
          No page opened? <a href={login.url} target="_blank" rel="noopener noreferrer">Open the sign-in page</a>.
        </p>
      {/if}
      <form
        class="code-row"
        onsubmit={(e) => {
          e.preventDefault();
          void sendLoginCode();
        }}
      >
        <label>
          If the page shows a code, paste it here
          <input bind:value={loginCode} autocomplete="off" spellcheck="false" />
        </label>
        <button class="secondary" type="submit" disabled={!loginCode.trim()}>submit code</button>
      </form>
      <button type="button" class="text-button" onclick={cancelLogin}>cancel sign-in</button>
    </div>
  {/if}
{/snippet}

{#snippet codexSetup()}
  {#if codexStatus?.version}
    <p class="note">Codex SDK {codexStatus.version}{codexStatus.signedIn ? ' · signed in with ChatGPT' : ''}</p>
  {/if}
  {#if codexStatus?.message && !codexLoginPending}<p class="note">{codexStatus.message}</p>{/if}
  {#if codexLogin?.url && codexLoginPending}
    <p class="note">
      <a href={codexLogin.url} target="_blank" rel="noreferrer">Open ChatGPT sign-in</a>
      and enter <code>{codexLogin.code}</code>. Your ChatGPT account must allow device code authorization.
    </p>
  {:else if codexLogin?.state === 'starting'}
    <p class="note" role="status">Starting Codex sign-in…</p>
  {:else if codexLogin?.state === 'failed'}
    <p class="note problem">{codexLogin.message}</p>
  {/if}
  <div class="actions">
    {#if codexInstalling}
      <span class="note" role="status">Downloading and installing Codex…</span>
    {:else if codexStatus && !codexStatus.version}
      <button class="primary" type="button" onclick={installCodex}>install Codex support</button>
    {:else if codexLoginPending}
      <button class="secondary" type="button" onclick={() => codexLoginAction('login_cancel')}>cancel sign-in</button>
    {:else if codexStatus?.signedIn && !allRolesOnCodex}
      <BusyButton class="primary" disabled={saving} onclick={() => useKeylessForRoles('codex')}>
        apply
      </BusyButton>
    {:else if codexStatus?.version && !codexStatus.signedIn && !codexStatus.restartNeeded}
      <button class="primary" type="button" onclick={() => codexLoginAction('login')}>sign in with ChatGPT</button>
    {/if}
    {#if codexStatus?.version && !codexLoginPending && !codexInstalling && !codexStatus.restartNeeded && !showChooser}
      <button class="text-button" type="button" onclick={installCodex}>update Codex SDK</button>
    {/if}
    <button class="text-button" type="button" disabled={codexChecking || codexInstalling} onclick={() => {
      codexError = '';
      void checkCodex();
    }}>
      {codexChecking ? 'checking…' : 'check again'}
    </button>
  </div>
  {#if codexError}<p class="note problem">{codexError}</p>{/if}
  {#if codexInstallOutput}
    <details><summary>pip output</summary><pre>{codexInstallOutput}</pre></details>
  {/if}
{/snippet}

{#snippet claudeApplyNote()}
  <p class="note">
    <strong>apply</strong> switches every role to <code>claude-code</code>, with Opus 5.5 for the
    main agent and Sonnet 5.5 for subagents. You can change the models per role afterwards.
  </p>
{/snippet}

{#snippet antigravityStatusLine()}
  <p class="status-line" aria-live="polite">
    {#if agyChecking || agyStatus === null}
      <span class="muted">Checking Antigravity...</span>
    {:else if agyNeedsSignIn}
      <span class="problem">Antigravity isn't signed in.</span>
    {:else if agyStatus.message}
      <span class="problem">{@render richText(agyStatus.message)}</span>
      <button type="button" class="text-button" onclick={checkAntigravity}>check again</button>
    {:else if agyStatus.cli.loggedIn}
      <span class="ok">Antigravity is installed and signed in.</span>
    {:else}
      <span class="muted">Antigravity is installed. Its sign-in couldn't be checked; the first message will say if it fails.</span>
    {/if}
  </p>
  {#if agyNeedsSignIn && !agyChecking}{@render antigravitySignIn()}{/if}
{/snippet}

{#snippet antigravitySignIn()}
  {#if !agyLogin || agyLogin.state === 'failed'}
    <div class="actions">
      <BusyButton class="primary" onclick={startAgyLogin}>sign in with Google</BusyButton>
      <button type="button" class="text-button" onclick={checkAntigravity}>check again</button>
    </div>
    {#if agyLogin?.state === 'failed'}
      <p class="note problem">{agyLogin.message}</p>
    {/if}
  {:else}
    <div class="sign-in" aria-live="polite">
      <p class="note">
        Finish signing in on the Google page that opened in your browser. This page updates
        by itself when you're done.
      </p>
      {#if agyLogin.url}
        <p class="note">
          No page opened? <a href={agyLogin.url} target="_blank" rel="noopener noreferrer">Open the sign-in page</a>.
        </p>
      {/if}
      <form
        class="code-row"
        onsubmit={(e) => {
          e.preventDefault();
          void sendAgyLoginCode();
        }}
      >
        <label>
          If the page shows a code, paste it here
          <input bind:value={agyLoginCode} autocomplete="off" spellcheck="false" />
        </label>
        <button class="secondary" type="submit" disabled={!agyLoginCode.trim()}>submit code</button>
      </form>
      <button type="button" class="text-button" onclick={cancelAgyLogin}>cancel sign-in</button>
    </div>
  {/if}
{/snippet}

{#snippet antigravityApplyNote()}
  <p class="note">
    <strong>apply</strong> switches every role to <code>antigravity</code>, using Antigravity's
    default models. You can change the models per role afterwards.
  </p>
{/snippet}

<div class="setup">
  <header class="setup-head">
    {#if chatStore.setupComplete}
      <BusyButton class="back" onclick={continueToApp}>back</BusyButton>
    {/if}
    <h1 class="setup-title">Setup</h1>
    {#if chatStore.setupData}
      <span class={chatStore.setupComplete ? 'readiness ok' : 'readiness waiting'}>
        {chatStore.setupComplete ? 'ready to chat' : 'not set up yet'}
      </span>
    {/if}
  </header>

  {#if !showChooser}
    <nav class="tabs" aria-label="Setup sections">
      <button class="tab" class:active={tab === 'roles'} aria-current={tab === 'roles'} onclick={() => (tab = 'roles')}>
        Roles{#if roleCount}<span class="count">{roleCount}</span>{/if}
      </button>
      <button class="tab" class:active={tab === 'providers'} aria-current={tab === 'providers'} onclick={() => (tab = 'providers')}>
        Providers
      </button>
      <button class="tab" class:active={tab === 'mcp'} aria-current={tab === 'mcp'} onclick={() => (tab = 'mcp')}>
        MCP servers{#if mcpServers.length}<span class="count">{mcpServers.length}</span>{/if}
      </button>
    </nav>
  {/if}

  <div class="setup-body">
    <div class="column">
      {#if chatStore.configError}
        <section class="config-error" aria-live="polite">
          <h2>Raggie can't read its configuration</h2>
          <div class="config-path">{chatStore.configError.path}</div>
          <p class="config-message">{chatStore.configError.message}</p>
          {#if chatStore.configError.issues?.length}
            <ul class="config-issues">
              {#each chatStore.configError.issues as issue (issue.path)}
                <li>
                  <span class="issue-path">{issue.path || '(root)'}</span>
                  <span class="issue-msg">{issue.message}</span>
                </li>
              {/each}
            </ul>
          {/if}
          <ol class="config-instructions">
            {#each chatStore.configError.instructions ?? [] as line (line)}
              <li>{line}</li>
            {/each}
          </ol>
        </section>
      {/if}

      {#if actionError}
        <p class="page-error" role="alert">{actionError}</p>
      {/if}

      {#if showChooser}
        <!-- First run: one question before any settings. -->
        <section class="chooser">
          <h2 class="chooser-title">How should Raggie reach a model?</h2>
          <p class="lede">You can change this later, and mix both: each role picks its own provider.</p>
          <div class="choices">
            <button
              class="choice"
              class:picked={chooserPick === 'claude'}
              aria-pressed={chooserPick === 'claude'}
              onclick={chooseClaude}
            >
              <span class="choice-title">My Claude subscription</span>
              <span class="choice-text">
                Runs Claude Code on your Pro or Max plan. No API key, no per-token bill.
              </span>
            </button>
            <button
              class="choice"
              class:picked={chooserPick === 'antigravity'}
              aria-pressed={chooserPick === 'antigravity'}
              onclick={chooseAntigravity}
            >
              <span class="choice-title">Google Antigravity</span>
              <span class="choice-text">
                Runs the <code>agy</code> CLI on your Google account. No API key, no per-token bill.
              </span>
            </button>
            <button
              class="choice"
              class:picked={chooserPick === 'codex'}
              aria-pressed={chooserPick === 'codex'}
              onclick={() => (chooserPick = 'codex')}
            >
              <span class="choice-title">OpenAI Codex</span>
              <span class="choice-text">Run Codex with your ChatGPT account.</span>
            </button>
            <button class="choice" onclick={chooseApiKey}>
              <span class="choice-title">An API key</span>
              <span class="choice-text">
                DeepSeek, OpenAI, Grok, Qwen, a local server like Ollama, and more.
              </span>
            </button>
          </div>

          {#if chooserPick === 'codex'}
            <div class="chooser-next">{@render codexSetup()}</div>
          {/if}

          {#if chooserPick === 'antigravity'}
            <div class="chooser-next">
              {@render antigravityStatusLine()}
              {#if agyStatus?.cli.installed}
                {@render antigravityApplyNote()}
                <div class="actions">
                  <BusyButton
                    class={agyNeedsSignIn ? 'secondary' : 'primary'}
                    disabled={saving}
                    onclick={() => useKeylessForRoles('antigravity')}
                  >
                    apply
                  </BusyButton>
                </div>
              {/if}
            </div>
          {/if}

          {#if chooserPick === 'claude'}
            <div class="chooser-next">
              {@render claudeStatusLine()}
              {#if claudeStatus?.sdk.installed}
                {@render claudeApplyNote()}
                <div class="actions">
                  <BusyButton
                    class={needsSignIn ? 'secondary' : 'primary'}
                    disabled={saving}
                    onclick={() => useKeylessForRoles('claude-code')}
                  >
                    apply
                  </BusyButton>
                </div>
              {:else if claudeStatus && !claudeInstalling}
                <p class="note">
                  Claude Code support is a one-time download{claudeStatus.sdk.downloadSize
                    ? ` of ${claudeStatus.sdk.downloadSize}`
                    : ''}. It includes a copy of Claude Code, so you don't need to install the
                  <code>claude</code> CLI yourself.
                </p>
              {/if}
              {#if claudeInstalling}
                <p class="note">Downloading and installing. This can take a few minutes.</p>
              {/if}
            </div>
          {/if}

          <button class="text-button skip" onclick={() => (chooserDismissed = true)}>
            show all settings instead
          </button>
        </section>
      {:else if tab === 'roles'}
        <section aria-labelledby="roles-heading">
          <h2 id="roles-heading" class="visually-hidden">Roles</h2>
          <p class="lede">Roles are the agents Raggie runs. Each one has its own provider and model.</p>

          {#if !roleCount}
            <p class="empty">
              {#if chatStore.configError}
                Fix the configuration problem above, then reload this page.
              {:else}
                No roles yet. They are read from <code>roles.json</code> in Raggie's config folder.
              {/if}
            </p>
          {:else}
            <ul class="roles">
              {#each chatStore.setupData?.roles ?? [] as role (role.name)}
                <li class="role" class:open={openRoles[role.name]}>
                  <div class="role-head">
                    <span class="role-name">{role.name}</span>
                    {#if roleDirty(role.name)}<span class="unsaved">unsaved changes</span>{/if}
                    <button
                      class="text-button role-toggle"
                      aria-expanded={!!openRoles[role.name]}
                      aria-controls={`role-editor-${role.name}`}
                      onclick={() => toggleRole(role.name)}
                    >
                      {openRoles[role.name] ? 'close' : 'edit'}
                    </button>
                  </div>

                  {#if !openRoles[role.name]}
                    <dl class="summary">
                      <div><dt>Provider</dt><dd class="mono">{role.provider || 'not set'}</dd></div>
                      <div><dt>Model</dt><dd>{summaryModel(role)}</dd></div>
                      <div><dt>Subagents</dt><dd>{summarySubagents(role)}</dd></div>
                      <div><dt>Reasoning</dt><dd>{role.reasoningEffort || 'auto'}</dd></div>
                    </dl>
                  {:else}
                    <div class="editor" id={`role-editor-${role.name}`}>
                      <div class="fields">
                        <label>
                          Provider
                          <select
                            id={`setup-role-${role.name}-provider`}
                            name="provider"
                            value={roleDrafts[role.name]?.provider ?? ''}
                            onchange={(e) => {
                              const d = roleDrafts[role.name];
                              if (!d) return;
                              const previous = d.provider;
                              d.provider = e.currentTarget.value;
                              adoptProviderModels(d, previous);
                              // Match the base URL to the provider (its key's
                              // URL when there is one, else the default).
                              const correct = providerBaseUrl(d.provider);
                              if (correct) d.baseUrl = correct;
                            }}
                          >
                            {#each roleProviderOptions(role.name) as p (p)}
                              <option value={p}>{p}</option>
                            {/each}
                          </select>
                        </label>
                        <label>
                          Reasoning effort
                          <select
                            id={`setup-role-${role.name}-effort`}
                            name="reasoningEffort"
                            value={roleDrafts[role.name]?.reasoningEffort ?? 'auto'}
                            onchange={(e) => {
                              const d = roleDrafts[role.name];
                              if (d) d.reasoningEffort = e.currentTarget.value;
                            }}
                          >
                            {#each roleEffortValues(role.name) as v (v)}
                              <option value={v}>{v}</option>
                            {/each}
                          </select>
                        </label>
                      </div>

                      <div class="fields">
                        <label>
                          Model
                          {#if roleModelChoices(role.name, 'model').length > 0}
                            <select
                              id={`setup-role-${role.name}-model`}
                              name="model"
                              value={roleDrafts[role.name]?.model ?? ''}
                              onchange={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.model = e.currentTarget.value;
                              }}
                            >
                              {@render modelOptions(roleModelChoices(role.name, 'model'))}
                            </select>
                          {:else}
                            <input
                              id={`setup-role-${role.name}-model`}
                              name="model"
                              value={roleDrafts[role.name]?.model ?? ''}
                              placeholder="model name, e.g. deepseek-v4-pro"
                              oninput={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.model = e.currentTarget.value;
                              }}
                            />
                          {/if}
                        </label>
                        <label>
                          Subagent model
                          {#if roleModelChoices(role.name, 'subagentModel').length > 0}
                            <select
                              id={`setup-role-${role.name}-subagent-model`}
                              name="subagentModel"
                              value={roleDrafts[role.name]?.subagentModel ?? ''}
                              onchange={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.subagentModel = e.currentTarget.value;
                              }}
                            >
                              <option value="">{subagentDefaultLabel(role.name)}</option>
                              {@render modelOptions(roleModelChoices(role.name, 'subagentModel'))}
                            </select>
                          {:else}
                            <input
                              id={`setup-role-${role.name}-subagent-model`}
                              name="subagentModel"
                              value={roleDrafts[role.name]?.subagentModel ?? ''}
                              placeholder={subagentDefaultLabel(role.name)}
                              oninput={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.subagentModel = e.currentTarget.value;
                              }}
                            />
                          {/if}
                        </label>
                        {#if providerInfo(roleDrafts[role.name]?.provider ?? '')?.permissionModes?.length}
                          <label>
                            Approvals
                            <select
                              id={`setup-role-${role.name}-permission-mode`}
                              name="permissionMode"
                              value={roleDrafts[role.name]?.permissionMode ?? 'manual'}
                              onchange={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.permissionMode = e.currentTarget.value;
                              }}
                            >
                              {#each providerInfo(roleDrafts[role.name]?.provider ?? '')?.permissionModes ?? [] as mode (mode)}
                                <option value={mode}>{permissionModeLabels[mode] ?? mode}</option>
                              {/each}
                            </select>
                          </label>
                        {/if}
                      </div>

                      {#if roleIsKeyless(role.name)}
                        {#if roleDrafts[role.name]?.provider === 'antigravity'}
                          <p class="note">
                            No API key needed: this uses the Google account your <code>agy</code>
                            CLI is signed in to.
                            {#if chatStore.antigravityModels}
                              The lists show the models your account offers.
                            {:else if chatStore.antigravityModelsLoading}
                              Getting the models your account offers...
                            {:else if chatStore.antigravityModelsMessage}
                              {chatStore.antigravityModelsMessage}
                            {/if}
                          </p>
                          {@render antigravityStatusLine()}
                        {:else}
                          <p class="note">
                            No API key needed: this uses the Claude account your <code>claude</code>
                            CLI is signed in to.
                            {#if chatStore.claudeModels}
                              The lists show the models your plan offers.
                            {:else if chatStore.claudeModelsLoading}
                              Getting the models your plan offers...
                            {:else if chatStore.claudeModelsMessage}
                              {chatStore.claudeModelsMessage}
                            {/if}
                          </p>
                          {#if roleDrafts[role.name]?.provider === 'claude-code'}{@render claudeStatusLine()}{/if}
                          {#if roleDrafts[role.name]?.provider === 'codex' && !codexStatus?.signedIn}
                            <button class="text-button" type="button" onclick={() => (tab = 'providers')}>
                              set up Codex in Providers
                            </button>
                          {/if}
                        {/if}
                      {:else}
                        <div class="fields">
                          <label class="wide">
                            Base URL
                            <select
                              id={`setup-role-${role.name}-url`}
                              name="baseUrl"
                              value={roleDrafts[role.name]?.baseUrl ?? role.baseUrl}
                              onchange={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.baseUrl = e.currentTarget.value;
                              }}
                            >
                              {#each roleBaseUrlOptions(role.name) as url (url)}
                                <option value={url}>{url}</option>
                              {/each}
                            </select>
                          </label>
                          <label>
                            Context window
                            <input
                              id={`setup-role-${role.name}-ctx`}
                              name="contextWindow"
                              inputmode="numeric"
                              value={roleDrafts[role.name]?.contextWindow ?? ''}
                              placeholder="tokens"
                              oninput={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.contextWindow = e.currentTarget.value;
                              }}
                            />
                          </label>
                        </div>
                        <details class="advanced">
                          <summary>Advanced</summary>
                          <label>
                            User agent
                            <input
                              id={`setup-role-${role.name}-ua`}
                              name="userAgent"
                              value={roleDrafts[role.name]?.userAgent ?? ''}
                              placeholder="default: raggie/<version>"
                              oninput={(e) => {
                                const d = roleDrafts[role.name];
                                if (d) d.userAgent = e.currentTarget.value;
                              }}
                            />
                          </label>
                          <p class="note">Sent as the User-Agent header with every request to the provider.</p>
                        </details>
                      {/if}

                      <div class="actions">
                        <BusyButton
                          class="primary"
                          onclick={() => saveRole(role.name)}
                          disabled={saving || !roleDirty(role.name)}
                        >
                          save
                        </BusyButton>
                        {#if roleDirty(role.name)}
                          <button class="text-button" type="button" onclick={() => discardRole(role.name)}>
                            discard changes
                          </button>
                        {/if}
                      </div>
                    </div>
                  {/if}
                </li>
              {/each}
            </ul>
          {/if}
        </section>
      {:else if tab === 'providers'}
        <section class="block" aria-labelledby="claude-heading" id="setup-claude-code">
          <h2 id="claude-heading">Claude subscription</h2>
          <p class="lede">
            Use your Claude Pro or Max plan instead of an API key, through Claude Code.
          </p>

          {#if claudeStatus === null}
            <p class="muted">Checking Claude Code...</p>
          {:else}
            <dl class="facts">
              <div>
                <dt>Claude Code support</dt>
                <dd>
                  {#if claudeStatus.sdk.installed}
                    version {claudeStatus.sdk.version}
                    {#if claudeStatus.sdk.updateAvailable}
                      <span class="attention">version {claudeStatus.sdk.latest} available</span>
                    {:else if claudeStatus.sdk.latest}
                      <span class="ok">up to date</span>
                    {:else if claudeStatus.sdk.checkedForUpdates}
                      <span class="muted">couldn't check for updates</span>
                    {/if}
                  {:else}
                    not installed
                  {/if}
                </dd>
              </div>
              <div>
                <dt>Claude Code</dt>
                <dd>
                  {#if !claudeStatus.cli.installed}
                    {claudeStatus.sdk.installed ? 'not found' : 'comes with Claude Code support'}
                  {:else}
                    {claudeStatus.cli.source === 'system' ? 'your claude CLI' : 'the bundled copy'}
                    {#if claudeStatus.cli.loggedIn === true}
                      <span class="ok">
                        signed in{claudeStatus.cli.authMethod === 'claude.ai' ? ' with a Claude account' : ''}
                      </span>
                    {:else if claudeStatus.cli.loggedIn === false}
                      <span class="problem">not signed in</span>
                    {/if}
                  {/if}
                </dd>
              </div>
              {#if chatStore.claudeModels}
                <div>
                  <dt>Models</dt>
                  <dd>{chatStore.claudeModels.length} available on your plan</dd>
                </div>
              {/if}
            </dl>

            {#if needsSignIn}
              {@render claudeStatusLine()}
            {:else if claudeStatus.message}
              <p class={claudeCodePicked ? 'note problem' : 'note'}>{@render richText(claudeStatus.message)}</p>
            {/if}
            {#if claudeStatus.restartNeeded}
              <p class="note attention">Restart Raggie to start using the new version.</p>
            {/if}

            {#if claudeStatus.sdk.installed && claudeRoles.length > 0}
              <div class="approval-mode">
                <span class="approval-label">Approvals</span>
                <div class="approval-choices" role="radiogroup" aria-label="Claude Code approvals">
                  {#each ['manual', 'auto'] as mode (mode)}
                    <button
                      type="button"
                      role="radio"
                      aria-checked={claudeApprovalMode === mode}
                      class={claudeApprovalMode === mode ? 'secondary selected' : 'secondary'}
                      disabled={saving}
                      onclick={() => setClaudeApprovalMode(mode)}
                    >
                      {permissionModeLabels[mode]}
                    </button>
                  {/each}
                </div>
              </div>
              <p class="note">
                {#if claudeApprovalMode === 'auto'}
                  Auto mode: Claude Code's safety classifier approves routine shell commands and edits and
                  blocks risky ones, without asking you. Needs a plan and model that support auto mode.
                {:else if claudeApprovalMode === 'manual'}
                  Manual: Raggie asks before shell commands that change things and before file access
                  outside the project.
                {:else}
                  Your Claude Code roles use different approval modes; pick one to set them all, or set
                  each role in Roles.
                {/if}
              </p>
            {/if}
            {#if claudeStatus.sdk.installed}
              {#if allRolesOnClaude}
                <p class="note">Every role uses <code>claude-code</code>. Change models per role in Roles.</p>
              {:else}
                {@render claudeApplyNote()}
              {/if}
            {/if}
            <div class="actions">
              {#if !claudeStatus.sdk.installed}
                <button class="primary" type="button" disabled={claudeInstalling} onclick={installClaudeCode}>
                  {claudeInstalling ? 'installing...' : 'install Claude Code support'}
                </button>
              {:else}
                {#if !allRolesOnClaude}
                  <BusyButton class="primary" disabled={saving} onclick={() => useKeylessForRoles('claude-code')}>
                    apply
                  </BusyButton>
                {/if}
                {#if claudeStatus.sdk.updateAvailable}
                  <button class="secondary" type="button" disabled={claudeInstalling} onclick={installClaudeCode}>
                    {claudeInstalling ? 'updating...' : `update to ${claudeStatus.sdk.latest}`}
                  </button>
                {/if}
              {/if}
              <button class="text-button" type="button" disabled={claudeChecking || claudeInstalling} onclick={checkClaudeCode}>
                {claudeChecking ? 'checking...' : 'check for updates'}
              </button>
            </div>
            {#if claudeInstalling}
              <p class="note">Downloading and installing. This can take a few minutes; you can keep this page open.</p>
            {/if}
            {#if claudeInstallResult && !claudeInstallResult.ok}
              <p class="note problem">{claudeInstallResult.message}</p>
              {#if claudeInstallResult.output}
                <details class="output">
                  <summary>pip output</summary>
                  <pre>{claudeInstallResult.output}</pre>
                </details>
              {/if}
            {/if}
          {/if}
        </section>

        <section class="block" aria-labelledby="antigravity-heading" id="setup-antigravity">
          <h2 id="antigravity-heading">Google Antigravity</h2>
          <p class="lede">
            Use your Google account instead of an API key, through the Antigravity CLI (<code>agy</code>).
          </p>

          {#if agyStatus === null}
            <p class="muted">Checking Antigravity...</p>
          {:else}
            <dl class="facts">
              <div>
                <dt>Antigravity CLI</dt>
                <dd>
                  {#if !agyStatus.cli.installed}
                    not installed
                  {:else}
                    {agyStatus.cli.version ? `version ${agyStatus.cli.version}` : 'installed'}
                    {#if agyStatus.cli.loggedIn === true}
                      <span class="ok">signed in</span>
                    {:else if agyStatus.cli.loggedIn === false}
                      <span class="problem">not signed in</span>
                    {/if}
                  {/if}
                </dd>
              </div>
              {#if chatStore.antigravityModels}
                <div>
                  <dt>Models</dt>
                  <dd>{chatStore.antigravityModels.length} available on your account</dd>
                </div>
              {/if}
            </dl>

            {#if agyNeedsSignIn}
              {@render antigravityStatusLine()}
            {:else if agyStatus.message}
              <p class={antigravityPicked ? 'note problem' : 'note'}>{@render richText(agyStatus.message)}</p>
            {/if}

            {#if agyStatus.cli.installed}
              {#if allRolesOnAntigravity}
                <p class="note">Every role uses <code>antigravity</code>. Change models per role in Roles.</p>
              {:else}
                {@render antigravityApplyNote()}
              {/if}
            {/if}
            <div class="actions">
              {#if agyStatus.cli.installed && !allRolesOnAntigravity}
                <BusyButton class="primary" disabled={saving} onclick={() => useKeylessForRoles('antigravity')}>
                  apply
                </BusyButton>
              {/if}
              <button class="text-button" type="button" disabled={agyChecking} onclick={checkAntigravity}>
                {agyChecking ? 'checking...' : 'check again'}
              </button>
            </div>
          {/if}
        </section>

        <section class="block" aria-labelledby="codex-heading" id="setup-codex">
          <h2 id="codex-heading">OpenAI Codex</h2>
          {@render codexSetup()}
        </section>

        <section class="block" aria-labelledby="keys-heading">
          <h2 id="keys-heading">API keys</h2>
          <p class="lede">For providers billed per token. Keys are stored in Raggie's config folder on this machine.</p>

          {#if (chatStore.setupData?.keys ?? []).length > 0}
            <ul class="items">
              {#each chatStore.setupData?.keys ?? [] as k (k.id)}
                <li class="item">
                  <div class="item-row">
                    <span class="item-name mono">{k.provider || 'custom'}</span>
                    <span class="item-detail mono">{k.baseUrl}</span>
                    <span class="item-detail mono masked">{k.masked}</span>
                    <span class="item-actions">
                      <button class="text-button" onclick={() => startKeyEdit(k.id)}>replace</button>
                      <BusyButton class="text-button danger" onclick={() => removeKey(k.id)}>remove</BusyButton>
                    </span>
                  </div>
                  {#if editingKeyId === k.id}
                    <div class="inline-form">
                      <label>
                        New key for {k.provider || k.baseUrl}
                        <input
                          id="setup-edit-key"
                          name="apiKey"
                          bind:value={editKeyValue}
                          type="password"
                          autocomplete="off"
                        />
                      </label>
                      <div class="actions">
                        <BusyButton class="primary" onclick={confirmKeyEdit} disabled={saving}>
                          {saving ? 'saving...' : 'save key'}
                        </BusyButton>
                        <button class="text-button" onclick={cancelKeyEdit}>cancel</button>
                      </div>
                    </div>
                  {/if}
                </li>
              {/each}
            </ul>
          {:else}
            <p class="empty">No API keys yet.</p>
          {/if}

          {#if !keyFormOpen}
            <div class="actions">
              <button class="secondary" type="button" onclick={() => (keyFormOpen = true)}>add an API key</button>
            </div>
          {:else}
            <form class="inline-form" onsubmit={addKey}>
              <div class="fields">
                <label>
                  Provider
                  <select
                    id="setup-key-provider"
                    name="provider"
                    bind:value={provider}
                    onchange={providerChanged}
                    use:reveal
                  >
                    <option value="" disabled selected>choose a provider</option>
                    {#each keyedProviders as p (p.name)}
                      <option value={p.name}>{p.name}</option>
                    {/each}
                  </select>
                </label>
                <label class="wide">
                  Base URL
                  <input
                    id="setup-key-base-url"
                    name="baseUrl"
                    bind:value={baseUrl}
                    placeholder={providerSuggestions[provider] ?? 'https://...'}
                  />
                </label>
              </div>
              <label>
                API key
                <input id="setup-key-api-key" name="apiKey" bind:value={apiKey} type="password" autocomplete="off" />
              </label>
              <div class="actions">
                <button class="primary" disabled={saving} type="submit">
                  {saving ? 'saving...' : 'add key'}
                </button>
                <button class="text-button" type="button" onclick={() => { keyFormOpen = false; actionError = ''; }}>
                  cancel
                </button>
              </div>
            </form>
          {/if}
        </section>
      {:else}
        <section class="block" aria-labelledby="mcp-heading">
          <h2 id="mcp-heading" class="visually-hidden">MCP servers</h2>
          <p class="lede">
            MCP servers give the agent extra tools. Changes take effect after restarting Raggie.
          </p>
          {#if mcpPath}
            <p class="path mono">{mcpPath}</p>
          {/if}

          {#if mcpServers.length > 0}
            <ul class="items">
              {#each mcpServers as server (server.name)}
                <li class="item">
                  <div class="item-row">
                    <span class="item-name mono">{server.name}</span>
                    <span class="item-detail">{server.kind}{server.trust ? ', trusted' : ''}</span>
                    <span class="item-detail mono">{mcpTarget(server)}</span>
                    <span class="item-actions">
                      <button
                        class="text-button"
                        onclick={() => testMcp(server.name)}
                        disabled={mcpTesting === server.name}
                      >
                        {mcpTesting === server.name ? 'testing...' : 'test'}
                      </button>
                      <BusyButton class="text-button danger" onclick={() => removeMcp(server.name)}>remove</BusyButton>
                    </span>
                  </div>
                  {#if mcpResults[server.name]}
                    {#if mcpResults[server.name].ok}
                      <p class="ok item-result">
                        Connected. {mcpResults[server.name].tools.length
                          ? `Tools: ${mcpResults[server.name].tools.join(', ')}`
                          : 'It offers no tools.'}
                      </p>
                    {:else}
                      <p class="problem item-result">
                        {mcpResults[server.name].error || "Couldn't connect."}
                      </p>
                    {/if}
                  {/if}
                </li>
              {/each}
            </ul>
          {:else}
            <p class="empty">No MCP servers yet.</p>
          {/if}

          {#if mcpFormError && !mcpFormOpen}
            <p class="problem">{mcpFormError}</p>
          {/if}

          {#if !mcpFormOpen}
            <div class="actions">
              <button class="secondary" type="button" onclick={() => (mcpFormOpen = true)}>add a server</button>
            </div>
          {:else}
            <form class="inline-form" onsubmit={addMcp}>
              <div class="fields">
                <label>
                  Name
                  <input id="setup-mcp-name" name="name" bind:value={mcpName} placeholder="my-server" use:reveal />
                </label>
                <label>
                  Transport
                  <select id="setup-mcp-kind" name="kind" bind:value={mcpKind}>
                    <option value="stdio">stdio (runs a command)</option>
                    <option value="http">http (connects to a URL)</option>
                  </select>
                </label>
              </div>
              {#if mcpKind === 'http'}
                <label>
                  URL
                  <input id="setup-mcp-url" name="url" bind:value={mcpUrl} placeholder="https://..." />
                </label>
              {:else}
                <div class="fields">
                  <label>
                    Command
                    <input id="setup-mcp-command" name="command" bind:value={mcpCommand} placeholder="npx" />
                  </label>
                  <label class="wide">
                    Arguments
                    <input
                      id="setup-mcp-args"
                      name="args"
                      bind:value={mcpArgs}
                      placeholder="-y @modelcontextprotocol/server-filesystem"
                    />
                  </label>
                </div>
                <label>
                  Environment variables
                  <textarea id="setup-mcp-env" name="env" bind:value={mcpEnv} rows="3" placeholder="KEY=VALUE, one per line"></textarea>
                </label>
              {/if}
              <label class="check">
                <input type="checkbox" name="trust" bind:checked={mcpTrust} />
                Trust this server (its tools run without asking)
              </label>
              {#if mcpFormError}
                <p class="problem" aria-live="polite">{mcpFormError}</p>
              {/if}
              <div class="actions">
                <button class="primary" disabled={saving} type="submit">
                  {saving ? 'saving...' : 'add server'}
                </button>
                <button class="text-button" type="button" onclick={() => { mcpFormOpen = false; mcpFormError = ''; }}>
                  cancel
                </button>
              </div>
            </form>
          {/if}
        </section>
      {/if}
    </div>
  </div>
</div>

<style>
  /* ---------- Shell ---------- */
  .setup {
    display: flex;
    flex-direction: column;
    width: 100%;
    height: 100%;
    background: var(--bg);
  }

  /* Same height and rule as the chat header, so both pages share a shell. */
  .setup-head {
    display: flex;
    align-items: center;
    gap: var(--sp-10);
    padding: var(--sp-6);
    height: calc(var(--control-sm) + 2 * var(--sp-6) + var(--border-w));
    border-bottom: var(--border-w) solid var(--border-soft);
    flex: 0 0 auto;
  }

  .setup-title {
    margin: 0;
    font-size: var(--fs-title);
    font-weight: 600;
    line-height: 1;
  }

  .readiness {
    margin-left: auto;
    font-size: var(--fs-sm);
  }

  .readiness::before {
    content: '';
    display: inline-block;
    width: 7px;
    height: 7px;
    margin-right: var(--sp-3);
    border-radius: 0px;
    background: currentColor;
    vertical-align: 1px;
  }

  .readiness.ok {
    color: var(--success-fg);
  }

  .readiness.waiting {
    color: var(--warn-fg);
  }

  .setup :global(.back) {
    font-family: var(--mono);
    font-size: var(--fs-xs);
    height: var(--control-sm);
    padding: 0 var(--sp-6);
    border: var(--border-w) solid var(--border);
    background: var(--bg);
    color: var(--fg-muted);
    white-space: nowrap;
  }

  .setup :global(.back:hover:enabled) {
    background: var(--bg-hover-alt);
    color: var(--fg);
  }

  /* ---------- Tabs ---------- */
  .tabs {
    display: flex;
    gap: var(--sp-10);
    padding: 0 var(--sp-12);
    border-bottom: var(--border-w) solid var(--border-soft);
    flex: 0 0 auto;
    /* Wrap instead of scrolling: a scroll container would also clip the
       active tab's bar, which sits on the strip's bottom rule, and show a
       scrollbar for it. */
    flex-wrap: wrap;
  }

  .tab {
    position: relative;
    padding: var(--sp-6) 0 var(--sp-5);
    border: 0;
    background: none;
    color: var(--fg-subtle);
    font-size: var(--fs-lg);
    white-space: nowrap;
  }

  .tab:hover {
    color: var(--fg);
  }

  /* The active tab is marked by a bar sitting on the tab strip's rule. */
  .tab.active {
    color: var(--fg);
    font-weight: 600;
  }

  .tab.active::after {
    content: '';
    position: absolute;
    left: 0;
    right: 0;
    bottom: calc(-1 * var(--border-w));
    height: 2px;
    background: var(--fg);
  }

  .count {
    margin-left: var(--sp-3);
    color: var(--fg-subtle);
    font-weight: 400;
    font-size: var(--fs-sm);
  }

  /* ---------- Body ---------- */
  .setup-body {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: var(--sp-12) var(--sp-12) var(--sp-14);
  }

  /* One readable column, left aligned. */
  .column {
    max-width: 680px;
    display: flex;
    flex-direction: column;
    gap: var(--sp-12);
  }

  section {
    display: flex;
    flex-direction: column;
    gap: var(--sp-6);
  }

  /* Provider and MCP blocks are separated by space and a rule, not boxes. */
  .block + .block {
    padding-top: var(--sp-12);
    border-top: var(--border-w) solid var(--border-soft);
  }

  h2 {
    margin: 0;
    font-size: var(--fs-xl);
    font-weight: 600;
  }

  p {
    margin: 0;
  }

  .lede {
    color: var(--fg-muted);
    font-size: var(--fs-md);
    line-height: 1.55;
    max-width: 60ch;
  }

  .approval-mode {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-6);
  }

  .approval-label {
    font-size: var(--fs-sm);
    color: var(--fg-muted);
  }

  .approval-choices {
    display: flex;
  }

  .approval-choices :global(.secondary + .secondary) {
    border-left: none;
  }

  .setup .approval-choices :global(.secondary.selected) {
    background: var(--primary-bg);
    color: var(--primary-fg);
    border-color: var(--primary-bg);
  }

  .note {
    color: var(--fg-muted);
    font-size: var(--fs-sm);
    line-height: 1.55;
    max-width: 64ch;
  }

  .empty {
    color: var(--fg-subtle);
    font-size: var(--fs-md);
  }

  .muted {
    color: var(--fg-subtle);
  }

  .ok {
    color: var(--success-fg);
  }

  .attention {
    color: var(--warn-fg);
  }

  .problem {
    color: var(--danger-fg);
  }

  .mono,
  code {
    font-family: var(--mono);
  }

  code {
    font-size: 0.95em;
  }

  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
  }

  .page-error {
    color: var(--danger-fg);
    background: var(--danger-bg);
    padding: var(--sp-5) var(--sp-6);
    font-size: var(--fs-md);
  }

  .status-line {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--sp-4);
    font-size: var(--fs-sm);
  }

  /* ---------- Claude Code sign-in ---------- */
  .sign-in {
    display: flex;
    flex-direction: column;
    gap: var(--sp-5);
    padding: var(--sp-7) var(--sp-8);
    background: var(--bg-hover);
    border-radius: 0px;
  }

  .sign-in a {
    color: var(--fg);
  }

  .sign-in .text-button,
  .sign-in :global(.text-button) {
    align-self: flex-start;
  }

  .code-row {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    gap: var(--sp-4) var(--sp-6);
  }

  .code-row label {
    flex: 1 1 200px;
  }

  /* ---------- First-run chooser (the page's one loud moment) ---------- */
  .chooser {
    gap: var(--sp-8);
    padding-top: var(--sp-8);
  }

  .chooser-title {
    font-size: 24px;
    line-height: 1.2;
    font-weight: 600;
    letter-spacing: -0.01em;
    max-width: 30ch;
  }

  .choices {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: var(--sp-6);
  }

  .choice {
    display: flex;
    flex-direction: column;
    gap: var(--sp-3);
    padding: var(--sp-10) var(--sp-8);
    text-align: left;
    background: var(--bg);
    border: var(--border-w) solid var(--border-soft);
    color: var(--fg);
  }

  .choice:hover {
    border-color: var(--border);
    background: var(--bg-hover);
  }

  .choice.picked {
    border-color: var(--fg);
    background: var(--bg-active);
  }

  .choice-title {
    font-size: var(--fs-xl);
    font-weight: 600;
  }

  .choice-text {
    color: var(--fg-muted);
    font-size: var(--fs-md);
    line-height: 1.5;
  }

  .chooser-next {
    display: flex;
    flex-direction: column;
    gap: var(--sp-6);
    padding-left: var(--sp-8);
    border-left: 2px solid var(--fg);
  }

  .skip {
    align-self: flex-start;
  }

  /* ---------- Roles ---------- */
  .roles,
  .items {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .role {
    padding: var(--sp-8) 0;
    border-top: var(--border-w) solid var(--border-soft);
  }

  .role:last-child {
    border-bottom: var(--border-w) solid var(--border-soft);
  }

  .role-head {
    display: flex;
    align-items: baseline;
    gap: var(--sp-6);
  }

  .role-name {
    font-family: var(--mono);
    font-size: var(--fs-xl);
    font-weight: 600;
  }

  .unsaved {
    color: var(--warn-fg);
    font-size: var(--fs-sm);
  }

  .role-toggle {
    margin-left: auto;
  }

  /* Summary: four short facts that wrap in a narrow panel. */
  .summary {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
    gap: var(--sp-4) var(--sp-8);
    margin: var(--sp-5) 0 0;
  }

  .summary dt,
  .facts dt {
    color: var(--fg-subtle);
    font-size: var(--fs-xs);
  }

  .summary dd {
    margin: var(--sp-1) 0 0;
    font-size: var(--fs-md);
    overflow-wrap: anywhere;
  }

  .editor {
    display: flex;
    flex-direction: column;
    gap: var(--sp-7);
    margin-top: var(--sp-7);
  }

  /* ---------- Forms ---------- */
  .fields {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: var(--sp-6) var(--sp-8);
  }

  label {
    display: flex;
    flex-direction: column;
    gap: var(--sp-2);
    min-width: 0;
    font-size: var(--fs-sm);
    color: var(--fg-muted);
  }

  /* A wide field takes the rest of its row (and a whole row when stacked). */
  .fields .wide {
    grid-column: span 2;
  }

  @media (max-width: 460px) {
    .fields .wide {
      grid-column: auto;
    }
  }

  input,
  select,
  textarea {
    width: 100%;
    min-width: 0;
    height: var(--control-lg);
    padding: 0 var(--sp-5);
    font-family: var(--mono);
    font-size: var(--fs-md);
    color: var(--fg);
    background: var(--bg-page);
    border: var(--border-w) solid var(--border-soft);
    border-radius: 0px;
  }

  textarea {
    height: auto;
    padding: var(--sp-4) var(--sp-5);
    resize: vertical;
  }

  input:focus-visible,
  select:focus-visible,
  textarea:focus-visible {
    outline: none;
    border-color: var(--fg);
  }

  input::placeholder,
  textarea::placeholder {
    color: var(--fg-disabled);
  }

  .check {
    flex-direction: row;
    align-items: center;
    gap: var(--sp-4);
  }

  .check input {
    width: auto;
    height: auto;
  }

  .advanced summary {
    cursor: pointer;
    color: var(--fg-muted);
    font-size: var(--fs-sm);
  }

  .advanced[open] {
    display: flex;
    flex-direction: column;
    gap: var(--sp-4);
  }

  .inline-form {
    display: flex;
    flex-direction: column;
    gap: var(--sp-6);
    padding: var(--sp-8);
    background: var(--bg-hover);
    border-radius: 0px;
  }

  .item .inline-form {
    margin-top: var(--sp-4);
  }

  /* ---------- Buttons ---------- */
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-6);
  }

  .setup :global(button) {
    border-radius: 0px;
  }

  .setup :global(.primary),
  .setup :global(.secondary) {
    height: var(--control-lg);
    padding: 0 var(--sp-8);
    font-family: var(--mono);
    font-size: var(--fs-md);
    white-space: nowrap;
  }

  .setup :global(.primary) {
    background: var(--primary-bg);
    color: var(--primary-fg);
    border: var(--border-w) solid var(--primary-bg);
  }

  .setup :global(.primary:hover:enabled) {
    background: var(--primary-bg-hover);
  }

  /* Nothing to save yet: look inactive, not like a live button. */
  .setup :global(.primary:disabled) {
    background: transparent;
    color: var(--fg-disabled);
    border-color: var(--border-disabled);
  }

  .setup :global(.secondary) {
    background: transparent;
    color: var(--fg);
    border: var(--border-w) solid var(--border);
  }

  .setup :global(.secondary:hover:enabled) {
    background: var(--bg-hover-alt);
  }

  .setup :global(.secondary:disabled) {
    color: var(--fg-disabled);
    border-color: var(--border-disabled);
  }

  .setup :global(.text-button) {
    padding: 0;
    border: 0;
    background: none;
    color: var(--fg-muted);
    font-family: var(--mono);
    font-size: var(--fs-sm);
    text-decoration: underline;
    text-underline-offset: 3px;
    text-decoration-color: var(--border);
  }

  .setup :global(.text-button:hover:enabled) {
    color: var(--fg);
    text-decoration-color: currentColor;
  }

  .setup :global(.text-button.danger:hover:enabled) {
    color: var(--danger-fg);
  }

  .setup :global(.text-button:disabled) {
    color: var(--fg-disabled);
  }

  button:focus-visible,
  .setup :global(button:focus-visible) {
    outline: 2px solid var(--fg);
    outline-offset: 2px;
  }

  /* ---------- Lists: keys, MCP servers ---------- */
  .item {
    padding: var(--sp-6) 0;
    border-top: var(--border-w) solid var(--border-soft);
  }

  .item:last-child {
    border-bottom: var(--border-w) solid var(--border-soft);
  }

  .item-row {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--sp-2) var(--sp-6);
  }

  .item-name {
    font-size: var(--fs-md);
    font-weight: 600;
  }

  .item-detail {
    color: var(--fg-subtle);
    font-size: var(--fs-sm);
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .item-actions {
    display: flex;
    gap: var(--sp-6);
    margin-left: auto;
  }

  .item-result {
    margin-top: var(--sp-3);
    font-size: var(--fs-sm);
  }

  .path {
    color: var(--fg-subtle);
    font-size: var(--fs-sm);
    overflow-wrap: anywhere;
  }

  /* ---------- Claude subscription facts ---------- */
  .facts {
    display: grid;
    gap: var(--sp-4);
    margin: 0;
  }

  .facts > div {
    display: grid;
    grid-template-columns: minmax(120px, 160px) 1fr;
    gap: var(--sp-6);
    align-items: baseline;
  }

  .facts dd {
    margin: 0;
    font-size: var(--fs-md);
    display: flex;
    flex-wrap: wrap;
    gap: var(--sp-2) var(--sp-4);
  }

  .output pre {
    max-height: 240px;
    overflow: auto;
    padding: var(--sp-5);
    background: var(--bg-code);
    font-size: var(--fs-xs);
    white-space: pre-wrap;
  }

  /* ---------- Configuration problem ---------- */
  .config-error {
    padding: var(--sp-8);
    border-left: 3px solid var(--danger-fg);
    background: var(--danger-bg);
  }

  .config-path {
    font-family: var(--mono);
    font-size: var(--fs-sm);
    color: var(--fg-muted);
    overflow-wrap: anywhere;
  }

  .config-message {
    font-size: var(--fs-md);
  }

  .config-issues,
  .config-instructions {
    margin: 0;
    padding-left: var(--sp-10);
    font-size: var(--fs-sm);
    line-height: 1.6;
  }

  .issue-path {
    font-family: var(--mono);
    margin-right: var(--sp-4);
  }

  .issue-msg {
    color: var(--fg-muted);
  }

  @media (prefers-reduced-motion: no-preference) {
    .choice,
    .tab {
      transition: color 120ms ease, background-color 120ms ease, border-color 120ms ease;
    }
  }
</style>
