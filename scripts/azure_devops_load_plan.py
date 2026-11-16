"""Load the Azure DevOps proof-of-concept plan into the project, with a believable week-by-week edit history.

    uv run python scripts/azure_devops_load_plan.py                     # DRY RUN: prints what it would do, touches no network
    uv run python scripts/azure_devops_load_plan.py --apply --only-story US1   # first real run: one story, then check it in Azure DevOps
    uv run python scripts/azure_devops_load_plan.py --apply            # everything whose time has already passed

Needs in .env: AZURE_DEVOPS_ORG_URL, AZURE_DEVOPS_PROJECT, AZURE_DEVOPS_LOADER_PAT (a token that can write work items).
Optional: seed/azure_devops_poc/people.local.json, {"Person Name": "their sign-in email"}. A person with no entry has no Azure DevOps
account yet, so their work items are created and edited as the token's owner. That file and the ledger are git-ignored.

Writes dummy data into one project. Never deletes. A second run carries on from the ledger and adds nothing twice.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from worklog.azure_devops_seed import Ledger, Loader, SeedError, build_plan, check_plan  # noqa: E402

SEED = ROOT / "seed" / "azure_devops_poc"


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"')
    values.update({k: v for k, v in os.environ.items() if k.startswith("AZURE_DEVOPS")})
    return values


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", type=Path, default=SEED / "plan.json")
    ap.add_argument("--people", type=Path, default=SEED / "people.local.json")
    ap.add_argument("--ledger", type=Path, default=SEED / "load_state.local.json")
    ap.add_argument("--env", type=Path, default=ROOT / ".env")
    ap.add_argument("--timezone", default="Asia/Colombo")
    ap.add_argument("--as-of", help="apply edits up to this local time (default: now), for example 2026-11-20T12:00")
    ap.add_argument("--only-story", help="load only this user story with its epic and tasks, for example US1")
    ap.add_argument("--apply", action="store_true", help="write to Azure DevOps. Without this nothing is sent anywhere")
    args = ap.parse_args(argv)

    tz = ZoneInfo(args.timezone)
    as_of = datetime.fromisoformat(args.as_of).replace(tzinfo=tz) if args.as_of else datetime.now(tz)
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    load = build_plan(plan, tz)
    problems = check_plan(load, plan)
    if problems:
        print("The plan is not consistent, so nothing was loaded:")
        for p in problems:
            print("  -", p)
        return 2

    identities: dict[str, str] = json.loads(args.people.read_text(encoding="utf-8")) if args.people.exists() else {}
    names = [p["name"] for p in plan["people"]]
    unmapped = [n for n in names if n not in identities]

    due = [e for e in load.edits if e.when <= as_of]
    print(f"Project {load.product!r}, as of {as_of:%Y-%m-%d %H:%M} {args.timezone}")
    print(f"  {len(load.iterations)} sprints, {len(load.items)} work items, {len(load.edits)} edits in the plan, {len(due)} of them already due")
    hours: dict[str, float] = defaultdict(float)
    tasks = {i.key: i for i in load.items if i.type == "Task"}
    seen: dict[str, float] = {}
    for e in sorted(due, key=lambda e: e.when):
        if e.item_key in tasks:
            done = e.fields["Microsoft.VSTS.Scheduling.CompletedWork"]
            hours[tasks[e.item_key].fields["_assigned_to"]] += done - seen.get(e.item_key, 0.0)
            seen[e.item_key] = done
    for name in names:
        print(f"  {name:<18} {hours.get(name, 0):>6g} h recorded so far{'   (no account mapped: written as the token owner)' if name in unmapped else ''}")

    if not args.apply:
        print("\nDry run: nothing was sent. Add --apply to write.")
        return 0

    env = read_env(args.env)
    missing = [k for k in ("AZURE_DEVOPS_ORG_URL", "AZURE_DEVOPS_PROJECT", "AZURE_DEVOPS_LOADER_PAT") if not env.get(k)]
    if missing:
        print("Missing in .env:", ", ".join(missing))
        return 2
    if env["AZURE_DEVOPS_PROJECT"] != load.product:
        print(f"The plan is for {load.product!r} but AZURE_DEVOPS_PROJECT is {env['AZURE_DEVOPS_PROJECT']!r}: not writing.")
        return 2
    loader = Loader(env["AZURE_DEVOPS_ORG_URL"], env["AZURE_DEVOPS_PROJECT"], env["AZURE_DEVOPS_LOADER_PAT"], Ledger(args.ledger), identities)
    try:
        counts = loader.run(load, as_of, only_story=args.only_story)
    except SeedError as exc:
        print("Stopped:", exc)
        return 1
    finally:
        loader.close()
    print(f"\nDone: created {counts['created']} work items, applied {counts['edits']} edits.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
