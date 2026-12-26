"""What each config field takes, how a refusal reads, and the JSON a recording keeps."""

from __future__ import annotations

import math
from decimal import Decimal
from pathlib import Path

import pytest

from procdiag.config import (
    BudgetConfig,
    ConfigError,
    ProcdiagConfig,
    ReportConfig,
    RetentionConfig,
    RulesConfig,
    SamplingConfig,
    TriggerConfig,
    WatchDir,
)


class _OldStyleSequence:
    """Iterable through ``__getitem__`` alone, as ``iter()`` accepts."""

    def __getitem__(self, index: int) -> str:
        if index:
            raise IndexError
        return "A"


# A config file may write a number or a flag as text, as procdiag 0.6 took it.
TAKEN = [
    (SamplingConfig, "system_interval", 2, 2.0),
    (SamplingConfig, "system_interval", "2.5", 2.5),
    (SamplingConfig, "system_interval", " 3 ", 3.0),
    (SamplingConfig, "system_interval", "1e2", 100.0),
    (SamplingConfig, "system_interval", True, 1.0),
    (SamplingConfig, "system_interval", Decimal("1.5"), 1.5),
    (SamplingConfig, "system_interval", b"4", 4.0),
    (SamplingConfig, "system_interval", "1_000", 1000.0),
    (SamplingConfig, "system_interval", "1_e2", 100.0),
    (SamplingConfig, "system_interval", "\u20282\u3000", 2.0),
    (TriggerConfig, "spike_cooldown_sec", 5.0, 5),
    (TriggerConfig, "spike_cooldown_sec", "5", 5),
    (TriggerConfig, "spike_cooldown_sec", " 5.00 ", 5),
    (TriggerConfig, "spike_cooldown_sec", Decimal("5"), 5),
    (TriggerConfig, "spike_cooldown_sec", b"5", 5),
    (TriggerConfig, "spike_cooldown_sec", " 1_0 ", 10),
    (SamplingConfig, "cmdline_normalize", "yes", True),
    (SamplingConfig, "cmdline_normalize", "OFF", False),
    (SamplingConfig, "cmdline_normalize", 0, False),
    (SamplingConfig, "cmdline_normalize", 1.0, True),
    (SamplingConfig, "cmdline_normalize", b"t", True),
    (ReportConfig, "hostname_label", b"web-1", "web-1"),
    (ReportConfig, "hostname_label", None, None),
    (RetentionConfig, "db_max_size_mb", None, None),
    (RulesConfig, "disabled", ("A",), ["A"]),
    (RulesConfig, "disabled", {"A"}, ["A"]),
    (RulesConfig, "overrides", {"A": {"x": "2"}}, {"A": {"x": 2.0}}),
    (RulesConfig, "overrides", {"A": {"x": math.inf}}, {"A": {"x": math.inf}}),
    (SamplingConfig, "watch_dirs", ({"path": "/x"},), [WatchDir(path="/x")]),
    (RulesConfig, "disabled", (x for x in ["A"]), ["A"]),
    (RulesConfig, "disabled", _OldStyleSequence(), ["A"]),
]


@pytest.mark.parametrize(("model", "field", "written", "kept"), TAKEN)
def test_a_value_is_kept_as_the_field_type(model, field, written, kept):
    value = getattr(model(**{field: written}), field)
    assert value == kept
    assert type(value) is type(kept)


REFUSED = [
    (SamplingConfig, "system_interval", "abc"),
    (SamplingConfig, "system_interval", ""),
    (SamplingConfig, "system_interval", None),
    (SamplingConfig, "system_interval", [1]),
    (SamplingConfig, "system_interval", 1j),
    (SamplingConfig, "system_interval", "nan"),
    (SamplingConfig, "system_interval", 10**400),
    (SamplingConfig, "system_interval", b"\xff"),
    (SamplingConfig, "system_interval", "1__0"),
    (SamplingConfig, "system_interval", "_10"),
    (SamplingConfig, "system_interval", " 1_0"),
    (SamplingConfig, "system_interval", "\x1c2"),
    (SamplingConfig, "system_interval", "١"),
    (TriggerConfig, "spike_cooldown_sec", 5.5),
    (TriggerConfig, "spike_cooldown_sec", "5.5"),
    (TriggerConfig, "spike_cooldown_sec", "5."),
    (TriggerConfig, "spike_cooldown_sec", 1e30),
    (TriggerConfig, "spike_cooldown_sec", Decimal("5.5")),
    (TriggerConfig, "spike_cooldown_sec", math.inf),
    (TriggerConfig, "spike_cooldown_sec", "x"),
    (TriggerConfig, "spike_cooldown_sec", None),
    (TriggerConfig, "spike_cooldown_sec", "1 .0"),
    (TriggerConfig, "spike_cooldown_sec", "5\x1c"),
    (TriggerConfig, "spike_cooldown_sec", "５"),
    (SamplingConfig, "cmdline_normalize", 2),
    (SamplingConfig, "cmdline_normalize", 0.5),
    (SamplingConfig, "cmdline_normalize", " true"),
    (SamplingConfig, "cmdline_normalize", ""),
    (ReportConfig, "lang", 1),
    (ReportConfig, "lang", None),
    (ReportConfig, "lang", Path("ja")),
    (RulesConfig, "disabled", "A"),
    (RulesConfig, "disabled", None),
    (RulesConfig, "disabled", [1]),
    (RulesConfig, "disabled", {"A": 1}),
    (RulesConfig, "overrides", {1: {}}),
    (RulesConfig, "overrides", {"A": [1]}),
    (RulesConfig, "overrides", None),
    (SamplingConfig, "watch_dirs", ["/x"]),
    (SamplingConfig, "watch_dirs", {"path": "/x"}),
    (ProcdiagConfig, "db_path", Path("p.db")),
    (ProcdiagConfig, "sampling", None),
    (ProcdiagConfig, "sampling", {1: 2}),
]


