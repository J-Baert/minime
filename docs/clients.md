# Connecting clients

Start the daemon first (it keeps running until Ctrl-C):

```sh
minime serve
```

It serves MCP at `http://127.0.0.1:<server.port>/mcp/<profile>` (default port 8765,
profile `claude`). Profiles come from `profiles:` in `~/minime/config.yaml`.

## Claude Code

```sh
claude mcp add --transport http minime http://127.0.0.1:8765/mcp/claude
```

## Claude Desktop

Claude Desktop's config file launches stdio servers, so use the shim. It forwards every
call to the running `minime serve`. In `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "minime": {
      "command": "/absolute/path/to/minime",
      "args": ["mcp", "--profile", "claude"]
    }
  }
}
```

Use the absolute path from `which minime`; Claude Desktop does not read your shell's `PATH`.

## First steps

1. `minime setup-models` once (about 2 GB, the only download minime makes).
2. In the client: "index ~/Documents/Projects" → the agent calls `add_source`.
3. Ask a question; the agent calls `search` and then `get`.
