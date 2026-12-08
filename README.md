# easy-datakit

English | [简体中文](README.zh-CN.md)

Zero-dependency profiler, SQL/filter query runner, sampler, and error-log stack triager for CSV, TSV, JSONL, SQLite, and large logs.

Part of the [`easy` Agent Skills](https://github.com/xinghe-labs/easy-skills) ecosystem.

## Install

```bash
# Via skills CLI (Claude Code / Codex / Antigravity / Cursor / OpenCode)
npx skills add xinghe-labs/easy-datakit
```

## Quick Test

```bash
python3 -B scripts/easy-datakit.py --help
python3 -B -m unittest discover -s tests -v
```
