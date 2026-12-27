import re
import sys
from pathlib import Path

PACKER_RE = re.compile(
    r"eval\(function\(p,a,c,k,e,[dr]\)\{.*?\}\(\s*'(?P<p>(?:\\.|[^'\\])*)'\s*,\s*(?P<a>\d+)\s*,\s*(?P<c>\d+)\s*,\s*'(?P<k>(?:\\.|[^'\\])*)'\.split\('\|'\)",
    re.DOTALL,
)

CHARS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def to_base(num: int, base: int) -> str:
    if base <= 1:
        return str(num)
    alphabet = CHARS[:base]
    if num == 0:
        return alphabet[0]
    out = []
    n = num
    while n > 0:
        n, rem = divmod(n, base)
        out.append(alphabet[rem])
    return "".join(reversed(out))


def unescape_js_string(s: str) -> str:
    return bytes(s, "utf-8").decode("unicode_escape", errors="replace")


def unpack_dean_edwards(source: str) -> tuple[str, bool]:
    """Return (unpacked_code, is_complete)."""
    match = PACKER_RE.search(source)
    if not match:
        return source, False

    payload = unescape_js_string(match.group("p"))
    radix = int(match.group("a"))
    count = int(match.group("c"))
    keywords = unescape_js_string(match.group("k")).split("|")

    # Dacă dicționarul e trunchiat, marcăm rezultatul ca incomplet
    is_complete = len(keywords) >= count

    def repl(m: re.Match) -> str:
        token = m.group(0)
        try:
            idx = int(token, radix) if radix <= 36 else _from_custom_base(token, radix)
        except ValueError:
            return token
        if 0 <= idx < len(keywords) and keywords[idx]:
            return keywords[idx]
        return token

    unpacked = re.sub(r"\b\w+\b", repl, payload)
    return unpacked, is_complete


def _from_custom_base(token: str, radix: int) -> int:
    alphabet = CHARS[:radix]
    val = 0
    for ch in token:
        pos = alphabet.find(ch)
        if pos == -1:
            raise ValueError(f"Invalid digit {ch}")
        val = val * radix + pos
    return val


def audit_strings(code: str) -> dict[str, list[str]]:
    patterns = {
        "urls": r"https?://[^\s\"'<>`]+",
        "playlists_subs": r"[^\s\"'<>`]+\.(?:m3u8|mpd|vtt|srt|json)(?:\?[^\s\"'<>`]*)?",
        "sinks_hooks": r"\b(?:postMessage|addEventListener|XMLHttpRequest|fetch|WebSocket|localStorage|sessionStorage|document\.cookie|importScripts)\b",
    }
    findings: dict[str, list[str]] = {}
    for name, pat in patterns.items():
        matches = sorted(set(re.findall(pat, code)))
        findings[name] = matches[:50]
    return findings


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python unpack_omega.py <input.js> [output.js]")
        sys.exit(1)

    in_path = Path(sys.argv[1])
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else in_path.with_suffix(".unpacked.js")

    raw = in_path.read_text(encoding="utf-8", errors="replace")
    unpacked, complete = unpack_dean_edwards(raw)

    try:
        import jsbeautifier  # type: ignore

        unpacked = jsbeautifier.beautify(unpacked)
    except ImportError:
        pass

    out_path.write_text(unpacked, encoding="utf-8")

    print(f"Saved: {out_path} | complete_dict={complete}")
    report = audit_strings(unpacked)
    for k, vals in report.items():
        print(f"\n[{k}] ({len(vals)})")
        for v in vals[:15]:
            print("  -", v)


if __name__ == "__main__":
    main()