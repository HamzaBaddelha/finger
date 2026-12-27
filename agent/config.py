from dataclasses import dataclass, field
from datetime import date
import os
from urllib.parse import urlsplit

from agent.errors import ConfigurationError


def boolean(env, key, default):
    value = env.get(key, str(default)).strip().lower()
    if value not in {"true", "false"}:
        raise ConfigurationError(f"{key} must be true or false.")
    return value == "true"


@dataclass(frozen=True)
class Settings:
    full_name: str = ""
    employee_code: str = ""
    cron_secret: str = field(default="", repr=False)
    admin_secret: str = field(default="", repr=False)
    enabled: bool = True
    dry_run: bool = True
    skip_dates: frozenset[date] = frozenset()
    jisr_base_url: str = "https://apis.jisr.net/api"
    jisr_slug: str = ""
    jisr_api_key: str = field(default="", repr=False)
    jisr_api_secret: str = field(default="", repr=False)
    jisr_terminal_sn: str = ""
    software_source_confirmed: bool = False
    redis_url: str = ""
    redis_token: str = field(default="", repr=False)
    vercel_env: str = ""

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        try:
            skip_dates = frozenset(date.fromisoformat(x.strip()) for x in
                                   env.get("SKIP_DATES", "").split(",") if x.strip())
        except ValueError:
            raise ConfigurationError("SKIP_DATES must contain YYYY-MM-DD dates.") from None
        redis_url = env.get("UPSTASH_REDIS_REST_URL", "")
        redis_token = env.get("UPSTASH_REDIS_REST_TOKEN", "")
        if not redis_url and not redis_token:
            # Vercel Marketplace manages this pair, including token rotation.
            # Select a complete namespace; never combine two databases' values.
            redis_url = env.get("KV_REST_API_URL", "")
            redis_token = env.get("KV_REST_API_TOKEN", "")
        return cls(
            full_name=env.get("EMPLOYEE_FULL_NAME", "").strip(),
            employee_code=env.get("JISR_EMPLOYEE_CODE", "").strip(),
            cron_secret=env.get("CRON_SECRET", ""),
            admin_secret=env.get("ADMIN_SECRET", ""),
            enabled=boolean(env, "AGENT_ENABLED", True),
            dry_run=boolean(env, "DRY_RUN", True),
            skip_dates=skip_dates,
            jisr_base_url=env.get("JISR_BASE_URL", "https://apis.jisr.net/api").rstrip("/"),
            jisr_slug=env.get("JISR_SLUG", "").strip(),
            jisr_api_key=env.get("JISR_API_KEY", ""),
            jisr_api_secret=env.get("JISR_API_SECRET", ""),
            jisr_terminal_sn=env.get("JISR_TERMINAL_SN", "").strip(),
            software_source_confirmed=boolean(env, "JISR_SOFTWARE_SOURCE_CONFIRMED", False),
            redis_url=redis_url.rstrip("/"),
            redis_token=redis_token,
            vercel_env=env.get("VERCEL_ENV", ""),
        )

    def validate_jisr(self):
        if self.jisr_base_url not in {"https://api.jisr.net", "https://api.jisr.net.sa/api", "https://apis.jisr.net/api"}:
            raise ConfigurationError("JISR_BASE_URL must be an official Jisr API URL.")
        if not all((self.jisr_slug, self.jisr_api_key, self.jisr_api_secret)):
            raise ConfigurationError("Set JISR_SLUG, JISR_API_KEY and JISR_API_SECRET.")
        for value in (self.jisr_slug, self.jisr_api_key, self.jisr_api_secret):
            if any(ord(c) < 32 or ord(c) > 126 for c in value):
                raise ConfigurationError("Jisr authentication settings must be header-safe ASCII.")

    def validate_cron_secret(self):
        if len(self.cron_secret) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in self.cron_secret):
            raise ConfigurationError("Set a random, header-safe CRON_SECRET of at least 32 characters.")

    def validate_identity(self):
        if not self.full_name or not self.employee_code:
            raise ConfigurationError("Set both EMPLOYEE_FULL_NAME and JISR_EMPLOYEE_CODE (your Jisr employee ID/number).")

    def validate_admin_secret(self):
        if len(self.admin_secret) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in self.admin_secret):
            raise ConfigurationError("Set ADMIN_SECRET to a random access key of at least 32 characters.")
        if self.admin_secret == self.cron_secret:
            raise ConfigurationError("ADMIN_SECRET must be different from CRON_SECRET.")

    def validate_live(self):
        self.validate_cron_secret()
        self.validate_jisr()
        if not self.software_source_confirmed or not self.jisr_terminal_sn:
            raise ConfigurationError(
                "Confirm Jisr supports this software source, then set "
                "JISR_SOFTWARE_SOURCE_CONFIRMED=true and JISR_TERMINAL_SN."
            )
        self.validate_storage()

    def validate_storage(self):
        try:
            url = urlsplit(self.redis_url)
            port = url.port
        except ValueError:
            raise ConfigurationError("Set a valid Upstash HTTPS REST URL and REST token.") from None
        if (url.scheme != "https" or not (url.hostname or "").endswith(".upstash.io")
                or url.username or url.password or port not in (None, 443)
                or url.path or url.query or url.fragment or not self.redis_token):
            raise ConfigurationError("Set a valid Upstash HTTPS REST URL and REST token.")
