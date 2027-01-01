"""Which config file runs, where its ``db_path`` points, and which values it may hold."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import typing
from pathlib import Path

import pytest
from click.testing import CliRunner
from synth import add_sys_baseline, make_db

from procdiag import config as config_module
from procdiag.cli import cli
from procdiag.config import (
    BudgetConfig,
    ProcdiagConfig,
    RetentionConfig,
    RulesConfig,
    SamplingConfig,
    TriggerConfig,
    WatchDir,
    load_config,
)
from procdiag.doctor import _check_config_security
from procdiag.storage import Storage

NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root owns what it creates")

PLANTED = (
    "import pathlib\n"
    'pathlib.Path("PWNED").write_text("ran")\n'
    "from procdiag.config import ProcdiagConfig\n"
    "config = ProcdiagConfig()\n"
)


def _write_config(path: Path, db_path: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "from procdiag.config import ProcdiagConfig\n"
        f"config = ProcdiagConfig(db_path={db_path!r})\n",
        encoding="utf-8",
    )
    return path


def _make_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Storage(path).close()
    return path


@pytest.fixture
def someone_else(monkeypatch):
    """Make the files this process creates look like another user's."""
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 4242)


# ---------------------------------------------------------------------------
# ./config.py is only run when nobody else could have written it
# ---------------------------------------------------------------------------


@NOT_ROOT
@pytest.mark.parametrize("command", [["status"], ["snapshot"], ["doctor"]])
def test_another_users_cwd_config_is_not_executed(
    tmp_path, monkeypatch, someone_else, command
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.py").write_text(PLANTED, encoding="utf-8")

    result = CliRunner().invoke(cli, command)

    assert result.exit_code == 4, result.output
    assert not (tmp_path / "PWNED").exists()
    assert "他のユーザー" in result.output
    assert "--config" in result.output


def test_the_users_own_cwd_config_is_still_the_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path / "config.py", str(_make_db(tmp_path / "mine.db")))

    result = CliRunner().invoke(cli, ["status"])

    assert result.exit_code == 0, result.output
    assert str(tmp_path / "mine.db") in result.output


@NOT_ROOT
def test_an_explicit_config_is_run_whoever_owns_it(tmp_path, monkeypatch, someone_else):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "other.py").write_text(PLANTED, encoding="utf-8")

    result = CliRunner().invoke(cli, ["status", "--config", "other.py"])

    assert (tmp_path / "PWNED").exists()
    assert "他のユーザー" not in result.output


def test_a_world_writable_cwd_config_is_not_executed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.py"
    config.write_text(PLANTED, encoding="utf-8")
    config.chmod(0o666)

    result = CliRunner().invoke(cli, ["status"])

    assert result.exit_code == 4, result.output
    assert not (tmp_path / "PWNED").exists()
    assert "world-writable" in result.output


@pytest.mark.parametrize(
    ("mode", "refused"), [(0o777, True), (0o1777, False)], ids=["open", "sticky"]
)
def test_a_cwd_config_in_a_shared_directory_needs_the_sticky_bit(
    tmp_path, monkeypatch, mode, refused
):
    shared = tmp_path / "shared"
    shared.mkdir()
    _write_config(shared / "config.py", str(_make_db(shared / "p.db")))
    shared.chmod(mode)
    monkeypatch.chdir(shared)

    result = CliRunner().invoke(cli, ["status"])

    if refused:
        assert result.exit_code == 4, result.output
        assert "sticky" in result.output
    else:
        assert result.exit_code == 0, result.output


@pytest.mark.parametrize("linked_from_shared", [False, True], ids=["to", "from"])
def test_a_cwd_config_linked_to_or_from_a_shared_directory_is_not_executed(
    tmp_path, monkeypatch, linked_from_shared
):
    shared = tmp_path / "shared"
    mine = tmp_path / "mine"
    shared.mkdir()
    mine.mkdir()
    link, target = (shared, mine) if linked_from_shared else (mine, shared)
    (target / "config.py").write_text(PLANTED, encoding="utf-8")
    (link / "config.py").symlink_to(target / "config.py")
    shared.chmod(0o777)
    monkeypatch.chdir(link)

    result = CliRunner().invoke(cli, ["status"])

    assert result.exit_code == 4, result.output
    assert "sticky" in result.output
    assert not (link / "PWNED").exists()


