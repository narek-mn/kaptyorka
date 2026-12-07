"""paths.is_own_hub: the hub host is joined through its LAN address, not only localhost."""
import pytest

from kaptyorka import paths


def test_own_hub_by_the_machines_own_lan_address():
    ip = paths.outbound_ip()
    if ip.startswith("127."):
        pytest.skip("no LAN address here")
    assert paths.is_own_hub(f"http://{ip}:8765", {"port": 8765})  # hub.json without a host
    assert paths.is_own_hub("http://127.0.0.1:8765", {"port": 8765})
    assert not paths.is_own_hub(f"http://{ip}:9001", {"port": 8765})  # another port
    assert not paths.is_own_hub("http://192.0.2.1:8765", {"port": 8765})  # someone else's


def test_own_hub_after_tls_on_by_its_https_port():
    """After `kaptyorka tls on` the hub machine's own bridge uses https on the TLS port: `start`,
    `doctor` and the rest must still see it as this machine's hub."""
    saved = {"port": 8765, "host": "10.0.0.5", "tls": {"mode": "both", "use": "https", "port": 8766}}
    assert paths.is_own_hub("https://10.0.0.5:8766", saved)
    assert paths.is_own_hub("https://127.0.0.1:8766", {**saved, "tls": {**saved["tls"], "mode": "only"}})
    assert paths.is_own_hub("http://10.0.0.5:8765", saved)
    assert not paths.is_own_hub("http://10.0.0.5:8766", saved)        # the TLS port only over https
    assert not paths.is_own_hub("https://10.0.0.5:8766", {"port": 8765, "host": "10.0.0.5"})  # tls off
    assert not paths.is_own_hub("https://192.0.2.1:8766", saved)      # someone else's
