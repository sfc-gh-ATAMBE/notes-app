"""Synthetic PCM and mocked decoders only; never read meeting audio or start capture."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from mn import live, transcribe

RATE = 16000


def segment(text=" Accepted speech.", start=0.2, end=0.8, **metrics):
    return {"text": text, "start": start, "end": end,
            "words": [{"word": text, "start": start, "end": end, "probability": 0.8}],
            "avg_logprob": -0.3, "compression_ratio": 1.1, "no_speech_prob": 0.1, **metrics}


class DecoderSafety(unittest.TestCase):
    def decode(self, audio, segments):
        decoder = mock.Mock(return_value={"segments": segments})
        with mock.patch.dict(sys.modules, {"mlx_whisper": SimpleNamespace(transcribe=decoder)}):
            words = live.whisper_words(audio, "unused-model", 10)
        return words, decoder

    def test_no_style_seed_or_recycled_context(self):
        words, decoder = self.decode(np.full(RATE, 0.01, np.float32), [segment()])
        self.assertTrue(words)
        self.assertFalse(decoder.call_args.kwargs.get("initial_prompt"))
        self.assertFalse(decoder.call_args.kwargs["condition_on_previous_text"])

    def test_silence_skips_decoder(self):
        words, decoder = self.decode(np.zeros(RATE), [segment()])
        self.assertEqual(words, [])
        decoder.assert_not_called()

    def test_quiet_speech_not_clipped_by_whole_window_rms(self):
        audio = np.zeros(30 * RATE, np.float32)
        audio[int(0.1 * RATE):2 * RATE] = 0.002
        words, decoder = self.decode(audio, [segment()])
        self.assertTrue(words)
        decoder.assert_called_once()

    def test_combined_non_speech_confidence_rejected(self):
        words, _ = self.decode(np.full(RATE, 0.01), [segment(avg_logprob=-1.5, no_speech_prob=0.7)])
        self.assertEqual(words, [])

    def test_confident_speech_overrides_no_speech_score(self):
        words, _ = self.decode(self.speech_audio(), [segment(no_speech_prob=0.9)])
        self.assertTrue(words)

    @staticmethod
    def speech_audio():
        audio = np.full(2 * RATE, 0.001, np.float32)
        audio[int(0.2 * RATE):int(0.8 * RATE)] = 0.2 * np.sin(np.arange(int(0.6 * RATE)) / 3)
        return audio

    def test_phantom_thank_you_on_noise_dropped(self):
        noise = (np.random.default_rng(1).standard_normal(2 * RATE) * 0.002).astype(np.float32)
        for text in (" Thank you.", " ありがとうございました", " Gracias.", " Thank you. Thank you."):
            words, _ = self.decode(noise, [segment(text, no_speech_prob=0.2)])
            self.assertEqual(words, [], text)

    def test_unsure_thank_you_dropped_even_when_loud(self):
        words, _ = self.decode(self.speech_audio(), [segment(" Thank you.", no_speech_prob=0.5)])
        self.assertEqual(words, [])

    def test_clear_loud_thank_you_kept(self):
        words, _ = self.decode(self.speech_audio(), [segment(" Thank you.")])
        self.assertTrue(words)

    def test_filler_detection(self):
        self.assertTrue(transcribe.is_filler("Thanks for watching!"))
        self.assertFalse(transcribe.is_filler("Thank you for the update on pricing"))

    def test_window_including_overlap_is_at_most_thirty_seconds(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "system.live.pcm"
            path.write_bytes(np.full(70 * RATE, 400, np.int16).tobytes())
            track = live.TrackState("system", "Others", path, 20)
            session = live.LiveSession.__new__(live.LiveSession)
            session.tracks, session.model, session.version = [track], "unused", 0
            with mock.patch.object(live, "whisper_words", return_value=[]) as decode, \
                    mock.patch.object(session, "_save_state"):
                session._pass(track)
            self.assertLessEqual(decode.call_args.args[0].size, 30 * RATE)

    def test_pcm_odd_truncated_sample(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "fixture.pcm"
            path.write_bytes(np.array([100, -100], np.int16).tobytes() + b"x")
            self.assertEqual(live.read_pcm(path, 0).size, 2)
            self.assertEqual(live.pcm_seconds(path), 2 / RATE)

    def test_shifted_overlap_not_committed_twice(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "fixture.pcm"
            path.write_bytes(np.full(20 * RATE, 400, np.int16).tobytes())
            track = live.TrackState("system", "Others", path, 0)
            session = live.LiveSession.__new__(live.LiveSession)
            session.tracks, session.model, session.version = [track], "unused", 0
            with mock.patch.object(live, "whisper_words", side_effect=[[(4, 5, " Repeat.")], [(4.2, 5.2, " Repeat.")]]), \
                    mock.patch.object(session, "_save_state"), mock.patch.object(session, "_commit") as commit:
                session._pass(track)
                session._pass(track)
            self.assertEqual(commit.call_count, 1)


    def test_silence_regions_keep_preroll_postroll_and_clock_offsets(self):
        audio = np.zeros(6 * RATE, np.float32)
        audio[RATE:2 * RATE] = 0.002
        audio[4 * RATE:5 * RATE] = 0.002
        self.assertEqual(transcribe.audio_regions(audio), [(9600, 38400), (57600, 86400)])
        decoder = mock.Mock(return_value={"segments": [segment(start=0.4, end=1.2)]})
        with mock.patch.dict(sys.modules, {"mlx_whisper": SimpleNamespace(transcribe=decoder)}):
            words = transcribe.decode_words(audio, "unused")
        self.assertEqual(decoder.call_count, 2)
        self.assertEqual([word.start for word in words], [1, 4])
        self.assertEqual([word.text for word in words], [" Accepted speech.", " Accepted speech."])

    def test_noise_with_quiet_modulated_signal_is_not_skipped(self):
        audio = np.random.default_rng(42).normal(0, 0.006, 4 * RATE).astype(np.float32)
        clock = np.arange(RATE) / RATE
        audio[RATE:2 * RATE] += (0.003 * np.sin(2 * np.pi * 220 * clock)).astype(np.float32)
        self.assertFalse(transcribe.stationary_noise(audio))

    def test_decoder_rejects_oversized_input_instead_of_truncating(self):
        with self.assertRaises(ValueError):
            transcribe.decode_words(np.ones(31 * RATE), "unused")

    def test_stationary_broadband_noise_skips_even_confident_hallucination(self):
        audio = np.random.default_rng(42).normal(0, 0.006, 4 * RATE).astype(np.float32)
        words, decoder = self.decode(audio, [segment()])
        self.assertEqual(words, [])
        decoder.assert_not_called()

    def test_low_confidence_alone_is_not_a_speech_veto(self):
        result = segment(avg_logprob=-1.4)
        result["words"][0]["probability"] = 0.1
        words, _ = self.decode(np.full(RATE, 0.002), [result])
        self.assertTrue(words)
        self.assertEqual(words[0].probability, 0.1)
        self.assertEqual(words[0].avg_logprob, -1.4)
        self.assertEqual(words[0].compression_ratio, 1.1)
        self.assertEqual(words[0].no_speech_prob, 0.1)

    def test_missing_confidence_is_unknown(self):
        result = {"words": [{"word": " Quiet.", "start": 0.2, "end": 0.8}]}
        words, _ = self.decode(np.full(RATE, 0.002), [result])
        self.assertTrue(words)
        self.assertIsNone(words[0].probability)

    def test_repetitive_low_confidence_output_rejected_generically(self):
        words, _ = self.decode(np.full(RATE, 0.01),
                               [segment(avg_logprob=-1.2, compression_ratio=3.0)])
        self.assertEqual(words, [])

    def test_padded_invalid_timestamps_rejected(self):
        for start, end in ((1.2, 2), (0.2, 1.5), (-0.2, 0.8), (0.2, 0.2), (float("nan"), 0.8)):
            with self.subTest(start=start, end=end):
                words, _ = self.decode(np.full(RATE, 0.01), [segment(start=start, end=end)])
                self.assertEqual(words, [])

    def test_hallucinated_words_in_silent_region_rejected(self):
        audio = np.zeros(4 * RATE, np.float32)
        audio[3 * RATE:] = 0.01
        words = transcribe.accepted_words({"segments": [segment()]}, audio)
        self.assertEqual(words, [])

    def test_same_phrase_at_later_time_is_preserved(self):
        history = [(4, 5, " Repeat.")]
        self.assertEqual(transcribe.novel_words([(6, 7, " Repeat.")], 5, history), [(6, 7, " Repeat.")])

    def test_batch_uses_same_word_timing_and_active_guard(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "synthetic.m4a"
            path.write_bytes(b"x" * 2048)
            decoder = mock.Mock(return_value={"segments": [segment()]})
            with mock.patch.object(transcribe, "_load_16k", return_value=np.full(RATE, 0.01)), \
                    mock.patch.dict(sys.modules, {"mlx_whisper": SimpleNamespace(transcribe=decoder)}):
                rows = transcribe._transcribe_track(path, "unused", "Others", 10)
            self.assertEqual(rows[0]["start"], 10.2)
            self.assertTrue(decoder.call_args.kwargs["word_timestamps"])
            self.assertEqual(decoder.call_args.kwargs["hallucination_silence_threshold"], 2.0)
            self.assertIsNone(decoder.call_args.kwargs["initial_prompt"])
            self.assertEqual(decoder.call_args.kwargs["language"], "en")
            self.assertEqual(decoder.call_args.kwargs["temperature"], 0.0)

    def test_batch_boundary_shift_and_repeated_speech(self):
        audio = np.full(60 * RATE, 0.01)
        calls = []
        def decode(samples, model, offset):
            calls.append((samples.size, offset))
            if offset == 0:
                return [(27, 27.8, " Repeat."), (29, 29.8, " Boundary.")]
            if offset < 30:
                return [(27.2, 28, " Repeat."), (29, 29.8, " Boundary."), (40, 41, " Repeat.")]
            return []
        with mock.patch.object(transcribe, "decode_words", side_effect=decode):
            rows = transcribe.transcribe_windows(lambda start, end: audio[int(start * RATE):int(end * RATE)],
                                                60, "unused", "Others")
        self.assertEqual([row["text"] for row in rows], ["Repeat.", "Boundary.", "Repeat."])
        self.assertTrue(all(size <= 30 * RATE for size, _ in calls))

    def test_leftovers_reconcile_persisted_boundary_words(self):
        import json
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            for track in ("system", "mic"):
                (folder / f"{track}.live.pcm").write_bytes(np.full(10 * RATE, 400, np.int16).tobytes())
            (folder / "live_state.json").write_text(json.dumps({"system": 5, "mic": 10,
                "_words": {"system": [[4, 5, " Repeat."]]}}))
            with mock.patch.object(transcribe, "decode_words", return_value=[(4.2, 5.2, " Repeat."), (6, 7, " Repeat.")]):
                rows, covered = live.leftovers(folder, 100, {"whisper_model": "unused", "my_label": "Me"})
            self.assertTrue(covered)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["start"], 6)

    def test_state_roundtrip_and_old_state_remain_readable(self):
        import json
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            cfg = {"whisper_model": "unused", "my_names": [], "my_label": "Me"}
            with mock.patch.object(live.config, "load", return_value=cfg):
                session = live.LiveSession("unused", folder, 0)
                session.tracks[0].committed = 5
                session.tracks[0].history = [transcribe.Word(4, 5, " Repeat.", 0.7, -0.2, 1, 0.1)]
                session._save_state()
                restored = live.LiveSession("unused", folder, 0)
                self.assertEqual(restored.tracks[0].committed, 5)
                self.assertEqual(restored.tracks[0].history[0][3], 0.7)
                (folder / "live_state.json").write_text(json.dumps({"system": 5, "mic": 2}))
                legacy = live.LiveSession("unused", folder, 0)
                self.assertEqual(legacy.tracks[0].history, [])
                self.assertEqual(legacy.tracks[1].committed, 2)

    def test_echo_never_becomes_decoder_context(self):
        track = live.TrackState("mic", "Me", Path("unused"), 0)
        self.assertFalse(hasattr(track, "context"))
        session = live.LiveSession.__new__(live.LiveSession)
        session.base, session.mid, session.names = 0, "unused", []
        with mock.patch.object(live.db, "get_segments", return_value=[
                {"start_s": 1, "end_s": 2, "text": "Repeated echo", "speaker": "Others"}]), \
                mock.patch.object(live.db, "append_segments") as append:
            session._commit(track, [{"start": 1, "end": 2, "text": "Repeated echo", "speaker": "Me"}])
        self.assertEqual(append.call_args.args[2], [])


if __name__ == "__main__":
    unittest.main()
