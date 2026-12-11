# OpenAI Codex

Use your ChatGPT account to run a Raggie role through the local Codex agent.

1. In Raggie, open **Setup → Providers → OpenAI Codex**, or pick **OpenAI Codex** during first-run setup.
2. Select **install Codex support**. Raggie installs the Python SDK and its bundled Codex runtime into the Python environment that runs the server. The standard Raggie installation leaves this download optional.
3. Select **sign in with ChatGPT**, open the sign-in link, and enter the displayed device code. Enable device code authorization in your ChatGPT account settings if prompted. Raggie can also use an existing local Codex ChatGPT sign-in.
4. Select **apply** to use Codex for all roles, or choose `codex` for individual roles in **Roles**. **Codex default** uses the runtime's default model. The model picker also shows models returned by your signed-in runtime.

For a terminal installation, run `python -m pip install "raggiecode[codex]"` in the environment that runs Raggie. From a source checkout, run `python -m pip install ".[codex]"`. Use `raggie roles` to select `codex` with `codex://local` and model `default`, or configure the role in the web UI.

Codex's built-in sandbox is read-only. Raggie exposes the role's tools over local MCP so edits, shell commands requiring writes, user questions, and task tracking go through Raggie's existing tool handlers. Raggie handles permission prompts for calls to this local bridge. Raggie resumes the Codex thread across turns and replays chat history if that history changes.
