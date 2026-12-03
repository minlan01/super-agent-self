# ruff: noqa
"""Controlled uvicorn reproduction: dump main-thread stack during the block."""
import faulthandler
import os
import pathlib
import sys
import threading
import time

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))
os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///" + os.path.join(os.environ["ZCODE_DATA_DIR"], "agent_platform.db"),
)
ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import httpx


def main() -> None:
    from apps.api_server.main import app

    import uvicorn
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def noop_lifespan(_app):
        yield

    app.router.lifespan_context = noop_lifespan

    # bisect step 1: add the static serving start_web has
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    FRONTEND = ROOT.parent.parent / "web-test" / "frontend"
    app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

    @app.get("/tauri-shim.js", include_in_schema=False)
    async def shim():
        return FileResponse(FRONTEND / "tauri-shim.js", media_type="application/javascript")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(FRONTEND / "index.html")

    cfg = uvicorn.Config(app, host="127.0.0.1", port=8799, log_level="info")
    server = uvicorn.Server(cfg)

    def trigger() -> None:
        time.sleep(1.5)
        try:
            token = httpx.post("http://127.0.0.1:8799/api/v1/auth/login", json={
                "username": "smoketest2", "password": "smoke-test-123",
            }, timeout=15).json()["data"]["token"]
            # LLM-triggering request on its own thread
            def llm_call():
                try:
                    with httpx.Client(base_url="http://127.0.0.1:8799", timeout=60) as lc:
                        with lc.stream("POST", "/api/v1/chat/stream",
                                       headers={"Authorization": f"Bearer {token}"},
                                       json={"message": "say hi", "user_id": "smoketest2",
                                             "edition": "personal", "provider": "deepseek"}) as r:
                            for _ in r.iter_text():
                                pass
                except Exception as e:
                    print("llm_call err:", e, flush=True)
            threading.Thread(target=llm_call, daemon=True).start()
        except Exception as e:
            print("trigger err:", e, flush=True)

        time.sleep(1.0)  # now inside the classify LLM window
        t0 = time.time()
        try:
            r = httpx.get("http://127.0.0.1:8799/tauri-shim.js", timeout=10)
            print(f"STATIC DURING LLM: {r.status_code} in {time.time()-t0:.2f}s", flush=True)
        except Exception as e:
            print(f"static err {type(e).__name__}", flush=True)
        # if blocked, dump stacks to see the culprit
        if time.time() - t0 > 1.0:
            faulthandler.dump_traceback(file=sys.stdout)

    threading.Thread(target=trigger, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
