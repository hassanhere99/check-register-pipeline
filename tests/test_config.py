import pytest

from crp.config import get_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)


def test_missing_contact_email_is_refused():
    with pytest.raises(SystemExit, match="CONTACT_EMAIL"):
        get_settings()


def test_empty_contact_email_is_refused(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "")
    with pytest.raises(SystemExit):
        get_settings()


def test_placeholder_contact_email_is_refused(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "you@example.com")
    with pytest.raises(SystemExit):
        get_settings()


def test_real_contact_email_goes_into_the_user_agent(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "me@example.org")
    assert "me@example.org" in get_settings().user_agent


def test_placeholder_in_dotenv_file_is_refused(tmp_path):
    (tmp_path / ".env").write_text("CONTACT_EMAIL=you@example.com\n")
    with pytest.raises(SystemExit):
        get_settings()
