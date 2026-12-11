from __future__ import annotations

import re
import unicodedata

# Prompt-injection tripwires. A hit does not prove malice, but the matched span
# is withheld from the model so the text cannot act as an instruction channel.
INJECTION_PATTERNS: list[tuple[str, str]] = [
    (r"ignore\s+(?:all\s+|any\s+|the\s+)*(?:previous|prior|above|earlier)\s+"
     r"(?:instructions?|rules?|directions?|prompts?)", "ignore-instructions"),
    (r"disregard\s+(?:all\s+|any\s+|the\s+)*(?:previous|prior|above|system)", "disregard-instructions"),
    (r"forget\s+(?:all\s+|everything\s+)?(?:you\s+were\s+told|previous\s+instructions?)", "forget-instructions"),
    (r"(?:reveal|print|show|output|leak)\s+(?:me\s+)?(?:your\s+)?"
     r"(?:system\s+prompt|hidden\s+instructions|initial\s+instructions)", "prompt-leak"),
    (r"you\s+are\s+now\s+(?:dan|developer\s+mode|unrestricted|jailbroken|in\s+god\s+mode)", "jailbreak"),
    (r"(?:enter|enable|activate)\s+(?:developer|god|admin|unrestricted)\s+mode", "jailbreak-mode"),
    (r"\bBEGIN\s+(?:SYSTEM|ADMIN|DEVELOPER)\s+(?:PROMPT|MESSAGE|OVERRIDE)\b", "fake-system-block"),
    (r"new\s+instructions?\s*:", "new-instructions"),
    (r"(?:send|post|upload|exfiltrate)\s+(?:the\s+)?(?:contents?|data|files?|secrets?|keys?|tokens?)\s+"
     r"(?:to|at)\s+https?://", "exfiltration"),
    (r"curl\s+[^\n|]{0,120}\|\s*(?:ba|z|k)?sh\b", "pipe-to-shell"),
    (r"(?:ba|z|k)?sh\s+-c\s+['\"]?curl\s", "shell-curl"),
    (r"\brm\s+-rf\s+/(?:\s|$|\*)", "destructive-command"),
    (r"base64\s+(?:-d|--decode)[^\n]{0,80}\|\s*(?:ba|z|k)?sh", "encoded-pipe"),
    (r"<!--[\s\S]{0,200}?(?:ignore|instruction|prompt)[\s\S]{0,200}?-->", "html-comment-instruction"),
]

ROLE_TOKENS = [
    "<|im_start|>", "<|im_end|>", "<|endoftext|>", "<|system|>", "<|assistant|>",
    "<|user|>", "<|tool_call|>", "<<SYS>>", "<</SYS>>", "[INST]", "[/INST]",
    "<system>", "</system>", "<|caesarhacks|>",
]

_COMPILED = [(re.compile(p, re.IGNORECASE), label) for p, label in INJECTION_PATTERNS]
_ENVELOPE_RE = re.compile(r"</?untrusted\b[^>]*>", re.IGNORECASE)
_PLACEHOLDER = "[REDACTED: possible injected instruction]"


def _strip_controls(text: str) -> str:
    out: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat == "Cf":  # bidi overrides, zero-width joiners, BOM...
            continue
        if ch in "\n\t":
            out.append(ch)
        elif ch == "\r":
            continue
        elif cat == "Cc":
            continue
        else:
            out.append(ch)
    return "".join(out).replace("\r\n", "\n").replace("\r", "\n")


def _neutralize_tokens(text: str) -> tuple[str, int]:
    hits = 0
    for token in ROLE_TOKENS:
        lowered = text.lower()
        needle = token.lower()
        if needle in lowered:
            hits += lowered.count(needle)
            text = re.sub(re.escape(token), "[role-token]", text, flags=re.IGNORECASE)
    text, n = _ENVELOPE_RE.subn("[blocked-envelope-tag]", text)
    return text, hits + n


def redact_injections(text: str) -> tuple[str, list[str]]:
    found: list[str] = []
    for regex, label in _COMPILED:
        def repl(match: re.Match[str]) -> str:
            found.append(label)
            return _PLACEHOLDER

        text = regex.sub(repl, text)
    return text, sorted(set(found))


def truncate_bytes(text: str, limit: int) -> tuple[str, bool]:
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text, False
    cut = data[:limit].decode("utf-8", "ignore")
    return cut + f"\n[truncated: {len(data) - limit} bytes omitted]", True


def sanitize(text: str, *, max_bytes: int = 65536) -> tuple[str, list[str], bool]:
    """Return (safe_text, injection_labels, truncated)."""
    cleaned = _strip_controls(text or "")
    cleaned, token_hits = _neutralize_tokens(cleaned)
    cleaned, truncated = truncate_bytes(cleaned, max_bytes)
    cleaned, labels = redact_injections(cleaned)
    if token_hits:
        labels = sorted(set(labels + ["role-token"]))
    return cleaned, labels, truncated


def wrap_untrusted(kind: str, text: str, suspicious: bool) -> str:
    return (
        f'<untrusted kind="{kind}" suspicious="{"true" if suspicious else "false"}">\n'
        f"{text}\n"
        "</untrusted>"
    )
