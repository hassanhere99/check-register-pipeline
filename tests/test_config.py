from decimal import Decimal

import pytest

from crp.config import get_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)


def test_missing_contact_email_is_refused():
    with pytest.raises(SystemExit, match="CONTACT_EMAIL in .env or as an environment variable"):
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


# ---- the LLM settings -----------------------------------------------------------------------

LLM_VARS = (
    "LLM_PROVIDER LLM_MODEL LLM_BASE_URL LLM_API_KEY LLM_VISION LLM_MAX_TOKENS LLM_NUM_CTX "
    "LLM_IMAGE_DPI LLM_TIMEOUT_SECONDS LLM_PRICE_IN_PER_MTOK LLM_PRICE_OUT_PER_MTOK "
    "ANTHROPIC_API_KEY OPENAI_API_KEY CRP_OLLAMA_URL"
).split()


@pytest.fixture
def llm_env(monkeypatch):
    for name in LLM_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTACT_EMAIL", "me@example.org")
    return monkeypatch


def test_llm_defaults_are_local_ollama_with_no_model(llm_env):
    s = get_settings()
    assert (s.llm_provider, s.llm_model, s.llm_base_url) == ("ollama", "", "http://localhost:11434")
    assert (s.llm_vision, s.llm_max_tokens, s.llm_num_ctx) == (False, 2048, 8192)
    assert (s.llm_image_dpi, s.llm_timeout_seconds) == (150, 900.0)
    assert (s.llm_price_in_per_mtok, s.llm_price_out_per_mtok) == (None, None)


def test_provider_changes_the_defaults(llm_env):
    llm_env.setenv("LLM_PROVIDER", "OpenAI")
    s = get_settings()
    assert (s.llm_provider, s.llm_base_url, s.llm_vision) == (
        "openai", "https://api.openai.com/v1", True,
    )  # fmt: skip
    llm_env.setenv("LLM_PROVIDER", "anthropic")
    s = get_settings()
    assert (s.llm_base_url, s.llm_vision) == ("", True)
    llm_env.setenv("LLM_BASE_URL", "https://proxy.example/")
    assert get_settings().llm_base_url == "https://proxy.example/"


def test_unknown_provider_is_refused(llm_env):
    llm_env.setenv("LLM_PROVIDER", "gemini")
    with pytest.raises(SystemExit, match="LLM_PROVIDER"):
        get_settings()


def test_model_is_not_needed_unless_a_llm_run_asks_for_it(llm_env):
    assert get_settings().llm_model == ""  # text, ocr and validate runs never look at it


def test_api_key_falls_back_to_the_providers_own_variable(llm_env):
    llm_env.setenv("LLM_PROVIDER", "anthropic")
    llm_env.setenv("ANTHROPIC_API_KEY", "sk-ant")
    assert get_settings().llm_api_key == "sk-ant"
    llm_env.setenv("LLM_API_KEY", "explicit")
    assert get_settings().llm_api_key == "explicit"
    llm_env.delenv("LLM_API_KEY")
    llm_env.setenv("LLM_PROVIDER", "openai")
    llm_env.setenv("OPENAI_API_KEY", "sk-oai")
    assert get_settings().llm_api_key == "sk-oai"
    llm_env.setenv("LLM_PROVIDER", "ollama")
    assert get_settings().llm_api_key == ""  # not used there, not borrowed


def test_numbers_and_flags_are_parsed(llm_env):
    for name, value in {
        "LLM_VISION": "yes", "LLM_MAX_TOKENS": "512", "LLM_NUM_CTX": "4096",
        "LLM_IMAGE_DPI": "200", "LLM_TIMEOUT_SECONDS": "30.5",
        "LLM_PRICE_IN_PER_MTOK": "3", "LLM_PRICE_OUT_PER_MTOK": "0.5",
    }.items():  # fmt: skip
        llm_env.setenv(name, value)
    s = get_settings()
    assert (s.llm_vision, s.llm_max_tokens) == (True, 512)
    assert (s.llm_num_ctx, s.llm_image_dpi) == (4096, 200)
    assert s.llm_timeout_seconds == 30.5
    assert (s.llm_price_in_per_mtok, s.llm_price_out_per_mtok) == (Decimal("3"), Decimal("0.5"))


@pytest.mark.parametrize(
    "name,value",
    [("LLM_PRICE_IN_PER_MTOK", "-1"), ("LLM_PRICE_OUT_PER_MTOK", "-0.01"),
     ("LLM_PRICE_IN_PER_MTOK", "cheap"), ("LLM_PRICE_IN_PER_MTOK", "NaN"),
     ("LLM_MAX_TOKENS", "0"), ("LLM_NUM_CTX", "lots"), ("LLM_VISION", "maybe"),
     ("LLM_TIMEOUT_SECONDS", "-5")],
)  # fmt: skip
def test_bad_values_are_refused_by_name(llm_env, name, value):
    llm_env.setenv(name, value)
    with pytest.raises(SystemExit, match=name):
        get_settings()


def test_zero_price_is_allowed(llm_env):
    llm_env.setenv("LLM_PRICE_IN_PER_MTOK", "0")
    assert get_settings().llm_price_in_per_mtok == Decimal(0)


_ENV_NAMES = ("CONTACT_EMAIL", "LLM_PROVIDER", "LLM_MODEL", "LLM_BASE_URL")


def _read_env(monkeypatch, tmp_path, text):
    for name in _ENV_NAMES:  # setenv first so monkeypatch removes what load_env adds
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    (tmp_path / ".env").write_text(text)
    return get_settings(require_email=False)


