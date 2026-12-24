"""Vosk grammar generation (JSON array of phrases) for v2.0.

Vosk's offline KaldiRecognizer.SetGrammar expects a JSON array of strings, e.g.
'["shutdown my pc", "jarvis", "cancel shutdown"]'. Restricting the vocabulary to
wake words and configured commands massively improves small-model accuracy.
"""

import json
import re

MAX_GRAMMAR_PHRASES = 500

CONTRACTIONS = {
    "it's": "it is", "i'm": "i am", "don't": "do not", "can't": "can not",
    "won't": "will not", "let's": "let us", "you're": "you are", "that's": "that is",
    "unmute": "un mute",
}


def _clean(s: str) -> str:
    s = (s or "").lower().strip()
    for k, v in CONTRACTIONS.items():
        s = re.sub(rf"\b{re.escape(k)}\b", v, s)
    s = re.sub(r"[^\w\s']", " ", s)
    s = re.sub(r"(\w)'(\w)", r"\1\2", s)
    s = s.replace("'", " ")
    return " ".join(s.split())


def _phrase_variants(phrase: str, include_fillers: bool = True) -> list[str]:
    """Generate common spoken variants of a phrase for grammar coverage."""
    p = _clean(phrase)
    if not p:
        return []
    out = {p}
    # alternate common command wording
    subs = [
        (r"\bshut down\b", "shutdown"),
        (r"\bshutdown\b", "shut down"),
        (r"\bturn off\b", "shut down"),
        (r"\bpower off\b", "shut down"),
        (r"\breboot\b", "restart"),
        (r"\bpc\b", "computer"),
        (r"\bcomputer\b", "pc"),
        (r"\bvolume\b", "sound"),
    ]
    for pat, repl in subs:
        v = re.sub(pat, repl, p)
        if v != p:
            out.add(v)
    if include_fillers:
        for prefix in ("please ", "hey ", "okay ", "ok ", "now "):
            if not p.startswith(prefix.strip()):
                out.add(prefix + p)
        for suffix in (" please", " now"):
            out.add(p + suffix)
        # "the"/"my" filler variants
        out.add(re.sub(r"\bmy\b", "the", p))
        out.add(re.sub(r"\bthe\b", "my", p))
    return [v for v in out if v]


def wake_word_phrases(wake_word: str, aliases: list[str] = None) -> list[str]:
    base = []
    for w in [wake_word] + list(aliases or []):
        raw = (w or "").lower().strip()
        cleaned = _clean(w)
        if not cleaned and not raw:
            continue
        # include both raw and cleaned forms (raw helps matching/display; cleaned is used by grammar)
        for form in (raw, cleaned):
            if form:
                base.append(form)
        for prefix in ("hey ", "okay ", "ok ", "yo ", "hi "):
            if cleaned:
                base.append(prefix + cleaned)
            if raw and raw != cleaned:
                base.append(prefix + raw)
        # small-model tolerance: "it is me" <-> "its me" and common mishears
        if " is " in cleaned:
            base.append(cleaned.replace(" is ", "s "))
            base.append(cleaned.replace(" is ", " iz "))
        if cleaned.startswith("its "):
            base.append("it is " + cleaned[4:])
        if cleaned:
            base.append(cleaned.replace(" me", " me now"))
    # dedupe preserving order
    seen = set()
    out = []
    for p in base:
        p = (p or "").strip().lower()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def cancel_phrases(commands: list[dict]) -> list[str]:
    out = set()
    for cmd in commands or []:
        if (cmd.get("action") or "").lower() == "abort_shutdown":
            for p in cmd.get("phrases", []):
                out.add(_clean(p))
    out.update(["cancel shutdown", "abort shutdown", "cancel", "abort", "never mind"])
    return sorted(out)


def build_grammar(cfg: dict, mode: str = "standby") -> str | None:
    """
    Return a JSON grammar string for Vosk, or None if grammar mode is disabled.
    mode = 'standby' (wake word + cancel) or 'command' (all command phrases).
    """
    if not cfg.get("grammar_enabled", True):
        return None

    commands = [c for c in cfg.get("commands", []) if c.get("enabled", True)]
    phrases: list[str] = []
    seen: set[str] = set()

    def add_many(items):
        for item in items:
            p = _clean(item)
            if p and p not in seen and len(seen) < MAX_GRAMMAR_PHRASES:
                seen.add(p)
                phrases.append(p)

    wake = cfg.get("wake_word", "it's me")
    aliases = cfg.get("wake_word_aliases", [])

    if mode == "standby":
        if cfg.get("wake_word_enabled", True):
            add_many(wake_word_phrases(wake, aliases))
        add_many(cancel_phrases(commands))
        add_many(["new command", "create command", "teach new command"])
        # Always include base command phrases so one-shot "wake word + command" works
        for cmd in commands:
            for p in cmd.get("phrases", []):
                add_many(_phrase_variants(p, include_fillers=False))
    else:  # command window
        add_many(wake_word_phrases(wake, aliases))
        add_many(cancel_phrases(commands))
        for cmd in commands:
            for p in cmd.get("phrases", []):
                add_many(_phrase_variants(p, include_fillers=True))
        # generic short fallbacks recognised by fuzzy matcher
        add_many(["shutdown", "shut down", "restart", "reboot", "sleep", "lock", "mute", "unmute", "log off", "yes", "no", "confirm"])

    if not phrases:
        return None
    return json.dumps(phrases)


def grammar_signature(cfg: dict) -> str:
    """Compact signature of all grammar-affecting settings (for in-place hot reload)."""
    import hashlib
    relevant = {
        "grammar_enabled": bool(cfg.get("grammar_enabled", True)),
        "wake_word": cfg.get("wake_word", ""),
        "wake_word_enabled": bool(cfg.get("wake_word_enabled", True)),
        "wake_word_aliases": cfg.get("wake_word_aliases", []),
        "max_alternatives": cfg.get("max_alternatives", 3),
        "commands": [
            {k: c.get(k) for k in ("label", "action", "phrases", "enabled", "safety")}
            for c in cfg.get("commands", [])
        ],
    }
    raw = json.dumps(relevant, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()