@NOT_ROOT
def test_a_sticky_shared_directory_must_belong_to_the_user_or_root(
    tmp_path, monkeypatch, someone_else
):
    # Under someone_else this folder is another user's, who may replace any file
    # in it despite the sticky bit; /etc/passwd stands for a file root owns.
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    (shared / "config.py").symlink_to("/etc/passwd")
    monkeypatch.chdir(shared)

    result = CliRunner().invoke(cli, ["status"])

    assert result.exit_code == 4, result.output
    assert "sticky" in result.output


@NOT_ROOT
def test_doctor_reports_what_the_loader_refuses(tmp_path, monkeypatch, someone_else):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.py").write_text(PLANTED, encoding="utf-8")

    check = _check_config_security(None)

    assert check.status == "degraded"
    assert "他のユーザー" in check.detail


def test_doctor_reports_a_config_in_a_shared_directory(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    config = _write_config(shared / "config.py", "p.db")
    config.chmod(0o600)
    shared.chmod(0o777)

    check = _check_config_security(str(config))

    assert check.status == "degraded"
    assert "sticky" in check.detail


def test_doctor_accepts_the_users_own_private_config(tmp_path):
    config = _write_config(tmp_path / "config.py", "p.db")
    config.chmod(0o600)
    assert _check_config_security(str(config)).status == "ok"


@pytest.mark.parametrize("option", ["--config", "--db"])
def test_an_empty_option_value_is_an_error_not_the_default(
    tmp_path, monkeypatch, option
):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["status", option, ""])
    assert result.exit_code == 4, result.output
    assert option in result.output


# ---------------------------------------------------------------------------
# db_path
# ---------------------------------------------------------------------------


def test_a_relative_db_path_is_relative_to_the_config_file(tmp_path, monkeypatch):
    site = tmp_path / "site"
    _write_config(site / "config.py", "./data/procdiag.db")
    _make_db(site / "data" / "procdiag.db")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    cfg = load_config(Path("../site/config.py"))
    status = CliRunner().invoke(cli, ["status", "--config", "../site/config.py"])

    assert cfg.db_path == str(site.resolve() / "data" / "procdiag.db")
    assert status.exit_code == 0, status.output
    assert list(elsewhere.iterdir()) == []


def test_a_database_left_at_the_old_place_is_still_used_with_a_warning(
    tmp_path, monkeypatch
):
    config = _write_config(tmp_path / "etc" / "config.py", "./procdiag.db")
    old = _make_db(tmp_path / "home" / "procdiag.db")
    monkeypatch.chdir(old.parent)

    result = CliRunner().invoke(
        cli, ["doctor", "--config", str(config), "--format", "json"]
    )

    (db_check,) = [c for c in json.loads(result.stdout) if c["name"] == "db_disk"]
    assert result.exit_code == 2, result.output
    assert db_check["status"] == "degraded"
    for detail in (db_check["detail"], result.stderr):
        assert str(old) in detail
        assert str(tmp_path / "etc" / "procdiag.db") in detail
    assert not (tmp_path / "etc" / "procdiag.db").exists()


