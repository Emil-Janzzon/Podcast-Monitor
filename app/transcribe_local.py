"""Transcribe downloaded episodes locally with faster-whisper + KB-Whisper (Swedish).

Speed/quality choices (all overridable in .env):
  * Model: KBLab's Swedish KB-Whisper. "auto" = large on an NVIDIA GPU,
    small on CPU. kb-whisper-small already beats OpenAI's large-v3 on Swedish.
  * GPU: float16 + batched inference (several 30 s windows at once).
  * CPU: int8 + beam size 2 (much faster than 5, nearly the same accuracy).
  * Language forced to Swedish, finance hotwords, and no
    condition_on_previous_text so mistakes can't snowball into loops.
"""
import argparse
import json
import os
import re
import time
from tqdm import tqdm
from .db import SessionLocal, init_db, Episode, Transcript
from .config import (
    WHISPER_MODEL, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE, WHISPER_LANGUAGE,
    WHISPER_BEAM_SIZE, WHISPER_BATCH_SIZE, WHISPER_CPU_THREADS, TRANSCRIPT_DIR, project_path,
)

# Words Whisper tends to mishear in Swedish finance talk. Add your own.
FINANCE_VOCAB = (
    "Stockholmsbörsen, First North, Nasdaq, OMXS30, S&P 500, aktie, utdelning, "
    "kvartalsrapport, EBITDA, EBIT, P/E-tal, EV/EBIT, kassaflöde, marginal, guidning, "
    "blankning, ISK, investmentbolag, substansrabatt, Investor, Latour, Lundbergs, "
    "Industrivärden, Atlas Copco, Evolution, Hacksaw, Betsson, Kambi, Hexagon, Sinch, "
    "Ericsson, Volvo, Saab, Novo Nordisk, Nvidia, Embracer, Sandvik, H&M, Avanza, "
    "Nordnet, Klarna, Storytel, Spotify, Balder, Castellum, Inwido, Munters, Addnode"
)

# Classic Whisper hallucinations on silence/music in Swedish audio.
_HALLUCINATIONS = re.compile(
    r"(textning\.nu|svensktextning|undertext(er|ning)|tack för att (ni|du) (tittade|lyssnade)|"
    r"prenumerera på kanalen|^\W*musik\W*$)",
    re.IGNORECASE,
)

_model = None
_settings = None


def resolve_settings():
    """Turn the 'auto' values in .env into concrete settings for this machine."""
    global _settings
    if _settings:
        return _settings
    device = WHISPER_DEVICE
    if device == "auto":
        try:
            import ctranslate2
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:
            device = "cpu"
    gpu = device == "cuda"
    model = WHISPER_MODEL
    if model == "auto":
        model = "KBLab/kb-whisper-large" if gpu else "KBLab/kb-whisper-small"
    compute = WHISPER_COMPUTE_TYPE
    if compute == "auto":
        compute = "float16" if gpu else "int8"
    beam = int(WHISPER_BEAM_SIZE) if WHISPER_BEAM_SIZE != "auto" else (5 if gpu else 2)
    # 16 runs out of memory on an 11 GB card (RTX 2080 Ti) with kb-whisper-large on
    # full-length episodes; 8 fits and is still ~20x realtime.
    batch = int(WHISPER_BATCH_SIZE) if WHISPER_BATCH_SIZE != "auto" else (8 if gpu else 0)
    _settings = dict(model=model, device=device, compute_type=compute, beam_size=beam, batch_size=batch)
    return _settings


def get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        s = resolve_settings()
        print(f"[transcribe] model={s['model']} device={s['device']} compute={s['compute_type']} "
              f"beam={s['beam_size']} batch={s['batch_size'] or 'off'} (first run downloads the model)")
        whisper = WhisperModel(s["model"], device=s["device"], compute_type=s["compute_type"],
                               cpu_threads=WHISPER_CPU_THREADS)
        if s["batch_size"] > 1:
            try:
                from faster_whisper import BatchedInferencePipeline
                _model = BatchedInferencePipeline(model=whisper)
            except ImportError:  # faster-whisper < 1.1
                print("[transcribe] batched inference needs faster-whisper>=1.1; running sequentially")
                s["batch_size"] = 0
                _model = whisper
        else:
            _model = whisper
    return _model


def _collapse_repeats(text, max_repeats=2):
    """'och så och så och så och så' -> 'och så och så'. Catches looping n-grams."""
    words = text.split()
    for n in range(1, 8):
        i, out = 0, []
        while i < len(words):
            gram = words[i:i + n]
            j, reps = i + n, 1
            while len(gram) == n and words[j:j + n] == gram:
                reps += 1
                j += n
            if reps > max_repeats:
                out.extend(gram * max_repeats)
                i = j
            else:
                out.append(words[i])
                i += 1
        words = out
    return " ".join(words)


def clean_segments(raw_segments):
    """Remove hallucinated filler, back-to-back repeats and looping phrases."""
    cleaned, prev_norm = [], None
    for seg in raw_segments:
        text = _collapse_repeats(seg["text"].strip())
        if not text or _HALLUCINATIONS.search(text):
            continue
        norm = re.sub(r"\W+", "", text.lower())
        if norm == prev_norm:
            continue
        prev_norm = norm
        cleaned.append({**seg, "text": text})
    return cleaned


