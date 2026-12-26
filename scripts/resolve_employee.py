from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.jisr import JisrClient
from scripts.env import load_local_env


def main():
    load_local_env()
    settings = Settings.from_env()
    settings.validate_jisr()
    settings.validate_identity()
    JisrClient(settings).resolve_employee(settings.full_name, settings.employee_code)
    print("Verified: your full name and Jisr employee number match one active employee.")


if __name__ == "__main__":
    try:
        main()
    except (ConfigurationError, UpstreamError) as error:
        raise SystemExit(str(error)) from None
