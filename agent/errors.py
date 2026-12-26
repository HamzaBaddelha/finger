class ConfigurationError(Exception):
    """A safe, actionable configuration message (never include credentials)."""


class UpstreamError(Exception):
    """An upstream operation failed; its response must not be exposed."""


class IdentityMismatch(Exception):
    """Supplied identity fields do not identify the same active employee."""