@pytest.mark.parametrize(("model", "field", "written"), REFUSED)
def test_a_value_of_another_kind_is_refused_naming_the_field(model, field, written):
    with pytest.raises(ConfigError, match=f"^{model.__name__} の {field}"):
        model(**{field: written})


def test_every_problem_is_reported_at_once_with_where_it_is():
    with pytest.raises(ConfigError) as caught:
        ProcdiagConfig(
            sampling={
                "system_interval": -1,
                "watch_dirs": [{"path": "/x"}, {"path": "/y", "time_budget_sec": 0}],
            },
            rules={"overrides": {"A": {"x": "many"}}},
        )
    assert str(caught.value).splitlines() == [
        "ProcdiagConfig の sampling.system_interval: "
        "サンプリング間隔は正の数でなければなりません: -1.0",
        "ProcdiagConfig の sampling.watch_dirs[1].time_budget_sec: "
        "time_budget_sec は正の数でなければなりません: 0.0",
        "ProcdiagConfig の rules.overrides['A']['x']: 数でなければなりません: 'many'",
    ]


def test_an_unknown_field_is_refused_with_the_fields_there_are():
    with pytest.raises(ConfigError) as caught:
        TriggerConfig(spike_cooldown=5)
    assert str(caught.value) == (
        "TriggerConfig の spike_cooldown: そういう項目はありません。書ける項目: "
        "psi_cpu_some10, psi_mem_some10, psi_mem_full10, psi_io_some10, "
        "spike_cooldown_sec, spike_storm_threshold"
    )


def test_a_watch_dir_without_a_path_is_refused():
    with pytest.raises(ConfigError, match="^WatchDir の path: 必須の項目です$"):
        WatchDir()


def test_fields_are_given_by_name_only():
    with pytest.raises(TypeError):
        WatchDir("/var/log")


def test_self_is_an_unknown_field_like_any_other():
    with pytest.raises(
        ConfigError, match="^WatchDir の self: そういう項目はありません"
    ):
        WatchDir(path="/x", self=1)


def test_a_field_set_later_takes_the_field_type():
    cfg = ProcdiagConfig()
    cfg.sampling.system_interval = 2
    cfg.trigger.spike_cooldown_sec = "5"
    cfg.rules.disabled = ("A",)
    assert cfg.sampling.system_interval == 2.0
    assert type(cfg.sampling.system_interval) is float
    assert cfg.trigger.spike_cooldown_sec == 5
    assert cfg.rules.disabled == ["A"]


def test_a_misspelt_field_set_later_is_refused():
    cfg = ProcdiagConfig()
    with pytest.raises(ConfigError, match="^SamplingConfig の sytem_interval: "):
        cfg.sampling.sytem_interval = 2


def test_a_model_written_inside_another_is_kept_as_written():
    sampling = SamplingConfig(system_interval=2)
    assert ProcdiagConfig(sampling=sampling).sampling is sampling


