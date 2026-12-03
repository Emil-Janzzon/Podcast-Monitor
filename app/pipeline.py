"""Run the full pipeline once: discover -> download -> transcribe -> extract -> extras."""
from .discover import discover_all
from .download import download_pending
from .transcribe_local import transcribe_pending
from .extract import extract_pending


def run_extras(force_now=False):
    """Share prices (track record) and weekly briefs. Never stops the pipeline."""
    from .prices import update_prices
    from .weekly import update_briefs
    print("=== 5. Prices (track record) ===")
    try:
        update_prices()
    except Exception as e:
        print(f"[prices] failed: {e}")
    print("=== 6. Weekly brief ===")
    try:
        update_briefs(force_now=force_now)
    except Exception as e:
        print(f"[weekly] failed: {e}")


def run_once(limit=None):
    print("=== 1. Discover ===")
    discover_all()
    print("=== 2. Download ===")
    download_pending(limit=limit)
    print("=== 3. Transcribe (local, faster-whisper) ===")
    transcribe_pending(limit=limit)
    print("=== 4. Extract (LLM) ===")
    extract_pending(limit=limit)
    run_extras()
    print("=== Done ===")


if __name__ == "__main__":
    run_once()