def load_audio(path, sampling_rate=16000):
    """Decode any audio file to 16 kHz mono float32 with PyAV.

    faster-whisper's own decoder passes `metadata_errors` to av.open(), which
    newer PyAV versions no longer accept ("unexpected keyword argument
    'metadata_errors'"). Decoding here works with old and new PyAV alike.
    """
    import av
    import numpy as np

    resampler = av.AudioResampler(format="s16", layout="mono", rate=sampling_rate)
    chunks = []

    def add(frames):
        if frames is None:
            return
        if not isinstance(frames, (list, tuple)):  # very old PyAV returns one frame
            frames = [frames]
        for f in frames:
            chunks.append(f.to_ndarray().reshape(-1))

    # Decode packet by packet so one corrupt packet (common where ads are
    # spliced in) is skipped. Catching the error around container.decode()
    # instead ends that generator, silently cutting off the rest of the episode.
    bad_packets = 0
    with av.open(str(path), mode="r") as container:
        stream = container.streams.audio[0]
        for packet in container.demux(stream):
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                bad_packets += 1
                continue
            for frame in frames:
                frame.pts = None
                add(resampler.resample(frame))
        add(resampler.resample(None))  # flush
        expected = (container.duration or 0) / 1e6  # seconds, as the file reports it
    if bad_packets:
        print(f"[transcribe] skipped {bad_packets} corrupt audio packet(s) in {os.path.basename(str(path))}")

    if not chunks:
        raise RuntimeError("could not decode any audio from the file")
    audio = np.concatenate(chunks).astype(np.float32) / 32768.0
    decoded = len(audio) / sampling_rate
    if expected > 120 and decoded < 0.8 * expected:
        raise RuntimeError(f"only decoded {decoded/60:.1f} of {expected/60:.1f} min of audio")
    return audio


def fmt_ts(seconds):
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def transcribe_file(path, show_progress=True):
    audio = load_audio(path)
    model = get_model()
    s = resolve_settings()
    kwargs = dict(
        language=WHISPER_LANGUAGE or None,
        task="transcribe",
        beam_size=s["beam_size"],
        vad_filter=True,
        no_speech_threshold=0.6,
        compression_ratio_threshold=2.4,
        log_prob_threshold=-1.0,
        hotwords=FINANCE_VOCAB,
    )
    if s["batch_size"] > 1:
        kwargs["batch_size"] = s["batch_size"]
    else:
        kwargs.update(condition_on_previous_text=False,
                      vad_parameters={"min_silence_duration_ms": 500},
                      temperature=[0.0, 0.2, 0.4, 0.6])
    try:
        segments_gen, info = model.transcribe(audio, **kwargs)
    except TypeError as e:  # older faster-whisper without some options
        print(f"[transcribe] falling back to basic options ({e})")
        basic = {k: kwargs[k] for k in ("language", "task", "beam_size", "vad_filter", "batch_size")
                 if k in kwargs}
        segments_gen, info = model.transcribe(audio, initial_prompt=FINANCE_VOCAB, **basic)

    duration = float(getattr(info, "duration", 0) or 0) or len(audio) / 16000
    bar = tqdm(total=round(duration), unit="s", desc="  audio", leave=False, disable=not show_progress)
    raw = []
    for seg in segments_gen:
        raw.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": seg.text})
        bar.update(max(0, round(seg.end) - bar.n))
    bar.close()

    segments = clean_segments(raw)
    return {
        "language": info.language,
        "duration": duration,
        "text": " ".join(x["text"] for x in segments).strip(),
        "segments": segments,
    }


def transcribe_pending(limit=None, episode_ids=None, podcast_ids=None):
    init_db()
    os.makedirs(TRANSCRIPT_DIR, exist_ok=True)
    db = SessionLocal()
    try:
        q = db.query(Episode)
        if episode_ids:
            q = q.filter(Episode.id.in_(episode_ids))
        else:
            q = q.filter(Episode.status == "downloaded").order_by(Episode.published_at.desc())
            if podcast_ids:
                q = q.filter(Episode.podcast_id.in_(podcast_ids))
        if limit:
            q = q.limit(limit)
        episodes = q.all()

        for ep in tqdm(episodes, desc="Transcribing"):
            audio = project_path(ep.audio_path)
            if not audio or not audio.exists():
                ep.status = "error"
                ep.error_message = f"transcribe: audio file missing on disk ({ep.audio_path})"
                db.commit()
                continue

            t0 = time.time()
            try:
                result = transcribe_file(str(audio))
                if len(result["text"]) < 200:
                    raise RuntimeError(f"transcript suspiciously short ({len(result['text'])} chars)")

                db.query(Transcript).filter_by(episode_id=ep.id).delete()
                db.add(Transcript(
                    episode_id=ep.id,
                    model_name=resolve_settings()["model"],
                    raw_text=result["text"],
                    language=result["language"],
                    segments_json=json.dumps(result["segments"], ensure_ascii=False),
                ))

                with open(os.path.join(TRANSCRIPT_DIR, f"{ep.id}.txt"), "w", encoding="utf-8") as f:
                    f.write(f"{ep.title}\n\n")
                    for x in result["segments"]:
                        f.write(f"[{fmt_ts(x['start'])}] {x['text']}\n")

                if result["duration"]:
                    ep.duration_seconds = int(result["duration"])
                ep.status = "transcribed"
                ep.error_message = None
                db.commit()
                took = time.time() - t0
                speed = (result["duration"] / took) if took else 0
                print(f"[transcribe] #{ep.id} done in {took/60:.1f} min ({speed:.1f}x realtime)")
            except Exception as e:
                db.rollback()
                ep = db.get(Episode, ep.id)
                ep.status = "error"
                ep.error_message = f"transcribe: {e}"
                db.commit()
                print(f"\n[transcribe] #{ep.id} FAILED: {e}")
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Transcribe downloaded episodes")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--episode", type=int, nargs="*", help="re-transcribe specific episode ids")
    a = ap.parse_args()
    transcribe_pending(limit=a.limit, episode_ids=a.episode)