def test_dotenv_inline_comment_is_stripped(monkeypatch, tmp_path):
    s = _read_env(monkeypatch, tmp_path, "CONTACT_EMAIL=me@example.org   # who to call\n")
    assert s.contact_email == "me@example.org"


def test_dotenv_provider_with_option_list_comment_is_valid(monkeypatch, tmp_path):
    text = "LLM_PROVIDER=ollama          # anthropic | ollama | openai\n"
    assert _read_env(monkeypatch, tmp_path, text).llm_provider == "ollama"


def test_dotenv_hash_without_space_is_kept(monkeypatch, tmp_path):
    s = _read_env(monkeypatch, tmp_path, "LLM_MODEL=a#b\n")
    assert s.llm_model == "a#b"


def test_dotenv_hash_inside_quotes_is_kept(monkeypatch, tmp_path):
    s = _read_env(monkeypatch, tmp_path, 'LLM_MODEL="a # b"\n')
    assert s.llm_model == "a # b"


def test_dotenv_comment_after_closing_quote_is_ignored(monkeypatch, tmp_path):
    text = "LLM_MODEL='my model'  # note\nCONTACT_EMAIL=\"me@example.org\" # x\n"
    s = _read_env(monkeypatch, tmp_path, text)
    assert (s.llm_model, s.contact_email) == ("my model", "me@example.org")


def test_dotenv_export_prefix_is_accepted(monkeypatch, tmp_path):
    text = "# comment\n\nexport LLM_PROVIDER=openai\nexport  CONTACT_EMAIL=me@example.org\n"
    s = _read_env(monkeypatch, tmp_path, text)
    assert (s.llm_provider, s.contact_email) == ("openai", "me@example.org")


def test_real_environment_beats_dotenv(monkeypatch, tmp_path):
    _read_env(monkeypatch, tmp_path, "")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    (tmp_path / ".env").write_text("LLM_PROVIDER=openai  # nope\n")
    assert get_settings(require_email=False).llm_provider == "anthropic"


def test_matching_settings_have_defaults_and_read_the_environment(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "me@example.org")
    s = get_settings()
    assert (s.merge_at, s.review_at) == (92, 80) and s.payee_kinds_csv.name == "payee_kinds.csv"
    monkeypatch.setenv("MERGE_AT", "95.5")
    monkeypatch.setenv("REVIEW_AT", "85")
    monkeypatch.setenv("PAYEE_KINDS_CSV", "mine.csv")
    s = get_settings()
    assert (s.merge_at, s.review_at, str(s.payee_kinds_csv)) == (95.5, 85, "mine.csv")


def test_a_bad_threshold_is_refused(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "me@example.org")
    monkeypatch.setenv("MERGE_AT", "high")
    with pytest.raises(SystemExit, match="MERGE_AT"):
        get_settings()


# ---- CRP_OLLAMA_URL: the ollama default address, for Docker --------------------------------


def test_ollama_with_blank_base_url_uses_crp_ollama_url(llm_env):
    llm_env.setenv("CRP_OLLAMA_URL", "http://host.docker.internal:11434")
    llm_env.setenv("LLM_BASE_URL", "")
    assert get_settings().llm_base_url == "http://host.docker.internal:11434"


def test_ollama_without_crp_ollama_url_is_localhost(llm_env):
    llm_env.setenv("CRP_OLLAMA_URL", "  ")
    assert get_settings().llm_base_url == "http://localhost:11434"


def test_dotenv_provider_openai_ignores_crp_ollama_url(monkeypatch, tmp_path):
    monkeypatch.setenv("CRP_OLLAMA_URL", "http://host.docker.internal:11434")
    s = _read_env(monkeypatch, tmp_path, "LLM_PROVIDER=openai\nLLM_BASE_URL=\n")
    assert (s.llm_provider, s.llm_base_url) == ("openai", "https://api.openai.com/v1")


def test_dotenv_provider_anthropic_ignores_crp_ollama_url(monkeypatch, tmp_path):
    monkeypatch.setenv("CRP_OLLAMA_URL", "http://host.docker.internal:11434")
    s = _read_env(monkeypatch, tmp_path, "LLM_PROVIDER=anthropic\n")
    assert (s.llm_provider, s.llm_base_url) == ("anthropic", "")


def test_dotenv_ollama_with_blank_base_url_uses_crp_ollama_url(monkeypatch, tmp_path):
    monkeypatch.setenv("CRP_OLLAMA_URL", "http://host.docker.internal:11434")
    s = _read_env(monkeypatch, tmp_path, "LLM_PROVIDER=ollama\nLLM_BASE_URL=\n")
    assert s.llm_base_url == "http://host.docker.internal:11434"


def test_explicit_base_url_always_wins(llm_env, monkeypatch, tmp_path):
    llm_env.setenv("CRP_OLLAMA_URL", "http://host.docker.internal:11434")
    llm_env.setenv("LLM_BASE_URL", "http://gpu-box:11434")
    assert get_settings().llm_base_url == "http://gpu-box:11434"
    llm_env.setenv("LLM_PROVIDER", "openai")
    assert get_settings().llm_base_url == "http://gpu-box:11434"


def test_dotenv_base_url_beats_crp_ollama_url(monkeypatch, tmp_path):
    monkeypatch.setenv("CRP_OLLAMA_URL", "http://host.docker.internal:11434")
    s = _read_env(monkeypatch, tmp_path, "LLM_BASE_URL=http://gpu-box:11434\n")
    assert s.llm_base_url == "http://gpu-box:11434"
