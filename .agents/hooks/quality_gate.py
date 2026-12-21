#!/usr/bin/env python3
"""Keep the agent working when the repository quality gate fails."""

import json
import subprocess
import sys


def main() -> int:
    event = json.load(sys.stdin)
    # The agent already continued once because of a Stop hook: let it stop
    # rather than block it again on a failure it may not be able to fix.
    if event.get("stop_hook_active"):
        print("{}")
        return 0

    result = subprocess.run(
        ["just", "quality"],
        cwd=event["cwd"],
        capture_output=True,
        text=True,
    )
    sys.stderr.write(result.stdout)
    sys.stderr.write(result.stderr)

    if result.returncode == 0:
        print("{}")
        return 0

    print(
        json.dumps(
            {
                "decision": "block",
                "reason": (
                    "The quality gate failed. Run `just quality`, fix the reported "
                    "formatting, linting, type-checking, or import-direction failures, "
                    "then try again."
                ),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
