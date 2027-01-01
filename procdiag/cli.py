"""``procdiag`` command-line interface.

Conclusion-first host-resource diagnosis: ``procdiag record`` collects
metrics, ``procdiag check`` runs all rules and prints the root cause and
next steps.  ``procdiag quick`` runs snapshot, a short record and check in
one go for a first-time user.  The remaining commands support that core
workflow (status, usage, export, explain, prune) or system integration (service, mcp).

Design mirrors netdiag's ``cli.py`` where possible:

- ``click.group`` + ``version_option``
- Thin command handlers: all logic lives in the library modules, imported
  inside each command so ``procdiag --help`` stays fast (no psutil /
  rule-registry import just to print usage).
- ``load_plugins()`` called once at group invocation (same as netdiag).
"""

from __future__ import annotations

import codecs
import errno
import io
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, NoReturn, Optional, TextIO

import click

from . import __version__
from .output import atomic_output, read_only_filesystem
from .plugins import load_plugins

if TYPE_CHECKING:
    from .config import ProcdiagConfig
    from .core import Diagnosis
    from .report import ChartData
    from .storage import Storage

# ---------------------------------------------------------------------------
# Shared command helpers
# ---------------------------------------------------------------------------

# Exit code for usage / precondition errors (missing or unusable DB, unreadable
# config, an output path that cannot be written, a mistake on the command
# line), kept distinct from the diagnosis-result codes (0/1/2/3) so automation
# can tell a broken observation pipeline (no DB = record never ran) from an
# unhealthy host.
_EXIT_NO_DATA = 3
_EXIT_USAGE = 4
# What the shell reports for a process killed by SIGPIPE (128 + 13): the reader
# of stdout went away, e.g. ``procdiag export | head``.
_EXIT_CLOSED_PIPE = 141
# What the shell reports for a process ended by Ctrl-C (128 + SIGINT).
_EXIT_INTERRUPTED = 130

_READ_ONLY_MOUNT = "読み取り専用のファイルシステムにあります"


def _fail(message: str) -> NoReturn:
    """Print ``エラー: <message>`` and exit with the precondition-error code."""
    click.echo(f"エラー: {message}", err=True)
    sys.exit(_EXIT_USAGE)


def _db_missing(path: object) -> NoReturn:
    _fail(
        f"DB ファイルが見つかりません: {path}\n先に procdiag record を実行してください。"
    )


def _reason(exc: OSError) -> str:
    """The cause of an ``OSError`` without the errno prefix, with its path."""
    reason = exc.strerror or str(exc)
    return f"{reason}: {exc.filename}" if exc.filename else reason


def _db_error(exc: sqlite3.Error, shown: object) -> str:
    """The error line for a DB that raised *exc*: busy, failing or unusable."""
    reason = str(exc)
    if "locked" in reason or "busy" in reason:
        return (
            f"DB は他のプロセスが使用中です: {shown} ({reason})。"
            "記録を止めるか、しばらくしてからもう一度実行してください"
        )
    if "disk I/O error" in reason:
        return (
            f"DB の読み書き中にディスクの I/O エラーが起きました: {shown} ({reason})。"
            "ディスクの状態を確認してください"
        )
    return f"DB を使えません: {shown} ({reason})"


@contextmanager
def _db_guard(*dbs: object) -> Iterator[None]:
    """Exit with a one-line error when a DB cannot be used.

    That is a DB written by a newer procdiag, one that is damaged or not SQLite,
    or a directory.  Without this each of them is a traceback and exit code 1,
    which reads as "problems found" to a cron job or CI step.
    """
    from .storage import StorageVersionError, wal_holds_data

    shown = ", ".join(str(db) for db in dbs)
    try:
        yield
    except StorageVersionError as exc:
        _fail(f"{shown}: {exc}")
    except sqlite3.DatabaseError as exc:
        # A comparison opens two DBs: name the one that failed, when it says.
        shown = str(getattr(exc, "db", None) or shown)
        for db in dbs:
            if os.path.isdir(db):
                _fail(
                    f"DB を使えません: {db} (ディレクトリです。DB ファイルを指定してください)"
                )
        hint = ""
        if "readonly" in str(exc):
            hint = (
                " DB のあるフォルダに書き込めないため、記録が動いている間は読めません。"
                "記録と同じユーザーで実行してください。"
            )
        elif any(e in str(exc) for e in ("disk I/O error", "unable to open")) and any(
            wal_holds_data(Path(db)) for db in dbs
        ):
            hint = (
                "。新しい記録が DB の隣の -wal に残っていて、読むには空き容量が要ります。"
                "ディスクが満杯なら、空きを作るか、DB を -wal ごと別のディスクへ写してください"
            )
        _fail(f"{_db_error(exc, shown)}{hint}")


def _output_problem(path: Path, *, make_parents: bool = False) -> Optional[str]:
    """Why a file cannot be written at *path*, or ``None`` when it can.

    With *make_parents* a folder that does not exist yet is fine as long as the
    nearest one that does can be written.
    """
    if os.path.isdir(path):
        return "ディレクトリです。ファイル名まで指定してください"
    if os.path.exists(path):
        if os.access(path, os.W_OK):
            return None
        return _READ_ONLY_MOUNT if read_only_filesystem(path) else "書き込めません"
    folder = path.parent
    while make_parents and not os.path.exists(folder):
        folder = folder.parent
    if not os.path.isdir(folder):
        return f"フォルダ {folder} がありません"
    if not os.access(folder, os.W_OK | os.X_OK):
        if read_only_filesystem(folder):
            return f"フォルダ {folder} は{_READ_ONLY_MOUNT}"
        return f"フォルダ {folder} に書き込めません"
    return None


def _output_failed(path: object, reason: str) -> NoReturn:
    _fail(f"出力先を使えません: {path} ({reason})")


def _stdout_problem() -> Optional[str]:
    """Why stdout takes no output, or ``None`` when it does.

    Asked after an ``OSError``, by writing one more line end: whether the failed
    output is still in the buffer to be flushed again depends on its size.
    """
    try:
        sys.stdout.write("\n")
        sys.stdout.flush()
    except OSError as exc:
        return _reason(exc)
    return None


