import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import webbrowser
from pathlib import Path

PORT = 8765
# When frozen into a standalone .exe (PyInstaller), bundled files (index.html)
# live in the temp extraction dir, not next to this script.
ROOT = sys._MEIPASS if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))

# Works for any Claude Code user on any OS: ~/.claude/projects/<project>/memory/*.md
CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)
FIELD_RE = {
    "name": re.compile(r'^\s*name:\s*"?([^"\n]+?)"?\s*$', re.MULTILINE),
    "description": re.compile(r'^\s*description:\s*"?([^"\n]+?)"?\s*$', re.MULTILINE),
    "type": re.compile(r'^\s*type:\s*"?([\w-]+)"?\s*$', re.MULTILINE),
}

STOPWORDS = {
    "rule", "tool", "tools", "client", "project", "my", "open", "q", "ai",
    "agency", "assistant", "paused", "abandoned", "history", "app", "the",
    "core", "os", "fashion", "luxury", "automation", "design", "web", "3d",
}


def split_frontmatter(text):
    m = FRONTMATTER_RE.match(text)
    if not m:
        return "", text
    return m.group(1), m.group(2)


def extract_field(frontmatter, key):
    m = FIELD_RE[key].search(frontmatter)
    return m.group(1).strip() if m else ""


ACRONYM_FIX = {"Ai": "AI", "Os": "OS", "Ux": "UX", "Ui": "UI", "Pr": "PR", "Seo": "SEO", "Llm": "LLM"}


def humanize(name, _description):
    # readable names (already have a space) are used as-is; kebab-slugs
    # ("project-adaptiq") get title-cased word by word — more reliable
    # than truncating the description, which cuts off mid-sentence.
    if not name:
        return "Untitled Memory"
    looks_like_slug = ("-" in name or "_" in name) and name == name.lower()
    if not looks_like_slug:
        return name
    words = [w for w in re.split(r"[-_]+", name) if w]
    words = [ACRONYM_FIX.get(w.capitalize(), w.capitalize()) for w in words]
    return " ".join(words)


def keyword_for(title):
    tokens = re.findall(r"\w+", title, re.UNICODE)  # \w is unicode-aware: keeps accented letters intact
    non_stop = [t for t in tokens if t.lower() not in STOPWORDS]
    candidates = [t for t in non_stop if len(t) >= 4]
    if not candidates:
        candidates = [t for t in non_stop if len(t) >= 3]
    if not candidates:
        return ""
    return max(candidates, key=len)


def discover_memories():
    """Scan every Claude Code project's memory/ folder and return a flat,
    de-duplicated list of memory records. Re-run fresh on every request —
    file counts are small (tens, not thousands), so there's no need to cache."""
    records = []
    if not CLAUDE_PROJECTS_DIR.is_dir():
        return records

    for md_path in sorted(CLAUDE_PROJECTS_DIR.glob("*/memory/*.md")):
        if md_path.name == "MEMORY.md":
            continue
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            continue
        frontmatter, body = split_frontmatter(text)
        if not frontmatter:
            continue
        name = extract_field(frontmatter, "name")
        description = extract_field(frontmatter, "description")
        mtype = extract_field(frontmatter, "type") or "project"
        title = humanize(name, description)
        try:
            mtime = md_path.stat().st_mtime
        except OSError:
            mtime = time.time()

        record_id = f"{md_path.parent.parent.name}/{md_path.name}"
        records.append({
            "id": record_id,
            "path": str(md_path),
            "file": md_path.name,
            "title": title,
            "type": mtype,
            "body": body.strip(),
            "mtime": mtime,
            "daysAgo": round((time.time() - mtime) / 86400, 1),
        })

    # cheap relationship inference: does memory A's body mention memory B's
    # keyword (e.g. "APEX", "BidRadar")? generalizes to any user's notes,
    # no manual curation required.
    keywords = [(r["id"], keyword_for(r["title"])) for r in records]
    for r in records:
        links = []
        body_lower = r["body"].lower()
        for other_id, kw in keywords:
            if other_id == r["id"] or not kw or len(kw) < 4:
                continue
            if kw.lower() in body_lower:
                links.append(other_id)
        r["links"] = links

    return records


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/memories":
            return self._json({"memories": discover_memories()})
        return super().do_GET()

    def do_POST(self):
        if self.path == "/api/memory/save":
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                return self._json({"error": "bad json"}, 400)

            target_id = payload.get("id", "")
            new_body = payload.get("body", "")

            # only ever write to a path we just discovered ourselves —
            # an id that isn't a real, currently-scanned memory file is
            # rejected outright (no user-controlled path ever reaches disk).
            match = next((r for r in discover_memories() if r["id"] == target_id), None)
            if not match:
                return self._json({"error": "unknown memory id"}, 404)

            fpath = Path(match["path"])
            text = fpath.read_text(encoding="utf-8")
            frontmatter, _old_body = split_frontmatter(text)
            if not frontmatter:
                return self._json({"error": "no frontmatter, refusing to overwrite"}, 500)

            # safety net: keep a timestamped copy of the pre-edit file before
            # every overwrite, since this endpoint writes directly to real
            # memory with no other undo path.
            backup_dir = fpath.parent / ".backups"
            backup_dir.mkdir(exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            (backup_dir / f"{fpath.stem}__{stamp}.md.bak").write_text(text, encoding="utf-8")

            fpath.write_text(f"---\n{frontmatter}\n---\n{new_body.strip()}\n", encoding="utf-8")
            return self._json({"ok": True, "backup": str(backup_dir / f'{fpath.stem}__{stamp}.md.bak')})
        return self._json({"error": "not found"}, 404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()


def main():
    httpd = None
    port = PORT
    for attempt in range(10):
        try:
            httpd = socketserver.TCPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            port += 1
    if httpd is None:
        print(f"Could not find a free port near {PORT}. Close other apps and try again.")
        return

    with httpd:
        url = f"http://127.0.0.1:{port}/index.html"
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        print(f"Particle Brain server running at {url}")
        print(f"Scanning: {CLAUDE_PROJECTS_DIR}")
        print("Press Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # the packaged app runs windowless (no console), so a crash here
        # would otherwise vanish silently — write it next to the exe instead.
        import traceback
        log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else ROOT
        try:
            with open(os.path.join(log_dir, "particlebrain_error.log"), "w", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except OSError:
            pass
        raise
