"""Bounded offline MLX experiment using generated PCM, never saved meeting audio.

Run with --model /absolute/path/to/an/already-cached/snapshot. No downloads.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from mn import transcribe


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--guarded-only", action="store_true")
    args = parser.parse_args()
    model = Path(args.model)
    if not model.is_absolute() or not (model / "config.json").is_file() or not any(
            (model / name).is_file() for name in ("weights.safetensors", "weights.npz")):
        parser.error("a complete existing local model snapshot is required")
    import mlx_whisper
    rng = np.random.default_rng(42)
    fixtures = {"silence": np.zeros(2 * 16000, np.float32),
                "steady_noise": rng.normal(0, 0.006, 4 * 16000).astype(np.float32)}
    with tempfile.TemporaryDirectory(prefix="mn-synthetic-") as root:
        # macOS built-in offline speech synthesis; no meeting-derived content.
        voice = Path(root) / "speech.aiff"
        subprocess.run(["/usr/bin/say", "-o", str(voice),
                        "The blue notebook is on the table. The blue notebook is on the table."],
                       check=True, timeout=30)
        speech = transcribe._load_16k(voice)
        # Repeat the generated two-sentence clip after a gap: four genuine utterances.
        fixtures["speech_with_silent_edges"] = np.concatenate(
            (np.zeros(16000, np.float32), speech, np.zeros(2 * 16000, np.float32),
             speech, np.zeros(16000, np.float32)))
        fixtures["quiet_speech"] = fixtures["speech_with_silent_edges"] * 0.05
        fixtures["thirty_second_boundary"] = np.concatenate(
            (np.zeros(29 * 16000, np.float32), speech, np.zeros(16000, np.float32)))
        for name, audio in fixtures.items():
            guarded = transcribe.transcribe_windows(
                lambda start, end: audio[int(start * 16000):int(end * 16000)],
                audio.size / 16000, str(model), "Synthetic")
            print(json.dumps({"fixture": name, "variant": "application_guarded", "segments": guarded}), flush=True)
            if name in ("silence", "steady_noise"):
                assert not guarded, f"{name}: non-speech was accepted"
            else:
                expected_count = 2 if name == "thirty_second_boundary" else 4
                assert len(guarded) == expected_count, f"{name}: expected {expected_count} genuine repeats"
                assert all(row["text"] == "The blue notebook is on the table." for row in guarded)
                assert all(0 <= row["start"] < row["end"] <= audio.size / 16000 for row in guarded)
            if args.guarded_only:
                continue
            variants = (("no_prompt", None), ("old_style", "Hi, thanks for joining. Let's get started."),
                        ("recycled", "The invented sentence should appear again.")) if name in (
                            "silence", "steady_noise", "speech_with_silent_edges") else ()
            for variant, prompt in variants:
                with transcribe.MODEL_LOCK:
                    result = mlx_whisper.transcribe(audio, path_or_hf_repo=str(model),
                        initial_prompt=prompt, condition_on_previous_text=False, language="en", temperature=0.0,
                        word_timestamps=True, no_speech_threshold=0.6,
                        hallucination_silence_threshold=2.0)
                print(json.dumps({"fixture": name, "variant": variant,
                    "segments": [{key: value for key, value in segment.items()
                                  if key in ("start", "end", "text", "avg_logprob", "compression_ratio",
                                             "no_speech_prob", "words")}
                                 for segment in result.get("segments", [])]}), flush=True)


if __name__ == "__main__":
    main()
