"""ALL_KEYS multi-provider key pool & non-context-lost AI router (v6.3).

Parses the multiline `ALL_KEYS` secret (as well as individual env vars) for:
- OpenRouter (up to 29+ keys)
- Gemini (up to 8+ keys)
- Mistral (up to 9+ keys)
- Groq (up to 5+ keys)
- Cloudflare Workers AI (Account ID + API Key pairs)
- Z.ai (GLM-5.3 coding/reasoning)
- Cohere (Command A reasoning)

Never logs, prints, or serializes raw API key values.
When any key hits HTTP 429/402/403/5xx, `ContextPreservingAIRouter` rotates to
the next key for that provider while replaying the exact canonical conversation
messages so zero context is lost mid-task. When ALL keys of a provider hit rate
limits, it raises `AllProviderKeysExhaustedError` with the earliest reset epoch
so the task can checkpoint and auto-resume once limits reset.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

_KEY_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$")
_TRAILING_NUM_RE = re.compile(r"_(\d+)$")

RECOMMENDED_MODELS_BY_PROVIDER: dict[str, list[dict[str, str]]] = {
    "openrouter": [
        {
            "id": "anthropic/claude-fable-5.2",
            "label": "Claude Fable 5.2",
            "tier": "Frontier #1",
            "note": "Top overall agentic coding & root-cause analysis (1M ctx)",
        },
        {
            "id": "google/gemini-4-neon",
            "label": "Gemini 4 Neon",
            "tier": "Frontier Reasoning",
            "note": "Highest analytical reasoning score (93.1), 1M unified ctx",
        },
        {
            "id": "openai/gpt-6.2-astra",
            "label": "GPT-6.2 Astra",
            "tier": "Frontier Agentic",
            "note": "OpenAI flagship for multi-step debugging & verification",
        },
        {
            "id": "anthropic/claude-opus-5.5",
            "label": "Claude Opus 5.5",
            "tier": "Long-Horizon Coding",
            "note": "Rock-solid long-horizon patches & double-check reviews",
        },
        {
            "id": "google/gemini-4-carbon",
            "label": "Gemini 4 Carbon",
            "tier": "Deep Frontier",
            "note": "Deepest Google frontier model for complex trajectories",
        },
        {
            "id": "google/gemini-4-hydrogen",
            "label": "Gemini 4 Hydrogen",
            "tier": "Fast Frontier",
            "note": "Fast Gemini 4 workhorse with 1M context",
        },
        {
            "id": "anthropic/claude-sonnet-5.5",
            "label": "Claude Sonnet 5.5",
            "tier": "Fast Coding",
            "note": "High coding accuracy at half Opus cost",
        },
        {
            "id": "moonshotai/kimi-k3.1-pro",
            "label": "Kimi K3.1 Pro",
            "tier": "Open-Weight Frontier",
            "note": "Top open-weight frontier reasoning model",
        },
    ],
    "gemini": [
        {
            "id": "gemini-4-neon",
            "label": "Gemini 4 Neon",
            "tier": "Frontier #1",
            "note": "Smartest balanced Gemini 4 model (paid API tier)",
        },
        {
            "id": "gemini-4-carbon",
            "label": "Gemini 4 Carbon",
            "tier": "Deep Frontier",
            "note": "Deepest long-horizon Gemini 4 model (paid API tier)",
        },
        {
            "id": "gemini-4-hydrogen",
            "label": "Gemini 4 Hydrogen",
            "tier": "Smartest Free+Paid",
            "note": "Frontier Gemini 4 available on both Free & Paid tiers",
        },
        {
            "id": "gemini-4-argon",
            "label": "Gemini 4 Argon",
            "tier": "Lean Frontier",
            "note": "Lean-turn frontier reasoning model",
        },
        {
            "id": "gemini-3.8-flash",
            "label": "Gemini 3.8 Flash",
            "tier": "Fast Fallback",
            "note": "High-throughput Flash model",
        },
    ],
    "mistral": [
        {
            "id": "mistral-large-4",
            "label": "Mistral Large 4",
            "tier": "Flagship 1T MoE",
            "note": "Mistral's smartest 1T-param MoE (1M ctx, reasoning)",
        },
        {
            "id": "mistral-large-latest",
            "label": "Mistral Large Latest",
            "tier": "Flagship Alias",
            "note": "Auto-tracks latest Mistral Large flagship",
        },
        {
            "id": "mistral-small-4",
            "label": "Mistral Small 4",
            "tier": "Fast Reasoning",
            "note": "119B MoE combining reasoning & coding",
        },
        {
            "id": "codestral-latest",
            "label": "Codestral Latest",
            "tier": "Coding Specialist",
            "note": "Dedicated code-generation & diff specialist",
        },
    ],
    "groq": [
        {
            "id": "openai/gpt-oss-120b",
            "label": "GPT-OSS 120B",
            "tier": "Flagship Production",
            "note": "Smartest production 120B model on Groq (~500 tok/s)",
        },
        {
            "id": "qwen/qwen3.8-27b",
            "label": "Qwen 3.8 27B",
            "tier": "Reasoning Preview",
            "note": "Strong analytical reasoning on Groq",
        },
        {
            "id": "openai/gpt-oss-20b",
            "label": "GPT-OSS 20B",
            "tier": "Ultra-Fast",
            "note": "~1,000 tok/s fallback for quick triage",
        },
    ],
    "cloudflare": [
        {
            "id": "@cf/openai/gpt-oss-120b",
            "label": "GPT-OSS 120B (CF)",
            "tier": "Flagship CF AI",
            "note": "Smartest 120B model on Cloudflare Workers AI",
        },
        {
            "id": "@cf/meta/llama-4-scout-17b-16e-instruct",
            "label": "Llama 4 Scout 17B-16E",
            "tier": "MoE Instruct",
            "note": "16-expert Llama 4 MoE on Workers AI",
        },
        {
            "id": "@cf/qwen/qwq-32b",
            "label": "QwQ 32B Reasoning",
            "tier": "Reasoning",
            "note": "Dedicated chain-of-thought reasoning model",
        },
    ],
    "zai": [
        {
            "id": "glm-5.3",
            "label": "GLM-5.3",
            "tier": "Flagship Coding 743B",
            "note": "Top open-weight agentic coding model (66.9 DeepSWE)",
        },
        {
            "id": "glm-5.3-flash",
            "label": "GLM-5.3 Flash",
            "tier": "Fast Coding",
            "note": "Low-latency GLM-5.3 variant",
        },
    ],
    "cohere": [
        {
            "id": "command-a-reasoning-08-2025",
            "label": "Command A Reasoning",
            "tier": "Flagship Reasoning",
            "note": "Cohere's smartest enterprise reasoning model",
        },
        {
            "id": "command-a-03-2025",
            "label": "Command A",
            "tier": "Enterprise Flagship",
            "note": "High-accuracy structured analysis & synthesis",
        },
    ],
}

DEFAULT_PROVIDER_ORDER: tuple[str, ...] = (
    "openrouter",
    "gemini",
    "mistral",
    "groq",
    "zai",
    "cloudflare",
    "cohere",
)

# ---------------------------------------------------------------------------
# Free-tier Auto-Route (all keys are on provider free tiers)
# ---------------------------------------------------------------------------
AUTO_FREE_PROVIDER = "auto_free"
AUTO_FREE_MODEL = "auto"

# Smartest *free-tier-eligible* models per provider, best first. Paid-only
# models (gemini-4-neon/carbon, claude-*, gpt-6.x, glm-5.3 ...) are never used
# by the Auto-Route pool so free keys never hit HTTP 402 Payment Required.
FREE_TIER_MODELS_BY_PROVIDER: dict[str, list[str]] = {
    "gemini": ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"],
    "openrouter": [
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "google/gemma-4-31b-it:free",
        "baidu/ernie-5.5-flash-preview:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "openrouter/free",
    ],
    "groq": ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
    "mistral": ["mistral-large-latest", "mistral-medium-latest", "mistral-small-latest"],
    "zai": ["glm-4.7-flash"],
    "cloudflare": ["@cf/openai/gpt-oss-120b", "@cf/meta/llama-4-scout-17b-16e-instruct", "@cf/qwen/qwq-32b"],
    "cohere": ["command-a-reasoning-08-2025", "command-a-03-2025"],
}

# Providers ranked by the intelligence of their best free-tier model.
FREE_TIER_PROVIDER_PRIORITY: tuple[str, ...] = (
    "gemini",
    "openrouter",
    "groq",
    "mistral",
    "zai",
    "cloudflare",
    "cohere",
)

# Model-level failures (model retired / not on free tier) -> try next model, keep key healthy.
_MODEL_UNAVAILABLE_STATUSES = frozenset({400, 404, 410, 422})


def is_auto_free_provider(provider: str | None) -> bool:
    return str(provider or "").lower().strip() in (AUTO_FREE_PROVIDER, "auto", "auto-free")


class _ModelUnavailableError(RuntimeError):
    """Raised internally when a specific model id is rejected (not a key/rate problem)."""


def parse_all_keys_blob(blob: str) -> dict[str, str]:
    """Parse multiline dotenv-formatted `ALL_KEYS` text into {KEY: VALUE}."""
    parsed: dict[str, str] = {}
    if not blob:
        return parsed
    for raw_line in blob.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _KEY_LINE_RE.match(line)
        if not match:
            continue
        name, val = match.group(1).strip(), match.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        val = val.strip()
        if name and val:
            parsed[name] = val
    return parsed


def load_merged_key_env(
    environ: Mapping[str, str] | None = None,
    all_keys_blob: str | None = None,
) -> dict[str, str]:
    """Combine `ALL_KEYS` blob and process environment (explicit env overrides blob)."""
    env = dict(os.environ if environ is None else environ)
    blob = env.get("ALL_KEYS", "") if all_keys_blob is None else all_keys_blob
    merged = parse_all_keys_blob(blob)
    for k, v in env.items():
        if k == "ALL_KEYS":
            continue
        if isinstance(v, str) and v.strip():
            merged[k] = v.strip()
    return merged


@dataclass
class ProviderCredential:
    provider: str
    label: str
    api_key: str
    account_id: str = ""
    cooldown_until: float = 0.0
    calls: int = 0
    errors: int = 0
    last_status: int | None = None


@dataclass
class ConversationCheckpoint:
    """Serializable, provider-agnostic conversation state for zero-context-loss failover."""

    provider: str
    model: str
    messages: list[dict[str, str]] = field(default_factory=list)
    turn_index: int = 0
    last_key_label: str = ""
    key_rotations: int = 0
    key_cooldowns: dict[str, float] = field(default_factory=dict)
    # Auto-Route: the concrete provider/model that served the latest turn.
    routed_provider: str = ""
    routed_model: str = ""
    route_history: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "messages": list(self.messages),
            "turn_index": self.turn_index,
            "last_key_label": self.last_key_label,
            "key_rotations": self.key_rotations,
            "key_cooldowns": dict(self.key_cooldowns),
            "routed_provider": self.routed_provider,
            "routed_model": self.routed_model,
            "route_history": list(self.route_history[-50:]),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConversationCheckpoint":
        return cls(
            provider=str(data.get("provider") or "openrouter"),
            model=str(data.get("model") or ""),
            messages=[
                {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
                for m in (data.get("messages") or [])
                if isinstance(m, Mapping)
            ],
            turn_index=int(data.get("turn_index") or 0),
            last_key_label=str(data.get("last_key_label") or ""),
            key_rotations=int(data.get("key_rotations") or 0),
            key_cooldowns={
                str(k): float(v)
                for k, v in (data.get("key_cooldowns") or {}).items()
            },
            routed_provider=str(data.get("routed_provider") or ""),
            routed_model=str(data.get("routed_model") or ""),
            route_history=[str(x) for x in (data.get("route_history") or [])][-50:],
        )


class AllProviderKeysExhaustedError(RuntimeError):
    """Raised when every key for a provider is rate-limited; carries resume epoch & checkpoint."""

    def __init__(
        self,
        provider: str,
        resume_after_epoch: float,
        checkpoint: ConversationCheckpoint,
        detail: str = "",
    ) -> None:
        self.provider = provider
        self.resume_after_epoch = float(resume_after_epoch)
        self.checkpoint = checkpoint
        super().__init__(
            detail or f"All {provider} API keys reached rate limits; auto-resume at epoch {int(resume_after_epoch)}"
        )


def _sort_key_names(names: list[str]) -> list[str]:
    def _rank(name: str) -> tuple[int, str]:
        m = _TRAILING_NUM_RE.search(name)
        return (int(m.group(1)) if m else 0, name)

    return sorted(names, key=_rank)


class MultiProviderKeyPool:
    """Holds all API credentials parsed from `ALL_KEYS` + env vars across all 7 providers."""

    def __init__(self, creds_by_provider: dict[str, list[ProviderCredential]]) -> None:
        self._creds = creds_by_provider

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        all_keys_blob: str | None = None,
    ) -> "MultiProviderKeyPool":
        merged = load_merged_key_env(environ=environ, all_keys_blob=all_keys_blob)
        creds: dict[str, list[ProviderCredential]] = {p: [] for p in DEFAULT_PROVIDER_ORDER}

        def _collect(provider: str, prefixes: tuple[str, ...]) -> None:
            matched_names = [
                k for k in merged
                if any(k == p or k.startswith(p + "_") for p in prefixes)
            ]
            seen_values: set[str] = set()
            for name in _sort_key_names(matched_names):
                val = merged[name].strip()
                if not val or val in seen_values:
                    continue
                seen_values.add(val)
                creds[provider].append(ProviderCredential(provider=provider, label=name, api_key=val))

        _collect("openrouter", ("OPENROUTER_API_KEY", "OPENROUTER_API"))
        _collect("gemini", ("GEMINI_API_KEY",))
        _collect("mistral", ("MISTRAL_API_KEY", "MISTRAL_API"))
        _collect("groq", ("GROQ_API_KEY", "GROQ_KEY"))
        _collect("zai", ("ZAI_API_KEY",))
        _collect("cohere", ("COHERE_API_KEY", "COHERE_TRIAL_KEY"))

        # Cloudflare pairs CLOUDFLARE_API_KEY_N / CLOUDFLARE_API_TOKEN_N with CLOUDFLARE_ACCOUNT_ID_N
        cf_accounts: dict[int, str] = {}
        for k, v in merged.items():
            if k == "CLOUDFLARE_ACCOUNT_ID":
                cf_accounts[1] = v
            elif k.startswith("CLOUDFLARE_ACCOUNT_ID_"):
                m = _TRAILING_NUM_RE.search(k)
                if m:
                    cf_accounts[int(m.group(1))] = v
        cf_keys = _sort_key_names([
            k for k in merged
            if k in ("CLOUDFLARE_API_KEY", "CLOUDFLARE_API_TOKEN")
            or k.startswith("CLOUDFLARE_API_KEY_")
            or k.startswith("CLOUDFLARE_API_TOKEN_")
        ])
        seen_cf: set[str] = set()
        for k in cf_keys:
            val = merged[k].strip()
            if not val or val in seen_cf:
                continue
            seen_cf.add(val)
            m = _TRAILING_NUM_RE.search(k)
            idx = int(m.group(1)) if m else 1
            acct = cf_accounts.get(idx) or cf_accounts.get(1) or ""
            creds["cloudflare"].append(
                ProviderCredential(provider="cloudflare", label=k, api_key=val, account_id=acct)
            )

        return cls(creds)

    def credentials(self, provider: str) -> list[ProviderCredential]:
        return list(self._creds.get(provider.lower().strip(), []))

    def count(self, provider: str) -> int:
        if is_auto_free_provider(provider):
            return self.total_keys()
        return len(self._creds.get(provider.lower().strip(), []))

    def total_keys(self) -> int:
        return sum(len(v) for v in self._creds.values())

    def default_model(self, provider: str) -> str:
        if is_auto_free_provider(provider):
            return AUTO_FREE_MODEL
        models = RECOMMENDED_MODELS_BY_PROVIDER.get(provider.lower().strip()) or []
        return models[0]["id"] if models else ""

    def free_tier_model(self, provider: str) -> str:
        models = FREE_TIER_MODELS_BY_PROVIDER.get(provider.lower().strip()) or []
        return models[0] if models else ""

    def active_count(self, provider: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return sum(1 for c in self._creds.get(provider.lower().strip(), []) if now >= c.cooldown_until)

    def free_tier_route_plan(self, now: float | None = None) -> list[dict[str, Any]]:
        """Providers in Auto-Route order with live key availability (secret-free).

        Order = providers that currently have at least one non-cooling key, ranked by
        free-tier model intelligence; providers with zero keys are omitted; fully
        cooling providers are appended last (ordered by earliest reset).
        """
        now = time.time() if now is None else now
        ready: list[dict[str, Any]] = []
        cooling: list[dict[str, Any]] = []
        for rank, provider in enumerate(FREE_TIER_PROVIDER_PRIORITY):
            items = self._creds.get(provider, [])
            if not items:
                continue
            active = sum(1 for c in items if now >= c.cooldown_until)
            next_reset = min((c.cooldown_until for c in items if c.cooldown_until > now), default=0.0)
            entry = {
                "provider": provider,
                "rank": rank,
                "models": list(FREE_TIER_MODELS_BY_PROVIDER.get(provider, [])),
                "total_keys": len(items),
                "active_keys": active,
                "next_reset_epoch": int(next_reset) if next_reset > now else None,
            }
            (ready if active > 0 else cooling).append(entry)
        cooling.sort(key=lambda e: e["next_reset_epoch"] or 0)
        return ready + cooling

    def earliest_reset_epoch(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        resets = [c.cooldown_until for items in self._creds.values() for c in items if c.cooldown_until > now]
        return min(resets) if resets else now + 120.0

    def health_summary(self) -> dict[str, Any]:
        """Safe, secret-free summary for dashboard display & backups."""
        now = time.time()
        providers_out: dict[str, Any] = {}
        for provider in DEFAULT_PROVIDER_ORDER:
            items = self._creds.get(provider, [])
            active = sum(1 for c in items if now >= c.cooldown_until)
            cooling = len(items) - active
            next_reset = min((c.cooldown_until for c in items if c.cooldown_until > now), default=0.0)
            providers_out[provider] = {
                "total_keys": len(items),
                "active_keys": active,
                "cooling_down": cooling,
                "next_reset_epoch": int(next_reset) if next_reset > now else None,
                "recommended_models": RECOMMENDED_MODELS_BY_PROVIDER.get(provider, []),
                "default_model": self.default_model(provider),
                "free_tier_model": self.free_tier_model(provider),
                "free_tier_models": list(FREE_TIER_MODELS_BY_PROVIDER.get(provider, [])),
            }
        total_active = sum(p["active_keys"] for p in providers_out.values())
        return {
            "total_keys": self.total_keys(),
            "total_active_keys": total_active,
            "providers": providers_out,
            "auto_free_route": [
                {k: v for k, v in e.items() if k != "models"} | {"model": (e["models"] or [""])[0]}
                for e in self.free_tier_route_plan(now)
            ],
        }


def _parse_retry_after(header_value: str | None, default_s: float = 60.0) -> float:
    if not header_value:
        return default_s
    try:
        val = float(str(header_value).strip())
        if val > 0:
            return min(max(val, 5.0), 3600.0)
    except ValueError:
        pass
    return default_s


class ContextPreservingAIRouter:
    """Routes multi-turn AI tasks across ALL keys of a provider with zero context loss."""

    def __init__(self, pool: MultiProviderKeyPool, *, timeout_seconds: float = 90.0) -> None:
        self.pool = pool
        self.timeout_seconds = timeout_seconds
        self._rr_offsets: dict[str, int] = {}

    async def complete_turn(
        self,
        checkpoint: ConversationCheckpoint,
        user_message: str | None = None,
        *,
        system_prompt: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> tuple[str, ConversationCheckpoint]:
        """Send one turn using `checkpoint.provider` & `checkpoint.model`.

        If `user_message` is provided, it is appended to `checkpoint.messages` once.
        On key failure (429/402/403/5xx), rotates to the next key for the SAME provider
        and replays the exact `checkpoint.messages` so zero context is lost.
        """
        if is_auto_free_provider(checkpoint.provider):
            return await self.complete_turn_auto_free(
                checkpoint,
                user_message,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )

        provider = checkpoint.provider.lower().strip()
        model = (checkpoint.model or self.pool.default_model(provider)).strip()
        checkpoint.provider = provider
        checkpoint.model = model
        self._append_inputs(checkpoint, user_message, system_prompt)
        reply = await self._run_provider_keys(
            checkpoint, provider, model, temperature=temperature, max_tokens=max_tokens
        )
        self._record_reply(checkpoint, provider, model, reply)
        return reply, checkpoint

    async def complete_turn_auto_free(
        self,
        checkpoint: ConversationCheckpoint,
        user_message: str | None = None,
        *,
        system_prompt: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> tuple[str, ConversationCheckpoint]:
        """Free-tier Auto-Route: pick whichever provider/key is available right now.

        Walks providers in `free_tier_route_plan()` order (smartest free-tier model
        first, skipping providers whose keys are all cooling down), rotates through
        every key of each provider, and falls back model-by-model within the
        provider's free-tier list. The canonical `checkpoint.messages` are replayed
        verbatim on every hop so zero context is lost across keys AND providers.
        Raises `AllProviderKeysExhaustedError(provider="auto_free")` with the
        earliest reset epoch across ALL providers only when nothing is available.
        """
        checkpoint.provider = AUTO_FREE_PROVIDER
        checkpoint.model = AUTO_FREE_MODEL
        self._append_inputs(checkpoint, user_message, system_prompt)

        # Hydrate persisted cooldowns for every provider so resumed tasks respect limits.
        for items in self.pool._creds.values():
            for c in items:
                persisted = checkpoint.key_cooldowns.get(c.label, 0.0)
                if persisted > c.cooldown_until:
                    c.cooldown_until = persisted

        if self.pool.total_keys() == 0:
            raise AllProviderKeysExhaustedError(
                AUTO_FREE_PROVIDER,
                time.time() + 300.0,
                checkpoint,
                detail="No API keys configured in ALL_KEYS for any provider",
            )

        tried: list[str] = []
        for entry in self.pool.free_tier_route_plan():
            provider = entry["provider"]
            if entry["active_keys"] <= 0:
                continue
            for model in entry["models"]:
                try:
                    reply = await self._run_provider_keys(
                        checkpoint,
                        provider,
                        model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        model_fallthrough=True,
                    )
                except _ModelUnavailableError:
                    tried.append(f"{provider}:{model}=model_unavailable")
                    continue
                except AllProviderKeysExhaustedError:
                    tried.append(f"{provider}=keys_exhausted")
                    break  # every key of this provider is cooling -> next provider
                self._record_reply(checkpoint, provider, model, reply)
                if tried:
                    logger.info("ai_ops_auto_free_failover served_by=%s/%s after=%s", provider, model, tried)
                return reply, checkpoint

        raise AllProviderKeysExhaustedError(
            AUTO_FREE_PROVIDER,
            self.pool.earliest_reset_epoch(),
            checkpoint,
            detail=(
                f"Auto-Route: all {self.pool.total_keys()} free-tier keys across every provider are "
                f"rate-limited or unavailable ({', '.join(tried[-6:]) or 'cooling down'})"
            ),
        )

    @staticmethod
    def _append_inputs(
        checkpoint: ConversationCheckpoint, user_message: str | None, system_prompt: str | None
    ) -> None:
        if system_prompt and not any(m.get("role") == "system" for m in checkpoint.messages):
            checkpoint.messages.insert(0, {"role": "system", "content": system_prompt})
        if user_message is not None:
            checkpoint.messages.append({"role": "user", "content": user_message})

    @staticmethod
    def _record_reply(checkpoint: ConversationCheckpoint, provider: str, model: str, reply: str) -> None:
        checkpoint.turn_index += 1
        checkpoint.routed_provider = provider
        checkpoint.routed_model = model
        checkpoint.route_history.append(f"{checkpoint.turn_index}:{provider}/{model}")
        checkpoint.route_history = checkpoint.route_history[-50:]
        checkpoint.messages.append({"role": "assistant", "content": reply})

    async def _run_provider_keys(
        self,
        checkpoint: ConversationCheckpoint,
        provider: str,
        model: str,
        *,
        temperature: float,
        max_tokens: int,
        model_fallthrough: bool = False,
    ) -> str:
        """Try every available key of `provider` with the exact checkpoint messages."""
        creds = self.pool.credentials(provider)
        if not creds:
            raise AllProviderKeysExhaustedError(
                provider,
                time.time() + 300.0,
                checkpoint,
                detail=f"No API keys configured for provider '{provider}'",
            )

        # Hydrate persisted cooldowns onto credentials
        now = time.time()
        for c in creds:
            persisted = checkpoint.key_cooldowns.get(c.label, 0.0)
            if persisted > c.cooldown_until:
                c.cooldown_until = persisted

        available = [c for c in creds if now >= c.cooldown_until]
        if not available:
            earliest = min(c.cooldown_until for c in creds)
            raise AllProviderKeysExhaustedError(provider, earliest, checkpoint)

        # Spread concurrent tasks across keys: start each call at a rotating offset.
        offset = self._rr_offsets.get(provider, 0) % len(available)
        self._rr_offsets[provider] = offset + 1
        available = available[offset:] + available[:offset]

        last_err: Exception | None = None
        for idx, cred in enumerate(available):
            cred.calls += 1
            try:
                reply = await self._dispatch_once(
                    cred,
                    model,
                    checkpoint.messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                cred.last_status = 200
                if checkpoint.last_key_label and checkpoint.last_key_label != cred.label:
                    checkpoint.key_rotations += 1
                checkpoint.last_key_label = cred.label
                return reply
            except httpx.HTTPStatusError as exc:
                last_err = exc
                status = exc.response.status_code
                cred.errors += 1
                cred.last_status = status
                if model_fallthrough and status in _MODEL_UNAVAILABLE_STATUSES:
                    # Model rejected (retired / not free) - not the key's fault.
                    raise _ModelUnavailableError(f"{provider}:{model} HTTP {status}") from exc
                if status in (401, 402, 403):
                    cooldown = 1800.0
                elif status == 429:
                    cooldown = _parse_retry_after(exc.response.headers.get("Retry-After"), default_s=120.0)
                elif status >= 500:
                    cooldown = 45.0
                else:
                    cooldown = 60.0
                cred.cooldown_until = time.time() + cooldown
                checkpoint.key_cooldowns[cred.label] = cred.cooldown_until
                logger.warning(
                    "ai_ops_key_rotate provider=%s key=%s status=%s cooldown_s=%.0f remaining=%d",
                    provider,
                    cred.label,
                    status,
                    cooldown,
                    len(available) - idx - 1,
                )
                continue
            except Exception as exc:
                last_err = exc
                cred.errors += 1
                cred.cooldown_until = time.time() + 45.0
                checkpoint.key_cooldowns[cred.label] = cred.cooldown_until
                logger.warning(
                    "ai_ops_key_error provider=%s key=%s err=%s rotating",
                    provider,
                    cred.label,
                    type(exc).__name__,
                )
                continue

        earliest = min((c.cooldown_until for c in creds), default=time.time() + 120.0)
        raise AllProviderKeysExhaustedError(
            provider,
            earliest,
            checkpoint,
            detail=f"All {len(creds)} {provider} keys exhausted ({type(last_err).__name__ if last_err else 'rate_limit'})",
        )

    async def _dispatch_once(
        self,
        cred: ProviderCredential,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
    ) -> str:
        provider = cred.provider
        timeout = httpx.Timeout(self.timeout_seconds, connect=15.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            if provider == "gemini":
                return await self._call_gemini(client, cred, model, messages, temperature=temperature, max_tokens=max_tokens)
            if provider == "cohere":
                return await self._call_cohere(client, cred, model, messages, temperature=temperature, max_tokens=max_tokens)
            return await self._call_openai_compat(client, cred, model, messages, temperature=temperature, max_tokens=max_tokens)

    async def _call_openai_compat(
        self,
        client: httpx.AsyncClient,
        cred: ProviderCredential,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
    ) -> str:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {cred.api_key}",
            "Content-Type": "application/json",
        }
        if cred.provider == "openrouter":
            url = "https://openrouter.ai/api/v1/chat/completions"
            headers["HTTP-Referer"] = "https://github.com/xtenrore/Plane-Alerts"
            headers["X-Title"] = "Plane Alerts Private AI Ops v2"
        elif cred.provider == "mistral":
            url = "https://api.mistral.ai/v1/chat/completions"
        elif cred.provider == "groq":
            url = "https://api.groq.com/openai/v1/chat/completions"
        elif cred.provider == "zai":
            url = "https://api.z.ai/api/coding/paas/v4/chat/completions"
        elif cred.provider == "cloudflare":
            if not cred.account_id:
                raise ValueError(f"Missing CLOUDFLARE_ACCOUNT_ID for {cred.label}")
            url = f"https://api.cloudflare.com/client/v4/accounts/{quote(cred.account_id, safe='')}/ai/v1/chat/completions"
        else:
            raise ValueError(f"Unsupported OpenAI-compatible provider: {cred.provider}")

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ValueError(f"{cred.provider} returned no choices")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        text = str(content or "").strip()
        if not text:
            raise ValueError(f"{cred.provider} returned empty content")
        return text

    async def _call_gemini(
        self,
        client: httpx.AsyncClient,
        cred: ProviderCredential,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
    ) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='')}:generateContent"
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role", "user")
            text = m.get("content", "")
            if role == "system":
                system_parts.append({"text": text})
            else:
                g_role = "model" if role == "assistant" else "user"
                contents.append({"role": g_role, "parts": [{"text": text}]})
        gen_cfg: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max(max_tokens, 1024)}
        if model.startswith("gemini-4"):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "MEDIUM"}
        payload: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        resp = await client.post(
            url,
            headers={"x-goog-api-key": cred.api_key, "Content-Type": "application/json"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise ValueError("Gemini returned no candidates")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise ValueError("Gemini returned empty response")
        return text

    async def _call_cohere(
        self,
        client: httpx.AsyncClient,
        cred: ProviderCredential,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
    ) -> str:
        url = "https://api.cohere.com/v2/chat"
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {cred.api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        content = (data.get("message") or {}).get("content") or []
        text = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict)).strip()
        if not text:
            raise ValueError("Cohere returned empty response")
        return text


# ---------------------------------------------------------------------------
# Process-wide shared pool so live key cooldowns are shared by every concurrent
# Auto-Route task (true "route by availability"), rebuilt only if keys change.
# ---------------------------------------------------------------------------
_SHARED_POOL: MultiProviderKeyPool | None = None
_SHARED_POOL_FINGERPRINT: str = ""


def _key_env_fingerprint(environ: Mapping[str, str] | None = None) -> str:
    import hashlib

    merged = load_merged_key_env(environ=environ)
    relevant = sorted(
        f"{k}={v}" for k, v in merged.items()
        if k.endswith(("_KEY", "_TOKEN", "_API")) or "_API_KEY" in k or "_ACCOUNT_ID" in k or "_KEY_" in k
    )
    return hashlib.sha256("\n".join(relevant).encode("utf-8")).hexdigest()


def get_shared_key_pool(environ: Mapping[str, str] | None = None) -> MultiProviderKeyPool:
    global _SHARED_POOL, _SHARED_POOL_FINGERPRINT
    fp = _key_env_fingerprint(environ)
    if _SHARED_POOL is None or fp != _SHARED_POOL_FINGERPRINT:
        _SHARED_POOL = MultiProviderKeyPool.from_env(environ=environ)
        _SHARED_POOL_FINGERPRINT = fp
    return _SHARED_POOL


def reset_shared_key_pool() -> None:
    global _SHARED_POOL, _SHARED_POOL_FINGERPRINT
    _SHARED_POOL = None
    _SHARED_POOL_FINGERPRINT = ""
