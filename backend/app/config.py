from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Agentic RAG API"
    app_env: str = "dev"
    app_port: int = 8000

    cors_origins: str = "*"

    openai_api_key: str | None = None
    openai_model: str = "gpt-5.6-luna"
    # none | low | medium | high. `low` measured at 0-30 reasoning tokens a turn
    # with no added latency; `medium` added ~1-2 s to the first token.
    openai_reasoning_effort: str = "low"

    # Google Generative AI for embeddings. gemini-embedding-2's space is NOT
    # compatible with gemini-embedding-001 — changing this requires a full
    # reindex with scripts/index_documents.py.
    google_api_key: str | None = None
    embedding_model: str = "gemini-embedding-2"

    # Retrieval and agent loop. top_k is a real limit now: it used to default to
    # 35 over a 25-document corpus, so every query returned the whole thing.
    retrieval_top_k: int = 6
    agent_max_iterations: int = 4
    agent_max_tool_calls: int = 6

    # Index locations. The primary path is tried first and the fallback second,
    # so a bad reindex cannot take the service down.
    embeddings_cache_path: str = "embeddings_cache.json"
    embeddings_cache_fallback: str = "embeddings_cache.previous.json"
    # In the container this sits beside the app; in a checkout it is under
    # data/kb/. initialize_cache tries the configured path then the other.
    vocabulary_path: str = "vocabulary.json"
    vocabulary_path_fallback: str = "data/kb/vocabulary.json"
    profile_facts_path: str = "profile_facts.json"
    profile_facts_path_fallback: str = "data/kb/profile_facts.json"

    # Product guardrails
    contact_emails: str = ""
    professional_linkedin: str = ""
    admin_read_key: str = ""
    show_citations: bool = False
    max_requests_per_minute_per_ip: int = 20
    # Real tokens, as billed: what the model reports for every completion of a
    # question (prompt + output + reasoning, across the tool-calling turns). It
    # used to be compared against `len(question) // 3`, about 100 per question
    # whatever the answer cost, so 50000 meant ~500 questions a day while the
    # true spend was unbounded. Size this from the `tokens` field in the
    # question log.
    max_tokens_per_day: int = 2_000_000
    # Reverse proxies between the internet and this process that append to
    # X-Forwarded-For. 1 in Azure Container Apps (its ingress). 0 trusts the
    # socket address and ignores the header. See services/client_ip.py.
    trusted_proxy_hops: int = 1

    # Captcha (Cloudflare Turnstile)
    turnstile_secret_key: str | None = None

    # FUTBOARD (Neon Postgres). Unset is a supported state, not an error: the
    # endpoints answer 503 and the frontend says so, which keeps the rest of the
    # site — chat, retrieval, the static models — working with no database at all.
    # Use the -pooler host. Neon suspends the compute after 5 minutes of
    # inactivity, so a direct connection is dropped between visits and the
    # pooler is what makes reconnecting cheap.
    futboard_database_url: str | None = None
    # Writes are open by design (no access code), so the per-IP write ceiling is
    # the only thing standing between the tables and a bored scraper.
    futboard_max_writes_per_minute_per_ip: int = 12
    futboard_max_teams: int = 200
    futboard_max_players: int = 500

    # extra="ignore" on purpose. The container's environment is managed
    # separately from this code (Container Apps env vars and secrets), so a
    # variable that outlives the field that read it must not crash startup.
    # Removing the AZURE_OPENAI_* / AZURE_SEARCH_* fields made exactly that
    # happen: the deployed app still carries those variables.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )


settings = Settings()
