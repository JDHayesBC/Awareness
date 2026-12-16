"""UPS event handler: order, limits, blips, and that it is a dry run by default."""
import importlib.util
import subprocess
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "ups_power", Path(__file__).resolve().parent.parent / "scripts" / "ups_power.py")


@pytest.fixture
def ups(tmp_path, monkeypatch):
    m = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(m)
    for name in ("STATE", "LOG", "LOCK"):
        monkeypatch.setattr(m, name, tmp_path / name)
    m.calls, m.slept, m.fail = [], [], lambda cmd: None

    def fake_run(cmd, timeout=None, **k):
        assert timeout, "every step needs a time limit"
        m.calls.append(" ".join(map(str, cmd)))
        m.fail(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    monkeypatch.setattr(m.time, "sleep", m.slept.append)
    return m


def at(m, text):
    hits = [i for i, c in enumerate(m.calls) if text in c]
    assert hits, f"{text!r} not in {m.calls}"
    return hits[0]


@pytest.mark.parametrize("cmd", ["on-battery", "power-back", "shutdown", "bring-back", "status"])
def test_dry_run_touches_nothing(ups, cmd):
    ups.main([cmd])
    assert ups.calls == [] and not ups.STATE.exists()


def test_shutdown_order(ups):
    assert ups.main(["shutdown", "--go"]) == 0
    order = [at(ups, t) for t in ("power_notice.py shutdown", "kg-ingest.timer",
                                  "lyra-backup.service", "caia-haven.service", " stop -t 30", "sync")]
    assert order == sorted(order)
    assert not any("corrade" in c for c in ups.calls)


def test_a_hung_step_does_not_stop_the_stack_from_stopping(ups):
    def fail(cmd):
        if "systemctl" in cmd or "power_notice" in str(cmd):
            raise subprocess.TimeoutExpired(cmd, 1)
    ups.fail = fail
    assert ups.main(["shutdown", "--go"]) == 1
    at(ups, " stop -t 30"), at(ups, "sync")


def test_second_shutdown_is_ignored(ups):
    ups.main(["shutdown", "--go"])
    n = len(ups.calls)
    ups.main(["shutdown", "--go"])
    assert len(ups.calls) == n


def test_blip_sends_nothing(ups, monkeypatch):
    # power returns during the wait, as a second process would report it
    monkeypatch.setattr(ups.time, "sleep", lambda s: ups.main(["power-back", "--go"]))
    ups.main(["on-battery", "--go"])
    assert ups.calls == [] and ups.get_phase() == "normal"


def test_outage_then_power_back(ups, monkeypatch):
    ups.main(["on-battery", "--go"])
    assert ups.slept == [ups.BLIP_S]
    at(ups, "power_notice.py battery"), at(ups, "stop kg-ingest.timer")
    assert not any("lyra-backup.service" in c for c in ups.calls)  # a running backup may finish
    ups.calls.clear()
    real = ups.time.time
    monkeypatch.setattr(ups.time, "time", lambda: real() + 600)
    ups.main(["power-back", "--go"])
    at(ups, "start kg-ingest.timer"), at(ups, "power_notice.py allclear")


def test_power_back_after_shutdown_began(ups):
    ups.main(["shutdown", "--go"])
    ups.calls.clear()
    ups.main(["power-back", "--go"])
    assert len(ups.calls) == 1 and "restarting-anyway" in ups.calls[0]


def test_state_from_an_earlier_boot_is_over(ups, monkeypatch):
    ups.set_phase("shutdown")
    monkeypatch.setattr(ups, "boot_id", lambda: "next-boot")
    assert ups.get_phase() == "normal"
