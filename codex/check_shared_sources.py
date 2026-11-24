#!/usr/bin/env python3
"""Check the shared source inputs recorded in a Codex harness preview."""
import argparse
import sys

if __package__:
    from . import harness
else:
    import harness


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, help="Reviewed plan in the repository cache")
    args = parser.parse_args()
    try:
        commit = harness.check_plan_shared_sources(args.plan)
    except (OSError, harness.HarnessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print("Shared source hashes match the plan (provenance commit recorded at plan creation: {})".format(commit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
