"""Suite-wide guards."""

import pytest


@pytest.fixture(autouse=True)
def _no_real_ntfy(monkeypatch):
    """Never push to Ron's real ntfy topic from a test. In the live
    checkout .env holds RON_ALERT_URL; an empty value in the environment
    wins over it (load_dotenv never overrides), in this process and in any
    subprocess a test starts."""
    monkeypatch.setenv('RON_ALERT_URL', '')
    from notifications import ntfy
    monkeypatch.setattr(ntfy, '_env_loaded', True)