def _discard(stream: TextIO) -> None:
    """Send what *stream* still holds, and is given from now on, nowhere."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def _require_output(path: object, *, make_parents: bool = False) -> None:
    """Exit (code 4) before the work starts when *path* cannot be written."""
    problem = _output_problem(Path(path), make_parents=make_parents)
    if problem:
        _output_failed(path, problem)


def _write_output(path: str, text: str) -> None:
    """Write the report to *path* whole, or exit (code 4) and leave nothing."""
    try:
        with atomic_output(path, encoding="utf-8") as fh:
            fh.write(text)
    except OSError as exc:
        _output_failed(path, _reason(exc))


def _db_option(help_text: str) -> Callable:
    """``--db PATH`` option (overrides ``config.db_path``)."""
    return click.option(
        "--db", "db_path", default=None, type=click.Path(), help=help_text
    )


def _config_option(
    help_text: str = "設定ファイルのパス (既定: ./config.py。"
    "他のユーザーが書き換えられるときは実行しない)。",
) -> Callable:
    """``--config PATH`` option."""
    # readable=False: an unreadable file reaches _load_config and exits 4,
    # not click's usage error, whose code 2 means "info only" for check.
    return click.option(
        "--config",
        "config_path",
        default=None,
        type=click.Path(readable=False),
        help=help_text,
    )


_since_option = click.option(
    "--since",
    default=None,
    help="診断する期間の始まり (例: '2026-10-28 09:00')。"
    "省略すると生データの残っている範囲を診断する (足りないルールはその前の記録も使う)。",
)
_until_option = click.option(
    "--until",
    default=None,
    help="診断する期間の終わり。この時刻ちょうどの記録は含まない。",
)

_quiet_option = click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="完了メッセージを抑止する (PROCDIAG_QUIET でも可)。",
)


def _load_config(
    config_path: Optional[str],
    db_path: Optional[str] = None,
    *,
    uses_db: bool = True,
    records: bool = False,
) -> ProcdiagConfig:
    """Load the config (``./config.py`` by default) with an optional DB override.

    Exits with code 4 when the config file is missing or broken, or when an
    option is given as an empty string (an unset shell variable, say) instead
    of being silently taken for "not given".  Warns on stderr when the DB is
    the one an older procdiag kept in the current folder
    (:meth:`~procdiag.config.ProcdiagConfig.db_path_notice`), unless the command
    never opens the config's DB (*uses_db* False), and, for a command that
    *records*, when ``budget.throttle_factor`` is used as a larger value
    (:meth:`~procdiag.config.BudgetConfig.throttle_notice`).
    """
    from .config import load_config

    _refuse_empty(config=config_path, db=db_path)
    try:
        cfg = load_config(Path(config_path) if config_path is not None else None)
    except ValueError as exc:
        _fail(str(exc))
    if db_path is not None:
        cfg = cfg.with_db_path(db_path)
    notice = cfg.db_path_notice() if uses_db else None
    if notice:
        click.echo(f"警告: {notice}", err=True)
    notice = cfg.budget.throttle_notice() if records else None
    if notice:
        click.echo(f"警告: {notice}", err=True)
    if cfg.rules.overrides or cfg.rules.disabled:
        _validate_rules(cfg)
    return cfg


def _validate_rules(
    cfg: ProcdiagConfig,
    only: Optional[list[str]] = None,
    skip: Optional[list[str]] = None,
) -> None:
    """Exit (code 4) when the rule settings or ``--only`` / ``--skip`` are wrong.

    That is an unknown rule or threshold in ``rules.overrides`` /
    ``rules.disabled`` / *only* / *skip*, or a selection that leaves no rule to
    run.  A typo there would otherwise silently keep a default or change which
    rules run, so it is treated like any other config error: reported at
    start-up.
    """
    from .core import validate_rule_overrides
    from .diagnosis import Engine

    problems: list[str] = []
    try:
        Engine(cfg).select(only=only, skip=skip)
    except ValueError as exc:
        problems = str(exc).splitlines()
    problems += validate_rule_overrides(cfg.rules.overrides)
    if problems:
        for msg in problems:
            click.echo(f"エラー: {msg}", err=True)
        sys.exit(_EXIT_USAGE)


def _ensure_db_and_config(
    config_path: Optional[str], db_path: Optional[str]
) -> tuple[ProcdiagConfig, str]:
    """Load config, resolve the DB path, and exit (code 4) if the DB is absent.

    Centralises the load_config + existence-check shared by check/status/
    export/prune, and gives the DB-missing case its own exit code (4)
    instead of overloading the diagnosis code 1.
    """
    cfg = _load_config(config_path, db_path)
    if not os.path.exists(cfg.db_path):
        _db_missing(cfg.db_path)
    return cfg, cfg.db_path


def _is_quiet(flag: bool) -> bool:
    """Whether completion/progress messages should be suppressed.

    True when ``--quiet`` is passed or ``PROCDIAG_QUIET`` is set — so unattended
    systemd/cron runs don't spew per-invocation chatter into journald, and
    ``--format json`` stays machine-clean on stdout.
    """
    return flag or bool(os.environ.get("PROCDIAG_QUIET"))


def _can_show_unicode() -> bool:
    """Best-effort check that stdout can render the ✔/⚠/✘/ℹ status glyphs.

    A POSIX/ascii locale (common on minimal serial consoles / journald pipes)
    cannot, so doctor / snapshot fall back to ASCII labels there.  When the
    encoding is unknown we assume a modern UTF-8 terminal and return True.
    """
    enc = getattr(sys.stdout, "encoding", None)
    if not enc:
        return True
    try:
        "✔⚠✘ℹ".encode(enc)
        return True
    except (LookupError, UnicodeEncodeError):
        return False


def _use_ascii(flag: bool) -> bool:
    """ASCII status labels: ``--ascii``, ``NO_COLOR``, or a non-Unicode stdout."""
    return flag or bool(os.environ.get("NO_COLOR")) or not _can_show_unicode()


_NON_ASCII = re.compile("[^\x00-\x7f]+")


def _echo_json(text: str) -> None:
    """Print a JSON document so that it parses whatever encoding stdout has.

    On a stdout that is not UTF-8 everything outside ASCII is written as
    ``\\uXXXX``: a character EUC-JP or CP932 lacks would otherwise come out as
    ``\\xb2``, which JSON does not know, and programs read JSON as UTF-8.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    if codecs.lookup(encoding).name != "utf-8":
        text = _NON_ASCII.sub(lambda m: json.dumps(m.group())[1:-1], text)
    click.echo(text)


def _refuse_empty(**options: Optional[str]) -> None:
    """Exit (code 4) when an option was given as an empty string.

    An unset shell variable (``-o "$REPORT"``) must not silently be taken for
    "not given".
    """
    for name, value in options.items():
        if value == "":
            _fail(f"--{name.replace('_', '-')} に空の値は指定できません")


def _split_ids(option: str, value: Optional[str]) -> Optional[list[str]]:
    """``"A, B,"`` -> ``["A", "B"]`` for the ``--only`` / ``--skip`` options."""
    if value is None:
        return None
    ids = [s.strip() for s in value.split(",") if s.strip()]
    if not ids:
        _fail(f"{option} に空の値は指定できません")
    return ids


def _parse_period(
    since: Optional[str], until: Optional[str]
) -> tuple[Optional[float], Optional[float]]:
    """``--since`` / ``--until`` as epoch seconds; exit (code 4) when unreadable."""
    from .compare import CompareError, parse_instant

    try:
        start = parse_instant(since) if since is not None else None
        end = parse_instant(until) if until is not None else None
    except CompareError as exc:
        _fail(str(exc))
    if start is not None and end is not None and start >= end:
        _fail("--since は --until より前の時刻にしてください")
    return start, end


def _nothing_recorded(store: Storage) -> str:
    """Why the chosen period has no data, and when the recording was made."""
    from .core.util import local_minute

    recorded = store.system_bounds()
    where = (
        f"記録があるのは {local_minute(recorded[0])} 〜 {local_minute(recorded[1])} です。"
        if recorded
        else "DB に記録がありません。"
    )
    return f"指定した期間に記録がありません。{where}"


