# Zero-Dependency CLI (`nobrainr-cli`)

`nobrainr-cli` is a single-file Python 3.10+ stdlib-only client for any nobrainr server.
It requires **no virtualenv, no pip packages, and no MCP client** — copy one file to any Linux, macOS, or Windows machine and run it.

Output is **summary-first by default** (~90% fewer tokens than raw MCP JSON); pass `--json` on any subcommand for raw JSON.

## Install

### Release package (recommended)

Every `cli-vX.Y.Z` tag publishes a GitHub release with one self-contained file, `nobrainr-cli.pyz`
(a stdlib-only Python zipapp), its `SHA256SUMS` and `install-cli.sh`:

```bash
gh release download --repo vicquick/nobrainr --pattern install-cli.sh   # newest cli-v* release
bash install-cli.sh                       # -> ~/.local/bin/nobrainr-cli (root: /usr/local/bin), checksum verified
bash install-cli.sh --version cli-v0.3.0 --url http://my-nobrainr:8420 --agent worker-1   # pin + write config
```

Without `gh` the installer falls back to `curl` against the public release URL. Upgrading = running it again.

### Single source file

```bash
curl -fsSL https://raw.githubusercontent.com/vicquick/nobrainr/main/src/nobrainr/client_cli.py \
  -o ~/.local/bin/nobrainr-cli
chmod +x ~/.local/bin/nobrainr-cli
```

### From the Python package

```bash
pip install nobrainr
nobrainr-cli --help
```

## Configuration

| Environment Variable | Default | Purpose |
|---|---|---|
| `NOBRAINR_URL` | `http://localhost:8420` | Base URL of the nobrainr server |
| `NOBRAINR_API_KEY` | *(unset)* | Optional Bearer token for authenticated deployments |
| `NOBRAINR_MACHINE` | `socket.gethostname()` | Default `source_machine` tag |
| `NOBRAINR_TIMEOUT` | `30` | HTTP request timeout in seconds |
| `NOBRAINR_AGENT` | *(unset)* | Default agent for `inbox`, `send --from`, `presence`, `wait` |
| `NOBRAINR_PROJECT` | *(unset)* | Session project for `search`, `error-search`, `decision-search`, `brief` |
| `NOBRAINR_CONFIG` | `~/.config/nobrainr/cli.env` | Optional `KEY=VALUE` file holding the variables above |

Precedence: command-line flag > environment > config file > default. Per call: `--url`, `--api-key`,
`--timeout`, `--config`. `nobrainr-cli doctor` prints the effective settings and checks the server.

### Project filter

Memories carry a project (resolved on store from tags, the role in `source_machine` such as
`<project>-<role>`, or a working directory). `search`, `error-search`, `decision-search` and `brief`
keep other projects out: the session project comes from `--project`, else `NOBRAINR_PROJECT`, else
`NOBRAINR_AGENT` (a role names its project), else the current directory. Memories without a project and
the project's predecessors stay visible. A hint the server does not know filters nothing. `--alle`
searches everything.

The project filter is about relevance, not access control: any caller can leave it out. Do not build
tenant separation on it.

The client speaks MCP Streamable HTTP. It performs the `initialize` handshake and keeps the
`Mcp-Session-Id`, so it works both against nobrainr directly (stateless) and through session-based MCP
proxies/gateways.

## Subcommands

### Memory

```bash
nobrainr-cli search "pgvector indexing" --limit 5 --tags db,ops
nobrainr-cli get <memory-id> --max-chars 6000
nobrainr-cli store "Use HNSW for >100k vectors" --tags db --category insight
echo "Long note" | nobrainr-cli store --stdin --tags notes
```

### Decisions & Solved Errors

```bash
nobrainr-cli decision-store \
  --scope api --decision "Use REST for uploads" \
  --rationale "Streams large files without base64 overhead" \
  --rejected "gRPC,GraphQL"
nobrainr-cli decision-search "uploads" --scope api --limit 5

nobrainr-cli error-store \
  --signature "asyncpg.TooManyConnectionsError" \
  --root-cause "Pool max_size exceeded under burst load" \
  --fix "Cap worker concurrency and raise pool limit" \
  --prevention "Alert at 80% pool utilization"
nobrainr-cli error-search "TooManyConnectionsError" --limit 5
```

### Agent Messaging

```bash
nobrainr-cli inbox worker-1 --limit 10 --since 2026-12-12T08:00:00Z   # agent defaults to $NOBRAINR_AGENT
nobrainr-cli inbox --thread <thread-id>
nobrainr-cli send --from worker-1 --to lead --subject "Done" --body "PR ready"
nobrainr-cli send --to lead,reviewer --subject "Re: Done" --stdin --reply-to <full-memory-id> --thread-id <thread-id> < body.txt
nobrainr-cli presence worker-1 --task "reviewing #42"     # announce + list who else is active
nobrainr-cli agents                                        # fleet roster
nobrainr-cli wait worker-1 --timeout-s 300                 # block until a message arrives
# Optional fnmatch recipient allowlist (one pattern per line, # comments supported):
nobrainr-cli send --from worker-1 --to lead --subject "Done" --body "PR ready" \
  --allowlist ~/.config/nobrainr/allowlist.txt
```

### Artifacts (zero LLM tokens for large files)

`artifact-store --file` reads directly from disk so coding agents can publish large HTML/SVG/Markdown artifacts without streaming the file through the LLM context window:

```bash
nobrainr-cli artifact-store \
  --slug weekly-report --title "Weekly Report" \
  --file ./report.html --content-type text/html --tags reports
nobrainr-cli artifact-list --limit 20
nobrainr-cli artifact-get weekly-report --out ./downloaded.html
```

### Handoffs & Web Research

```bash
nobrainr-cli handoff-create \
  --summary "CLI client implemented" --status ready \
  --next-step "Review PR and release"
nobrainr-cli handoff-pickup --limit 5

nobrainr-cli web "python urllib streamable http" --limit 5
nobrainr-cli crawl "https://example.com" --max-chars 8000
```

### Context, updates, crawling into memory

```bash
nobrainr-cli brief "migrate postgres 18" --limit 3       # trust-filtered context cards (session_brief)
nobrainr-cli update <memory-id> --summary "corrected" --tags a,b
nobrainr-cli crawl-store "https://docs.example.com/page" --tags docs --max-content-chars 20000
```

### Any other tool

Everything the server exposes is reachable without a dedicated subcommand:

```bash
nobrainr-cli tools                # all tools with parameters (* = required)
nobrainr-cli tools memory_        # filter by name
nobrainr-cli call decision_search query="pins" limit:int=3 scope=infra
nobrainr-cli call memory_search query="x" tags:list=a,b hybrid:bool=true metadata:json='{"k":1}'
```

Types for `call`: `str` (default), `int`, `float`, `bool`, `list` (comma-separated), `json`.

## Exit codes

`0` success, `1` server/tool/validation error (message on stderr), `2` usage error.

## Releasing

1. Bump `__version__` in `src/nobrainr/client_cli.py`.
2. Tag `cli-v<version>` and push the tag. The `cli-release` workflow tests on Python 3.10 and 3.13,
   builds `nobrainr-cli.pyz` with `scripts/build_cli_pyz.py` (fails if tag and version differ) and
   publishes the release. Server releases (`v*` tags, `publish.yml`) are independent.
