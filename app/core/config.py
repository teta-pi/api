from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    secret_key: str = "dev-secret-key-change-in-production"
    access_token_expire_minutes: int = 60 * 24 * 7  # 1 week

    database_url: str = "postgresql+asyncpg://tetapi:tetapi_dev@localhost:5432/tetapi"
    redis_url: str = "redis://localhost:6379"

    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_bucket: str = "tetapi-media"

    anthropic_api_key: str = ""
    openai_api_key: str = ""
    resend_api_key: str = ""  # https://resend.com — free tier 3k emails/month
    pii_encryption_key: str = ""  # Fernet key for at-rest PII encryption (server .env only)

    ukraine_edr_api_url: str = "https://usr.minjust.gov.ua/api"
    germany_hr_api_url: str = "https://www.handelsregister.de/rp_web/search"
    uk_companies_house_api_key: str = ""
    uk_companies_house_api_url: str = "https://api.company-information.service.gov.uk"
    opencorporates_api_key: str = ""
    northdata_api_key: str = ""  # commercial — activates NorthData DE/EU verifier
    opendatabot_api_key: str = ""  # commercial — activates Opendatabot UA verifier

    pi_camera_root_ca_pem: str = ""

    # Public base URLs for links we hand out (profile pages, badges, proofs,
    # magic links). Profiles live on the Next.js app, badges/proofs on the API
    # — the bare landing domain serves neither (known-issues §6.6 / 1.23).
    app_url: str = "https://app.tetapi.dev"
    api_url: str = "https://api.tetapi.dev"

    # C2PA signing — P-256 ECDSA key + certificate chain
    # Set from .env; fallback to certs/ files if env vars are empty
    c2pa_signing_key_pem: str = ""
    c2pa_signing_cert_pem: str = ""
    c2pa_root_ca_pem: str = ""

    # Gate for claiming C2PA verification happened (known-issues §6.8). False
    # until real manifest verification (c2pa-python, cert-chain validation) is
    # in place — today verify_pi_camera_signature() is a substring match on a
    # client-supplied manifest_json, so it proves nothing about the file.
    # Flip to True only once that work (docs/verification-rework.md "task B")
    # ships; until then every upload path must leave c2pa_verified False.
    c2pa_verification_enabled: bool = False

    # Self-hosted GoatCounter analytics — read-only SQLite bridge for the
    # Back Office Analytics tab. See docs/analytics.md.
    goatcounter_db_path: str = "/opt/goatcounter/db/goatcounter.sqlite3"

    # 1.30 — everything free, pay only for extra blocks. 10 included forever;
    # packs are one-time-forever grants (block_entitlements), never expire.
    included_block_allowance: int = 10
    # 1.36 — which PaymentProvider new pack orders use (app/services/payments).
    # 'manual' = an admin marks orders paid; no keys, no money handling.
    # Stripe (1.31) will be a second value.
    payment_provider: str = "manual"
    # 1.36b — junk/abuse surface of POST /businesses/{id}/orders: at most this
    # many `pending` orders per entity (409 above), plus a per-user Redis
    # limit (fails open — the per-entity cap is the hard bound).
    max_pending_orders_per_entity: int = 3
    rate_limit_pack_orders: int = 20
    rate_limit_pack_orders_window_seconds: int = 3600

    # 1.37 — app-side cap on one uploaded media file (POST /media/upload and
    # /media/device-upload). Same value as nginx `client_max_body_size 50M` on
    # the api vhost, so no upload nginx lets through today starts failing; the
    # point is that the app no longer relies on nginx alone and never reads an
    # oversize file into memory. Over it → 413 before file.read().
    max_media_upload_bytes: int = 50 * 1024 * 1024

    # Rate limiting (S-10, app/core/ratelimit.py). Values unchanged from the
    # per-process limiters they replace — this task only moves where the
    # counter lives, not what it's set to. docs/api.md "Rate limiting" has
    # the fail-open/fail-closed reasoning per group.
    rate_limit_claim: int = 5
    rate_limit_claim_window_seconds: int = 60
    rate_limit_badge: int = 120
    rate_limit_badge_window_seconds: int = 60
    rate_limit_tag_ping: int = 240
    rate_limit_tag_ping_window_seconds: int = 60
    rate_limit_verify_endpoint: int = 5
    rate_limit_verify_endpoint_window_seconds: int = 60
    rate_limit_email_code_cooldown_seconds: int = 60
    rate_limit_email_code_max_attempts: int = 5
    rate_limit_email_code_attempts_window_seconds: int = 900  # = email code TTL

    cors_origins: list[str] = [
        "http://localhost:3000",
        "http://localhost:3001",
        "https://tetapi.dev",
        "https://app.tetapi.dev",
        "https://api.tetapi.dev",
    ]


settings = Settings()
