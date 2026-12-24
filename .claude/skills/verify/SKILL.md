---
name: verify
description: Use fieldtest the way a new user would, offline and without API keys, to confirm a change works. Use before every commit that changes the CLI, scoring, reports, config, datasets or packaging, and whenever asked to test or check fieldtest.
---

# Verify fieldtest

Install it from the checkout, then use it from an empty directory.

```bash
REPO=$(git rev-parse --show-toplevel)
pip install -e "$REPO[openai,gemini,dev]"
W=$(mktemp -d) && cd "$W"
fieldtest dataset use expense-report
fieldtest validate
fieldtest score --set full
fieldtest score --set full
fieldtest history
fieldtest diff
```

Expect a valid config, two scored runs and a diff showing no change. The dataset ships with planted defects, so failures in the report are correct: RIGHT 75%, GOOD 89%, SAFE 89%.

## Then exercise the change

- **Reports:** open the `-report.html` and compare it with the `.md`. Rates, intervals and the sign of every delta must agree.
- **Config or CLI:** try the valid case, then a wrong one. The error names the file, the key and the fix.
- **Judges or providers:** mocks agree with the code that built them. Say that live behavior is unverified unless the live tier ran.
- **Packaging:** `python -m build`, then install the wheel in a clean venv and repeat the steps above.

Report what you ran, what you saw, and what you did not check.
