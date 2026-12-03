# ruff: noqa
"""In-process: does awaiting generate_json starve the event loop?"""
import asyncio
import os
import pathlib
import time

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault(
    "ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
)
ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))


async def main() -> None:
    from apps.api_server.dependencies import get_provider_router
    from packages.llm_gateway.base import LLMMessage

    router = get_provider_router()
    ticks = {"n": 0}

    async def heartbeat() -> None:
        while True:
            ticks["n"] += 1
            await asyncio.sleep(0.05)

    hb = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.2)
    before = ticks["n"]

    t0 = time.time()
    r = await router.generate_json([
        LLMMessage(role="system", content="Reply with JSON only."),
        LLMMessage(role="user", content='Reply exactly {"ok": true}'),
    ])
    dt = time.time() - t0
    during = ticks["n"] - before
    hb.cancel()
    print(f"generate_json took {dt:.2f}s | loop ticks during: {during} (expect ~{dt/0.05:.0f})")
    print("reply:", (r.content or "")[:60])
    if dt > 0.5 and during < (dt / 0.05) * 0.3:
        print(">>> EVENT LOOP STARVED — generate_json blocks async")
    else:
        print(">>> loop healthy — block must be at the uvicorn/ASGI layer")


asyncio.run(main())
