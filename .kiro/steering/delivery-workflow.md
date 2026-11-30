---
inclusion: auto
---

# Delivery Workflow

- The dependency waves in `.kiro/specs/sourcing-intake/tasks.md` are authoritative. A wave may not start until every task in the previous wave is complete.
- Create one focused git commit per completed task, with the task number in the message, and mark the task `[x]` in `tasks.md` in the same commit.
- Group two to three tasks per pull request, under roughly 4,000 changed lines. Do not include unfinished tasks.
- Run `pytest`, `ruff check`, `ruff format --check` and `mypy --strict` before opening a pull request, and state the test count in its body.

## Provider integrations

- Integrate external dependencies through the port triad used by the Outreach_Service: a `Port` protocol, a `validate_*` shape check, a `Local*` adapter forbidden outside local and test, and a `require_*` selector that fails closed in staging and production.
- Partner field names (Naukri, LinkedIn) appear only in that partner's adapter and its Fake_Sources module.
- Automated tests never call a real partner or the network; adapters are tested against the Fake_Sources ASGI app.
- Fake_Sources uses synthetic data only. Never add real candidate data to fixtures.