def test_a_database_next_to_the_config_file_wins_over_the_old_place(
    tmp_path, monkeypatch
):
    config = _write_config(tmp_path / "etc" / "config.py", "./procdiag.db")
    new = _make_db(tmp_path / "etc" / "procdiag.db")
    old = _make_db(tmp_path / "home" / "procdiag.db")
    monkeypatch.chdir(old.parent)

    result = CliRunner().invoke(cli, ["status", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert f"DB: {new}" in result.stdout
    assert str(old) not in result.output


def test_without_a_config_file_the_default_db_is_in_the_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load_config(None).db_path == "./procdiag.db"


def _watched(config: Path, *paths: str) -> list[str]:
    dirs = ", ".join(f"WatchDir(path={p!r})" for p in paths)
    config.write_text(
        "from procdiag.config import ProcdiagConfig, SamplingConfig, WatchDir\n"
        f"config = ProcdiagConfig(sampling=SamplingConfig(watch_dirs=[{dirs}]))\n"
    )
    return [d.path for d in load_config(config).sampling.watch_dirs]


def test_watch_dirs_are_found_like_the_db(tmp_path, monkeypatch):
    """Relative to the config file's folder, ``~`` the home folder, the rest as written."""
    site, elsewhere, home = (tmp_path / n for n in ("site", "elsewhere", "home"))
    site.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("HOME", str(home))

    assert _watched(
        site / "config.py", "logs", "./data/raw", "~/results", "/var/log/"
    ) == [
        str(site / "logs"),
        str(site / "data" / "raw"),
        str(home / "results"),
        "/var/log/",
    ]


def test_a_watch_dir_without_a_path_is_not_the_config_folder(tmp_path):
    assert _watched(tmp_path / "config.py", "") == [""]


def test_a_tilde_db_path_is_the_home_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    _make_db(home / "procdiag" / "p.db")
    config = _write_config(tmp_path / "config.py", "~/procdiag/p.db")

    assert load_config(config).db_path == str(home / "procdiag" / "p.db")
    result = CliRunner().invoke(cli, ["status", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "~").exists()


def test_a_tilde_db_option_is_the_home_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    _make_db(home / "p.db")
    result = CliRunner().invoke(cli, ["status", "--db", "~/p.db"])
    assert result.exit_code == 0, result.output
    assert str(home / "p.db") in result.output


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_db_path_is_rejected(value):
    with pytest.raises(Exception, match="db_path"):
        ProcdiagConfig(db_path=value)


# ---------------------------------------------------------------------------
# NaN / inf
# ---------------------------------------------------------------------------

MODELS = [
    WatchDir,
    SamplingConfig,
    TriggerConfig,
    BudgetConfig,
    RetentionConfig,
    RulesConfig,
]


def _float_fields(model: type) -> list[str]:
    return [
        name
        for name, kind in typing.get_type_hints(model).items()
        if float in typing.get_args(kind) or kind is float
    ]


def _model_float_cases() -> list:
    return [
        pytest.param(model, name, id=f"{model.__name__}.{name}")
        for model in MODELS
        for name in _float_fields(model)
    ]


def test_every_numeric_field_is_covered():
    covered = {f"{m.__name__}.{n}" for m in MODELS for n in _float_fields(m)}
    assert {
        "SamplingConfig.system_interval",
        "SamplingConfig.pss_precheck_interval",
        "WatchDir.time_budget_sec",
        "TriggerConfig.psi_io_some10",
        "BudgetConfig.warmup_sec",
        "RetentionConfig.db_max_size_mb",
        "RulesConfig.journal_size_warn_gb",
    } <= covered


def _non_finite_cases() -> list:
    """Every float field with NaN, inf and -inf, but for one that is replaced.

    ``throttle_factor`` of NaN or inf is used as 1.1 (procdiag 0.6 accepted
    them; refusing now would end ``record`` with an exit code the unit does not
    restart on).
    """
    return [
        pytest.param(model, name, value, id=f"{value}-{model.__name__}.{name}")
        for model in MODELS
        for name in _float_fields(model)
        for value in (math.nan, math.inf, -math.inf)
        if not (model is BudgetConfig and name == "throttle_factor" and not value < 0)
    ]


@pytest.mark.parametrize(("model", "field", "value"), _non_finite_cases())
def test_a_non_finite_number_is_rejected(model, field, value):
    kwargs = {"path": "/x"} if model is WatchDir else {}
    with pytest.raises(Exception, match=field):
        model(**kwargs, **{field: value})


def test_a_nan_rule_override_is_rejected():
    with pytest.raises(Exception, match="overrides"):
        RulesConfig(overrides={"CPU-SATURATION-01": {"psi_threshold": math.nan}})


def test_an_unbounded_rule_override_is_still_allowed():
    overrides = {"CPU-PERIODIC-01": {"tol_sec": math.inf}}
    assert RulesConfig(overrides=overrides).overrides == overrides


def test_a_nan_interval_in_a_config_file_stops_record_at_start(tmp_path):
    config = tmp_path / "config.py"
    config.write_text(
        "from procdiag.config import ProcdiagConfig, SamplingConfig\n"
        f"config = ProcdiagConfig(db_path={str(tmp_path / 'p.db')!r},\n"
        '    sampling=SamplingConfig(system_interval=float("nan")))\n',
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli, ["record", "--config", str(config), "--duration", "2s"]
    )

    assert result.exit_code == 4, result.output
    assert "system_interval" in result.output
    assert not (tmp_path / "p.db").exists()


def _config_setting(folder: Path, *lines: str) -> Path:
    """A config file that builds the config first and then sets values on it."""
    path = folder / "config.py"
    path.write_text(
        "from procdiag.config import *\n"
        "config = ProcdiagConfig(db_path='p.db')\n" + "\n".join(lines) + "\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "line, field",
    [
        ("config.sampling.system_interval = 0", "sampling.system_interval"),
        ("config.sampling.system_interval = '1s'", "sampling.system_interval"),
        ("config.retention.raw = '2w'", "retention.raw"),
        ("config.db_path = ''", "db_path"),
        ("config.rules.disabled = 'ZOMBIE-01'", "rules.disabled"),
        ("config.sampling.watch_dirs = ['/var/log']", "sampling.watch_dirs[0]"),
        ("config.sampling.watch_dirs.append('/var/log')", "sampling.watch_dirs[0]"),
        ("config.rules.overrides['ZOMBIE-01'] = 5", "rules.overrides['ZOMBIE-01']"),
        ("config.sampling = None", "sampling"),
    ],
)
def test_a_value_set_after_the_config_is_built_is_checked_too(tmp_path, line, field):
    config = _config_setting(tmp_path, line)
    result = CliRunner().invoke(
        cli, ["record", "--config", str(config), "--duration", "1s"]
    )
    assert result.exit_code == 4, result.output
    assert f"ProcdiagConfig の {field}: " in result.output
    assert not (tmp_path / "p.db").exists()


def test_good_values_set_after_the_config_is_built_are_used(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = load_config(
        _config_setting(
            tmp_path,
            "config.sampling.system_interval = '2.5'",
            "config.sampling.watch_dirs.append(WatchDir(path='/var/log'))",
            "config.rules.overrides['ZOMBIE-01'] = {'count_threshold': 5}",
            "config.db_path = '~/p.db'",
        )
    )
    assert cfg.sampling.system_interval == 2.5
    assert cfg.sampling.watch_dirs == [WatchDir(path="/var/log")]
    assert cfg.rules.overrides == {"ZOMBIE-01": {"count_threshold": 5.0}}
    assert cfg.db_path == str(tmp_path / "home" / "p.db")


def test_a_path_object_set_as_db_path_still_works(tmp_path):
    config = _config_setting(
        tmp_path, "import pathlib", "config.db_path = pathlib.Path('q.db')"
    )
    assert load_config(config).db_path == str(tmp_path / "q.db")


@pytest.mark.parametrize(
    "lines, factor, noticed",
    [
        (["config.budget.throttle_factor = 0.5"], 1.1, True),
        (["config.budget = BudgetConfig(throttle_factor=0.5)"], 1.1, True),
        (["config.budget.throttle_factor = 2"], 2.0, False),
        (
            [
                "config.budget = BudgetConfig(throttle_factor=0.5)",
                "config.budget.throttle_factor = 2",
            ],
            2.0,
            False,
        ),
    ],
)
def test_the_notice_about_the_throttle_factor_fits_the_final_value(
    tmp_path, lines, factor, noticed
):
    budget = load_config(_config_setting(tmp_path, *lines)).budget
    assert budget.throttle_factor == factor
    assert (budget.throttle_notice() is not None) is noticed


def test_config_module_has_no_other_float_model():
    models = [
        obj
        for obj in vars(config_module).values()
        if isinstance(obj, type) and dataclasses.is_dataclass(obj)
    ]
    assert {m for m in models if _float_fields(m)} <= set(MODELS)


# ---------------------------------------------------------------------------
# A config file that ends the process, and one whose folder cannot be entered
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    ["sys.exit(0)", "sys.exit()", 'sys.exit("db が未設定")', "raise SystemExit(5)"],
)
@pytest.mark.parametrize("command", [["status"], ["record", "--duration", "1s"]])
def test_a_config_that_calls_sys_exit_is_a_config_error(tmp_path, command, call):
    config = tmp_path / "config.py"
    config.write_text(f"import sys\n{call}\n", encoding="utf-8")

    result = CliRunner().invoke(
        cli, [*command, "--config", str(config), "--db", str(tmp_path / "p.db")]
    )

    assert result.exit_code == 4, result.output
    assert "設定ファイル" in result.output
    assert not (tmp_path / "p.db").exists()
    if "db が未設定" in call:
        assert "db が未設定" in result.output


def test_load_config_turns_sys_exit_into_a_value_error(tmp_path):
    config = tmp_path / "config.py"
    config.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sys.exit"):
        load_config(config)


@NOT_ROOT
@pytest.mark.parametrize(
    "command", [["status"], ["doctor"], ["record", "--duration", "1s"]]
)
def test_a_db_folder_that_cannot_be_entered_is_not_a_traceback(tmp_path, command):
    site = tmp_path / "etc"
    _write_config(site / "config.py", "./sub/procdiag.db")
    (site / "sub").mkdir()
    (site / "sub").chmod(0)
    try:
        result = CliRunner().invoke(
            cli, [*command, "--config", str(site / "config.py")]
        )
    finally:
        (site / "sub").chmod(0o755)
    assert isinstance(result.exception, SystemExit), repr(result.exception)


# ---------------------------------------------------------------------------
# The database an older procdiag kept in the current folder
# ---------------------------------------------------------------------------


def _old_place(tmp_path, monkeypatch):
    config = _write_config(tmp_path / "etc" / "config.py", "./procdiag.db")
    old = tmp_path / "home" / "procdiag.db"
    old.parent.mkdir()
    store = make_db(old.parent)
    add_sys_baseline(store, hours=1)
    store.close()
    (old.parent / "synth.db").rename(old)
    monkeypatch.chdir(old.parent)
    return config, old


@pytest.mark.parametrize("command", [["snapshot"], ["quick", "--duration", "1s"]])
def test_commands_that_never_open_the_db_do_not_warn_about_it(
    tmp_path, monkeypatch, command
):
    config, _ = _old_place(tmp_path, monkeypatch)
    monkeypatch.setattr("procdiag.snapshot.run_snapshot", lambda cfg: [])

    result = CliRunner().invoke(cli, [*command, "--config", str(config)])

    assert "以前の版" not in result.output, result.output


def test_compare_of_two_given_dbs_does_not_warn_about_the_configs_db(
    tmp_path, monkeypatch
):
    config, old = _old_place(tmp_path, monkeypatch)
    other = tmp_path / "other.db"
    other.write_bytes(old.read_bytes())

    result = CliRunner().invoke(
        cli, ["compare", str(old), str(other), "--config", str(config)]
    )

    assert "以前の版" not in result.output, result.output


def test_doctor_still_checks_the_folder_of_a_db_found_at_the_old_place(
    tmp_path, monkeypatch
):
    config, old = _old_place(tmp_path, monkeypatch)
    old.parent.chmod(0o555)
    try:
        result = CliRunner().invoke(
            cli, ["doctor", "--config", str(config), "--format", "json"]
        )
    finally:
        old.parent.chmod(0o755)

    (db_check,) = [c for c in json.loads(result.stdout) if c["name"] == "db_disk"]
    assert str(old) in db_check["detail"]
    if os.geteuid() != 0:
        assert "書き込めません" in db_check["detail"]


def test_a_report_of_a_db_found_at_the_old_place_names_the_db(tmp_path, monkeypatch):
    config, old = _old_place(tmp_path, monkeypatch)

    for fmt in ("json", "html", "text"):
        result = CliRunner().invoke(
            cli, ["check", "--config", str(config), "--format", fmt, "--no-color"]
        )
        assert result.exit_code in (0, 1, 2, 3), result.output
        assert str(old) in result.stdout, fmt


def test_a_report_of_the_db_the_config_names_says_nothing_about_a_fallback(
    tmp_path, monkeypatch
):
    config, old = _old_place(tmp_path, monkeypatch)
    new = tmp_path / "etc" / "procdiag.db"
    new.parent.mkdir(exist_ok=True)
    old.rename(new)

    result = CliRunner().invoke(
        cli, ["check", "--config", str(config), "--format", "json"]
    )

    assert "以前の版" not in result.stdout


def test_a_directory_at_the_old_place_is_not_a_database(tmp_path, monkeypatch):
    config = _write_config(tmp_path / "etc" / "config.py", "./procdiag.db")
    (tmp_path / "home" / "procdiag.db").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "home")

    cfg = load_config(config)

    assert cfg.db_path == str(tmp_path / "etc" / "procdiag.db")
    assert cfg.db_path_notice() is None


@NOT_ROOT
def test_a_db_folder_that_exists_but_cannot_be_written_stops_record_with_one_line(
    tmp_path,
):
    folder = tmp_path / "mnt"
    folder.mkdir()
    folder.chmod(0o555)
    try:
        result = CliRunner().invoke(
            cli,
            ["record", "--duration", "1s", "--db", str(folder / "procdiag.db")],
        )
    finally:
        folder.chmod(0o755)

    assert result.exit_code == 1, result.output
    assert len([ln for ln in result.output.splitlines() if ln.strip()]) == 1
    assert str(folder / "procdiag.db") in result.output
    assert list(folder.iterdir()) == []


def test_the_db_option_drops_the_old_place_warning(tmp_path, monkeypatch):
    config, old = _old_place(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        cli, ["status", "--config", str(config), "--db", str(old)]
    )

    assert result.exit_code == 0, result.output
    assert "以前の版" not in result.output


def test_a_config_reached_through_a_link_keeps_the_link_in_db_path(tmp_path):
    site = tmp_path / "site"
    _write_config(site / "config.py", "./procdiag.db")
    (tmp_path / "link").symlink_to(site, target_is_directory=True)

    cfg = load_config(tmp_path / "link" / "config.py")

    assert cfg.db_path == str(tmp_path / "link" / "procdiag.db")
