# fieldtest

Python eval framework, published on PyPI. Users define right, good and safe before they measure. Python 3.10 to 3.14.

## Read before you change

- What it is and refuses to be: `docs/philosophy.md`, and the Declined table in `ROADMAP.md` when it exists (it is gitignored, so cloud clones lack it)
- Design record: `docs/specs/00-index.md`
- Any bug fix: `docs/specs/15-one-concept-one-home.md`

## Principles

- The tool measures and the human judges. No thresholds in core.
- One eval per failure mode. No bundled evals or rubric objects.
- Never state something the run did not record. "Unknown" is a valid output.
- No runtime, sandbox or solver. The user's generator writes files and fieldtest scores them.
- `-data.json` and the config schema are contracts that people gate CI on. Changing their shape needs a spec and a compatibility section.

## Commands

```bash
pip install -e ".[openai,gemini,dev]"
pytest -q                          # unit and integration; no network, no keys
python scripts/verify_tiers.py     # reintroduces shipped defects and checks each is caught
```

`pytest -m live` calls real providers and costs money. Ask first.

## Fixing a bug

1. Name the concept, not the symptom.
2. Find every place that computes it. More than one is the finding.
3. Fix them all, or collapse them to one.
4. Add an inventory test that fails when they diverge.

## Done means

- `pytest -q` passes, and you ran the `verify` skill.
- `verify_tiers.py` passes if you touched judges, providers, the runner or the tests.
- The README, the docs and `--help` agree with the code.
- `CHANGELOG.md` has an entry.

## Rules

- Support 3.10. No imports from newer stdlib modules without a guard, in code or tests.
- The core installs without the provider extras.
- Dependency floors carry a comment saying what breaks below them. Keep that.
- Ask before pushing a `v*` tag. It publishes to PyPI and cannot be taken back.
