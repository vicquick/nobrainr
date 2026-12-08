"""Pure JSON extraction, schema-strict wrapping, and natural-language salvage.

Zero network, clock, or GPU state — every function in this module is pure and
directly unit-testable. Used by ``nobrainr.extraction.llm`` to turn raw LLM
completions (including markdown code fences, JS-style unquoted keys, or
paragraph-style decision answers) into structured dicts matching a JSON schema.
"""

from __future__ import annotations

import json
import logging
import re

logger = logging.getLogger("nobrainr")

# Regex to quote bare JS object keys: {name: "val"} -> {"name": "val"}
_JS_KEY_RE = re.compile(
    r"([\[{,\n]|^)\s*([a-zA-Z_]\w*)\s*:",
    re.MULTILINE,
)

# Regex for decision-style natural language answers.
_NL_DECISION_RE = re.compile(
    r"(?:\*\*)?\b"
    r"(yes(?:,?\s+(?:these|they|the))?|"
    r"no(?:,?\s+(?:these|they|the|do\s*not|should\s*not))?|"
    r"(?:decision|answer|verdict)\s*[:—-]\s*(?:do\s*not\s*merge|merge|no|yes|"
    r"add|update|supersede|noop))\b",
    re.IGNORECASE,
)

_NL_ACTION_RE = re.compile(
    r"\*\*\s*(ADD|UPDATE|SUPERSEDE|NOOP|MERGE|DO\s*NOT\s*MERGE)\s*\*\*|"
    r"\b(ADD|UPDATE|SUPERSEDE|NOOP)\b",
)


def normalize_list(parsed: object) -> dict:
    """Wrap a bare list in the expected extraction result structure."""
    if isinstance(parsed, list):
        return {"entities": parsed, "relationships": []}
    return parsed  # type: ignore[return-value]


def quote_js_keys(text: str) -> str:
    """Convert JS-like object notation to valid JSON by quoting bare keys."""
    s = text.strip()
    if s and not s.startswith("{") and not s.startswith("["):
        s = "{" + s + "}"
    return _JS_KEY_RE.sub(r'\1"\2":', s)


def try_parse(text: str) -> dict | None:
    """Try JSON parse, then JS-key-quoting fallback. Returns None on failure."""
    try:
        return normalize_list(json.loads(text))
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        return normalize_list(json.loads(quote_js_keys(text)))
    except (json.JSONDecodeError, ValueError):
        pass
    return None


def salvage_nl_decision(content: str, schema: dict) -> dict | None:
    """Salvage a decision-style response from natural-language LLM output."""
    props = (schema or {}).get("properties", {}) if isinstance(schema, dict) else {}
    required = set((schema or {}).get("required", []) if isinstance(schema, dict) else [])

    lower = content.lower()

    # Shape 1: should_merge boolean (entity_merging)
    if "should_merge" in props or "should_merge" in required:
        m = _NL_DECISION_RE.search(content)
        if m:
            word = m.group(1).lower()
            if word.startswith("no") or "do not merge" in word or "do_not_merge" in word:
                return {"should_merge": False, "reason": content[:200]}
            if word.startswith("yes") or word.endswith("merge"):
                return {"should_merge": True, "reason": content[:200]}
        stripped = content.lstrip("* \n\t").lower()
        if stripped.startswith("yes"):
            return {"should_merge": True, "reason": content[:200]}
        if stripped.startswith("no"):
            return {"should_merge": False, "reason": content[:200]}
        if re.search(r"(?i)(should\s+not|do\s+not|not\s+be|should\s*n'?t)\s+(?:be\s+)?merge", content):
            return {"should_merge": False, "reason": content[:200]}
        if re.search(r"(?i)(should\s+be\s+merged|are\s+the\s+same|refer\s+to\s+the\s+same)", content):
            return {"should_merge": True, "reason": content[:200]}

    # Shape 2: action enum (dedup write-path)
    if "action" in props or "action" in required:
        m = _NL_ACTION_RE.search(content.upper())
        if m:
            action = (m.group(1) or m.group(2) or "").replace(" ", "").upper()
            if action == "DONOTMERGE":
                action = "NOOP"
            if action in ("ADD", "UPDATE", "SUPERSEDE", "NOOP"):
                return {"action": action, "reason": content[:200]}

    # Shape 3: is_valid boolean (extraction_quality)
    if "is_valid" in props or "is_valid" in required:
        if "yes" in lower[:50] or ("valid" in lower[:50] and "not" not in lower[:50]):
            return {"is_valid": True, "confidence": 0.7, "reason": content[:200]}
        if "no" in lower[:50] or "not valid" in lower[:50] or "invalid" in lower[:50]:
            return {"is_valid": False, "confidence": 0.7, "reason": content[:200]}

    return None


def extract_json(content: str, schema: dict | None = None) -> dict:
    """Extract JSON from LLM response that may contain markdown, preamble,
    JS notation, or paragraph-style natural language."""
    cleaned = content.strip()

    # 1. Direct parse (valid JSON or JS-key-quoted)
    result = try_parse(cleaned)
    if result is not None:
        return result

    # 2. Strip markdown code blocks
    md_match = re.search(r"```(?:json)?\s*\n(.+?)\n\s*```", cleaned, re.DOTALL)
    if md_match:
        result = try_parse(md_match.group(1).strip())
        if result is not None:
            return result

    # 3. Find first { to last } (skip preamble text)
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        result = try_parse(cleaned[first_brace : last_brace + 1])
        if result is not None:
            return result

    # 4. Find first [ to last ] — bare list
    first_bracket = cleaned.find("[")
    last_bracket = cleaned.rfind("]")
    if first_bracket != -1 and last_bracket > first_bracket:
        result = try_parse(cleaned[first_bracket : last_bracket + 1])
        if result is not None:
            return result

    # 5. Natural-language salvage for decision-style prompts
    if schema is not None:
        nl_result = salvage_nl_decision(cleaned, schema)
        if nl_result is not None:
            logger.warning(
                "NL salvage fired — grammar constraint bypassed somehow. Keys=%s, "
                "first 120 chars of response: %.120s",
                list(nl_result.keys()),
                cleaned,
            )
            return nl_result

    logger.warning("Failed to parse LLM response as JSON: %.300s", cleaned)
    return {"entities": [], "relationships": []}


def wrap_schema_strict(schema: dict) -> dict:
    """Return a copy of the schema with ``additionalProperties: false`` injected recursively."""
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if out.get("type") == "object":
        out.setdefault("additionalProperties", False)
        props = out.get("properties")
        if isinstance(props, dict):
            out["properties"] = {k: wrap_schema_strict(v) for k, v in props.items()}
    elif out.get("type") == "array":
        items = out.get("items")
        if isinstance(items, dict):
            out["items"] = wrap_schema_strict(items)
    return out
