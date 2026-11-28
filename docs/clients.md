# Connecting clients

`minime serve` serves one MCP endpoint per profile at
`http://127.0.0.1:<server.port>/mcp/<profile>`. The default port is 8765 and the default profile is `claude`.
Profiles come from `profiles:` in `~/minime/config.yaml` and decide which skills
and agents a client sees. All other tools are the same for every profile.

`minime serve` must be running for any client to work; `minime doctor` checks it.

## Claude Code

```sh
claude mcp add --scope user --transport http minime http://127.0.0.1:8765/mcp/claude
```

- `--scope user`: available in every project. Leave it out (scope `local`) to enable
  minime for the current project only.
- Check: `claude mcp list` should show `minime` as connected while `serve` is running.
- Remove: `claude mcp remove --scope user minime`.
- Keep the name `minime`: the built-in `minime-researcher` agent calls tools named `mcp__minime__…`.
- Subagents: `ln -s ~/minime/store/agents ~/.claude/agents/minime` (once) makes minime's agents Claude Code subagents. See the README, section Agents.

## Claude Desktop

Claude Desktop's config file starts local programs that talk over stdio, so it uses the
`minime mcp` bridge. The bridge forwards every call to the running `minime serve`; it has no
data or search engine of its own.

In `~/Library/Application Support/Claude/claude_desktop_config.json` (create it if it does not
exist; if it does, add `minime` next to the other entries under `mcpServers`):

```json
{
  "mcpServers": {
    "minime": {
      "command": "/Users/YOU/.local/bin/minime",
      "args": ["mcp", "--profile", "claude"]
    }
  }
}
```

- Use the absolute path from `which minime`: Claude Desktop does not read your shell's `PATH`.
- Data folder not in `~/minime`? Add `"--root", "/path/to/folder"` after `"mcp"`, so the
  bridge finds the right port in that folder's `config.yaml`.
- Restart Claude Desktop after editing the file.

## Other clients

Any MCP client that speaks Streamable HTTP can use the URL directly. Give each client its own
profile so you control which skills it sees:

```yaml
profiles:
  claude: [all]
  copilot: [writing, meeting]   # skill names or tags
```

Then `http://127.0.0.1:8765/mcp/copilot`. An unknown profile in the URL gets HTTP 404.

## First steps

1. In the client: *"index ~/Documents/Projects in minime"*. The agent calls `add_source`.
2. Ask a question. The agent calls `search` and then `get`.
3. *"Process my inbox"*, *"write up this meeting"*, *"tidy my notes"*. These are the built-in routines.
