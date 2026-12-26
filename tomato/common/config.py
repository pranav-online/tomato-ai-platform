"""Settings from the environment, plus the provider and model catalogue."""
import os
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _bool(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    def __init__(self):
        e = os.getenv
        self.database_url = e("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato")
        self.redis_url = e("REDIS_URL", "redis://localhost:6379/0")
        self.admin_token = e("ADMIN_TOKEN", "")
        self.viewer_token = e("VIEWER_TOKEN", "")
        self.agent_api_key = e("AGENT_API_KEY", "")
        self.eval_api_key = e("EVAL_API_KEY", "")
        self.gateway_url = e("GATEWAY_URL", "http://localhost:8000").rstrip("/")
        self.eval_hooks = _bool("ENABLE_EVAL_HOOKS")
        self.eval_default_budget_inr = float(e("EVAL_DEFAULT_BUDGET_INR", "25"))
        self.eval_default_rpm = int(e("EVAL_DEFAULT_RPM", "300"))
        self.eval_teams_per_hour = int(e("EVAL_TEAMS_PER_HOUR", "300"))
        self.chaos_enabled = _bool("ENABLE_CHAOS", "1")
        self.mock_providers = _bool("MOCK_PROVIDERS")
        self.usd_inr = float(e("USD_INR", "92.3"))
        self.model_dir = e("EMBED_MODEL_DIR", str(ROOT / ".models" / "minilm"))
        self.connect_timeout = float(e("PROVIDER_CONNECT_TIMEOUT_S", "4"))
        self.first_token_timeout = float(e("PROVIDER_FIRST_TOKEN_TIMEOUT_S", "20"))
        self.idle_timeout = float(e("PROVIDER_IDLE_TIMEOUT_S", "30"))
        self.request_deadline = float(e("REQUEST_DEADLINE_S", "90"))
        self.breaker_failures = int(e("BREAKER_FAILURES", "5"))
        self.breaker_window = float(e("BREAKER_WINDOW_S", "30"))
        self.breaker_cooldown = float(e("BREAKER_COOLDOWN_S", "15"))
        self.cache_timeout = float(e("CACHE_LOOKUP_TIMEOUT_MS", "250")) / 1000
        self.db_pool = int(e("DB_POOL_SIZE", "8"))


settings = Settings()


@dataclass(frozen=True)
class Model:
    name: str
    provider: str
    upstream: str
    base_url: str
    api_key: str
    price_in: float
    price_out: float
    quality: float
    latency_ms: float
    caps: frozenset
    defaults: dict = field(default_factory=dict, hash=False)
    price_changes: tuple = ()
    reasoning_headroom: int = 0
    thought_signatures: bool = False

    def prices(self) -> tuple[float, float]:
        p = (self.price_in, self.price_out)
        for starts, pin, pout in self.price_changes:
            if date.today() >= starts:
                p = (pin, pout)
        return p

    def cost_inr(self, prompt_tokens: int, completion_tokens: int) -> float:
        pin, pout = self.prices()
        return (prompt_tokens * pin + completion_tokens * pout) / 1e6 * settings.usd_inr


def build_catalogue(raw: dict) -> dict[str, Model]:
    out: dict[str, Model] = {}
    for pname, p in raw["providers"].items():
        if p.get("mock"):
            if not settings.mock_providers:
                continue
            key = "mock-key"
        else:
            key = os.getenv(p["api_key_env"], "").strip()
            if not key:
                continue
        base = p["base_url"].replace("${MOCK_URL}", os.getenv("MOCK_URL", "http://localhost:9001")).rstrip("/")
        for name, m in p["models"].items():
            if name in out:
                raise ValueError(f"model {name} is defined twice")
            changes = tuple(sorted((date.fromisoformat(c["from"]), c["in"], c["out"]) for c in m.get("price_changes", [])))
            out[name] = Model(
                name=name, provider=pname, upstream=m.get("upstream", name), base_url=base, api_key=key,
                price_in=m["in"], price_out=m["out"], quality=m["quality"], latency_ms=m["latency_ms"],
                caps=frozenset(m.get("caps", [])), defaults=m.get("defaults", {}), price_changes=changes,
                reasoning_headroom=m.get("reasoning_headroom", 0), thought_signatures=m.get("thought_signatures", False))
    return out


@lru_cache
def catalogue() -> dict[str, Model]:
    path = Path(os.getenv("MODELS_FILE", ROOT / "config" / "models.yaml"))
    return build_catalogue(yaml.safe_load(path.read_text()))


def provider_names() -> list[str]:
    return list(dict.fromkeys(m.provider for m in catalogue().values()))
