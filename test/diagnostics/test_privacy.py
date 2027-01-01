import pytest

from chipcompiler.diagnostics.core.model import build_diagnostic_record
from chipcompiler.diagnostics.core.privacy import project_diagnostic_for_audience, safe_redact_text


@pytest.mark.parametrize(
    "path",
    ["/tmp/ecos_qa_cli_alpha1/init_tests/proj_blank", "/work/ecc_project_baseline/rtl/gcd.v"],
)
def test_local_diagnostics_keep_project_paths(path):
    record = build_diagnostic_record(code="source.invalid", summary=path)
    assert safe_redact_text(path, strip_paths=False) == path
    assert project_diagnostic_for_audience(record, "cli_user")["summary"] == path


@pytest.mark.parametrize(
    "token",
    [
        "ecos_pat_12345678",
        "ecc_sk_abcdefgh",
        "ecos_tok_12345678",
        "ecc_pk_12345678",
        "sk_live_12345678",
        "pat_12345678",
        "ghp_12345678",
        "Bearer 12345678",
    ],
)
def test_local_diagnostics_redact_tokens(token):
    record = build_diagnostic_record(code="source.invalid", summary=token)
    assert safe_redact_text(token, strip_paths=False) == "[REDACTED_SECRET]"
    assert project_diagnostic_for_audience(record, "cli_user")["summary"] == "[REDACTED_SECRET]"
