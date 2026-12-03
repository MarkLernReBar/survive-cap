"""The demo and CLI are runnable checks, not just narration."""

from __future__ import annotations

import json

from conftest import WORKER, build_snapshot_payload

from survive_cap import cli
from survive_cap.demo import run_demo
from survive_cap.optimizer import seal_snapshot_payload


def test_demo_passes():
    assert run_demo() == 0


def test_cli_default_runs_the_demo(capsys):
    assert cli.main([]) == 0
    assert "All demonstrations passed." in capsys.readouterr().out


def test_cli_forecast_reads_a_sealed_snapshot(tmp_path, capsys):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(seal_snapshot_payload(build_snapshot_payload())), encoding="utf-8")
    assert cli.main(["forecast", "--snapshot", str(path), "--owner", WORKER]) == 0
    out = capsys.readouterr().out
    assert "recommended new items  : 8" in out


def test_cli_forecast_emits_json(tmp_path, capsys):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(seal_snapshot_payload(build_snapshot_payload())), encoding="utf-8")
    assert cli.main(["forecast", "--snapshot", str(path), "--owner", WORKER, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["recommended_start_count"] == 8
    assert len(payload["output_digest"]) == 64


def test_cli_forecast_rejects_a_tampered_snapshot(tmp_path, capsys):
    payload = seal_snapshot_payload(build_snapshot_payload())
    payload["lanes"][0]["inventory_available_count"] = 3  # type: ignore[index]
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert cli.main(["forecast", "--snapshot", str(path), "--owner", WORKER]) == cli.EXIT_INPUT
    assert "digest does not match" in capsys.readouterr().err


def test_cli_forecast_rejects_a_missing_file(tmp_path, capsys):
    missing = tmp_path / "nope.json"
    assert cli.main(["forecast", "--snapshot", str(missing), "--owner", WORKER]) == cli.EXIT_INPUT
