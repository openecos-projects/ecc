"""Run the CI admission controller as a single local service."""

import argparse
import fcntl
import logging
import subprocess
import time
from pathlib import Path

from .controller import GitHub, State, tick


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub owner/repository")
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.interval < 1:
        parser.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.state_dir.mkdir(parents=True, exist_ok=True)
    with (args.state_dir / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        github = GitHub(args.repo)
        state = State(args.state_dir, args.repo)
        while True:
            try:
                tick(github, state, dry_run=args.dry_run)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                logging.exception("Queue poll failed; no further PRs will be admitted this poll")
                if args.once:
                    raise
            if args.once:
                return
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