def _diagnose(
    cfg: ProcdiagConfig,
    db: str,
    *,
    only: Optional[list[str]] = None,
    skip: Optional[list[str]] = None,
    since: Optional[float] = None,
    until: Optional[float] = None,
    verbose: bool = False,
    with_charts: bool = False,
) -> tuple[Diagnosis, Optional[ChartData], Optional[str]]:
    """Run the rules on *db*; return ``(diagnosis, charts, meta_hostname)``.

    Without *since* / *until* the engine picks the period (the raw samples).
    With either, the rules run over the records in ``[since, until)``; with
    none in it the diagnosis has no data (exit code 3) and is still returned,
    so ``-o`` writes a report instead of leaving an old one.  Charts and the recorded
    hostname are only needed for HTML output, so they are read (inside the
    open connection) only when *with_charts* is set and are ``None`` otherwise.
    """
    from .compare import period_notes
    from .core import Diagnosis, Window
    from .diagnosis import Engine
    from .report import build_charts
    from .storage import Storage

    charts = None
    meta_hostname = None
    chosen = since is not None or until is not None
    with _db_guard(db), Storage(db, read_only=True) as store:
        window = None
        if chosen:
            bounds = store.system_bounds(since, before=until)
            if bounds is None:
                reason = _nothing_recorded(store)
                click.echo(f"エラー: {reason}", err=True)
                empty = Diagnosis(findings=[], healthy=False, no_data=True)
                empty.quality.notes.append(reason)
                return empty, None, store.meta().get("hostname")
            window = Window(*bounds)
        diag = Engine(cfg, verbose=verbose).run(
            store, only=only, skip=skip, window=window
        )
        diag.quality.notes.extend(period_notes(store, diag, chosen=chosen))
        notice = cfg.db_path_notice() if db == cfg.db_path else None
        if notice:
            diag.quality.notes.insert(0, notice)
        if with_charts:
            shown = diag.window
            charts = build_charts(
                store,
                since=shown.start_ts if shown else None,
                until=shown.end_ts if shown else None,
                config=cfg,
            )
            meta_hostname = store.meta().get("hostname")
    return diag, charts, meta_hostname


# ``check --output`` suffix -> format, used when ``--format`` is not given, so
# ``-o report.html`` writes HTML instead of terminal text in an .html file.
_FORMAT_BY_SUFFIX = {".html": "html", ".htm": "html", ".json": "json"}


def _render_html(
    cfg: ProcdiagConfig,
    diag: Diagnosis,
    charts: Optional[ChartData],
    meta_hostname: Optional[str],
    snapshot: Optional[list] = None,
) -> str:
    """The self-contained HTML report, as ``check`` and ``quick`` write it."""
    from .report import render_html

    return render_html(
        diag,
        charts,
        hostname_label=cfg.report.hostname_label,
        meta_hostname=meta_hostname,
        snapshot=snapshot,
    )


def _host_label(cfg: ProcdiagConfig) -> str:
    """Host name shown by ``snapshot``: ``report.hostname_label`` or the real one."""
    import socket

    return cfg.report.hostname_label or socket.gethostname()


def _exit_code(diag: Diagnosis, *, exit_zero_on_info: bool = False) -> int:
    """Nothing recorded exits 3, not 0, so that CI can tell it from "all clear"."""
    from .report import Outcome, outcome_of

    return {
        Outcome.PROBLEMS: 1,
        Outcome.INFO_ONLY: 0 if exit_zero_on_info else 2,
        Outcome.NO_DATA: _EXIT_NO_DATA,
        Outcome.NOT_EVALUATED: 0,
        Outcome.PARTIAL: 0,
        Outcome.CLEAR: 0,
    }[outcome_of(diag)]


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------


# Removed command name -> what to run instead.  Kept so an old script or
# muscle memory gets a pointer instead of click's bare "No such command".
_REMOVED_COMMANDS = {
    "report": "procdiag check --output report.html",
    "list-rules": "procdiag explain",
    "list-samplers": "procdiag explain",
    "advise": "procdiag check",
}


class _HelpGroup(click.Group):
    # A bare group (``procdiag``, ``procdiag service``) shows the help and
    # succeeds.  click 8.1 does that; click 8.2 and later treat it as a usage
    # error, which would be 4 here.
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if not args and not ctx.resilient_parsing:
            click.echo(ctx.get_help(), color=ctx.color)
            ctx.exit(0)
        return super().parse_args(ctx, args)


class _ProcdiagGroup(_HelpGroup):
    def main(self, *args: Any, **kwargs: Any) -> Any:
        for name in ("stdout", "stderr"):
            if getattr(sys, name) is None:  # closed: ``>&-``
                # click before 8.1.4 writes to it all the same.
                nowhere = open(
                    os.devnull, "w", encoding="utf-8", errors="backslashreplace"
                )
                setattr(sys, name, nowhere)
        # Here and not in invoke: --help and --version write before it runs.
        try:
            return super().main(*args, **kwargs)
        except OSError:
            reason = _stdout_problem()
            if reason is None:
                raise
        # What is still buffered would fail once more at interpreter exit, which
        # prints "Exception ignored" and exits 120.
        _discard(sys.stdout)
        try:
            _fail(f"標準出力に書き込めません ({reason})")
        except OSError:  # ``>> log 2>&1``: stderr is on the same full disk
            _discard(sys.stderr)
            sys.exit(_EXIT_USAGE)

    # A mistake on the command line is a precondition error (4), not click's 2:
    # check and compare document 2 as "info only", so a wrapper would read a
    # mistyped option as a pass.
    def make_context(self, *args: Any, **kwargs: Any) -> click.Context:
        try:
            return super().make_context(*args, **kwargs)
        except BrokenPipeError:  # click ends ``--help | head`` with 1
            _discard(sys.stdout)
            sys.exit(_EXIT_CLOSED_PIPE)
        except click.UsageError as exc:
            exc.exit_code = _EXIT_USAGE
            raise

    def invoke(self, ctx: click.Context) -> Any:
        # A path that is not UTF-8 is shown escaped, as Python does on stderr,
        # instead of ending the command with a UnicodeEncodeError.
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(errors="backslashreplace")
        try:
            try:
                return super().invoke(ctx)
            finally:
                # Flush here so a reader that left is noticed now: the flush at
                # interpreter exit prints "Exception ignored" and exits 120.
                sys.stdout.flush()
        except BrokenPipeError:
            _discard(sys.stdout)
            sys.exit(_EXIT_CLOSED_PIPE)
        except KeyboardInterrupt:
            # Not click's "Aborted!" with exit 1, which check and quick give to
            # "problems found".  130 is what a shell reports for a SIGINT.
            click.echo("中断しました。", err=True)
            sys.exit(_EXIT_INTERRUPTED)
        except click.UsageError as exc:
            exc.exit_code = _EXIT_USAGE
            raise

    def get_command(self, ctx: click.Context, cmd_name: str) -> Optional[click.Command]:
        replacement = _REMOVED_COMMANDS.get(cmd_name)
        if replacement is not None:
            if ctx.resilient_parsing:
                # Shell completion: nothing to offer after a removed command.
                return click.Command(cmd_name, add_help_option=False)
            # Exit 4, not click's usage code 2: an old CI job calling a removed
            # name must not read as check's "info only" (2) and pass.
            err = click.UsageError(
                f"procdiag {cmd_name} は削除されました。"
                f"代わりに {replacement} を使ってください。",
                ctx,
            )
            err.exit_code = _EXIT_USAGE
            raise err
        return super().get_command(ctx, cmd_name)


