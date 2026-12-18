"""Keep the digest page under its 256 MiB file limit by moving old audio to Dropbox.

The page (a claude.ai Artifact) can hold at most 256 MiB of files. Brief MP3s and
full-article MP3s fill it in a few months, after which new audio cannot be published.
Adam's rule (2026-12-18), for audio older than KEEP_DAYS (default 30):
- Brief MP3s are simply removed from the page (no Dropbox copy). The brief keeps its text,
  links and votes; the page shows "Audio removed after 30 days" where the player was.
- Full-article MP3s of saved articles are removed from the page too. Their text, PDF and
  audio stay in the article's Dropbox share folder (share.py), so the page links there
  instead ("Listen in Dropbox"). Only an article with no share folder gets its MP3 copied
  to Dropbox /Claude/AI Digest Archive/page-audio/ first (copy checked by size).
Old briefs that already point at an archived copy keep that link.

Usage:
  python3 archive_audio.py plan INDEX_JSON [KEEP_DAYS]
      Prints JSON {"briefs": [...]}: the page paths of the brief JSONs to read (briefs older
      than KEEP_DAYS that still have audio on the page, plus saved-article briefs whose
      full-article audio may be old). Read them into one folder (Artifact read with
      out_dir), then run "files".
  python3 archive_audio.py files DIR [KEEP_DAYS]
      DIR holds those briefs (DIR/briefs/...). Prints JSON {"read": [...]}: the page paths of
      the full-article JSONs (and any MP3 that needs a Dropbox copy) to read into DIR.
  python3 archive_audio.py run DIR [KEEP_DAYS]
      Uploads every old MP3 in DIR to Dropbox, checks it, links it, edits the JSONs in DIR,
      and prints (last line) the Artifact "files" map: each edited JSON at its page path
      and each archived MP3 set to null. Publish exactly that map. An MP3 whose upload or
      check fails is left on the page and its JSON is not changed.

Needs DROPBOX_APP_KEY / _SECRET / _REFRESH_TOKEN (files.content.write, sharing.write).
"""
import json
import os
import sys
from datetime import date, timedelta

import requests

from saved import VERIFY, token
from share import public_link, upload

ARCHIVE = "/Claude/AI Digest Archive/page-audio"


def cutoff(keep_days):
    return (date.today() - timedelta(days=keep_days)).isoformat()


def bid(e):
    return e.get("id") or e["date"]


def load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)


def cmd_plan(index_path, keep):
    cut = cutoff(keep)
    # Every brief older than the cutoff (small JSONs; ones already archived are skipped later).
    out = [f"briefs/{bid(e)}.json" for e in load(index_path) if e.get("date", "") < cut]
    print(json.dumps({"briefs": sorted(set(out))}))


def old_briefs(d, keep):
    cut = cutoff(keep)
    bdir = os.path.join(d, "briefs")
    for name in sorted(os.listdir(bdir)):
        if name.endswith(".json") and name != "index.json":
            b = load(os.path.join(bdir, name))
            if b.get("date", "") < cut:
                yield name, b


def cmd_files(d, keep):
    need = []
    for _, b in old_briefs(d, keep):
        for it in b.get("items", []):
            full = it.get("full") or {}
            if full.get("src") and not full.get("archived"):
                need.append(full["src"])  # briefs/full/<key>.json; its versions name the MP3s
    print(json.dumps({"read": sorted(set(need))}))


def remote_size(tok, path):
    r = requests.post("https://api.dropboxapi.com/2/files/get_metadata", timeout=30, verify=VERIFY,
                      headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                      json={"path": path})
    return r.json().get("size") if r.ok else None


def archive_one(tok, d, page_path, done):
    """Upload DIR/page_path to Dropbox, check it, return its public link (or None)."""
    if page_path in done:
        return done[page_path]
    local = os.path.join(d, page_path)
    if not os.path.exists(local):
        print(f"skip {page_path}: not read into {d} (already gone from the page?)")
        done[page_path] = None
        return None
    remote = f"{ARCHIVE}/{os.path.basename(page_path)}"
    size = os.path.getsize(local)
    try:
        with open(local, "rb") as fh:
            upload(tok, fh.read(), remote)
        got = remote_size(tok, remote)
        if got != size:
            raise RuntimeError(f"size check failed ({got} in Dropbox vs {size} here)")
        link = public_link(tok, remote)
    except Exception as e:
        print(f"KEEP {page_path}: {str(e)[:200]}")
        done[page_path] = None
        return None
    print(f"archived {page_path} -> {remote} ({size:,} bytes)")
    done[page_path] = link
    return link


def cmd_run(d, keep):
    tok = None
    done, files, freed = {}, {}, 0
    for name, b in old_briefs(d, keep):
        changed = False
        a = b.get("audio") or {}
        if a.get("src") and not a.get("archived") and not a.get("removed"):
            a["removed"] = date.today().isoformat()
            done[a["src"]] = "removed"
            changed = True
        for it in b.get("items", []):
            full = it.get("full") or {}
            if not full.get("src") or full.get("archived"):
                continue
            fpath = os.path.join(d, full["src"])
            if not os.path.exists(fpath):
                continue
            doc = load(fpath)
            ok = True
            for v in doc.get("versions", []):
                if v.get("src") and not v.get("archived"):
                    if full.get("share"):
                        v["archived"] = full["share"]  # the share folder has this MP3, text and PDF
                        done[v["src"]] = full["share"]
                        continue
                    tok = tok or token()
                    link = archive_one(tok, d, v["src"], done)
                    if link:
                        v["archived"] = link
                    else:
                        ok = False
            if ok:
                save(fpath, doc)
                files[full["src"]] = fpath
                full["archived"] = True
                for v in full.get("versions", []):
                    v["archived"] = True
                changed = True
        if changed:
            path = os.path.join(d, "briefs", name)
            save(path, b)
            files[f"briefs/{name}"] = path
    for page_path, link in done.items():
        if link:
            files[page_path] = None
            local = os.path.join(d, page_path)
            freed += os.path.getsize(local) if os.path.exists(local) else 0
    print(f"removed {sum(1 for l in done.values() if l)} MP3s from the page, about {freed / 1048576:.1f} MiB freed")
    print(json.dumps(files))


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("plan", "files", "run"):
        sys.exit(__doc__)
    k = int(sys.argv[3]) if len(sys.argv) > 3 else 30
    {"plan": cmd_plan, "files": cmd_files, "run": cmd_run}[sys.argv[1]](sys.argv[2], k)
