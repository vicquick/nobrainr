# Agent Prompt Snippet (`nobrainr-cli`)

Drop this ~180-token block into `CLAUDE.md`, `AGENTS.md`, or your coding-agent system prompt when using `nobrainr-cli` instead of (or alongside) MCP:

```markdown
## Memory & Artifacts (`nobrainr-cli`)
Zero-dep CLI (`NOBRAINR_URL`, optional `NOBRAINR_API_KEY`). Output is compact by default; add `--json` only when needed.
- Recall: `nobrainr-cli search "<query>" --limit 5` → `nobrainr-cli get <id>`
- Store insight: `nobrainr-cli store "<text>" --tags a,b --category insight`
- Decisions: `nobrainr-cli decision-store --scope <s> --decision <d> --rationale <r>` / `decision-search "<q>"`
- Solved errors: `nobrainr-cli error-store --signature <s> --root-cause <c> --fix <f>` / `error-search "<q>"`
- Messages: `nobrainr-cli inbox <agent>` / `send --from <a> --to <b> --subject <s> --body <m>`
- Artifacts (0 tokens): `nobrainr-cli artifact-store --slug <s> --title <t> --file <path>` / `artifact-list` / `artifact-get <slug> --out <path>`
- Handoff: `nobrainr-cli handoff-create --summary <s> --status <st> --next-step <n>` / `handoff-pickup`
- Web: `nobrainr-cli web "<q>"` / `crawl "<url>"`
```
