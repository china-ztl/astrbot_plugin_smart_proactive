"""Unit tests for LLM token/cache extraction across providers and UsageStats aggregation."""
from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import Storage
from usage_stats import UsageStats, extract_llm_usage


class TestUsageStats(unittest.TestCase):
    def test_extract_llm_usage_formats(self) -> None:
        # 1. AstrBot LLMResponse.usage
        r_ab = SimpleNamespace(
            usage=SimpleNamespace(input_other=120, input_cached=380, output=45),
            raw_completion=SimpleNamespace(model="gpt-4o-mini"),
        )
        u1 = extract_llm_usage(r_ab)
        self.assertEqual((u1["input_other"], u1["input_cached"], u1["output"], u1["model_name"]), (120, 380, 45, "gpt-4o-mini"))

        # 2. OpenAI prompt_tokens_details.cached_tokens
        r_oai = SimpleNamespace(
            raw_completion={
                "model": "gpt-4.1",
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 80,
                    "prompt_tokens_details": {"cached_tokens": 700},
                },
            }
        )
        u2 = extract_llm_usage(r_oai)
        self.assertEqual((u2["input_other"], u2["input_cached"], u2["output"]), (300, 700, 80))

        # 3. DeepSeek prompt_cache_hit_tokens
        r_ds = SimpleNamespace(
            raw_completion={
                "model": "deepseek-chat",
                "usage": {"prompt_tokens": 500, "completion_tokens": 40, "prompt_cache_hit_tokens": 400},
            }
        )
        u3 = extract_llm_usage(r_ds)
        self.assertEqual((u3["input_other"], u3["input_cached"], u3["output"]), (100, 400, 40))

        # 4. Gemini usage_metadata
        r_gem = SimpleNamespace(
            raw_completion={
                "model_version": "gemini-2.5-flash",
                "usage_metadata": {
                    "prompt_token_count": 900,
                    "cached_content_token_count": 600,
                    "candidates_token_count": 90,
                },
            }
        )
        u4 = extract_llm_usage(r_gem)
        self.assertEqual((u4["input_other"], u4["input_cached"], u4["output"], u4["model_name"]), (300, 600, 90, "gemini-2.5-flash"))

        # 5. Anthropic cache_read_input_tokens (input_tokens excludes cached tokens)
        r_ant = SimpleNamespace(
            raw_completion={
                "model": "claude-sonnet",
                "usage": {"input_tokens": 200, "cache_read_input_tokens": 800, "output_tokens": 60},
            }
        )
        u5 = extract_llm_usage(r_ant)
        self.assertEqual((u5["input_other"], u5["input_cached"], u5["output"]), (200, 800, 60))

    def test_usage_summary_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Storage(tmp)
            stats = UsageStats(store)
            now = 1_700_000_000.0
            stats.record("proactive_generate", model_name="m1", scope="s1", input_other=100, input_cached=300, output_tokens=50, latency_ms=200, created_at=now - 10)
            stats.record("commitment_extract", model_name="m2", scope="s1", status="error", error_type="TimeoutError", latency_ms=1000, created_at=now - 5)

            s = stats.summary(days=7, now=now)
            self.assertEqual(s["calls"], 2)
            self.assertEqual(s["ok_calls"], 1)
            self.assertEqual(s["err_calls"], 1)
            self.assertEqual(s["input_total"], 400)
            self.assertAlmostEqual(s["cache_hit_rate"], 0.75)
            self.assertEqual(len(s["by_purpose"]), 2)
            self.assertEqual(stats.clear(), 2)
            self.assertEqual(stats.summary(days=7, now=now)["calls"], 0)


if __name__ == "__main__":
    unittest.main()
