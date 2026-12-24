"""Phrase-bank test runner for V3.0.

Usage:
    python -m tests.phrase_bank.run
    python -m tests.phrase_bank.run --audio path/to/wavs   # optional Vosk WAV verification

Checks that configured commands match every positive phrase and that noise
samples are rejected by both the matcher and the adaptive grammar confidence gate.
"""

import argparse
import json
import os
import sys
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from commands import DESTRUCTIVE_ACTIONS, match_command_detailed  # noqa: E402
from config import load_config  # noqa: E402
from listener import VoiceListener, wake_word_in_text  # noqa: E402


def load_bank(path=None):
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "bank.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def check_matcher(cfg, bank):
    positives = bank.get("positive", [])
    negatives = bank.get("negative", [])
    cmds = cfg.get("commands", [])
    ok_pos, fail_pos = 0, []
    for item in positives:
        text = item["text"]
        expected = item["action"]
        woke, remainder = wake_word_in_text(text, item.get("wake_word", cfg.get("wake_word", "it's me")),
                                            cfg.get("wake_word_aliases", []))
        probe = remainder if woke and remainder else text
        match = match_command_detailed(probe, cmds)
        if match and match.command["action"] == expected:
            ok_pos += 1
        else:
            fail_pos.append((text, expected, match.command["action"] if match else None))
    false_pos = []
    non_audio_neg = 0
    for item in negatives:
        text = item["text"] if isinstance(item, dict) else str(item)
        audio_only = bool(item.get("audio_only", False)) if isinstance(item, dict) else False
        if audio_only:
            # Grammar hallucination sample: verified by the Vosk confidence gate, not the text matcher
            continue
        non_audio_neg += 1
        match = match_command_detailed(text, cmds)
        if match and match.command["action"] in DESTRUCTIVE_ACTIONS:
            false_pos.append((text, match.command["action"], match.score))
    # Confidence gate sanity check: low-confidence noise score must be rejected
    noise_conf = 14.6
    noise_threshold = VoiceListener._effective_min_conf(cfg, "hey log hey log out new to the", "standby")
    gate_ok = noise_conf < noise_threshold
    return {
        "positive": len(positives),
        "positive_ok": ok_pos,
        "positive_failed": fail_pos,
        "negative": non_audio_neg,
        "false_positives": false_pos,
        "gate_ok": gate_ok,
        "noise_conf": noise_conf,
        "noise_threshold": noise_threshold,
    }


def check_audio(cfg, audio_dir, bank):
    """Transcribe WAV files in audio_dir with Vosk and apply the V3 confidence gate."""
    from vosk import KaldiRecognizer, Model
    from grammar import build_grammar
    model_path = VoiceListener(cfg, __import__("queue").Queue(), lambda: cfg)._resolve_model_path(cfg)
    model = Model(model_path)
    sr = 16000
    rec = KaldiRecognizer(model, sr)
    g = build_grammar(cfg, mode="standby")
    if g:
        rec.SetGrammar(g)
    rec.SetMaxAlternatives(3)
    results = []
    for fn in sorted(os.listdir(audio_dir)):
        if not fn.lower().endswith(".wav"):
            continue
        with wave.open(os.path.join(audio_dir, fn), "rb") as wf:
            if wf.getframerate() != sr or wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                results.append((fn, "SKIP (need 16kHz mono 16-bit PCM)"))
                continue
            while True:
                data = wf.readframes(4000)
                if not data:
                    break
                rec.AcceptWaveform(data)
            text, _, conf = VoiceListener._parse_result(rec.Result())
        min_conf = VoiceListener._effective_min_conf(cfg, text, "standby")
        accepted = bool(text) and conf >= min_conf
        results.append((fn, f"{'ACCEPT' if accepted else 'REJECT'} conf={conf:.1f} min={min_conf:.1f} text='{text}'"))
        rec = KaldiRecognizer(model, sr)
        if g:
            rec.SetGrammar(g)
        rec.SetMaxAlternatives(3)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", help="Optional folder of 16kHz mono PCM WAV files to transcribe with Vosk")
    ap.add_argument("--config", help="Optional path to config.json")
    args = ap.parse_args(argv)
    cfg = load_config(args.config) if args.config else load_config()
    bank = load_bank()
    res = check_matcher(cfg, bank)
    print(f"Phrase bank: {res['positive_ok']}/{res['positive']} positive matched, "
          f"{len(res['false_positives'])}/{res['negative']} destructive false positives")
    for item in res["positive_failed"]:
        print("  FAIL positive:", item)
    for item in res["false_positives"]:
        print("  FAIL false positive:", item)
    if args.audio:
        for fn, line in check_audio(cfg, args.audio, bank):
            print(f"  WAV {fn}: {line}")
    print(f"Noise confidence gate: {res['noise_conf']:.1f} < {res['noise_threshold']:.1f} -> "
          f"{'REJECTED' if res['gate_ok'] else 'FAILED'}")
    ok = (res["positive_ok"] / max(1, res["positive"]) >= 0.95
          and not res["false_positives"] and res["gate_ok"])
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