# Written by procdiag 0.6 (pydantic) for the same values: compare reports two
# recordings whose texts differ as recorded with different settings.
KEPT_JSON = (
    '{"db_path":"/srv/日本/p.db","sampling":{"system_interval":2.0,"cgroup_in'
    'terval":5.0,"process_interval":10.0,"disk_interval":60.0,"dir_scan_int'
    'erval":3600.0,"thermal_interval":10.0,"service_interval":300.0,"kernel'
    '_log_interval":300.0,"watch_dirs":[{"path":"/var/log","time_budget_sec'
    '":3.0}],"cmdline_normalize":true,"pss_precheck_interval":3600.0},"trig'
    'ger":{"psi_cpu_some10":20.0,"psi_mem_some10":5.0,"psi_mem_full10":1.0,'
    '"psi_io_some10":30.0,"spike_cooldown_sec":5,"spike_storm_threshold":10'
    '},"budget":{"overhead_budget_pct":1.0,"throttle_factor":1.1,"throttle_'
    'max_interval":60.0,"warmup_sec":60.0},"retention":{"raw":"48h","rollup'
    '":"90d","db_max_size_mb":null,"min_free_disk_mb":512.0},"rules":{"disa'
    'bled":["MEM-LEAK-01"],"extra_rules":[],"min_observation_hours":0.00001'
    ',"journal_size_warn_gb":1e+20,"overrides":{"CPU-PERIODIC-01":{"tol_sec'
    '":null,"a":1e-7,"b":-0.0,"c":5e-324}}},"report":{"lang":"ja","hostname'
    '_label":"ホスト\\t1"}}'
)

KEPT_JSON_WITH_A_NON_UTF8_PATH = (
    '{"db_path":"./procdiag.db","sampling":{"system_interval":1.0,"cgroup_i'
    'nterval":5.0,"process_interval":10.0,"disk_interval":60.0,"dir_scan_in'
    'terval":3600.0,"thermal_interval":10.0,"service_interval":300.0,"kerne'
    'l_log_interval":300.0,"watch_dirs":[{"path":"/v/\\udc91","time_budget_s'
    'ec":10.0}],"cmdline_normalize":true,"pss_precheck_interval":3600.0},"t'
    'rigger":{"psi_cpu_some10":20.0,"psi_mem_some10":5.0,"psi_mem_full10":1'
    '.0,"psi_io_some10":30.0,"spike_cooldown_sec":30,"spike_storm_threshold'
    '":10},"budget":{"overhead_budget_pct":1.0,"throttle_factor":1.5,"throt'
    'tle_max_interval":60.0,"warmup_sec":60.0},"retention":{"raw":"48h","ro'
    'llup":"90d","db_max_size_mb":2048.0,"min_free_disk_mb":512.0},"rules":'
    '{"disabled":[],"extra_rules":[],"min_observation_hours":1e-05,"journal'
    '_size_warn_gb":4.0,"overrides":{}},"report":{"lang":"ja","hostname_lab'
    'el":"\\u30db\\u30b9\\u30c8"}}'
)


def test_a_recording_keeps_the_config_as_procdiag_0_6_wrote_it():
    cfg = ProcdiagConfig(
        db_path="/srv/日本/p.db",
        sampling=SamplingConfig(
            system_interval=2,
            watch_dirs=[WatchDir(path="/var/log", time_budget_sec=3)],
        ),
        trigger=TriggerConfig(spike_cooldown_sec=5.0),
        budget=BudgetConfig(throttle_factor=math.inf),
        retention=RetentionConfig(db_max_size_mb=None),
        rules=RulesConfig(
            disabled=["MEM-LEAK-01"],
            min_observation_hours=1e-05,
            journal_size_warn_gb=1e20,
            overrides={
                "CPU-PERIODIC-01": {
                    "tol_sec": math.inf,
                    "a": 1e-07,
                    "b": -0.0,
                    "c": 5e-324,
                }
            },
        ),
        report=ReportConfig(hostname_label="ホスト\t1"),
    )
    assert cfg.to_json() == KEPT_JSON


def test_a_dict_edited_in_place_is_kept_like_one_given_to_the_model():
    given = ProcdiagConfig(rules=RulesConfig(overrides={"R": {"warning_days": 14}}))
    edited = ProcdiagConfig()
    edited.rules.overrides["R"] = {"warning_days": 14}
    assert edited.to_json() == given.to_json()
    edited.rules.overrides["R"] = {"warning_days": "many"}
    assert '"R":{"warning_days":"many"}' in edited.to_json()


def test_a_path_that_is_not_utf8_keeps_an_unbounded_threshold_as_infinity():
    cfg = ProcdiagConfig(
        sampling=SamplingConfig(watch_dirs=[WatchDir(path="/v/\udc91")]),
        rules=RulesConfig(overrides={"CPU-PERIODIC-01": {"tol_sec": math.inf}}),
    )
    assert '"overrides":{"CPU-PERIODIC-01":{"tol_sec":Infinity}}' in cfg.to_json()


def test_a_path_that_is_not_utf8_is_kept_as_escapes():
    cfg = ProcdiagConfig(
        sampling=SamplingConfig(watch_dirs=[WatchDir(path="/v/\udc91")]),
        rules=RulesConfig(min_observation_hours=1e-05),
        report=ReportConfig(hostname_label="ホスト"),
    )
    assert cfg.to_json() == KEPT_JSON_WITH_A_NON_UTF8_PATH
