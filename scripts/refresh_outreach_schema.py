"""Regenerate the vendored ``outreach-request-v1`` JSON schema from an Outreach_Service checkout.

Usage::

    uv run python scripts/refresh_outreach_schema.py [path-to-outreach-checkout]

The default path is the sibling directory ``../ai_agentic_Calling_Emailing_and_Scheduling``. The
contract module depends only on pydantic, so it is imported from the checkout's ``src`` directly.
The checkout's commit is recorded in the schema's ``$comment`` so a reviewer can see which
version the Hiring Platform was built against.
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "src" / "hiring_platform" / "forwarding" / "outreach-request-v1.schema.json"
DEFAULT_CHECKOUT = ROOT.parent / "ai_agentic_Calling_Emailing_and_Scheduling"


def main() -> int:
    checkout = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else DEFAULT_CHECKOUT
    source = checkout / "src"
    if not (source / "candidate_outreach" / "intake" / "contract.py").exists():
        print(f"not an Outreach_Service checkout: {checkout}", file=sys.stderr)
        return 1
    sys.path.insert(0, str(source))
    from candidate_outreach.intake.contract import OutreachRequestV1  # noqa: PLC0415

    commit = (
        subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        ).stdout.strip()
        or "unknown"
    )
    schema = OutreachRequestV1.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$comment"] = (
        f"Generated from candidate_outreach.intake.contract.OutreachRequestV1 at commit {commit}. "
        "Do not edit by hand; run scripts/refresh_outreach_schema.py."
    )
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {TARGET.relative_to(ROOT)} from commit {commit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
