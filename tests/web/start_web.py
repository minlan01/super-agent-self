"""Web test server — runs sidecar + frontend without Nuitka/Tauri.

Usage: python start_web.py
Opens http://localhost:8765 in browser.
"""

from __future__ import annotations

import os
import sys
import webbrowser
from pathlib import Path

# Set desktop profile BEFORE importing the app
os.environ["ZCODE_API_PROFILE"] = "desktop"
os.environ["ZCODE_DATA_DIR"] = os.path.join(
    os.environ.get("LOCALAPPDATA", "."), "zcode"
)
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    os.environ["ZCODE_DATA_DIR"], "agent_platform.db"
)

# ALWAYS read API key from apikey.txt (guaranteed to work)
_key_file = Path(__file__).parent / "apikey.txt"
if _key_file.exists():
    _key = _key_file.read_text().strip()
    if _key:
        os.environ["DEEPSEEK_API_KEY"] = _key
        print(f"  [boot] DEEPSEEK_API_KEY loaded: {_key[:8]}...")
else:
    print("  [boot] WARNING: apikey.txt not found!")

# Read API key from apikey.txt if present, or from Windows user env
if not os.environ.get("DEEPSEEK_API_KEY"):
    _key_file = Path(__file__).parent / "apikey.txt"
    if _key_file.exists():
        key = _key_file.read_text().strip()
        if key:
            os.environ["DEEPSEEK_API_KEY"] = key
            print(f"  [env] DEEPSEEK_API_KEY from file: {key[:8]}...")
    else:
        import subprocess

        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "[Environment]::GetEnvironmentVariable('DEEPSEEK_API_KEY','User')"],
                capture_output=True, text=True, timeout=10,
            )
            key = result.stdout.strip()
            if key:
                os.environ["DEEPSEEK_API_KEY"] = key
                # Save for next time
                _key_file.write_text(key)
                print(f"  [env] DEEPSEEK_API_KEY from Windows env: {key[:8]}...")
        except Exception as e:
            print(f"  [env] Failed to read API key: {e}")

# Add project root to path AND change working directory (for relative configs)
ROOT = Path(__file__).parent.parent / "services" / "control-core"
sys.path.insert(0, str(ROOT))
os.chdir(str(ROOT))  # Provider router reads configs/models.yaml relative to cwd

# Ensure data dir exists
Path(os.environ["ZCODE_DATA_DIR"]).mkdir(parents=True, exist_ok=True)

# Deploy skills: copy from source to data directory so SkillLoader finds them
import shutil as _shutil

_src_skills = ROOT / "skills"
_dst_skills = Path(os.environ["ZCODE_DATA_DIR"]) / "skills"
if _src_skills.exists() and _src_skills.resolve() != _dst_skills.resolve():
    if _dst_skills.exists():
        _shutil.rmtree(str(_dst_skills))
    _shutil.copytree(str(_src_skills), str(_dst_skills))
    _n = len(list(_dst_skills.rglob("SKILL.md")))
    print(f"  [boot] {_n} skills deployed to data directory")

FRONTEND = Path(__file__).resolve().parent / "frontend"


def main():
    import uvicorn
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    # Import the desktop API app (all routes at /api/v1/*)
    from apps.api_server.main import app

    # Add static file serving to the existing app
    app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

    @app.get("/tauri-shim.js", include_in_schema=False)
    async def shim():
        return FileResponse(FRONTEND / "tauri-shim.js", media_type="application/javascript")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(FRONTEND / "index.html")

    port = 8765

    # Disable lifespan (avoids Redis/migration startup requirements)
    # by replacing the router's lifespan with a no-op
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def noop_lifespan(app):
        yield

    app.router.lifespan_context = noop_lifespan

    print(f"\n  ┌─────────────────────────────────────┐")
    print(f"  │  SuperSelf Agent Web Test           │")
    print(f"  │  http://localhost:{port}             │")
    print(f"  │  API: /api/v1/*                     │")
    print(f"  │  Ctrl+C to stop                     │")
    print(f"  └─────────────────────────────────────┘\n")

    webbrowser.open(f"http://localhost:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
