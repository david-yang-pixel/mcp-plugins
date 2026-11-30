import json
from pathlib import Path

import pytest

from difyctl_mcp.policy import PolicyError, check_input
from difyctl_mcp.settings import Settings

DESCRIPTOR = {"input": {"properties": {"app_id": {"type": "string"}, "include_secret": {"type": "boolean"}}}}


def test_include_secret_blocked_by_default():
    assert not Settings.from_env({}).allow_include_secret
    with pytest.raises(PolicyError) as err:
        check_input("export.console_app.dsl", DESCRIPTOR, {"app_id": "a", "include_secret": True})
    assert err.value.code == "forbidden_input"


@pytest.mark.parametrize("value", ["true", "1", "yes", "TRUE"])
def test_include_secret_allowed_when_enabled(value):
    settings = Settings.from_env({"DIFYCTL_ALLOW_INCLUDE_SECRET": value})
    assert settings.allow_include_secret
    assert check_input("export.console_app.dsl", DESCRIPTOR, {"app_id": "a", "include_secret": True},
                       allow_include_secret=settings.allow_include_secret)


def test_deployment_defaults_allow_cleanup_without_exporting_secrets():
    deployment = Path(__file__).resolve().parents[1] / "deploy" / "runtime.json"
    settings = Settings.from_env(json.loads(deployment.read_text())["environment"])
    assert not settings.allow_include_secret
    assert settings.max_account_runs == 12
    assert "difyctl:destructive" in settings.service_scopes
