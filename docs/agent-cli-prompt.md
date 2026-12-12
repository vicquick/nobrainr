# Agent Prompt Snippet (`nobrainr-cli`)

Drop this ~180-token block into `CLAUDE.md`, `AGENTS.md`, or your coding-agent system prompt when using `nobrainr-cli` instead of (or alongside) MCP:

```markdown
## Memory & Artifacts (`nobrainr-cli`)
Zero-dep CLI (`NOBRAINR_URL`, `NOBRAINR_AGENT`, optional `NOBRAINR_API_KEY`; or `~/.config/nobrainr/cli.env`). Output is compact by default; add `--json` only when needed.
- Start: `nobrainr-cli brief "<task>"` and `nobrainr-cli inbox`
- Recall: `nobrainr-cli search "<query>" --limit 5` → `nobrainr-cli get <id>`
- Store insight: `nobrainr-cli store "<text>" --tags a,b --category insight`
- Decisions: `nobrainr-cli decision-store --scope <s> --decision <d> --rationale <r>` / `decision-search "<q>"`
- Solved errors: `nobrainr-cli error-store --signature <s> --root-cause <c> --fix <f> --prevention <p>` / `error-search "<q>"`
- Messages: `nobrainr-cli inbox [--since <iso>]` / `send --to <b> --subject <s> --body <m> [--reply-to <full-id>]` / `presence --task <t>`
- Artifacts (0 tokens): `nobrainr-cli artifact-store --slug <s> --title <t> --file <path>` / `artifact-list` / `artifact-get <slug> --out <path>`
- Handoff: `nobrainr-cli handoff-create --summary <s> --status <st> --next-step <n>` / `handoff-pickup`
- Web: `nobrainr-cli web "<q>"` / `crawl "<url>"` / `crawl-store "<url>" --tags t`
- Anything else: `nobrainr-cli tools` then `nobrainr-cli call <tool> key=value key:int=5`
```