@click.group(cls=_ProcdiagGroup)
@click.version_option(version=__version__, prog_name="procdiag")
def cli() -> None:
    """procdiag — local-first Linux ホスト資源診断ツール。

    初めての方は procdiag quick を実行してください。いまの状態の確認・1 時間の記録・診断を 1 回で行います。
    """
    load_plugins()


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("dir", default=".", type=click.Path())
def init(dir: str) -> None:
    """DIR に config.py と data/ ディレクトリを生成します (既定: カレントディレクトリ)。"""
    from .config import CONFIG_TEMPLATE

    if not dir:
        _fail("DIR に空の値は指定できません")
    target = Path(dir)
    config_path = target / "config.py"
    data_dir = target / "data"
    if os.path.exists(target) and not os.path.isdir(target):
        _fail(f"作成先がディレクトリではありません: {target}")

    done = []
    problem = None
    try:
        target.mkdir(parents=True, exist_ok=True)
        if config_path.exists():
            click.echo(
                f"警告: {config_path} はすでに存在します。上書きしません。", err=True
            )
        else:
            config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
            done.append(f"config.py を生成しました: {config_path}")

        if data_dir.is_dir():
            done.append(f"data/ ディレクトリはすでに存在します: {data_dir}")
        else:
            data_dir.mkdir()
            done.append(f"data/ ディレクトリを生成しました: {data_dir}")
    except OSError as exc:
        problem = _reason(exc)
    # Not in the block above: a full stdout is an OSError too.
    for line in done:
        click.echo(line)
    if problem is not None:
        _fail(f"{target} に作成できません: {problem}")
    config = shlex.quote(str(config_path))
    click.echo(
        "\n次のステップ:\n"
        "  1. config.py を必要に応じて編集してください\n"
        "  2. 観測能力を確認します\n"
        f"       procdiag doctor --config {config}\n"
        "  3. 記録を開始します (Ctrl-C で止まります)\n"
        f"       procdiag record --config {config}\n"
        "  4. 常駐させるときは、systemd のユニットを作ります\n"
        f"       procdiag service install --config {config}"
    )


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


@cli.command()
@_config_option()
@_db_option("記録状況を確認する DB ファイル (既定: config の db_path)。")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="出力フォーマット (既定: text)。",
)
@click.option("--no-color", is_flag=True, help="ANSI カラーを無効化する。")
@click.option(
    "--ascii",
    "ascii_",
    is_flag=True,
    help="記号を ASCII ([OK]/[WARN]/[CRIT]/[INFO]) で出力する。",
)
def snapshot(
    config_path: Optional[str],
    db_path: Optional[str],
    fmt: str,
    no_color: bool,
    ascii_: bool,
) -> None:
    """記録なしで、いまのホストの状態をその場で網羅チェックします (数秒)。

    CPU・メモリ・I/O の圧迫、ディスク容量・inode・読み取り専用化、ファイルハンドル、
    ゾンビ・上位プロセス、failed / 自動再起動したサービス、直近24時間のカーネル異常、
    温度、時刻同期、記録の稼働状況を確認します。

    終了コード: 0=警告なし / 1=warning・critical あり
    """
    from . import snapshot as snapshot_mod
    from .core.util import should_use_color

    cfg = _load_config(config_path, db_path, uses_db=False)
    items = snapshot_mod.run_snapshot(cfg)
    hostname = _host_label(cfg)
    if fmt == "json":
        _echo_json(snapshot_mod.render_json(items, hostname=hostname))
    else:
        click.echo(
            snapshot_mod.render_text(
                items,
                hostname=hostname,
                color=should_use_color(no_color),
                ascii_only=_use_ascii(ascii_),
            )
        )
    sys.exit(snapshot_mod.exit_code(items))


# ---------------------------------------------------------------------------
# record
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--duration", default=None, help="記録時間 (例: 24h, 60s)。省略時は無期限。"
)
@_config_option()
@_db_option("記録先 DB ファイルのパス (config の db_path を上書き)。")
def record(
    duration: Optional[str], config_path: Optional[str], db_path: Optional[str]
) -> None:
    """CPU・メモリ・ディスクを記録します (フォアグラウンド)。Ctrl-C で安全に停止します。"""
    from .core.util import parse_duration
    from .mounts import unmounted_disk
    from .recorder import Recorder

    cfg = _load_config(config_path, db_path, records=True)

    duration_sec: Optional[float] = None
    if duration is not None:
        try:
            duration_sec = parse_duration(duration)
        except ValueError as exc:
            _fail(str(exc))

    disk = unmounted_disk(cfg.db_path)
    if disk is not None:
        # 1, not 4: the unit restarts on 1 and records once the disk is mounted.
        click.echo(
            f"エラー: DB の置き場 {disk} のディスクがまだマウントされていません"
            " (/etc/fstab にあるマウントポイント)。システムのディスクに記録しないよう、"
            "記録を始めません。systemd のユニットは再起動して、マウントされるのを待ちます",
            err=True,
        )
        sys.exit(1)

    with _db_guard(cfg.db_path):
        try:
            recorder = Recorder(
                cfg,
                duration=duration_sec,
                on_start=lambda: click.echo(
                    "記録を開始します。停止するには Ctrl-C を押してください。"
                ),
            )
        except (OSError, sqlite3.OperationalError) as exc:
            if os.path.isdir(cfg.db_path):
                raise
            # 1, not 4: a DB folder that cannot be created or is read-only now (a disk
            # mounted late) can clear up, and the unit restarts on 1.
            if isinstance(exc, OSError):
                message = f"DB を使えません: {cfg.db_path} ({_reason(exc)})"
            else:
                message = _db_error(exc, cfg.db_path)
            click.echo(f"エラー: {message}", err=True)
            sys.exit(1)
    sys.exit(recorder.run())


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


@cli.command()
@_db_option("診断対象の DB ファイル (既定: config の db_path)。")
@_config_option("設定ファイルのパス。")
@click.option("--only", default=None, help="カンマ区切りのルール ID のみ実行。")
@click.option("--skip", default=None, help="カンマ区切りのルール ID をスキップ。")
@_since_option
@_until_option
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json", "html"]),
    default=None,
    help="出力フォーマット (既定: --output の拡張子が .html/.htm なら html、"
    ".json なら json、それ以外は text)。",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    default=None,
    help="レポートをファイルに書き出す (例: -o report.html)。",
)
@click.option("--verbose", is_flag=True, help="推論過程を表示する。")
@click.option("--no-color", is_flag=True, help="ANSI カラーを無効化する。")
@click.option(
    "--exit-zero-on-info",
    is_flag=True,
    help="info のみの Finding のとき終了コード 0 を返す (既定は 2)。CI 向け。",
)
@_quiet_option
def check(
    db_path: Optional[str],
    config_path: Optional[str],
    only: Optional[str],
    skip: Optional[str],
    since: Optional[str],
    until: Optional[str],
    fmt: Optional[str],
    output: Optional[str],
    verbose: bool,
    no_color: bool,
    exit_zero_on_info: bool,
    quiet: bool,
) -> None:
    """記録済みデータに診断ルールを実行し、改善提案を出力します。

    既定では生データの残っている期間を診断します。--since / --until で期間を
    選べます (時刻はオフセットなしならこのホストのローカルタイム)。

    終了コード: 0=問題なし / 1=critical・warning あり / 2=info のみ /
    3=観測データなし（DB にサンプルが1件もない＝記録が回っていない、
    または指定した期間に記録がない）/ 4=前提条件エラー（DB ファイルが無い・
    開けない、出力先に書けない、コマンドラインの誤り等）
    """
    from . import report as report_mod
    from .core.util import should_use_color

    _refuse_empty(output=output)
    start, end = _parse_period(since, until)
    fmt = fmt or _FORMAT_BY_SUFFIX.get(Path(output or "").suffix.lower(), "text")
    cfg, resolved_db = _ensure_db_and_config(config_path, db_path)
    only_ids, skip_ids = _split_ids("--only", only), _split_ids("--skip", skip)
    _validate_rules(cfg, only_ids, skip_ids)
    if output:
        _require_output(output)
    diag, charts, meta_hostname = _diagnose(
        cfg,
        resolved_db,
        only=only_ids,
        skip=skip_ids,
        since=start,
        until=end,
        verbose=verbose,
        with_charts=fmt == "html",
    )

    if fmt == "json":
        text = report_mod.render_json(diag)
    elif fmt == "html":
        text = _render_html(cfg, diag, charts, meta_hostname)
    else:
        color = should_use_color(no_color) and not output
        text = report_mod.render_terminal(diag, color=color, verbose=verbose)

    if output:
        _write_output(output, text)
        if not _is_quiet(quiet):
            click.echo(f"レポートを書き出しました: {output}")
    elif fmt == "json":
        _echo_json(text)
    else:
        click.echo(text)

    sys.exit(_exit_code(diag, exit_zero_on_info=exit_zero_on_info))


