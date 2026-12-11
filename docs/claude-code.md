# Claude Code: use your Claude subscription

Raggie can run on your **Claude Pro or Max subscription**, with no API key and no per-token bill. It does this by driving the Claude Code CLI you already have installed and signed in to.

This combines the two:

- **From Claude Code:** Claude models, Claude Code's agent loop, and its built-in file, shell and web tools: Bash, Read, Edit, Write, Glob, Grep, WebFetch, WebSearch and the rest.
- **From Raggie:** the semantic code index (symbols, call graphs, `EditSymbol`), snapshots with `/undo` and `/redo`, code health reports, skills, `AGENTS.md`, your MCP servers, the web UI, the VS Code extension and ACP editors such as Zed.

You chat with Raggie as usual. Behind the scenes each turn goes to Claude Code, which can call Raggie's tools whenever they help.

## Contents

- [Requirements](#requirements)
- [Setup](#setup)
- [Updates](#updates)
- [Models and effort](#models-and-effort)
- [Which tools come from where](#which-tools-come-from-where)
- [Permissions](#permissions)
- [Conversations and context](#conversations-and-context)
- [Usage limits](#usage-limits)
- [How it differs from other providers](#how-it-differs-from-other-providers)
- [Troubleshooting](#troubleshooting)
- [Personal use only](#personal-use-only)

## Requirements

- A Claude plan that includes Claude Code, such as Pro or Max.
- **Claude Code support** for Raggie. It's an optional add-on, because it is a one-time download of about 185 MB: it includes its own copy of the Claude Code CLI. Install it from the setup page with one click, see step 1.
- Python 3.10 or newer, as for Raggie itself.

You don't need to install the Claude Code CLI separately. If you already have it, Raggie uses yours; otherwise it uses the copy that comes with Claude Code support.

## Setup

### 1. Install Claude Code support

**From the setup page (VS Code extension or `raggie code --web`).** Open the setup page and find the **Claude Code (optional)** section. Click **install Claude Code support**. It downloads in the background and can take a few minutes. When it's done, the section shows the installed version.

**From a terminal.** Install the extra into the same Python environment Raggie runs from:

| How you run Raggie | Command |
|---|---|
| `pip install raggiecode` | `pip install "raggiecode[claude-code]"` |
| From a source checkout | `pip install ".[claude-code]"` |
| VS Code extension on Linux or BSD | `~/.config/raggie/venv/bin/pip install "raggiecode[claude-code]"` (the extension's private virtualenv) |
| VS Code extension on macOS or Windows | `pip install "raggiecode[claude-code]"` with the same Python the extension installed Raggie with |

The setup page button always installs into the right environment, so it's the easier route.

### 2. Sign in with your Claude account

**From the setup page.** If Claude Code isn't signed in, the setup page shows a **sign in with Claude** button. It is in the first-run chooser, the Providers tab and any `claude-code` role. Clicking it runs Claude Code's own sign-in on your machine, which opens claude.ai in your browser:

1. Approve the sign-in on the claude.ai page. Choose your Claude account (the subscription), not an Anthropic Console API account.
2. The setup page notices by itself and switches to "signed in".
3. If no page opened, use the **Open the sign-in page** link. If the page shows a code instead of finishing, paste it into the box and press **submit code**.

Raggie only starts the sign-in and shows its progress. Claude Code keeps the login in `~/.claude` as usual; Raggie never sees or stores it. The web server only listens on your own machine (127.0.0.1), so the button always signs in the computer Raggie runs on.

**From a terminal.** If you have the Claude Code CLI installed (or you install it from Anthropic's [setup guide](https://code.claude.com/docs/en/setup)), run:

```bash
claude auth login
```

Then confirm it:

```bash
claude auth status
```

You want `"loggedIn": true` and `"authMethod": "claude.ai"`.

Without your own CLI, Raggie uses the copy bundled with Claude Code support; the sign-in button uses that copy too. In a terminal, `raggie roles` shows that copy's full path, such as `"/home/you/.../claude_agent_sdk/_bundled/claude" auth login`. Both copies share one sign-in, so you only sign in once.

### 3. Point a role at Claude Code

There is no API key to add. Set a role's provider to `claude-code` and choose a model. Use whichever way you prefer.

**VS Code extension or web UI.** Open the setup page. Under the role, pick `claude-code` as the provider. The base URL fills in by itself (`claude-code://local`, a placeholder). To switch every role at once, pick `claude-code` in the first section's provider list and press **apply**: it sets the model to Opus 5.5 and the subagent model to Sonnet 5.5. To change them, pick from the **model** and **subagent model** lists, then save. Skip the API key section: `claude-code` does not appear there because it needs no key.

**Terminal.** Run `raggie roles`, choose the role, and answer:

- **Model:** press Enter. Once you pick `claude-code` as the provider, a model name from another provider is replaced with `claude-opus-5-5`.
- **Subagent model:** press Enter for the default, `claude-sonnet-5-5`
- **Provider:** `claude-code`
- **Base URL:** press Enter. The value doesn't matter for this provider.

Press Enter at the remaining prompts to keep their values. `raggie setup` works too: skip adding a key and go straight to the role.

**By hand.** Edit `~/.config/raggie/roles.json`:

```json
{
  "code": {
    "provider": "claude-code",
    "model": "claude-opus-5-5",
    "subagent_model": "claude-sonnet-5-5",
    "base_url": "",
    "reasoning_effort": "",
    "tools": ["...keep your existing list..."]
  }
}
```

An empty `base_url` is fine; it falls back to the placeholder. Leave `tools` as it is: Raggie works out which of its tools to offer, see [Which tools come from where](#which-tools-come-from-where).

### 4. Start a chat

```bash
raggie code .
```

The web UI (`raggie code --web`), the VS Code extension and ACP editors work the same way. Ask for something that touches code. You should see Claude Code's tools (`Bash`, `Edit`, ...) and Raggie's (`GetSymbolSourceCode`, `EditSymbol`, ...) in the same conversation.

## Updates

Claude Code support updates separately from Raggie. Each update also updates the bundled Claude Code CLI.

The setup page checks PyPI for a newer compatible version every time you open it. Click **check for updates** to check again. When one is available, the section shows it with an **update to** button. Updates only install versions this release of Raggie supports, so an update can't break the provider.

After an update, **restart Raggie** (or reload the VS Code window) if the page asks you to. The server keeps using the version it loaded until then.

If you use your own Claude Code CLI, it updates itself as usual; Raggie always uses that one when it's installed.

## Models and effort

The setup page's **model** and **subagent model** lists show the models your Claude plan offers. Raggie asks Claude Code for them (no prompt is sent, so this doesn't touch your limits). Older models are grouped under **more models**. The model button above the chat's message box offers the current ones.

Typical choices:

| Model | ID | Notes |
|---|---|---|
| Opus 5.5 | `claude-opus-5-5` | The default for the main agent. |
| Sonnet 5.5 | `claude-sonnet-5-5` | Lighter on your limits. The default for subagents. |
| Fable 5.2 | `claude-fable-5-2` | For the toughest problems. |
| Haiku 5.5 | `claude-haiku-5-5` | Fastest and lightest. |

If Claude Code support isn't installed or Claude Code can't be reached, the lists fall back to these four. The value is passed straight to Claude Code, so in `roles.json` you can also use any other ID it accepts, or the aliases `opus`, `sonnet` and `haiku`, which always point at the newest release.

### Main agent and subagents

The agent hands some work to subagents through Raggie's `DispatchSubagent` tool. They can run on a different model from the main agent, so the expensive model is only used for the main conversation:

| Field | Used for | When empty |
|---|---|---|
| `model` | The main agent you chat with | `claude-opus-5-5` |
| `subagent_model` | Every subagent the agent starts | `claude-sonnet-5-5` |

Set both in the setup page (**model** and **subagent model**), in `raggie roles`, or in `roles.json`. To run subagents on the same model as the main agent, set `subagent_model` to the same value.

`reasoning_effort` maps to Claude Code's effort level: `low`, `medium`, `high`, `xhigh` or `max`. Leave it empty (`auto` in the setup page) to use Claude Code's default.

`context_window` is ignored for this provider, because Claude Code manages its own context.

## Which tools come from where

Claude Code keeps its file, shell and web tools. Raggie adds the tools Claude Code doesn't have, through an in-process MCP server, and replaces Claude Code's todo list and subagents with its own, so they show up in Raggie's UI and history. The model never has two tools for the same job.

| Job | Tool used | Raggie tool left out |
|---|---|---|
| Run shell commands | `Bash` | `Shell` |
| Background processes | `Bash` (background), `KillShell` | `TempBackgroundService`, `ShellKill` |
| Read files and images | `Read` | `WholeFileContentDump`, `ReadImage` |
| Find files | `Glob` | `FileNameSearch`, `ListDir` |
| Search file contents | `Grep` | `SearchAllFilesContent` |
| Create and edit files | `Write`, `Edit` | `WriteFile`, `ReplaceText` |
| Delete files | `Bash` | `RemoveFile` |
| Web | `WebFetch`, `WebSearch` | `WebFetch`, `WebSearch` |

Raggie adds:

| Tool | What it gives Claude Code |
|---|---|
| `GetSymbolSourceCode`, `GetFileCodeSemantics`, `WalkCallTree` | Symbol lookup, file structure and call graphs from the code index |
| `EditSymbol` | Replace a whole function, method or class by name |
| `Document` | Read and write symbol descriptions in the index (when the role includes it) |
| `DispatchSubagent` | Subagents, shown in Raggie's UI (replaces `Task`) |
| `CreateTodoList` and the other todo list tools | Todo lists with plan approval (replace `TodoWrite`) |
| `ViewChanges` | Raggie's change tracking (`.raggie/git`) |
| `GetSkill`, `SetSkill` | Raggie [skills](skills.md) |
| `AskUser` | Questions to you, shown in Raggie's UI |
| Your MCP servers | Everything in [`mcp_servers.json`](mcp.md) |

The index tools only appear when the role has indexing turned on. When Claude Code edits a file with `Edit` or `Write`, Raggie records the change and refreshes the index, so the index tools see the new code within the same turn.

Six Claude Code tools are turned off. `AskUserQuestion`, `EnterPlanMode` and `ExitPlanMode` need Claude Code's own interface, which does not exist inside Raggie, so questions go through Raggie's `AskUser` instead. `TodoWrite`, `Task` and `Agent` are replaced by Raggie's todo list tools and `DispatchSubagent`.

## Permissions

Raggie's approval rules apply to Claude Code's tools, and the prompts appear in Raggie's usual places (the terminal, the web UI, VS Code or your ACP editor).

- **Bash** follows the same rules as Raggie's `Shell` tool. Read-only commands run without asking, as do statements you approved with "always" (see `/whitelist`). Anything else asks you. Commands that touch paths outside the project always ask.
- **Edit and Write** run without asking inside the project. Writing outside the project or to a gitignored file asks first.
- **Read, Glob and Grep** run without asking inside the project and ask before reading outside it.
- **Raggie's own tools** apply their own checks, as they do with any provider.
- **Everything else** (WebFetch, WebSearch, ...) runs without asking, like Raggie's equivalents.

If you refuse, Claude Code is told why and carries on without that action.

Your Claude Code permission rules from `~/.claude/settings.json` are not used. See [How it differs](#how-it-differs-from-other-providers).

## Conversations and context

Each Raggie chat is backed by a Claude Code session. Later messages resume that session, so Claude Code keeps its full context and its prompt cache between turns. Raggie stores the link in `.raggie/claude_code_sessions.json` in your project.

Raggie's chat history records every message and tool call, so the UI, `/undo` and code health work as usual.

If Raggie's history stops matching what Claude Code saw, the next turn starts a new Claude Code session with the earlier conversation replayed as text. That happens when you delete a message, or switch the chat from another provider to `claude-code`. A replayed conversation keeps the content but loses the exact tool-call structure and the cache, so the first turn after it is slower.

Long conversations are compacted by Claude Code itself. Raggie's own [handover](planning-and-subagents.md) does not run for this provider.

**Cancel** (the stop button in the web UI, VS Code or your ACP editor) interrupts Claude Code mid-turn. A tool call that was still running is marked cancelled in history.

## Usage limits

Usage counts against your Claude plan's limits, shared with claude.ai and with any other Claude Code sessions you run. When you get close to or hit a limit, Raggie shows a notice. The turn then fails until the limit resets.

To make your allowance go further:

- Use Sonnet or Haiku for routine work, and Opus for hard problems.
- Keep subagents on Sonnet (the default), or move them to Haiku.
- Lower `reasoning_effort`.
- Start a new chat for an unrelated task instead of continuing a long one.

An `ANTHROPIC_API_KEY` in your environment is ignored for this provider, so usage never moves to API billing by accident. To use the API with an API key instead, use one of the [regular providers](configuration.md#providers).

## How it differs from other providers

| | Other providers | `claude-code` |
|---|---|---|
| Authentication | API key in `keys.json` | Your Claude Code login |
| Agent loop | Raggie's | Claude Code's |
| File, shell and web tools | Raggie's | Claude Code's built-ins |
| Context limit | Raggie handover | Claude Code compaction |
| `context_window` | Used | Ignored |
| System prompt | The role's prompt file | The same: the role's prompt file, plus a short note on which tools this session has |
| `CLAUDE.md`, Claude Code settings and hooks | n/a | Not loaded |

Claude Code's own system prompt is not used. A `claude-code` role runs on the role's prompt file, the same one every other provider gets (for the coder role, `coder_system_prompt.md`), together with the date, working directory, your skills and `AGENTS.md`. To change how Claude behaves, edit that file. Raggie adds a short section listing the tools this session has. Some Raggie tools are swapped for Claude Code's built-ins, such as `Shell` for `Bash` and `WholeFileContentDump` for `Read`. That section tells the model which built-in to use when the prompt names a swapped tool. The built-in tools still come with their own descriptions.

Claude Code's user and project settings are not loaded. That keeps your Claude Code hooks, permission rules and plugins from changing how Raggie behaves. Put project instructions in `AGENTS.md`; Raggie passes it to Claude Code. If you already have a `CLAUDE.md`, a one-line `AGENTS.md` that says "Follow CLAUDE.md" works, since Claude Code can read the file.

## Troubleshooting

**"Claude Code support isn't installed"**
Install it from the Claude Code section of the setup page, or see [step 1](#1-install-claude-code-support) for the terminal commands.

**"Claude Code is not signed in"**
Open the setup page and press **sign in with Claude**, or run the command the message shows (`claude auth login`, or the bundled copy's full path). Then send your message again.

**The install button fails**
Open **pip output** under the error to see why. The two common causes are no internet access, and a system-managed Python that doesn't allow installs ("externally-managed-environment"). For the second, run Raggie from a virtual environment or install with `pip install --user "raggiecode[claude-code]"`.

**Authentication errors, or "Claude Code failed: ..."**
Run `claude auth status`. If it doesn't say `"loggedIn": true`, run `claude auth login`. Try a plain `claude -p "hello"` to make sure Claude Code works on its own.

**A rate limit notice, or turns failing with a usage limit error**
You've used your plan's allowance for now. Wait for the reset, or switch the role to another provider.

**Too many approval prompts for shell commands**
Answer "always" for commands you trust. Raggie remembers each statement for the session; review them with `/whitelist`.

**Claude Code seems to have forgotten the conversation**
Its session was replaced, usually after a message was deleted. See [Conversations and context](#conversations-and-context). Start a new chat for a clean session.

**The provider isn't in the list**
Update Raggie. Older versions don't have `claude-code`.

## Personal use only

This provider is for running Raggie on your own machine with your own Claude subscription, through the unmodified Claude Code CLI. Raggie never reads or stores your Claude credentials; Claude Code handles the sign-in.

Don't use it to give other people access through your account. Anthropic does not permit third-party products to offer Claude.ai login or to route other users' requests through Pro or Max credentials. See Anthropic's [legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance). If you're building something for other people, use an API key with a [regular provider](configuration.md#providers).
