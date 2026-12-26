"""Every service on one port, for hosts that give you a single container.

Gateway, control plane and agent share one web process; the workers run in a second process.
docker-compose.yml runs them as separate services, which is the shape to use for real traffic.
"""
import asyncio
import os
import signal
import subprocess
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .agent import app as agent
from .agent import shop
from .control import app as control
from .gateway import app as gateway


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with gateway.lifespan(app), control.mcp_running():
        await shop.ensure_fresh()
        yield
        await agent.aclose()


app = FastAPI(title="Tomato AI Platform", lifespan=lifespan)
app.include_router(gateway.router)
app.include_router(agent.router)
gateway.install_errors(app)
control.attach(app)


def main():
    port = os.getenv("PORT", "8000")
    # In one container the agent and evals reach the gateway on localhost.
    os.environ.setdefault("GATEWAY_URL", f"http://127.0.0.1:{port}")
    env = os.environ
    subprocess.run([sys.executable, "-m", "tomato.seed"], check=True, env=env)
    procs = [subprocess.Popen([sys.executable, "-m", "tomato.workers.all"], env=env),
             subprocess.Popen([sys.executable, "-m", "uvicorn", "tomato.allinone:app", "--host", "0.0.0.0", "--port", port,
                               "--no-access-log", "--proxy-headers"], env=env)]
    if env.get("MOCK_PROVIDERS") == "1" and "MOCK_URL" not in env:
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "tomato.mock_llm:app", "--port", "9001", "--no-access-log"], env=env))

    def stop(*_):
        for p in procs:
            if p.poll() is None:
                p.terminate()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    async def watch():
        # If any part dies, stop everything so the host restarts the container.
        while all(p.poll() is None for p in procs):
            await asyncio.sleep(1)
    asyncio.run(watch())
    stop()
    for p in procs:
        p.wait(15)
    sys.exit(max((p.returncode or 0) for p in procs) and 1)


if __name__ == "__main__":
    main()