# ---------------------------------------------------------------------------
# quick
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--duration",
    default="1h",
    show_default=True,
    help="記録する時間 (例: 30m, 2h)。",
)
@click.option(
    "--out",
    "out_dir",
    default=None,
    # readable=False: an unusable path gets quick's own exit-4 message, not
    # click's usage error, whose code 2 means "info only" for check.
    type=click.Path(readable=False),
    help="記録 DB とレポートを置くディレクトリ (既定: ./procdiag-quick-<日時>)。"
    "空でないディレクトリは指定できません。",
)
@_config_option()
@click.option("--no-color", is_flag=True, help="ANSI カラーを無効化する。")
def quick(
    duration: str, out_dir: Optional[str], config_path: Optional[str], no_color: bool
) -> None:
    """いまの状態の確認・短い記録・診断を 1 回で行います (初めての方向け)。

    snapshot でいまの状態を確認し、--duration の間だけ記録してから check
    と同じルールで診断します。記録中に Ctrl-C
    を押すと記録を早めに終え、そこまでの記録を診断します。記録 DB と HTML
    レポートは --out のディレクトリに置きます。

    終了コード: 0=問題なし / 1=snapshot か診断に critical・warning あり /
    2=info のみ / 3=観測データなし / 4=前提条件エラー
    """
    from . import report as report_mod
    from . import snapshot as snapshot_mod
    from .core.util import (
        humanize_duration,
        neutralize,
        parse_duration,
        should_use_color,
    )
    from .recorder import Recorder

    _refuse_empty(out=out_dir)
    try:
        seconds = parse_duration(duration)
    except ValueError as exc:
        _fail(str(exc))
    if seconds <= 0:
        _fail(f"--duration には 0 より長い時間を指定してください: {duration}")
    cfg = _load_config(config_path, uses_db=False, records=True)
    out = Path(out_dir or time.strftime("procdiag-quick-%Y%m%d-%H%M%S"))
    try:
        occupied = out.exists() and (not out.is_dir() or any(out.iterdir()))
        if not occupied:
            out.mkdir(parents=True, exist_ok=True)
            if not os.access(out, os.W_OK | os.X_OK):
                if read_only_filesystem(out):
                    raise OSError(errno.EROFS, _READ_ONLY_MOUNT)
                raise PermissionError(errno.EACCES, "書き込めません")
    except OSError as exc:
        _fail(
            f"出力先を使えません: {out} ({exc.strerror})\n"
            "書き込めるディレクトリで実行するか、--out で書き込める場所を指定してください。"
        )
    if occupied:
        _fail(
            f"出力先が空のディレクトリではありません: {out}\n"
            "まだ無いパスか、空のディレクトリを --out に指定してください。"
        )
    db = out / "procdiag.db"
    color = should_use_color(no_color)

    click.echo("[1/3] いまの状態を確認します (snapshot)\n")
    # The "recording" line would tell the user to run procdiag record, which
    # is what step 2 does next.
    items = [i for i in snapshot_mod.run_snapshot(cfg) if i.name != "recording"]
    click.echo(
        snapshot_mod.render_text(
            items,
            hostname=_host_label(cfg),
            color=color,
            ascii_only=_use_ascii(False),
            next_step="",
        )
    )
    problems = [
        i for i in items if i.status in (snapshot_mod.WARNING, snapshot_mod.CRITICAL)
    ]

    end = time.strftime("%H:%M:%S", time.localtime(time.time() + seconds))
    click.echo(f"\n[2/3] {humanize_duration(seconds)} 記録します ({end} に終わります)")
    click.echo("Ctrl-C で早めに終えても、それまでの記録を診断します。")
    Recorder(cfg.copy_with(db_path=str(db)), duration=seconds).run()

    diag, charts, meta_hostname = _diagnose(cfg, str(db), with_charts=True)
    # Write the report before printing anything more: when an SSH drop ended
    # the recording (SIGHUP), the terminal is gone and the next echo fails.
    report = out / "report.html"
    try:
        report.write_text(
            _render_html(cfg, diag, charts, meta_hostname, items), encoding="utf-8"
        )
    except OSError as exc:
        report_error = (
            f"エラー: HTML レポートを書けませんでした: {report} ({exc.strerror})"
        )
    else:
        report_error = ""
    click.echo("\n[3/3] 記録を診断しました (check)\n")
    click.echo(report_mod.render_terminal(diag, color=color).lstrip("\n"))
    if problems:
        click.echo(
            f"\n[1/3] いまの状態の確認で、注意が必要な項目が {len(problems)} 件ありました:"
        )
        marks = {snapshot_mod.CRITICAL: "重大", snapshot_mod.WARNING: "警告"}
        for item in problems:
            click.echo(
                f"  [{marks[item.status]}] {neutralize(item.label)}: "
                f"{neutralize(item.detail)}"
            )
            if item.hint:
                click.echo(f"      → {neutralize(item.hint)}")

    if report_error:
        click.echo(f"\n{report_error}", err=True)
    else:
        click.echo(f"\nHTML レポートを書き出しました: {report}")
    click.echo(f"記録 DB: {db}")
    click.echo(
        "メモリリークや慢性的なメモリ不足を見るには、"
        "procdiag record --duration 24h で記録してから procdiag check を実行してください。"
    )
    if report_error:
        sys.exit(_EXIT_USAGE)
    sys.exit(1 if problems else _exit_code(diag))


