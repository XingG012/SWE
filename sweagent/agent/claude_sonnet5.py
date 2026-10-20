"""Claude Sonnet 5 through a configured OpenAI-compatible relay."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
from openai import OpenAI

from sweagent.agent.deepseek_flash import DeepSeekFlashModel, model_settings
from sweagent.utils.config import keys_config
from sweagent.utils.secrets import redact, register_secret


class ClaudeSonnet5Model(DeepSeekFlashModel):
    MODELS = {"claude-sonnet-5": {"max_context": 1_000_000,
              "cost_per_input_token": 2.0 / 1_000_000,
              "cost_per_output_token": 10.0 / 1_000_000}}

    def _setup_client(self):
        self.settings = model_settings(self.api_model, "claude_settings.json")
        self._setup_pricing()
        base_url = self.settings["base_url"].rstrip("/")
        if base_url not in {"https://x1api.top/v1", "https://api.teamorouter.com/v1"}:
            raise ValueError("Sonnet 5 requires a supported relay /v1 endpoint")
        self.api_protocol = self.settings.get("api_protocol", "chat_completions")
        if self.api_protocol not in {"chat_completions", "responses"}:
            raise ValueError("Sonnet 5 api_protocol must be chat_completions or responses")
        key = keys_config[self.settings.get("credential_env", "X1API_API_KEY")]
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Missing Sonnet 5 relay credential")
        register_secret(key)
        self._disable_http_logging()
        self.client = OpenAI(api_key=key, base_url=base_url, max_retries=0, timeout=120.0,
                             http_client=httpx.Client(follow_redirects=False))
        self.budget_source = None
        self.accounting_role = "primary"
        self._cache_write_tokens = 0
        self._cache_hit_unspecified = False
        self._raw_usage = None
        self._response_model = None

    def _request(self, messages):
        self._cache_write_tokens = 0
        self._cache_hit_unspecified = False
        self._raw_usage = None
        self._response_model = None
        # Sonnet 5 rejects non-default sampling settings. Let the provider use
        # its defaults, including adaptive thinking, without GPT/DeepSeek fields.
        if self.api_protocol == "responses":
            reply = self.client.responses.create(
                model=self.api_model, input=messages,
                max_output_tokens=self.settings["max_output_tokens"],
            )
            raw = getattr(reply, "usage", None)
            usage = None if raw is None else SimpleNamespace(
                prompt_tokens=getattr(raw, "input_tokens", None),
                completion_tokens=getattr(raw, "output_tokens", None),
                prompt_tokens_details=getattr(raw, "input_tokens_details", None),
                prompt_cache_hit_tokens=getattr(raw, "prompt_cache_hit_tokens", None),
                cache_creation_input_tokens=getattr(raw, "cache_creation_input_tokens", None),
            )
            # Normalize only the transport shape; retain shared usage validation,
            # retries and primary/summary budget accounting in the parent adapter.
            response = SimpleNamespace(model=getattr(reply, "model", None), usage=usage,
                choices=[SimpleNamespace(finish_reason=getattr(reply, "status", None),
                    message=SimpleNamespace(content=getattr(reply, "output_text", "")
                        if getattr(reply, "status", None) in {"completed", "incomplete"} else ""))])
        else:
            response = self.client.chat.completions.create(
                model=self.api_model, messages=messages,
                max_tokens=self.settings["max_output_tokens"],
            )
        usage = getattr(response, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None)
        response_model = getattr(response, "model", None)
        self._response_model = redact(str(response_model)) if response_model is not None else None
        if usage is not None:
            self._raw_usage = {
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "prompt_cache_hit_tokens": getattr(usage, "prompt_cache_hit_tokens", None),
                "cached_tokens": getattr(details, "cached_tokens", None),
                "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", None),
                "cache_creation_tokens": getattr(details, "cache_creation_tokens", None),
            }
            self._raw_usage = {key: redact(value) if isinstance(value, str) else value
                               for key, value in self._raw_usage.items()}
        self._cache_write_tokens = getattr(usage, "cache_creation_input_tokens", None)
        if self._cache_write_tokens is None:
            self._cache_write_tokens = getattr(details, "cache_creation_tokens", 0)
        if usage is not None and getattr(usage, "prompt_cache_hit_tokens", None) is None and \
                getattr(details, "cached_tokens", None) is None:
            # Some relays return cached_tokens=null on fresh cache writes. Keep the
            # raw values, charge unknown reads as uncached for the upper bound,
            # and bound their possible discount separately in _costs.
            self._cache_hit_unspecified = True
            usage.prompt_cache_hit_tokens = 0
        return response

    def _costs(self, prompt, completion, hit):
        write = self._cache_write_tokens
        if not self._integer(write) or write > prompt - hit:
            self._ledger({"accounting_complete": False, "error": "InvalidCacheWriteUsage",
                          "cost_upper_usd": None})
            raise RuntimeError("Sonnet 5 cache write usage invalid; stopping")
        costs = super()._costs(prompt, completion, hit)
        # If the proxy reports writes but omits their TTL, bound both durations.
        costs["peak"] += write * (self.pricing["cache_write_1h"] - self.pricing["peak"]["cache_miss"]) / 1_000_000
        costs["off_peak"] += write * (self.pricing["cache_write_5m"] - self.pricing["off_peak"]["cache_miss"]) / 1_000_000
        if self._cache_hit_unspecified:
            costs["off_peak"] = ((prompt - write) * self.pricing["off_peak"]["cache_hit"] +
                                 write * self.pricing["cache_write_5m"] +
                                 completion * self.pricing["off_peak"]["output"]) / 1_000_000
        return costs

    def _ledger(self, data):
        diagnostic = {}
        if self._response_model is not None:
            diagnostic = {"response_model": self._response_model, "request_succeeded": True,
                          "raw_usage": self._raw_usage,
                          "cache_hit_tokens_reported": not self._cache_hit_unspecified,
                          "cache_hit_accounting": "unreported_upper_bound_as_uncached"
                              if self._cache_hit_unspecified else "reported_or_omitted_default"}
        super()._ledger({"base_url": self.settings["base_url"],
                         "api_protocol": self.api_protocol,
                         "sampling_mode": "provider_default",
                         "thinking": "provider_default_adaptive",
                         "cache_write_tokens": self._cache_write_tokens, **diagnostic, **data})
