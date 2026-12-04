"""Settings from the environment."""

import pytest

from yamlo.settings import load


@pytest.mark.parametrize(
    "value, port",
    [
        (None, 8080),
        ("9000", 9000),
        # a Service named yamlo in the namespace: Kubernetes' service link
        ("tcp://10.0.0.1:8080", 8080),
        ("tcp://10.0.0.1:9999", 8080),
    ],
)
def test_port(monkeypatch, value, port):
    if value is None:
        monkeypatch.delenv("YAMLO_PORT", raising=False)
    else:
        monkeypatch.setenv("YAMLO_PORT", value)
    assert load().port == port


def test_a_port_that_is_not_a_number_is_refused(monkeypatch):
    monkeypatch.setenv("YAMLO_PORT", "eighty")
    with pytest.raises(SystemExit, match="YAMLO_PORT must be a port number"):
        load()