@cli.command()
@click.argument("dbs", nargs=-1, type=click.Path(), metavar="[BEFORE_DB AFTER_DB]")
@_db_option("1 つの DB の 2 期間を比べるときの DB (既定: config の db_path)。")
@_config_option("設定ファイルのパス。しきい値は両方の期間に同じものを使う。")
@click.option(
    "--at",
    default=None,
    help="対策した時刻。この前後で比べる (例: '2026-10-28 09:00')。",
)
@click.option(
    "--before",
    "before_spec",
    default=None,
    help="修正前の期間 START..END (END は含まない。片側は省略可)。",
)
@click.option(
    "--after",
    "after_spec",
    default=None,
    help="修正後の期間 START..END (END は含まない。片側は省略可)。",
)
@click.option("--only", default=None, help="カンマ区切りのルール ID のみ実行。")
@click.option("--skip", default=None, help="カンマ区切りのルール ID をスキップ。")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default=None,
    help="出力フォーマット (既定: --output の拡張子が .json なら json、"
    "それ以外は text)。",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    default=None,
    help="結果をファイルに書き出す (例: -o compare.txt)。",
)
@click.option("--verbose", is_flag=True, help="推論過程と修正後の提案を表示する。")
@click.option("--no-color", is_flag=True, help="ANSI カラーを無効化する。")
@click.option(
    "--exit-zero-on-info",
    is_flag=True,
    help="修正後が info のみのとき終了コード 0 を返す (既定は 2)。",
)
@_quiet_option
def compare(
    dbs: tuple[str, ...],
    db_path: Optional[str],
    config_path: Optional[str],
    at: Optional[str],
    before_spec: Optional[str],
    after_spec: Optional[str],
    only: Optional[str],
    skip: Optional[str],
    fmt: Optional[str],
    output: Optional[str],
    verbose: bool,
    no_color: bool,
    exit_zero_on_info: bool,
    quiet: bool,
) -> None:
    """修正前と修正後の 2 期間 (または 2 つの DB) を同じルール・しきい値で比べます。

    時刻はオフセットなしならこのホストのローカルタイムです
    (例: '2026-10-28 09:00'、'2026-10-28T00:00Z')。

    終了コード: 0=修正後に critical・warning なし (修正前の検出はすべて判定できた) /
    1=修正後に critical・warning が残っている (「変化なし」「悪化」「改善
    (しきい値以上)」を含む)・新たに出た / 2=修正後に info のみ /
    3=判定できない検出がある・期間に記録がない・検出が無くてもどちらの期間も記録時間が
    足りず評価できないルールがある / 4=前提条件エラー
    """
    from . import report as report_mod
    from .compare import CompareError, PeriodsRequest, plan_request, run_compare
    from .compare import exit_code as compare_exit_code
    from .core.util import should_use_color

    _refuse_empty(before=before_spec, after=after_spec, output=output)
    if dbs and db_path:
        _fail("--db と DB の位置引数は同時に指定できません")
    suffix = Path(output or "").suffix.lower()
    fmt = fmt or ("json" if _FORMAT_BY_SUFFIX.get(suffix) == "json" else "text")
    cfg = _load_config(config_path, db_path, uses_db=not dbs)
    only_ids, skip_ids = _split_ids("--only", only), _split_ids("--skip", skip)
    _validate_rules(cfg, only_ids, skip_ids)
    if output:
        _require_output(output)
    try:
        request = plan_request(
            dbs=dbs, default_db=cfg.db_path, at=at, before=before_spec, after=after_spec
        )
        paths = (
            (request.before_db, request.after_db)
            if isinstance(request, PeriodsRequest)
            else (request.db,)
        )
        for path in paths:
            if not os.path.exists(path):
                _db_missing(path)
        with _db_guard(*paths):
            result = run_compare(
                cfg, request, only=only_ids, skip=skip_ids, verbose=verbose
            )
    except CompareError as exc:
        _fail(str(exc))

    if fmt == "json":
        text = report_mod.render_comparison_json(result)
    else:
        text = report_mod.render_comparison_terminal(
            result, color=should_use_color(no_color) and not output, verbose=verbose
        )

    if output:
        _write_output(output, text)
        if not _is_quiet(quiet):
            click.echo(f"比較結果を書き出しました: {output}")
    elif fmt == "json":
        _echo_json(text)
    else:
        click.echo(text)

    sys.exit(compare_exit_code(result, exit_zero_on_info=exit_zero_on_info))


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@cli.command()
@_db_option("対象の DB ファイル。")
@_config_option()
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="出力フォーマット。",
)
def status(db_path: Optional[str], config_path: Optional[str], fmt: str) -> None:
    """記録済み DB の概況 (期間、サンプル数、自己負荷) を表示します。"""
    from .core.util import humanize_bytes, neutralize
    from .status import TIME_FMT, collect_status
    from .storage import Storage

    _cfg, resolved_db = _ensure_db_and_config(config_path, db_path)
    with _db_guard(resolved_db), Storage(resolved_db, read_only=True) as store:
        info = collect_status(store)

    if fmt == "json":
        _echo_json(json.dumps(info, ensure_ascii=False, indent=2))
        return

    counts = info["counts"]
    click.echo(f"DB: {resolved_db}  ({humanize_bytes(counts.get('db_bytes'))})")
    click.echo(f"期間: {info['start']} 〜 {info['end']}  ({info['span']})")
    click.echo(
        f"サンプル数: sys={counts.get('sys_samples', 0)},  "
        f"proc={counts.get('proc_samples', 0)},  "
        f"cg={counts.get('cg_samples', 0)}"
    )
    click.echo(f"ロールアップ: sys_rollup_1m={counts.get('sys_rollup_1m', 0)}")
    if info["self_cpu_avg"] is not None:
        click.echo(
            f"自己負荷: avg={info['self_cpu_avg']:.2f}%  max={info['self_cpu_max']:.2f}%"
        )
    else:
        click.echo("自己負荷: —")

    if info["recent_events"]:
        click.echo("\n直近イベント (最大5件):")
        for ev in info["recent_events"]:
            ts_str = time.strftime(TIME_FMT, time.localtime(ev["ts"]))
            kind, detail = neutralize(ev["kind"]), neutralize(ev["detail"] or "")
            click.echo(f"  [{ts_str}] {kind}  {detail}")

    if not info["has_data"]:
        click.echo(
            "\n⚠ まだサンプルがありません。procdiag record が稼働しているか、"
            "--db のパスが正しいかを確認してください。",
            err=True,
        )


# ---------------------------------------------------------------------------
# usage
# ---------------------------------------------------------------------------


@cli.command()
@_db_option("対象の DB ファイル (既定: config の db_path)。")
@_config_option()
@click.option(
    "--since",
    default=None,
    help="期間の始まり (例: '2026-10-28 14:00')。省略すると期間の終わりの 24 時間前。",
)
@click.option(
    "--until",
    default=None,
    help="期間の終わり。この時刻ちょうどの記録は含まない。省略すると記録の終わり。",
)
@click.option(
    "--top",
    "-n",
    type=click.IntRange(min=1),
    default=5,
    show_default=True,
    help="CPU・メモリ・ディスクのそれぞれに出すプログラムの数。",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="出力フォーマット。",
)
def usage(
    db_path: Optional[str],
    config_path: Optional[str],
    since: Optional[str],
    until: Optional[str],
    top: int,
    fmt: str,
) -> None:
    """いつ忙しかったか、何が CPU・メモリ・ディスクを使っていたかを表示します。

    記録をもとに、時間帯ごとのホストの様子と、使った量の多いプログラムを出します。
    診断はしません (原因と対処は procdiag check)。既定の期間は、記録のある最後の
    24 時間です。時刻はオフセットなしならこのホストのローカルタイムです。

    終了コード: 0=表示した / 3=期間に記録がない / 4=前提条件エラー
    """
    from .storage import Storage
    from .usage import collect_usage, render_json, render_text

    start, end = _parse_period(since, until)
    _cfg, resolved_db = _ensure_db_and_config(config_path, db_path)
    with _db_guard(resolved_db), Storage(resolved_db, read_only=True) as store:
        found = collect_usage(store, start, end, top)
        if found is None:
            click.echo(f"エラー: {_nothing_recorded(store)}", err=True)
            sys.exit(_EXIT_NO_DATA)
    if fmt == "json":
        _echo_json(render_json(found))
    else:
        click.echo(render_text(found))


# ---------------------------------------------------------------------------
# bundle
# ---------------------------------------------------------------------------


