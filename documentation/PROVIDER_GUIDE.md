# Dynamic Provider & Model Configuration Guide

ASCEN Engine uses a **fully dynamic, database-backed provider and model registry**. No API keys or fixed provider selections are hardcoded in Omni Router runtime logic.

**Grok (xAI) is intentionally excluded.**

## How Dynamic Routing Works

1. **`provider_configs` (SQLite):** Stores provider slug, display name, adapter type (`openai_compatible`, `openrouter`, `gemini`, `huggingface`, `cohere`, `pollinations`), base URL, capabilities, `requires_api_key`, and `is_enabled`.
2. **`provider_api_keys` (SQLite):** Stores **Fernet-encrypted** API keys (key derived from `JWT_SECRET_KEY`), masked token preview, permitted capabilities, `is_active`, and `last_used_at`.
3. **`model_configurations` (SQLite):** Stores `provider`, `model_id`, `capability`, `tier` (`free` | `paid`), `priority`, `daily_limit`, `timeout_seconds`, and `is_enabled`.
4. **Omni Router:** Dynamically queries enabled free-tier models (unless `ALLOW_PAID_FALLBACK=true`), checks provider availability, key permissions, and daily quotas, fails over automatically without duplicate retries on empty-content/429/402 errors, and preserves conversation/task context across hops.

## Adding a Brand-New OpenAI-Compatible Provider (Zero Code Changes)

1. Open **API Keys** in the sidebar.
2. Click **Add Provider** and enter:
   - **Slug:** e.g., `mygateway`
   - **Display Name:** e.g., `My OpenAI-Compatible Gateway`
   - **Base URL:** e.g., `https://api.example.com/v1`
   - **Capabilities:** select `chat`, `reasoning`, `code`, `embedding`, etc.
3. Click **Add New API Key** to save your encrypted key for that provider.
4. Click **Add Model** under **Dynamic model routing** to assign a model ID, capability, tier (`free`), and priority.

The new provider is immediately instantiated via `OpenAICompatibleProvider` and picked up by the Omni Router **without restarting the server or editing Python code**.

## Free-Tier Policy

- `ALLOW_PAID_FALLBACK` defaults to `false`.
- Even if a `paid` model is added to `model_configurations`, the Omni Router will **never** route to it while `ALLOW_PAID_FALLBACK=false`.
- Optional `.env` keys (`OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `HUGGINGFACE_API_KEY`, `COHERE_API_KEY`, `POLLINATIONS_API_KEY`) act solely as fallback if no active dynamic key is present in SQLite.
