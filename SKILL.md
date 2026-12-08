---
name: easy-datakit
description: |
  Zero-dependency profiler, SQL/filter query runner, sampler, and error-log stack triager for CSV, TSV, JSONL, SQLite, and large logs.
  Use whenever the user asks for easy-datakit capabilities.
---

# easy-datakit

> Execution contract for AI agents (Operator / Translator / Record Keeper).

## Ground Rules

1. **You are the operator.** Run the bundled script yourself; never ask the user to type commands.
2. **You are the translator.** Turn raw JSON/stdout into a concise answer; never dump raw logs.
3. **You are the record keeper.** Cite only facts that appeared in script output and report failures honestly.

## Setup

```bash
SKILL_DIR=$(for d in . ./easy-datakit \
    "$HOME/.agents/skills/easy-datakit" \
    "$HOME/.claude/skills/easy-datakit" \
    "$HOME/.codex/skills/easy-datakit" \
    "$HOME/.config/opencode/skills/easy-datakit"; do
  if [ -f "$d/scripts/easy-datakit.py" ]; then
    (cd "$d" && pwd); break
  fi
done)
[ -n "$SKILL_DIR" ] || echo SKILL_NOT_FOUND
```

Pick an executable Python (`python3` or `python`; on Windows verify `python3 -c "import sys"` to avoid the Microsoft Store stub).

## Commands

```bash
python3 -B "$SKILL_DIR/scripts/easy-datakit.py" --help
python3 -B "$SKILL_DIR/scripts/easy-datakit.py" doctor --json
```