@cli.command()
@_config_option()
@_db_option("同梱する DB ファイル (既定: config の db_path)。")
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(),
    help="出力先のファイル (既定: procdiag-bundle-<ホスト名>-<日時>.tar.gz)。",
)
@click.option(
    "--keep-cmdline",
    is_flag=True,
    help="DB にプロセスのコマンドラインを残す (既定は秘密情報保護のため削除)。",
)
@_quiet_option
def bundle(
    config_path: Optional[str],
    db_path: Optional[str],
    out_path: Optional[str],
    keep_cmdline: bool,
    quiet: bool,
) -> None:
    """記録 DB・レポート・現在の状態を 1 つの tar.gz にまとめます (USB 持ち出し用)。

    記録中でも実行できます。DB が無い場合も、その場の状態 (snapshot) と
    観測能力 (doctor) だけを収録したバンドルを作成します。
    """
    import socket

    from .bundle import create_bundle, default_bundle_name
    from .core.util import humanize_bytes

    _refuse_empty(out=out_path)
    cfg = _load_config(config_path, db_path)
    out = Path(out_path or default_bundle_name(socket.gethostname()))
    _require_output(out, make_parents=True)
    with _db_guard(cfg.db_path):
        try:
            result = create_bundle(
                cfg, config_path=config_path, out=out, keep_cmdline=keep_cmdline
            )
        except OSError as exc:
            _fail(f"バンドルを作成できません: {_reason(exc)}")
    if not _is_quiet(quiet):
        size = humanize_bytes(result.path.stat().st_size)
        click.echo(f"バンドルを作成しました: {result.path} ({size})")
        click.echo(f"  収録: {', '.join(result.files)}")
        if not result.has_db:
            click.echo(
                f"  ※ 記録 DB ({cfg.db_path}) が無いため、傾向の診断は含まれません"
            )
        if result.cmdline_redacted:
            click.echo(
                "  ※ DB からプロセスのコマンドラインを削除しました (--keep-cmdline で保持)"
            )


# ---------------------------------------------------------------------------
# explain
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("name", required=False)
def explain(name: Optional[str]) -> None:
    """ルールまたはサンプラーの検出内容と手動確認コマンドを表示します。

    引数なし: 登録済みのルールとサンプラーを一覧表示します。
    引数あり: ルール ID (大文字) またはサンプラー名 (小文字) の詳細を表示します。
    """
    from . import diagnosis, samplers  # noqa: F401  (imported for registration)
    from .core.rule import all_rules, get_rule
    from .core.sampler import all_samplers, get_sampler
    from .core.util import neutralize

    if name is None:
        rules = all_rules()
        click.echo("━━━ 登録済みルール (procdiag explain <RULE-ID> で詳細) ━━━")
        for category, rule_ids in _group_by(rules, "category").items():
            click.echo(f"\n[{category}]")
            for rid in rule_ids:
                click.echo(f"  {rid.ljust(22)} {rules[rid].title}")

        samplers = all_samplers()
        click.echo("\n━━━ 登録済みサンプラー (procdiag explain <name> で詳細) ━━━")
        for tier, names in _group_by(samplers, "tier").items():
            click.echo(f"\n[{tier}]")
            for sname in names:
                cls = samplers[sname]
                click.echo(
                    f"  {sname.ljust(14)} {cls.interval_key.ljust(20)} {cls.title}"
                )
        return

    # Look up by rule_id (uppercase convention) or sampler name (lowercase).
    rule_cls = get_rule(name)
    sampler_cls = get_sampler(name)

    if rule_cls is not None:
        category = getattr(rule_cls, "category", "")
        heading = f"# {name} — {getattr(rule_cls, 'title', '')}  (カテゴリ: {category})"
        _print_detail(heading, rule_cls, what_label="検出内容")
    elif sampler_cls is not None:
        tier = getattr(sampler_cls, "tier", "")
        interval_key = getattr(sampler_cls, "interval_key", "")
        heading = (
            f"# {name} — {getattr(sampler_cls, 'title', '')}"
            f"  (Tier: {tier}, 間隔: {interval_key})"
        )
        _print_detail(heading, sampler_cls, what_label="計測内容")
    else:
        _fail(
            f"不明な名前です: {neutralize(name)} "
            "(procdiag explain で一覧を表示できます)"
        )


def _group_by(registry: dict[str, type], attr: str) -> dict[str, list[str]]:
    """Registry names grouped by a class attribute (``category`` / ``tier``), sorted."""
    groups: dict[str, list[str]] = {}
    for name in sorted(registry):
        groups.setdefault(getattr(registry[name], attr) or "?", []).append(name)
    return dict(sorted(groups.items()))


def _print_detail(heading: str, cls: type, *, what_label: str) -> None:
    """Print a rule's / sampler's what, why and manual check commands."""
    click.echo(f"{heading}\n")
    click.echo(f"{what_label}:  {getattr(cls, 'what', '') or ''}")
    click.echo(f"理由:      {getattr(cls, 'why', '') or ''}")
    cmds = getattr(cls, "manual_commands", []) or []
    if cmds:
        click.echo("\n手動確認コマンド:")
        for cmd in cmds:
            click.echo(f"  $ {cmd}")
    tunables = cls.tunables() if hasattr(cls, "tunables") else {}
    if tunables:
        click.echo(
            "\n調整可能なしきい値 (config.py の rules.overrides で上書き、括弧内は既定値):"
        )
        for name, default in tunables.items():
            click.echo(f"  {name} ({default})")


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


@cli.command()
@_db_option("対象の DB ファイル。")
@_config_option()
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["csv", "json"]),
    default="csv",
    help="出力フォーマット (既定: csv)。",
)
@click.option(
    "--rollup",
    "rollup",
    type=click.Choice(["1min", "raw"]),
    default="1min",
    help="1min=sys_rollup_1m  raw=sys_samples (既定: 1min)。",
)
@click.option(
    "--out",
    "out_path",
    default="-",
    type=click.Path(),
    help="出力先ファイル (既定: - = stdout)。",
)
@_quiet_option
def export(
    db_path: Optional[str],
    config_path: Optional[str],
    fmt: str,
    rollup: str,
    out_path: str,
    quiet: bool,
) -> None:
    """記録データを CSV または JSON でエクスポートします。"""
    from .export import export_rows
    from .storage import Storage

    _refuse_empty(out=out_path)
    _cfg, resolved_db = _ensure_db_and_config(config_path, db_path)
    table = "sys_samples" if rollup == "raw" else "sys_rollup_1m"
    if out_path != "-":
        _require_output(out_path)
    elif sys.__stdout__ is None:
        _fail(
            "標準出力が閉じられているため、書き出せません。"
            "--out で書き出すファイルを指定してください"
        )

    with _db_guard(resolved_db), Storage(resolved_db, read_only=True) as store:
        if out_path == "-":
            export_rows(store, table=table, fmt=fmt, out=sys.stdout)
            return
        try:
            with atomic_output(out_path, encoding="utf-8", newline="") as fh:
                count = export_rows(store, table=table, fmt=fmt, out=fh)
        except OSError as exc:
            _output_failed(out_path, _reason(exc))
    if not _is_quiet(quiet):
        click.echo(f"{count} 行を書き出しました: {out_path}", err=True)


# ---------------------------------------------------------------------------
# prune
# ---------------------------------------------------------------------------


