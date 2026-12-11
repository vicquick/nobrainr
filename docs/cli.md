# Zero-Dependency CLI (`nobrainr-cli`)

`nobrainr-cli` is a single-file Python 3.10+ stdlib-only client for any nobrainr server.
It requires **no virtualenv, no pip packages, and no MCP client** — copy one file to any Linux, macOS, or Windows machine and run it.

Output is **summary-first by default** (~90% fewer tokens than raw MCP JSON); pass `--json` on any subcommand for raw JSON.

## Install

### Standalone (zero dependencies)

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

All three can also be overridden per call via `--url`, `--api-key`, and `--timeout`.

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
nobrainr-cli inbox worker-1 --limit 10
nobrainr-cli send --from worker-1 --to lead --subject "Done" --body "PR ready"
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
