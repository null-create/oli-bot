# Prompt

We want to expand our harness' ability to work with `arxiv` so we can enhance its ability to gather and parse scientific papers for analysis and engineering purposes. We have added some new implementations under `oli_bot/tools/arxiv.py` that we need to wire into the harness as part of a single new builtin tool, `builtin__arxiv`. It should have enough parameters so that the agent can decide whether to search, download, parse, or perform other operations on a given arxiv resource (like search, download a paper, read a paper, etc).

## Notes

There is a simple query for `arxiv` under `oli_bot/tools/web.py` that can be consolidated into this new `arxiv.py` file.

## Documents to update upon completion

- `docs/TOOLS.md`
- `docs/PROFILES.md`

## Agent Profiles to update upon completion

- `oli_bot/profiles/default/AGENTS.md`
- `oli_bot/profiles/default/SKILLS.md`
- `oli_bot/profiles/default/profile.json`
- `oli_bot/profiles/researcher/AGENTS.md`
- `oli_bot/profiles/researcher/SKILLS.md`
- `oli_bot/profiles/researcher/profile.json`

## Dependencies

- If any new dependences are needed, ensure `pyproject.toml` is updated accordingly

## Tests

- Add any necessary tests. Ensure they are are all properly mocked and follow the conventions used under `tests/`

## Rules

- `.local` is a scratch directory -- we don't need to worry about exploring this
- Follow current conventions for wiring in built in tools that are used by the current codebase