@cli.command()
@_db_option("対象の DB ファイル。")
@_config_option()
@click.option(
    "--raw",
    "raw_retention",
    default=None,
    help="生サンプルの保持期間 (例: 48h)。省略時は config の値。",
)
@click.option(
    "--rollup",
    "rollup_retention",
    default=None,
    help="ロールアップの保持期間 (例: 90d)。省略時は config の値。",
)
@_quiet_option
def prune(
    db_path: Optional[str],
    config_path: Optional[str],
    raw_retention: Optional[str],
    rollup_retention: Optional[str],
    quiet: bool,
) -> None:
    """期限切れのサンプルを削除します (保持ポリシーの手動実行)。"""
    from .core.util import clock_synchronized, parse_duration
    from .storage import Storage

    _refuse_empty(raw=raw_retention, rollup=rollup_retention)
    cfg, resolved_db = _ensure_db_and_config(config_path, db_path)
    raw = raw_retention or cfg.retention.raw
    rollup = rollup_retention or cfg.retention.rollup
    for label, value in (
        ("--raw" if raw_retention else "retention.raw", raw),
        ("--rollup" if rollup_retention else "retention.rollup", rollup),
    ):
        try:
            parse_duration(value)
        except ValueError as exc:
            _fail(f"{label}: {exc}")

    with _db_guard(resolved_db), Storage(resolved_db) as store:
        result = store.retention(raw=raw, rollup=rollup)

    if not _is_quiet(quiet):
        click.echo(
            f"削除完了: 生サンプル {result['raw_deleted']} 件, "
            f"ロールアップ {result['rollup_deleted']} 件"
        )
        if not clock_synchronized():
            click.echo(
                "この PC の時計が合っているか確かめられないため (NTP と同期していません)、"
                "保持期間は今の時刻からではなく、記録した時間だけで数えました。"
                "記録していなかった時間の分、古い記録が長く残ります"
            )


# ---------------------------------------------------------------------------
# service (subgroup)
# ---------------------------------------------------------------------------

_unit_config_option = _config_option("ユニットに渡す --config パス。")
_unit_db_option = _db_option("ユニットに渡す --db パス。")
_unit_duration_option = click.option(
    "--duration", default=None, help="ユニットに渡す --duration 値。"
)


@cli.group(cls=_HelpGroup)
def service() -> None:
    """systemd ユニットファイルの生成と配置を行います。"""


@service.command("print")
@click.option(
    "--system", is_flag=True, help="system ユニットとして出力 (既定: user ユニット)。"
)
@_unit_config_option
@_unit_db_option
@_unit_duration_option
def service_print(
    system: bool,
    config_path: Optional[str],
    db_path: Optional[str],
    duration: Optional[str],
) -> None:
    """systemd ユニットファイルのテキストを標準出力に表示します。

    パスは絶対パスにして書き出します。--config も --db も無い system ユニットは
    /var/lib/procdiag/procdiag.db に記録します。
    """
    from .service import print_unit

    try:
        text = print_unit(
            system=system,
            config_path=config_path,
            db_path=db_path,
            duration=duration,
        )
    except ValueError as exc:
        _fail(str(exc))
    click.echo(text)


@service.command("install")
@_unit_config_option
@_unit_db_option
@_unit_duration_option
def service_install(
    config_path: Optional[str],
    db_path: Optional[str],
    duration: Optional[str],
) -> None:
    """~/.config/systemd/user/ に user ユニットを配置します。

    systemctl は実行しません。有効化コマンドを画面に表示します。
    """
    from .service import UNIT_NAME, install_unit, system_print_command

    try:
        unit_path = install_unit(
            config_path=config_path,
            db_path=db_path,
            duration=duration,
        )
        system_command = system_print_command(config_path, db_path, duration)
    except ValueError as exc:
        _fail(str(exc))
    click.echo(f"ユニットファイルを書き出しました: {unit_path}\n")
    click.echo("有効化するには以下のコマンドを実行してください:")
    click.echo("  systemctl --user daemon-reload")
    click.echo(f"  systemctl --user enable --now {UNIT_NAME}")
    click.echo("  # ログアウト後も継続する場合: sudo loginctl enable-linger $USER")
    click.echo("\nsystem ユニットとして配置する場合:")
    click.echo(f"  {system_command} | sudo tee /etc/systemd/system/{UNIT_NAME}")


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

_DOCTOR_SYMBOLS = {
    # ascii?: {status: symbol}
    False: {"ok": "✔", "degraded": "⚠", "info": "ℹ"},
    True: {"ok": "[OK]", "degraded": "[WARN]", "info": "[INFO]"},
}


@cli.command()
@_config_option()
@_db_option("記録先 DB ファイルのパス (config の db_path を上書き)。")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="出力フォーマット (既定: text)。",
)
@click.option(
    "--ascii",
    "ascii_",
    is_flag=True,
    help="記号を ASCII ([OK]/[WARN]/[INFO]) で出力する (Unicode 非対応端末向け)。",
)
def doctor(
    config_path: Optional[str],
    db_path: Optional[str],
    fmt: str,
    ascii_: bool,
) -> None:
    """記録開始前にホストの観測能力を診断します。

    終了コード: 0=すべて ok/info / 2=degraded あり
    """
    from .doctor import SETTING_CHECKS, run_doctor

    cfg = _load_config(config_path, db_path)
    checks = run_doctor(cfg, config_path=config_path)
    degraded_count = sum(1 for c in checks if c.status == "degraded")

    if fmt == "json":
        _echo_json(
            json.dumps([c.to_dict() for c in checks], ensure_ascii=False, indent=2)
        )
    else:
        symbols = _DOCTOR_SYMBOLS[_use_ascii(ascii_)]
        for c in checks:
            click.echo(f"{symbols.get(c.status, '?')} [{c.label}] {c.detail}")

        click.echo("")
        if degraded_count:
            degraded = {c.name for c in checks if c.status == "degraded"}
            if "db_disk" in degraded:
                effect = "記録 DB の置き場を先に確認してください"
            elif degraded - SETTING_CHECKS:
                effect = "記録は可能ですが該当データは欠損します"
            else:
                effect = "記録はできます。上の設定の項目を確認してください"
            click.echo(
                f"{symbols['degraded']} {degraded_count} 件の降格があります。{effect}"
            )
        else:
            click.echo(f"{symbols['ok']} すべての観測能力が利用可能です")

    sys.exit(2 if degraded_count else 0)


# ---------------------------------------------------------------------------
# mcp
# ---------------------------------------------------------------------------


@cli.command()
@_db_option(
    "診断対象の DB ファイル (既定: --config の db_path。--config も無ければ ./procdiag.db)。"
)
@_config_option("設定ファイルのパス。省略時は ./config.py を読まず、既定の設定を使う。")
def mcp(db_path: Optional[str], config_path: Optional[str]) -> None:
    """AI エージェントがこのホストの状態と診断を調べるための MCP サーバーです。

    MCP クライアント (Claude Code など) が起動し、標準入出力でやり取りします。
    使えるのは読み取り専用の snapshot・check・usage・compare・status・doctor・explain です。

    相対パスは、サーバーを起動したフォルダからの位置です。
    """
    from .config import ProcdiagConfig
    from .mcp import serve

    def absolute(path: str) -> str:
        return os.path.abspath(os.path.expanduser(path))

    _refuse_empty(config=config_path, db=db_path)
    setup = []
    if config_path is not None:
        config = absolute(config_path)
        if not os.path.exists(config):
            _fail(f"設定ファイルが見つかりません: {config}")
        setup.append(f"--config={config}")
    if db_path is not None or config_path is None:
        setup.append(f"--db={absolute(db_path or ProcdiagConfig().db_path)}")
    serve(setup)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Entry point registered in pyproject.toml as ``procdiag``."""
    cli()


if __name__ == "__main__":
    main()
