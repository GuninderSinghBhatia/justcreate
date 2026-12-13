# JustCreate MCP server

Read-only access to your JustCreate boards for coding agents (Claude Code, Cursor, any MCP client).

| Tool | What it returns |
|---|---|
| `list_boards` | Boards with reference counts, accepted clusters, latest design.md version |
| `get_design_spec(board, version?)` | The board's design.md (latest by default). `board` is a name or id |
| `get_references(board, cluster?)` | References with source links, 1 hour image URLs, palette, tags, clusters. `ref` matches `[ref:xxxxxx]` citations |
| `get_colors(path, region?, k?)` | Color Tool on a local image: exact pixel palette, roles (canvas, surface, ink, cta, accent), WCAG contrast, temperature, harmony. Needs the desktop app running |
| `find_font(path, region?)` | Font Tool on a local image: per role the category, size, weight and 3 look-alike fonts ("similar to", never an identification), a pairing, and each text line's box. Needs the desktop app running |

`get_colors` and `find_font` talk to the JustCreate desktop app on this machine (`127.0.0.1`, port and per-run token from `~/JustCreate/app.json`, or `$JUSTCREATE_HOME/app.json`); they don't use `JUSTCREATE_TOKEN`.

## Setup

1. Build: `npm run build -w @justcreate/mcp` (from the repo root).
2. Create a token in JustCreate → **Settings → Coding agents**. The page shows the exact command / config with your token and path filled in.
3. Claude Code:

   ```sh
   claude mcp add justcreate -e JUSTCREATE_URL=http://localhost:3100 -e JUSTCREATE_TOKEN=jc_… -- node /path/to/justcreate/apps/mcp/dist/index.js
   ```

   Cursor (`.cursor/mcp.json`):

   ```json
   { "mcpServers": { "justcreate": { "command": "node", "args": ["/path/to/justcreate/apps/mcp/dist/index.js"],
     "env": { "JUSTCREATE_URL": "http://localhost:3100", "JUSTCREATE_TOKEN": "jc_…" } } } }
   ```

The server only calls the JustCreate web API (`/api/agent/*`) with your token; it never holds database keys. Revoke a token in Settings to cut access immediately.
