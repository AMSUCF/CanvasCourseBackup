"""Build the download page into an output folder.

    python site/build_site.py OUTPUT_DIR [RELEASE_JSON]

RELEASE_JSON is the output of `gh api repos/OWNER/REPO/releases/latest` (or "{}" when
there is no release yet). Token-request settings come from canvas_backup/__init__.py so
the page and the app always say the same thing.
"""

import ast
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAC_ASSET = "CanvasCourseBackup-Mac.zip"
WIN_ASSET = "CanvasCourseBackup-Windows.exe"


def app_settings():
    tree = ast.parse((ROOT / "canvas_backup" / "__init__.py").read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    try:
                        out[target.id] = ast.literal_eval(node.value)
                    except ValueError:
                        pass
    return out


def main():
    out_dir = Path(sys.argv[1])
    release = {}
    if len(sys.argv) > 2 and Path(sys.argv[2]).exists():
        try:
            release = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            release = {}
    assets = {a.get("name"): a for a in release.get("assets", []) if isinstance(a, dict)}
    settings = app_settings()

    data = {
        "repo": os.environ.get("GITHUB_REPOSITORY", "AMSUCF/CanvasCourseBackup"),
        "app_version": settings.get("VERSION"),
        "release": None,
        "token_request": {
            "url": settings.get("TOKEN_REQUEST_URL"),
            "note": settings.get("TOKEN_REQUEST_NOTE"),
            "text": settings.get("TOKEN_REQUEST_TEXT"),
        },
    }
    if release.get("tag_name") and (MAC_ASSET in assets or WIN_ASSET in assets):
        mac, win = assets.get(MAC_ASSET, {}), assets.get(WIN_ASSET, {})
        data["release"] = {
            "tag": release.get("tag_name"),
            "published": release.get("published_at"),
            "url": release.get("html_url"),
            "mac": mac.get("browser_download_url"),
            "mac_size": mac.get("size"),
            "windows": win.get("browser_download_url"),
            "windows_size": win.get("size"),
        }

    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "index.html").write_text(html.replace("__SITE_DATA__", blob), encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Built {out_dir / 'index.html'} (release: {data['release']['tag'] if data['release'] else 'none yet'})")


if __name__ == "__main__":
    main()
