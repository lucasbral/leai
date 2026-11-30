from __future__ import annotations

import os

from leai.ai.anthropic_client import AnthropicClient
from leai.ai.async_gateway_client import AsyncGatewayClient
from leai.ai.base import BaseLLMClient
from leai.ai.gemini_client import GeminiClient
from leai.ai.openai_client import OpenAICompatibleClient
from leai.config import LeaiConfig

PROVIDER_DEFAULTS = {
    "openai": {
        "env_key": "OPENAI_API_KEY",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
    },
    "gemini": {
        "env_key": "GEMINI_API_KEY",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-flash",
    },
    "anthropic": {
        "env_key": "ANTHROPIC_API_KEY",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-3-5-sonnet-20241022",
    },
    "deepseek": {
        "env_key": "DEEPSEEK_API_KEY",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
    },
    "qwen": {
        "env_key": "DASHSCOPE_API_KEY",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
    },
    "kimi": {
        "env_key": "MOONSHOT_API_KEY",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-8k",
    },
    "grok": {
        "env_key": "GROK_API_KEY",
        "base_url": "https://api.x.ai/v1",
        "default_model": "grok-2-latest",
    },
    "xai": {
        "env_key": "XAI_API_KEY",
        "base_url": "https://api.x.ai/v1",
        "default_model": "grok-2-latest",
    },
    "ollama": {
        "env_key": None,
        "base_url": "http://localhost:11434/v1",
        "default_model": "qwen2.5-coder:latest",
        "num_ctx": 16384,
    },
    "local": {
        "env_key": None,
        "base_url": "http://localhost:1234/v1",
        "default_model": "qwen2.5",
        "num_ctx": 16384,
    },
    "custom": {
        "env_key": None,
        "base_url": "http://localhost:8000/v1",
        "default_model": "default",
    },
    "gateway": {
        "env_key": "AI_GATEWAY_TOKEN",
        "base_url": "http://localhost:8080/v1/ai-platform",
        "default_model": "default",
        "protocol": "async_gateway",
    },
}


def get_llm_client(
    config: LeaiConfig,
    provider_override: str | None = None,
    model_override: str | None = None,
) -> BaseLLMClient:
    """Instantiates and returns the appropriate LLM client based on configuration or overrides."""
    provider_name = (provider_override or config.ai.default_provider or "openai").lower()
    p_cfg = config.ai.providers.get(provider_name)
    defaults = PROVIDER_DEFAULTS.get(provider_name, {})

    env_var = defaults.get("env_key")
    api_key = (
        (p_cfg and p_cfg.api_key)
        or (os.getenv(env_var) if env_var else None)
        or os.getenv(f"{provider_name.upper()}_API_KEY")
        or (os.getenv("XAI_API_KEY") if provider_name == "grok" else None)
        or (os.getenv("GROK_API_KEY") if provider_name == "xai" else None)
    )
    base_url = (p_cfg and p_cfg.base_url) or defaults.get("base_url")
    model = model_override or (p_cfg and p_cfg.model) or defaults.get("default_model") or "gpt-4o-mini"
    temp = p_cfg.temperature if (p_cfg and p_cfg.temperature is not None) else config.ai.temperature
    timeout = p_cfg.timeout if (p_cfg and p_cfg.timeout is not None) else (config.ai.timeout or 300.0)

    num_ctx = (p_cfg and p_cfg.num_ctx) if (p_cfg and p_cfg.num_ctx is not None) else defaults.get("num_ctx") or config.ai.num_ctx
    max_tokens = (p_cfg and p_cfg.max_tokens) if (p_cfg and p_cfg.max_tokens is not None) else config.ai.max_tokens
    top_p = (p_cfg and p_cfg.top_p) if (p_cfg and p_cfg.top_p is not None) else config.ai.top_p
    keep_alive = (p_cfg and p_cfg.keep_alive) if (p_cfg and p_cfg.keep_alive is not None) else config.ai.keep_alive
    options = dict(p_cfg.options) if (p_cfg and p_cfg.options) else {}

    protocol = ((p_cfg and p_cfg.protocol) or defaults.get("protocol") or "").lower()

    if protocol == "async_gateway" or provider_name == "gateway":
        return AsyncGatewayClient(
            api_key=api_key,
            model=model,
            base_url=base_url,
            temperature=temp,
            timeout=timeout,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            top_p=top_p,
            keep_alive=keep_alive,
            options=options,
            endpoints=(p_cfg.endpoints if p_cfg else None),
            execution_mode=(p_cfg.execution_mode if p_cfg else "auto"),
            sync_char_limit=(p_cfg.sync_char_limit if p_cfg else 8000),
            sync_timeout=(p_cfg.sync_timeout if p_cfg else 45.0),
            poll_interval=(p_cfg.poll_interval if p_cfg else 2.5),
            max_poll_time=(p_cfg.max_poll_time if p_cfg else 900.0),
            max_retries=(p_cfg.max_retries if p_cfg else 5),
            tool_calling=(p_cfg.tool_calling if p_cfg else "json_schema"),
            ssl_verify=(p_cfg.ssl_verify if p_cfg else True),
            ca_bundle=(p_cfg.ca_bundle if p_cfg else None),
            traceparent=(p_cfg.traceparent if p_cfg else True),
            headers=(p_cfg.headers if p_cfg else None),
        )
    elif provider_name == "gemini" or protocol == "gemini":
        return GeminiClient(
            api_key=api_key,
            model=model,
            base_url=base_url,
            temperature=temp,
            timeout=timeout,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            top_p=top_p,
            keep_alive=keep_alive,
            options=options,
        )
    elif provider_name in ("anthropic", "claude"):
        return AnthropicClient(
            api_key=api_key,
            model=model,
            base_url=base_url,
            temperature=temp,
            timeout=timeout,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            top_p=top_p,
            keep_alive=keep_alive,
            options=options,
        )
    else:
        # Default OpenAI-compatible client (handles OpenAI, DeepSeek, Qwen, Kimi, Ollama, etc.)
        return OpenAICompatibleClient(
            api_key=api_key,
            model=model,
            base_url=base_url,
            temperature=temp,
            timeout=timeout,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            top_p=top_p,
            keep_alive=keep_alive,
            options=options,
        )
