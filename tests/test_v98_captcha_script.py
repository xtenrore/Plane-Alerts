"""9.8.1: Cloudflare's ready() throws when its script was added by code, which is how the page adds it."""
from pathlib import Path


def test_only_googles_script_is_waited_for():
    text = (Path(__file__).resolve().parent.parent / "frontend/src/ui/Captcha.tsx").read_text(encoding="utf-8")
    assert text.count(".ready(") == 1 and 'k === "second" && s.ready) s.ready(done)' in text
