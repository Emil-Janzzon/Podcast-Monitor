"""One-off backfill script: run discover + download + transcribe + extract
in bounded batches, so you can safely re-run it and resume where it left off.
Intended to be run manually once for the historical (e.g. last 12 months) backlog.
"""
import argparse
from .discover import discover_all
from .download import download_pending
from .transcribe_local import transcribe_pending
from .extract import extract_pending
from .manage import retry_errors
from .pipeline import run_extras


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=10,
                         help="How many episodes to process per stage per run")
    parser.add_argument("--retry-errors", action="store_true",
                        help="Re-queue previously failed episodes first")
    parser.add_argument("--days", type=int, default=None,
                        help="Look back N days this run (overrides BACKFILL_DAYS in .env; 0 = everything)")
    parser.add_argument("--now", action="store_true",
                        help="Run DeepSeek even during its peak (double price) hours")
    args = parser.parse_args()

    if args.retry_errors:
        print(f"=== Re-queued {retry_errors()} failed episodes ===")

    print("=== Backfill: discover ===")
    discover_all()

    print("=== Backfill: download batch ===")
    download_pending(limit=args.batch_size, days=args.days)

    print("=== Backfill: transcribe batch (local) ===")
    transcribe_pending(limit=args.batch_size)

    print("=== Backfill: extract batch ===")
    extract_pending(limit=args.batch_size, force_now=args.now)

    run_extras(force_now=args.now)

    print("Backfill batch complete. Re-run this script repeatedly until all episodes are done.")


if __name__ == "__main__":
    main()
