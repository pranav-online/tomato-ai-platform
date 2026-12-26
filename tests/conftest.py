"""Starts the whole platform (fake providers, all services, workers) against a throwaway database."""
import asyncio
import os
import subprocess
import sys
import time

import asyncpg
import httpx2 as httpx
import pytest
import redis

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PG = os.getenv("TEST_PG", "postgresql://tomato:tomato@localhost:5432")
PORT, MOCK = 8100, 9101
BASE, MOCK_URL = f"http://127.0.0.1:{PORT}", f"http://127.0.0.1:{MOCK}"
ENV = {**os.environ, "DATABASE_URL": f"{PG}/tomato_test", "REDIS_URL": os.getenv("TEST_REDIS", "redis://localhost:6379/9"),
       "MOCK_PROVIDERS": "1", "MOCK_URL": MOCK_URL, "GATEWAY_URL": BASE, "ENABLE_EVAL_HOOKS": "1", "EVAL_TEAMS_PER_HOUR": "100000",
       "ADMIN_TOKEN": "admin", "VIEWER_TOKEN": "viewer", "AGENT_API_KEY": "tmt_test_agent", "EVAL_API_KEY": "tmt_test_evals",
       "BREAKER_COOLDOWN_S": "2", "PROVIDER_FIRST_TOKEN_TIMEOUT_S": "1.5", "REQUEST_DEADLINE_S": "5", "GEMINI_API_KEY": "", "GROQ_API_KEY": ""}
os.environ.update({k: ENV[k] for k in ("DATABASE_URL", "REDIS_URL", "MOCK_PROVIDERS", "MOCK_URL")})


@pytest.fixture(scope="session", autouse=True)
def stack():
    async def fresh():
        c = await asyncpg.connect(f"{PG}/postgres")
        await c.execute("DROP DATABASE IF EXISTS tomato_test WITH (FORCE)")
        await c.execute("CREATE DATABASE tomato_test")
        await c.close()
    asyncio.run(fresh())
    redis.from_url(ENV["REDIS_URL"]).flushdb()
    run = lambda *a: subprocess.Popen([sys.executable, "-m", *a], cwd=ROOT, env=ENV)
    subprocess.run([sys.executable, "-m", "tomato.seed"], cwd=ROOT, env=ENV, check=True)
    procs = [run("uvicorn", "tomato.mock_llm:app", "--port", str(MOCK), "--no-access-log"),
             run("uvicorn", "tomato.allinone:app", "--port", str(PORT), "--no-access-log"), run("tomato.workers.all")]
    for _ in range(100):
        try:
            if httpx.get(BASE + "/healthz").status_code == 200 and httpx.get(MOCK_URL + "/_log").status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    else:
        raise RuntimeError("the stack did not start")
    yield
    procs[0].kill()     # it may be sleeping inside a simulated timeout
    for p in procs[1:]:
        p.terminate()
    for p in procs:
        p.wait(10)


@pytest.fixture(autouse=True)
def clean_providers():
    httpx.post(MOCK_URL + "/_reset")
    r = redis.from_url(ENV["REDIS_URL"])
    for pat in ("breaker:*", "cooldown:*", "route:*"):
        for k in r.scan_iter(pat):
            r.delete(k)
    yield


class Client:
    def __init__(self, key=None, **team):
        self.http = httpx.Client(base_url=BASE, timeout=30)
        self.key = key or self.http.post("/api/eval/team", json=team).json()["api_key"]

    def chat(self, content="hello there", headers=None, **body):
        body.setdefault("model", "auto")
        body.setdefault("messages", [{"role": "user", "content": content}])
        return self.http.post("/v1/chat/completions", json=body, headers={"authorization": f"Bearer {self.key}", **(headers or {})})


@pytest.fixture
def team():
    return lambda **kw: Client(**kw)


@pytest.fixture
def admin():
    return httpx.Client(base_url=BASE + "/admin/api", headers={"authorization": "Bearer admin"}, timeout=30)


@pytest.fixture
def mock():
    class M:
        def set(self, name, **kw):
            httpx.post(f"{MOCK_URL}/_control/{name}", json=kw)

        def log(self):
            return httpx.get(MOCK_URL + "/_log").json()
    return M()


@pytest.fixture
def trace(admin):
    def get(resp_or_id):
        tid = resp_or_id if isinstance(resp_or_id, str) else resp_or_id.headers["x-tomato-trace-id"]
        for _ in range(60):
            r = admin.get(f"/traces/{tid}")
            if r.status_code == 200:
                return r.json()
            time.sleep(0.1)
        raise AssertionError(f"trace {tid} never arrived")
    return get
