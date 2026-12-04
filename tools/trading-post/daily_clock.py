"""Recover the daily 08:17 KST collection if the native schedule arrives late."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone


def plan(now, runs):
    due = now.replace(hour=23, minute=17, second=0, microsecond=0)
    if due > now:
        due -= timedelta(days=1)
    recent = [r for r in runs if datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) >= due]
    if any(r["conclusion"] == "success" for r in recent):
        remaining = (due + timedelta(days=1) - now).total_seconds() / 60
        wait = next((delay for delay in (1380, 60) if remaining >= delay + 1), 15)
        return False, wait
    if any(r["status"] != "completed" for r in runs):
        return False, 15
    # Back off after an unsuccessful full order-book collection.
    cutoff = now - timedelta(hours=1)
    retry = all(datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) <= cutoff for r in recent)
    return retry, 15


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    endpoint = f"repos/{repo}/actions/workflows/pages.yml/runs?branch=main&per_page=100"
    runs = json.loads(subprocess.check_output(["gh", "api", endpoint]))["workflow_runs"]
    current = os.environ["GITHUB_RUN_ID"]
    runs = [r for r in runs if str(r["id"]) != current]
    now = datetime.now(timezone.utc)
    if sys.argv[1:] == ["--before-publish"]:
        # The publisher holds the Pages concurrency lock here. Only a previous
        # success can satisfy this day's collection, even if other runs are queued.
        successful = [r for r in runs if r["conclusion"] == "success"]
        publish, _ = plan(now, successful)
        output = f"publish={str(publish).lower()}"
    else:
        publish, wait = plan(now, runs)
        if publish:
            subprocess.run(["gh", "workflow", "run", "pages.yml", "--repo", repo, "--ref", "main",
                            "-f", "if_due=true"], check=True)
        output = f"wait={wait}"
    print(output)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as dest:
        print(output, file=dest)


if __name__ == "__main__":
    main()
