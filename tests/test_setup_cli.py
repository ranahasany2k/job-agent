"""Tests for outreach.setup_cli (offline; never opens a browser or reads the real .env)."""
from __future__ import annotations

import pytest

from outreach import setup_cli


def test_check_env_keys_hides_secret_and_reports_statuses(tmp_path, capsys, monkeypatch):
    env_file = tmp_path / ".env"
    k1, k2 = setup_cli.REQUIRED_ENV_KEYS[:2]
    env_file.write_text(f"{k1}=SECRETVALUE123\n# {k2}=ignored\n", encoding="utf-8")

    res = setup_cli.check_env_keys(env_file)
    assert res == [("OK", k1), ("MISSING", k2)]

    # Run full report function pointing at tmp files/dirs so real .env is never touched
    monkeypatch.setattr(setup_cli, "check_packages", lambda: [("OK", "package: flask")])
    monkeypatch.setattr(setup_cli, "check_browsers", lambda env=None, localappdata=None: [("OK", "playwright chromium")])
    monkeypatch.setattr(setup_cli, "check_latex", lambda: [("OK", "pdflatex: /usr/bin/pdflatex")])

    profile_file = tmp_path / "profile.yaml"
    profile_file.write_text("phone: '+1'\nsalary: {min: 1}\nnotice_period: 1m\nyears_experience: {ai: 3}\nvisa: {pk: citizen}\n", encoding="utf-8")
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    (sess_dir / "linkedin.json").write_text("{}", encoding="utf-8")
    (sess_dir / "wellfound.json").write_text("{}", encoding="utf-8")

    rc = setup_cli.run_check(env_path=env_file, profile_path=profile_file, sessions_dir=sess_dir)
    out = capsys.readouterr().out
    assert rc == 1  # k2 is MISSING
    assert "SECRETVALUE123" not in out
    assert f"[OK] env: {k1}" in out
    assert f"[MISSING] env: {k2}" in out


def test_check_env_keys_missing_file_and_empty_value(tmp_path):
    missing_env = tmp_path / "nope.env"
    res = setup_cli.check_env_keys(missing_env)
    assert all(status == "MISSING" for status, _ in res)
    assert [name for _, name in res] == list(setup_cli.REQUIRED_ENV_KEYS)

    empty_env = tmp_path / ".env"
    k1, k2 = setup_cli.REQUIRED_ENV_KEYS[:2]
    empty_env.write_text(f"{k1}=\n{k2}=\"\"\n", encoding="utf-8")
    assert setup_cli.check_env_keys(empty_env) == [("MISSING", k1), ("MISSING", k2)]


def test_check_profile_flags_empty_and_keeps_filled():
    profile_dict = {
        "phone": "",
        "visa": {},
        "salary": {"min": 5000, "currency": "USD"},
        "notice_period": None,
        # years_experience intentionally omitted
    }
    res = setup_cli.check_profile(profile_dict)
    by_field = {msg.split(".", 1)[1].split(":")[0].split()[0]: status for status, msg in res}
    assert by_field["phone"] == "WARN"
    assert by_field["visa"] == "WARN"
    assert by_field["notice_period"] == "WARN"
    assert by_field["years_experience"] == "WARN"
    assert by_field["salary"] == "OK"


def test_check_browsers_with_env_and_localappdata(tmp_path):
    empty_dir = tmp_path / "empty_browsers"
    empty_dir.mkdir()
    res_empty = setup_cli.check_browsers(env={"PLAYWRIGHT_BROWSERS_PATH": str(empty_dir)})
    assert res_empty[0][0] == "MISSING"

    browsers_dir = tmp_path / "browsers"
    (browsers_dir / "chromium-1234").mkdir(parents=True)
    res_ok = setup_cli.check_browsers(env={"PLAYWRIGHT_BROWSERS_PATH": str(browsers_dir)})
    assert res_ok[0][0] == "OK"

    la_dir = tmp_path / "localappdata"
    (la_dir / "ms-playwright" / "chromium-9999").mkdir(parents=True)
    res_la = setup_cli.check_browsers(env={}, localappdata=str(la_dir))
    assert res_la[0][0] == "OK"


def test_check_sessions_linkedin_only(tmp_path):
    (tmp_path / "linkedin.json").write_text("{}", encoding="utf-8")
    res = setup_cli.check_sessions(tmp_path)
    assert len(res) == 2
    by_site = {("linkedin" if "linkedin" in msg else "wellfound"): (st, msg) for st, msg in res}
    assert by_site["linkedin"][0] == "OK"
    assert by_site["wellfound"][0] == "WARN"
    assert "login wellfound" in by_site["wellfound"][1]


def test_check_latex_and_packages(monkeypatch):
    monkeypatch.setattr(setup_cli.shutil, "which", lambda cmd: "C:/texlive/pdflatex.exe" if cmd == "pdflatex" else None)
    ok_res = setup_cli.check_latex()
    assert ok_res[0][0] == "OK"
    assert "pdflatex.exe" in ok_res[0][1]

    monkeypatch.setattr(setup_cli.shutil, "which", lambda cmd: None)
    miss_res = setup_cli.check_latex()
    assert miss_res[0][0] == "MISSING"

    def fake_import(name):
        if name == "jobspy":
            raise ImportError("no jobspy")
        return object()

    monkeypatch.setattr(setup_cli.importlib, "import_module", fake_import)
    pkg_res = setup_cli.check_packages()
    pkg_map = {msg.split(": ", 1)[1]: st for st, msg in pkg_res}
    assert pkg_map["flask"] == "OK"
    assert pkg_map["jobspy"] == "MISSING"


def test_main_login_rejects_unknown_site():
    with pytest.raises(SystemExit) as exc_info:
        setup_cli.main(["login", "facebook"])
    assert exc_info.value.code == 2
    assert setup_cli.login("facebook") == 2


def test_main_check_dispatches(monkeypatch):
    monkeypatch.setattr(setup_cli, "run_check", lambda: 0)
    assert setup_cli.main(["check"]) == 0


def test_run_check_returns_zero_when_only_warnings(tmp_path, capsys, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}=val" for k in setup_cli.REQUIRED_ENV_KEYS) + "\n", encoding="utf-8")
    profile_file = tmp_path / "profile.yaml"
    profile_file.write_text("name: Test\n", encoding="utf-8")
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()

    monkeypatch.setattr(setup_cli, "check_packages", lambda: [("OK", "package: flask")])
    monkeypatch.setattr(setup_cli, "check_browsers", lambda env=None, localappdata=None: [("OK", "playwright chromium")])
    monkeypatch.setattr(setup_cli, "check_latex", lambda: [("OK", "pdflatex: /usr/bin/pdflatex")])

    rc = setup_cli.run_check(env_path=env_file, profile_path=profile_file, sessions_dir=sess_dir)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[WARN]" in out
    assert "[MISSING]" not in out
