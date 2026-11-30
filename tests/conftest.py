"""Keep integrity keys/checkpoints from test databases out of the user's files."""
import pytest


@pytest.fixture(autouse=True)
def isolated_audit_storage(tmp_path,monkeypatch):
    monkeypatch.setenv('AUDIT_INTEGRITY_DIR',str(tmp_path/'audit-integrity'))
    monkeypatch.delenv('AUDIT_HMAC_KEY',raising=False)
    monkeypatch.delenv('AUDIT_DATABASE_ID',raising=False)
