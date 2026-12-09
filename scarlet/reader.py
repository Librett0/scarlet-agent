"""reader.py URL [max_chars] - one web page as clean text, for the local Qwen harness (tools.read_page).

Runs in ~/.local/share/scarlet/venvs/reader (trafilatura) as a short-lived process, so its memory is returned at once.
1. HTTP GET (browser-like headers, 12 s, at most 6 MB, HTML or plain text only);
2. trafilatura -> Markdown (tables kept, boilerplate dropped);
3. when that leaves almost nothing (a page built by JavaScript), Lightpanda renders the page and step 2 runs on
   its DOM.
Prints one JSON object: {"url", "title", "text", "via"} or {"error"}.
"""
import json
import subprocess
import sys
import urllib.error
import urllib.request

import trafilatura

LIGHTPANDA = __import__("os").path.expanduser("~/.local/opt/lightpanda/lightpanda")
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
           "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5", "Accept-Language": "ru,en;q=0.8"}
LIMIT = 6 * 1024 * 1024


def fetch(url):
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=12) as response:
        kind = (response.headers.get("Content-Type") or "").lower()
        if kind and not any(k in kind for k in ("html", "text/plain", "xml", "json")):
            raise ValueError(f"not a web page ({kind.split(';')[0]}); only HTML and text can be read")
        raw = response.read(LIMIT + 1)
        charset = response.headers.get_content_charset() or "utf-8"
        return response.geturl(), raw[:LIMIT].decode(charset, errors="replace"), kind


def extract(html, url):
    text = trafilatura.extract(html, url=url, output_format="markdown", include_tables=True, include_links=False,
                               include_comments=False, favor_recall=True) or ""
    meta = trafilatura.extract_metadata(html, default_url=url)
    return (meta.title if meta and meta.title else ""), text.strip()


def render(url):
    out = subprocess.run([LIGHTPANDA, "fetch", "--dump", "html", "--dump-max-bytes", str(LIMIT), url],
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError("the browser could not render the page")
    return out.stdout


def main():
    url = sys.argv[1]
    try:
        final, body, kind = fetch(url)
        if "html" not in kind and "<html" not in body[:2000].lower():
            print(json.dumps({"url": final, "title": "", "text": body, "via": "http"}, ensure_ascii=False))
            return
        title, text = extract(body, final)
        via = "http"
        if len(text) < 500:
            try:
                title2, text2 = extract(render(final), final)
                if len(text2) > len(text):
                    title, text, via = title2 or title, text2, "lightpanda"
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass
        print(json.dumps({"url": final, "title": title, "text": text or "(no readable text on this page)", "via": via}, ensure_ascii=False))
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as error:
        print(json.dumps({"error": f"{type(error).__name__}: {error}"[:300]}))


if __name__ == "__main__":
    main()
