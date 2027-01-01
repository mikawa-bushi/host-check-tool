"""Proposal text for each built-in rule.

Each function turns one finding's evidence into the five lines shown under the
finding: what was detected, the grounds, a stopgap, a lasting fix and the
expected impact.  ``PROPOSALS`` maps a rule ID to its function.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..core.util import (
    humanize_bytes,
    humanize_duration,
    local_minute,
    neutralize,
    shell_quote,
)
from .episodes import minutes_range

Evidence = Mapping[str, Any]


def _inert(value: object) -> str:
    """*value* as text; a string from the host stays on its line.

    A backtick is shown as ``\\x60``: the proposals put commands between
    backticks, so a name must not be able to open or close such a span.
    """
    if isinstance(value, str):
        return neutralize(value).replace("`", "\\x60")
    return str(value)


def _shq(value: object) -> str:
    """*value* as one shell word inside a suggested command."""
    return _inert(shell_quote(value))


def _join(items: Iterable[object], sep: str) -> str:
    return _inert(sep.join(map(str, items)))


def _int(value: Any) -> int:
    """*value* as a whole number; 0 when there is none."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _cpu_periodic(ev: Evidence) -> str:
    daily = ev["period_kind"] == "daily"
    unit = "日" if daily else "時間"
    anchor = _inert(ev["anchor"])
    count = _inert(ev["count"])
    if ev["tol_sec"] < 60:
        tolerance = f"{ev['tol_sec']:g}秒"
    else:
        tolerance = f"{ev['tol_minutes']:g}分"
    if ev["chance"] < 0.0001:
        chance = "0.01% 未満"
    else:
        chance = f"{ev['chance'] * 100:.2g}% 以下"
    return "\n".join(
        [
            f"[検出] {'日次' if daily else '時次'}の周期的 CPU スパイクを検出 — "
            f"{'毎日' if daily else '毎時'} {anchor} 頃 (このホストのローカル時刻) に発生"
            f" ({count}回観測)",
            f"[根拠] spike_events の発火時刻分析: {_inert(ev['event_count'])}件の"
            "イベントを、6分以内に続くものは 1 回の負荷にまとめて始まりの時刻を比較。"
            f"記録のある {_inert(ev['cycles'])}{unit}のうち {count}{unit}で、"
            f"負荷が「{anchor}」から ±{tolerance}以内に始まっている。"
            f"でたらめな時刻に始まる負荷がこれほど揃う確率は {chance}。"
            f"trigger_type: {_inert(ev['trigger_type'])}。",
            "[暫定対処] 該当時刻帯のシステム負荷を軽減するため、競合するタスクの"
            "スケジュールをずらすことを検討してください。`crontab -l` と "
            "`systemctl list-timers` で登録済みタスクを確認してください。",
            "[恒久対処] 周期タスク同士の時刻衝突を解消してください: "
            "(1) `systemctl list-timers --all` でsystemdタイマーを確認、"
            "(2) `crontab -l -u root` および各ユーザーのcrontabを確認、"
            "(3) 同時刻に集中しているタスクを分散させてください。"
            "各タスクに `RandomizedDelaySec=` (systemd) や分散した分指定 (cron) を"
            "追加することを推奨します。",
            "[影響予測] スパイク発生時にユーザーアプリケーションの応答が遅延します。"
            f"現在のパターンが継続する場合、{'毎日' if daily else '毎時'}定期的に"
            "パフォーマンス劣化が起きます。"
            f"スパイクが{'1日' if daily else '1時間'}に複数回に増加する場合は"
            "より深刻な問題の兆候です。",
        ]
    )


def _cpu_saturation(ev: Evidence) -> str:
    threshold = _inert(ev["psi_threshold"])
    minutes = _inert(ev["duration_minutes"])
    top = ev["top_processes"]
    return "\n".join(
        [
            f"[検出] CPU 飽和 (PSI) を検出 — psi_cpu_some10 が {threshold}% 超の状態が"
            f" {minutes}分間継続 (ピーク {_inert(ev['peak_psi_cpu_some10'])}%)"
            + (f"。上位プロセス: {_join(top, ', ')}" if top else ""),
            f"[根拠] sys_samples の psi_cpu_some10 が {threshold}% を超えていた秒が"
            f" 1 分の半分以上を占める分が、連続 {minutes}分。"
            "spike_events から集計した上位プロセス: "
            + (_join(top, "、") if top else "(該当スパイクイベントなし)")
            + f"。スパイクイベント数: {_inert(ev['spike_event_count'])} 件。",
            "[暫定対処] `top -b -n 1 | head -20` または "
            "`ps -eo pid,ppid,cmd,%cpu --sort=-%cpu | head -20` で CPU 消費プロセスを"
            "特定してください。`cat /proc/pressure/cpu` で現在の PSI 値を確認できます。"
            "高負荷プロセスが特定できた場合は `nice -n 10 <command>` または "
            "`renice +10 -p <PID>` で優先度を下げることを検討してください。",
            "[恒久対処] (1) CPU バウンドな処理は並列化・分散化を検討してください。"
            "(2) `systemctl list-timers` でバッチジョブが重なっていないか確認し、"
            "スケジュールを分散させてください。"
            "(3) ワークロードがシステムのコア数を常に上回っている場合は"
            "スケールアウト (ホスト追加) またはスケールアップ (CPU 増強) が必要です。"
            "(4) `sar -u ALL 1 60` で長期傾向を把握してください。",
            "[影響予測] psi_cpu_some10 が高い状態ではタスクの実行待ちが積み上がり、"
            "応答レイテンシが増大します。"
            "飽和が継続すると CPU バウンドのサービスが SLA を満たせなくなります。"
            "スパイクがさらに長時間化すると他の問題 (タイムアウト、デッドロック) を"
            "誘発する可能性があります。",
        ]
    )


def _cpu_singlecore(ev: Evidence) -> str:
    peak = _inert(ev["core_max_pct"])
    minutes = _inert(ev["duration_minutes"])
    top = ev["top_processes"]
    labels = ev.get("top_labels", top)
    cpus = ev.get("cpu_count")
    python = ""
    if top and "python" in top[0].lower():
        python = (
            f" Python プロセス ({_inert(top[0])}) が原因の場合: "
            "GIL(Global Interpreter Lock)による制約の可能性があります。"
            "`py-spy` でホットスポットを特定してください: "
            "`sudo pip install py-spy && py-spy record -o profile.svg --pid <PID>`。"
            "また、`multiprocessing` モジュールへの切り替えや、処理の `asyncio` 化を"
            "検討してください。"
        )
    runs = ev.get("runs", [])
    run_count = ev.get("run_count", 0)
    listed = "、".join(
        f"PID {run['pid']} が {local_minute(run['start'])} から {run['minutes']}分"
        for run in runs
    ) + (f"、ほか {run_count - len(runs)}回" if run_count > len(runs) else "")
    if "pid" in ev:
        others = _join(labels[1:], "、")
        at_same_time = ""
        if "core_full_minutes" in ev:
            at_same_time = (
                "このプログラムがいちばん多く CPU を使っていた時間には、"
                "最も忙しいコアがふさがった状態が、ほかのプロセスの分も含めて"
                f" {ev['core_full_minutes']}分間続きました。"
            )
        if others:
            at_same_time += f"同じ時間に CPU を使っていたほかの上位: {others}。"
        if run_count > 1:
            pids = ",".join(dict.fromkeys(str(run["pid"]) for run in runs))
            each = minutes_range(ev["run_minutes"])
            return "\n".join(
                [
                    f"[検出] プログラム「{_inert(labels[0])}」が CPU 1 コア分を"
                    f"使い続けたことが {run_count}回ありました"
                    f" ({ev['process_count']}プロセス、1 回 {each}。"
                    f"この間の CPU 全体の平均は {ev['cpu_avg_pct']:.1f}%)。",
                    f"[根拠] proc_rollup_1m で、長い順に {listed}。"
                    f"どの回も、CPU 使用率 (1 コアが 100%) が"
                    f" {_inert(ev['process_pct_threshold'])}% 以上の分が"
                    "ほぼ途切れずに続き、"
                    f"その分の平均は {_inert(ev['process_cpu_pct'])}% でした。"
                    + at_same_time,
                    f"[暫定対処] `ps -o pid,etime,args -p {pids}` で何の処理かを調べ、"
                    "続いていてよい処理 (計算・変換・バックアップなど) かを確かめて"
                    "ください (PID は記録したときのものです。終わったプロセスは"
                    "出ません)。予定に無い処理なら、無限ループや、失敗と再試行の"
                    "くり返しが疑われます。",
                    "[恒久対処] 予定に無い処理なら、そのプログラムの不具合を直して"
                    "ください。必要な処理なら、ほかの処理と重ならない時間に動かすか、"
                    "同時に動かす数を減らすことを検討してください。" + python,
                    "[影響予測] 動いているプロセス 1 つにつき、1 コアがふさがります。"
                    "CPU の少ないホストやほかの負荷が重なる時間には、ほかの処理も"
                    "遅くなります。",
                ]
            )
        pid = _inert(ev["pid"])
        return "\n".join(
            [
                f"[検出] プロセス「{_inert(labels[0])}」が、CPU 1 コア分を {minutes}分間"
                f"使い続けています (この間の CPU 全体の平均は {ev['cpu_avg_pct']:.1f}%)。",
                "[根拠] proc_rollup_1m で、このプロセスの CPU 使用率 (1 コアが 100%) が"
                f" {_inert(ev['process_pct_threshold'])}% 以上の分が、"
                f"{local_minute(runs[0]['start'])} からほぼ途切れずに"
                f" {minutes}分続きました。その分の平均は"
                f" {_inert(ev['process_cpu_pct'])}% です。" + at_same_time,
                f"[暫定対処] `ps -o pid,etime,args -p {pid}` で何の処理かを調べ、"
                "続いていてよい処理 (計算・変換・バックアップなど) かを確かめてください "
                "(PID は記録したときのものです)。"
                f"スレッドごとの使用率は `top -H -p {pid}` で分かります。"
                "予定に無い処理なら、無限ループや、失敗と再試行のくり返しが疑われます。",
                "[恒久対処] 予定に無い処理なら、そのプログラムの不具合を直してください。"
                "必要な処理なら、並列化するか、ほかの処理と重ならない時間に動かすことを"
                "検討してください。" + python,
                "[影響予測] この処理が続く間、1 コアがふさがります。この処理自体の速さも"
                " 1 コア分で頭打ちです。CPU の少ないホストやほかの負荷が重なる時間には、"
                "ほかの処理も遅くなります。",
            ]
        )
    episodes = ev.get("episode_count", 1)
    lasted = (
        f"続いたことが {episodes}回あり、最も長い回は {minutes}分間です"
        if episodes > 1
        else f"{minutes}分間続いています"
    )
    jobs = ""
    if ev.get("process_count", 0) > 1:
        jobs = (
            f"上位の {_inert(labels[0])} と同じプログラムでは、"
            f"{ev['process_count']}個のプロセスがそれぞれ 1 コア分を"
            f" {minutes_range(ev['run_minutes'])}使いました ({listed})。"
        )
    return "\n".join(
        [
            f"[検出] シングルコア飽和を検出 — cpu_max_core が {peak}% に達する一方、"
            f"CPU 全体平均は {ev['cpu_avg_pct']:.1f}% と低い状態が"
            f"{lasted}。上位プロセス: {_join(labels, ', ')}",
            "[根拠] sys_samples を 1 秒ごとに見て、最も忙しいコアが"
            f" {_inert(ev['core_pct_threshold'])}% 以上で、CPU 全体"
            + (f" (記録した CPU 数 {_inert(cpus)} 個)" if cpus else "")
            + f"が {_inert(ev['cpu_avg_limit_pct'])}% 未満の秒が 1 分の半分以上を"
            f"占める分が、{'最長で' if episodes > 1 else ''}連続 {minutes}分。"
            "該当時間帯の proc_rollup_1m で CPU 使用量の多かった上位: "
            + "、".join(_inert(p) for p in labels)
            + "。"
            + jobs,
            f"[暫定対処] 上位プロセス ({_inert(labels[0] if labels else '不明')}) を"
            "確認してください: `top -H` または `ps -eLf | grep -F -- "
            + (_shq(top[0]) if top else "<プロセス名>")
            + "` でスレッドレベルのCPU使用率を確認できます。"
            "シングルスレッドのボトルネックが疑われます。",
            "[恒久対処] シングルスレッドでの CPU 集中処理を並列化または分散させることを"
            "検討してください。" + python,
            "[影響予測] マルチコアシステムの計算資源が有効活用されておらず、"
            "このコアに依存する処理全体のスループットが制限されています。"
            "ワークロードが増加した場合にボトルネックがさらに顕在化します。",
        ]
    )


def _recent(ev: Evidence) -> str:
    """What a disk forecast rests on when it is the last hours alone."""
    hours = ev["recent_hours"]
    return f" (増え方が変わった直近 {hours:g} 時間)" if hours else ""


def _disk_full(ev: Evidence) -> str:
    mountpoint = ev["mountpoint"]
    days = ev["days_left"]
    if ev["avail_recorded"]:
        basis = " (ext4 などが root 用に予約した領域は空きに数えない)"
    else:
        basis = (
            "。この記録には root 以外の空きが無い (古い版の記録) ため、"
            "予約領域を含む合計容量に対する値"
        )
    trend = ""
    if days is not None:
        growth = ev["daily_growth_bytes"]
        trend = (
            f"disk_samples の used 系列に対する線形外挿{_recent(ev)}: 1日あたり "
            f"{growth / 1024 / 1024:.0f} MB ({growth / 1024 / 1024 / 1024:.2f} GB/日)"
            " の増加。"
        )
    return "\n".join(
        [
            f"[検出] マウントポイント「{_inert(mountpoint)}」の使用率 "
            f"{_inert(ev['used_pct'])}% (空き {ev['avail_gb']:.1f} GB / 合計 "
            f"{_inert(round(ev['total_gb'], 1))} GB)"
            + (f"。約 {days:.1f}日後に満杯になる予測" if days is not None else ""),
            "[根拠] 使用率と空きは、root 以外のプロセスが書き込める容量 "
            "(使用量 + 空き) に対する値"
            + basis
            + f"。警告しきい値は {_inert(ev['warning_pct'])}%、"
            f"重大は {_inert(ev['critical_pct'])}%。" + trend,
            f"[暫定対処] `du -sh -- {_shq(mountpoint)}/*` で肥大しているディレクトリを"
            "確認してください。不要なログ・一時ファイルを削除することで時間を稼げます。"
            "`sudo journalctl --vacuum-size=500M` も有効です。",
            "[恒久対処] ディスク増加の根本原因を特定して対処してください: "
            "(1) ログローテーションの設定確認 (`/etc/logrotate.conf`)、"
            "(2) アプリケーションの一時ファイル蓄積の解消、"
            "(3) パーティション拡張またはストレージ追加の検討。",
            "[影響予測] "
            + (f"残り {days:.1f}日以内に" if days is not None else "空きが尽きると")
            + "書き込みエラーが発生し始め、データベース破損・サービス停止・ログ欠落が"
            "起こる可能性があります。"
            + (" 緊急対応が必要です。" if ev["critical"] else ""),
        ]
    )


def _disk_growth(ev: Evidence) -> str:
    path = ev["path"]
    mountpoint = ev["mountpoint"]
    growth = f"{ev['daily_growth_mb']:.0f}"
    threshold = f"{round(ev['threshold_mb'], 2):g}"
    return "\n".join(
        [
            f"[検出] ディレクトリ「{_inert(path)}」のサイズが急増 — 日次増分 {growth}"
            f" MB/日 (閾値 {threshold} MB/日)"
            + (f" (マウントポイント: {_inert(mountpoint)})" if mountpoint else ""),
            f"[根拠] dir_samples の観測期間 {ev['observation_days']:.1f} 日間における"
            f"増分: 開始 {ev['start_gb']:.1f} GB → 終了 {ev['end_gb']:.1f} GB。"
            f"日次増分 {growth} MB/日は閾値 {threshold} MB/日を超過。",
            f"[暫定対処] `du -sh -- {_shq(path)}/*` でサブディレクトリごとのサイズを"
            "確認し、肥大しているファイルを特定してください。"
            "不要なファイルを削除または圧縮してください。",
            "[恒久対処] (1) ログローテーション設定 (`/etc/logrotate.d/`) を見直して"
            "保持日数を調整。(2) アプリケーションの出力先を別パーティションに変更して"
            "ルートディスクを保護。(3) 定期クリーンアップジョブ (cron) を設定。"
            "(4) 継続増加が見込まれる場合はストレージ拡張を計画してください。",
            "[影響予測] このまま増加が続くと"
            + (f"マウントポイント {_inert(mountpoint)} の" if mountpoint else "")
            + "ディスク容量が枯渇し、サービス停止・ログ欠落・データ破損が発生する"
            "可能性があります。",
        ]
    )


def _disk_inode(ev: Evidence) -> str:
    mountpoint = ev["mountpoint"]
    days = ev["days_left"]
    bytes_pct = ev["bytes_used_pct"]
    return "\n".join(
        [
            f"[検出] マウントポイント「{_inert(mountpoint)}」の inode 使用率が "
            f"{_inert(ev['used_pct'])}% ({_inert(ev['inodes_used'])} / "
            f"{_inert(ev['inodes_total'])})"
            + (
                f"、現在の増加率では約 {days:.1f}日で枯渇する見込み"
                if days is not None
                else ""
            )
            + (
                f" (容量の使用率は {_inert(bytes_pct)}%)"
                if bytes_pct is not None
                else ""
            ),
            "[根拠] disk_samples の inodes_used / inodes_total (statvfs) の最新値"
            + (f"と線形外挿{_recent(ev)}" if days is not None else "")
            + f"。警告しきい値は {_inert(ev['warning_pct'])}%。"
            "inode が尽きると容量に空きがあっても「No space left on device」で"
            "新規ファイルを作れません。",
            f"[暫定対処] `df -i -- {_shq(mountpoint)}` で状況を確認し、"
            f"`sudo du --inodes -x -- {_shq(mountpoint)} | sort -n | tail -20` で"
            "ファイル数の多いディレクトリを特定して、不要な小ファイル "
            "(一時ファイル・キャッシュ・セッションファイル等) を削除してください。",
            "[恒久対処] 小ファイルを大量に生成しているアプリケーションの保存方式 "
            "(定期削除・アーカイブ化・ローテーション) を見直してください。"
            "ファイル数が本質的に多い用途では、inode 数を増やしてファイルシステムを"
            "作り直す (`mkfs.ext4 -N` / `-i`) か、inode 上限のない XFS / btrfs への"
            "移行を検討してください。",
            "[影響予測] inode が枯渇すると、ログ出力・一時ファイル作成・DB の WAL 作成"
            "などあらゆる新規ファイル作成が失敗し、サービス停止やデータ欠落に"
            "つながります。"
            + (" 緊急対応が必要です。" if days is not None and days < 7 else ""),
        ]
    )


def _disk_journal(ev: Evidence) -> str:
    size = ev["size_gb"]
    warn = ev["warn_gb"]
    return "\n".join(
        [
            f"[検出] systemd journal ディレクトリ「{_inert(ev['path'])}」のサイズが "
            f"{size:.2f} GB — 警告閾値 {_inert(warn)} GB を超過",
            f"[根拠] dir_samples の最新サンプル ({_inert(ev['latest_ts_str'])}) に"
            f"おけるサイズ: {size:.2f} GB。設定閾値 `rules.journal_size_warn_gb` = "
            f"{_inert(warn)} GB を {size - warn:.2f} GB 超過。",
            "[暫定対処] `sudo journalctl --vacuum-size=500M` を実行して journal サイズを"
            "即座に削減できます。または `sudo journalctl --vacuum-time=7d` で古い"
            "エントリを削除できます。",
            "[恒久対処] `/etc/systemd/journald.conf` に以下を追記して journal の"
            "最大サイズを制限してください:",
            "  [Journal]",
            "  SystemMaxUse=500M",
            "  RuntimeMaxUse=100M",
            "設定後 `sudo systemctl restart systemd-journald` で反映されます。",
            "[影響予測] journal が肥大し続けるとディスク容量を圧迫します。"
            "`/var` パーティションが満杯になるとシステム全体のログ記録が停止し、"
            "障害追跡が困難になります。",
        ]
    )


def _leaking_process(ev: Evidence) -> str:
    """The process a leak rule names, with the PIDs it ran as."""
    script = ev["script"]
    pid = ev["pid"]
    return (
        f"プロセス「{_inert(ev['process_name'])}"
        + (f" {_inert(script)}" if script else "")
        + "」"
        + (f" (PID {_inert(pid)})" if pid is not None else "")
    )


def _leak_spread(ev: Evidence) -> str:
    """Restarts and sibling processes that leak the same way."""
    text = ""
    pids = ev["pids"]
    if len(pids) > 1:
        many = len(pids) > 5
        text += (
            " 記録中に再起動されても増え続けています (PID "
            + ("… → " if many else "")
            + _join(pids[-5:], " → ")
            + (f"、計 {len(pids)} プロセス" if many else "")
            + ")。"
        )
    others = ev.get("other_processes")
    if others:
        other_pids = ev["other_pids"]
        text += (
            f" 同じプログラムの他 {_inert(others)} プロセス (PID "
            + _join(other_pids, ", ")
            + (" ほか" if others > len(other_pids) else "")
            + ") も同様に増えています。"
        )
    return text


def _find_leaking_process(ev: Evidence) -> str:
    pid = ev["pid"]
    if pid is None:
        return (
            f"`pgrep -a -- {_shq(ev['process_name'])}` でこのプログラムのプロセスと "
            "PID を調べてください。"
        )
    return (
        f"PID {_inert(pid)} は記録中に動いていたプロセスで、最後に記録したのは "
        f"{_inert(local_minute(ev['last_seen']))} です。PID は終了後に別のプロセスへ"
        f"使い回されるので、記録したホストで `ps -p {_inert(pid)} -o args=` を"
        "実行し、同じプログラムか確かめてから操作してください。"
    )


def _pid_or_placeholder(ev: Evidence) -> str:
    pid = ev["pid"]
    return _inert(pid if pid is not None else "<PID>")


def _fd_leak(ev: Evidence) -> str:
    pid = _pid_or_placeholder(ev)
    span = f"{ev['span_hours']:.1f}"
    r2 = f"{ev['r2']:.3f}"
    soft = _inert(ev["fd_soft_limit"])
    hard = _inert(ev["fd_hard_limit"])
    if ev["fd_limit_source"] == "measured":
        limits = (
            f"このプロセスの FD 上限は soft={soft}、hard={hard} です (記録時に取得)。"
        )
    else:
        limits = (
            "このプロセスの FD 上限は取得できなかったため、一般的な既定値 "
            f"soft={soft}、hard={hard} で見積もっています "
            "(root で記録すると実値を取得できます)。"
        )
    to_soft = ev["days_to_soft_limit"]
    if ev["at_limit"]:
        limits += "最後の記録で、FD 数は soft 上限に達していました。"
    elif to_soft is not None:
        limits += (
            f"現在の増加率では約{to_soft:.1f}日後に soft 上限({soft})に到達する"
            "見込みです。"
        )
    else:
        limits += (
            "到達日数は計算できません(現在の FD 数が不明または上限を超えています)。"
        )
    to_hard = ev["days_to_hard_limit"]
    if to_hard is not None:
        limits += f" hard 上限({hard})には約{to_hard:.1f}日後に到達する見込みです。"
    if ev["at_limit"]:
        detected = (
            f"のファイルディスクリプタ(FD) が上限に達しています — FD数 "
            f"{ev['current_fds']:.0f} / 上限 {soft}"
        )
        grounds = (
            "[根拠] proc_rollup_1m の fds_max の最後の値と、記録した soft 上限の比較。"
            "上限に達すると FD 数はそれ以上増えず、傾きには現れなくなります。"
        )
    else:
        detected = (
            "でファイルディスクリプタ(FD)リーク疑い — FD数が "
            f"{ev['slope_fd_per_h']:.1f} FD/時 の速度で増加中 (観測時間 {span}時間、"
            f"R²={r2})" + _leak_spread(ev)
        )
        grounds = (
            "[根拠] proc_rollup_1m の fds_max に対する線形回帰: "
            f"slope={ev['slope_fd_per_h']:.2f} FD/h、R²={r2}、"
            f"サンプル数={_inert(ev['n'])}、観測期間={span}時間。"
            "直線に沿って増え続けています。"
        )
    return "\n".join(
        [
            "[検出] " + _leaking_process(ev) + detected,
            grounds,
            "[暫定対処] "
            + _find_leaking_process(ev)
            + f"`cat /proc/{pid}/limits` で FD 上限、`ls /proc/{pid}/fd | wc -l` で"
            "現在の FD 数を確認してください。"
            f"上限に近い場合は `systemctl status {pid}` でこのプロセスを動かしている"
            "サービスを確かめ、`sudo systemctl restart <サービス名>` で再起動して FD を"
            "解放してください。",
            f"[恒久対処] 開発チームに「fds_max の時系列グラフ({span}時間分)」を提供し、"
            "原因コードの特定を依頼してください。`lsof -p <PID>` で開いているファイル・"
            "ソケットの種類を確認し、close() 漏れや accept ループの実装を見直して"
            "ください。FD 上限を上げる場合は `/etc/security/limits.conf` または "
            "systemd の `LimitNOFILE=` で設定できます。",
            "[影響予測] "
            + limits
            + " FD 枯渇するとプロセスは新しいファイル・ソケット・パイプのオープンに"
            "失敗し、接続拒否やデータ損失が発生します。",
        ]
    )


def _fs_readonly(ev: Evidence) -> str:
    if ev["switched_at"] is not None:
        state = "記録中に読み取り専用へ切り替わりました"
    else:
        state = "読み取り専用で稼働しています"
    if ev["still_read_only"]:
        now = " (現在も読み取り専用)"
    else:
        now = " (その後 読み書き可能に復帰)"
    return "\n".join(
        [
            f"[検出] マウントポイント「{_inert(ev['mountpoint'])}」が{state}{now}",
            "[根拠] disk_samples の read_only フラグ (マウントオプションの ro) の推移。"
            "ext4 / xfs はディスクの I/O エラーやメタデータ破損を検出すると、"
            "データ保護のため自動的に読み取り専用で再マウントします "
            "(errors=remount-ro)。",
            "[暫定対処] `journalctl -k -b all | grep -iE 'remount|EXT4-fs error|"
            "I/O error'` で原因となったカーネルログを確認してください。"
            "重要データのバックアップを先に取り、メンテナンス時間に `fsck` を実行して"
            "から再マウント (または再起動) してください。読み取り専用のまま運用すると、"
            "書き込みを伴う処理はすべて失敗します。",
            "[恒久対処] `sudo smartctl -a <デバイス>` でディスクの健全性 "
            "(再割り当てセクタ数・CRC エラー) を確認し、劣化していればディスクを"
            "交換してください。ケーブル・電源の接触不良や突然の電源断も原因になるため、"
            "UPS の導入や配線の点検も検討してください。",
            "[影響予測] 書き込みができないため、ログ・データ収集・設定保存が失敗し、"
            "生産データの欠落や装置連携の停止につながります。"
            "同じディスクで再発する場合は故障の前兆である可能性が高いです。",
        ]
    )


def _io_totals(name: object, row: Mapping[str, Any]) -> str:
    return (
        f"{_inert(name)} (読み {row['read_mb_total']:.0f} MB / "
        f"書き {row['write_mb_total']:.0f} MB)"
    )


def _io_bottleneck(ev: Evidence) -> str:
    minutes = f"{ev['duration_minutes']:.1f}"
    writers = ev["top_writers"]
    groups = ev["top_cg_writers"]
    # At low confidence the processes procdiag could read are not the cause.
    if ev["confidence"] == "low":
        suspect = groups[0]["unit_path"] if groups else ""
    else:
        suspect = writers[0]["name"] if writers else ""
    grounds = ""
    if writers:
        grounds += (
            " 圧迫が続いた間の I/O 上位プロセス: "
            + ", ".join(_io_totals(p["name"], p) for p in writers)
            + "。"
        )
    if groups:
        grounds += (
            " 圧迫が続いた間の cgroup I/O 上位: "
            + ", ".join(_io_totals(c["unit_path"], c) for c in groups)
            + "。"
        )
    return "\n".join(
        [
            f"[検出] I/Oボトルネックを検出 — psi_io_some10 が {ev['psi_io_avg']:.1f}%"
            f" (平均) で {minutes}分間継続"
            + (" (cgroup代替データによる推定)" if ev["confidence"] == "low" else ""),
            f"[根拠] sys_samples の psi_io_some10 が閾値 {_inert(ev['threshold'])}% を"
            f"超えていた秒が 1 分の半分以上を占める分が、連続 {minutes}分。" + grounds,
            "[暫定対処] `iostat -x 1 5` でデバイス別のI/O使用率を確認してください。"
            "`iotop -ao` で現在のI/Oトッププロセスを特定できます。"
            + (f"特に {_inert(suspect)} の動作を確認してください。" if suspect else ""),
            "[恒久対処] (1) I/O の多いプロセスにI/O優先度を設定 (`ionice -c 3 -p <PID>`)。"
            "(2) ログローテーション・バックアップ処理を低負荷時間帯に移動。"
            "(3) SSD化またはRAID/LVMによるI/O分散の検討。"
            "(4) `fio` でストレージベンチマークを取得して性能上限を確認。",
            "[影響予測] I/O圧迫が継続するとアプリケーションの応答遅延・タイムアウト・"
            "ファイル書き込みエラーが発生する可能性があります。"
            "データベースやログ集約サービスでの遅延が特に顕著です。",
        ]
    )


_DATA_AT_RISK = "データ破損・突然の停止・起動不能につながる重大な兆候です。"
_DISK_ADVICE = (
    "重要データのバックアップを最優先で取ってください。`sudo smartctl -a <デバイス>` で"
    "ディスクの健全性 (再割り当てセクタ・ペンディングセクタ・CRC エラー) を確認し、"
    "`journalctl -k -b all | grep -iE 'I/O error|EXT4-fs'` でエラーの出ている"
    "デバイスを特定してください。",
    "ディスク (またはケーブル・コントローラ) の交換を計画してください。"
    "I/O エラーは故障の前兆であることが多く、放置するとファイルシステムが"
    "読み取り専用になったり起動不能になります。",
    _DATA_AT_RISK,
)
# (stopgap, lasting fix, impact) by kernel_events kind.
_KERNEL_ADVICE: dict[str, tuple[str, str, str]] = {
    "io_error": _DISK_ADVICE,
    "fs_error": _DISK_ADVICE,
    "mce": (
        "`journalctl -k -b all | grep -i 'Hardware Error'` で発生箇所 "
        "(CPU・メモリバンク) を確認し、`rasdaemon` / `ras-mc-ctl --errors` が"
        "使えれば詳細を確認してください。",
        "該当するメモリモジュールや CPU の交換をベンダーに相談してください。"
        "訂正可能なエラーでも増加傾向なら故障の前兆です。",
        _DATA_AT_RISK,
    ),
    "hung_task": (
        "ログに出ているタスク名から、どの処理がディスクや NFS の応答待ちで"
        "止まったかを特定してください。同時刻の I/O エラー・IO-BOTTLENECK-01 の"
        "有無も確認してください。",
        "待ちの原因 (遅いディスク・不安定なネットワークストレージ) を解消してください。",
        "処理の停止・アプリケーションの異常終了が繰り返し発生する可能性があります。",
    ),
    "segfault": (
        "ログに出ているプログラム名を確認し、`coredumpctl list` でクラッシュ時の"
        "ダンプが残っていないか確認してください。",
        "該当アプリケーションのベンダー・開発者にクラッシュ情報を提供して修正を"
        "依頼してください。",
        "処理の停止・アプリケーションの異常終了が繰り返し発生する可能性があります。",
    ),
    "usb_disconnect": (
        "切断された USB 機器 (ログのバス番号・デバイス番号) を特定し、ケーブル・"
        "コネクタ・ハブの接触不良や給電不足がないか確認してください。",
        "給電付き USB ハブの使用、ケーブルの固定・短縮、USB の省電力設定 "
        "(autosuspend) の無効化を検討してください。",
        "USB 接続の計測器・PLC・バーコードリーダー等との通信が途切れ、"
        "データ取りこぼしや装置停止につながります。",
    ),
}
_KERNEL_ADVICE_THERMAL = (
    "`sensors` で温度を確認し、ファン・ヒートシンクの埃詰まりや設置環境の温度を"
    "点検してください。",
    "冷却を改善してください (THERMAL-01 の提案も参照)。",
    "処理の停止・アプリケーションの異常終了が繰り返し発生する可能性があります。",
)


def _kernel_error(ev: Evidence) -> str:
    stopgap, lasting, impact = _KERNEL_ADVICE.get(ev["kind"], _KERNEL_ADVICE_THERMAL)
    return "\n".join(
        [
            f"[検出] カーネルログに{_inert(ev['label'])}が {_inert(ev['count'])} 件"
            f"記録されています。例: {_join(ev['samples'], ' / ')}",
            "[根拠] 記録中にカーネルログから抽出した異常行 (kernel_events) を種類別に"
            f"集計 (最初 {_int(ev['first_ts'])} / 最後 {_int(ev['last_ts'])}、"
            "UNIX 時刻)。",
            f"[暫定対処] {stopgap}",
            f"[恒久対処] {lasting}",
            f"[影響予測] {impact}",
        ]
    )


def _mem_leak(ev: Evidence) -> str:
    pid = _pid_or_placeholder(ev)
    span = f"{ev['span_hours']:.1f}"
    r2 = f"{ev['r2']:.3f}"
    grounds = ""
    pss_slope = ev.get("pss_slope_mb_per_h")
    if pss_slope:
        grounds += (
            f" PSS でも増加を確認: +{pss_slope:.3f} MB/h "
            "(共有メモリを除いた実質的なリーク)。"
        )
    pss_note = ev.get("pss_note")
    if pss_note:
        grounds += f" {_inert(pss_note)}"
    days = ev["days_to_oom"]
    if days is not None:
        until_oom = (
            "空きメモリ (MemAvailable、記録の最後で約 "
            f"{ev['mem_available_mb']:.0f} MB) をこのプロセスだけで使い切るまで約 "
            f"{days:.1f}日です"
        )
    else:
        until_oom = (
            "空きメモリ (MemAvailable) が記録にないため、枯渇までの日数は不明です"
        )
    python = ""
    if ev.get("is_python"):
        python = (
            " Python プロセスの場合: py-spy を使ってスタックトレース・メモリ"
            "プロファイルを取得できます。`sudo pip install py-spy && "
            "py-spy dump --pid <PID>` を試してください。"
        )
    return "\n".join(
        [
            "[検出] "
            + _leaking_process(ev)
            + f"でメモリリーク疑い — RSS が {ev['slope_mb_per_h']:.1f} MB/時 の速度で"
            f"増加中 (観測時間 {span}時間、R²={r2})" + _leak_spread(ev),
            "[根拠] proc_rollup_1m の RSS (読み込んだファイルの分を除く) に対する線形回帰: "
            f"slope={ev['slope_mb_per_h']:.2f} MB/h、R²={r2}、"
            f"サンプル数={_inert(ev['n'])}、観測期間={span}時間。"
            "直線に沿って増え続けています。" + grounds,
            "[暫定対処] "
            + _find_leaking_process(ev)
            + f"`systemctl status {pid}` でこのプロセスを動かしているサービスを"
            "確かめ、`sudo systemctl restart <サービス名>` で再起動してメモリを"
            "解放してください。サービスでない場合は `kill -TERM <PID>` で安全に"
            "停止してから起動し直してください。",
            f"[恒久対処] 開発チームに「rss_avg の時系列グラフ({span}時間分)」を提供し、"
            "原因コードの特定を依頼してください。" + python,
            "[影響予測] 現在の増加率が続き、他のプロセスの使用量が変わらないと仮定すると、"
            + until_oom
            + "。使い切ると OOM Killer によるプロセス強制終了またはシステム停止が"
            "発生する可能性があります。",
        ]
    )


def _mem_pressure(ev: Evidence) -> str:
    threshold = _inert(ev["psi_threshold"])
    minutes = _inert(ev["min_pressure_minutes"])
    pressure_days = _inert(ev["n_pressure_days"])
    total_days = _inert(ev["n_total_days"])
    day_equivalents = f"{ev['observed_day_equivalents']:g}"
    full_day_hours = f"{ev['min_day_observed_hours']:g}"
    observed_day_hours = f"{ev['observed_day_hours']:g}"
    min_swap_out = _inert(humanize_bytes(ev["min_swap_out_bytes"]))
    swap_out = ev["swap_out_total_bytes"]
    recurrence = ev["recurrence_fraction"]
    return "\n".join(
        [
            f"[検出] 慢性メモリ圧迫を検出 — psi_mem_max が {threshold} を超える状態が "
            f"{minutes} 分以上途切れず続き、スワップアウトを伴った圧迫のあった日が "
            f"{pressure_days} / {day_equivalents} 日 "
            f"({_int(round(recurrence * 100, 0))}%) あり、圧迫中の swap_out 総量は "
            f"{_inert(humanize_bytes(swap_out))} です "
            f"(ピーク psi_mem_max={_inert(ev['peak_psi_mem_max'])})",
            "[根拠] sys_rollup_1m の psi_mem_max 系列をこのホストのローカル日付ごとに"
            f"まとめ、観測が {observed_day_hours} 時間以上ある日と、観測がそれに満たなくても"
            f"圧迫日にあたる日を数えた (圧迫日 {pressure_days} / 観測日 {total_days}、"
            f"反復率 {_inert(recurrence)}。圧迫日は 1 日、圧迫のない日は、観測が "
            f"{observed_day_hours} 時間以上ある日の観測時間の中央値 (この記録では "
            f"{ev['typical_day_hours']:g} 時間。上限は 24 時間) を 1 日として、"
            "観測できた長さで数えた (1 日を超えれば 1 日)。"
            f"観測日 {total_days} 日は {day_equivalents} 日分になり、"
            f"圧迫日 {pressure_days} / {day_equivalents} 日分 = 反復率)。"
            f"psi_mem_max > {threshold} の状態が {minutes} 分以上途切れず続いた時間帯を"
            f"圧迫とし、間が {ev['occurrence_gap_hours']:g} 時間未満の圧迫はまとめて"
            f" 1 回とした。前後 1 分を含めた swap_out が {min_swap_out} 以上ある回を、"
            "時刻の順に、その回がかかった日のうちまだ圧迫日でない最も早い日の圧迫日に"
            "した (日付をまたぐ圧迫も 1 日)。それに満たない回は、同じ日に数えた回と"
            f"合わせて {min_swap_out} 以上になったときに、その日を圧迫日にした。"
            f"1 回の圧迫が {full_day_hours} 時間以上かかった日は、その日の分だけで "
            f"swap_out が {min_swap_out} 以上あれば、その日も圧迫日にした "
            "(同じ分のスワップで 2 日は数えない)。スワップアウトを伴った圧迫の"
            f"超過分数は合計 {_inert(ev['pressure_event_count'])} 分、"
            f"swap_out 合計 {_inert(swap_out)} バイト。",
            "[暫定対処] `free -h` でメモリ使用量を確認してください。消費量の大きい"
            "プロセスを特定し、不要なサービスを停止または再起動して一時的にメモリを"
            "解放してください。`vmstat 1 10` で si/so 列を観察すると swap 活動の"
            "継続状況を確認できます。",
            "[恒久対処] (1) `ps -eo pid,comm,rss --sort=-rss | head -20` で常時高 RSS な"
            "プロセスを特定しメモリリークがないか確認してください。"
            "(2) ワークロードに対してメモリが不足している場合はメモリ増設を検討して"
            "ください。(3) `/proc/sys/vm/swappiness` を下げることでスワップへの転出を"
            "遅らせられますが、根本的には物理メモリの確保が必要です。",
            "[影響予測] 慢性的なメモリ圧迫が継続すると、ページフォルトによる応答遅延が"
            "常態化します。圧力が高まると OOM Killer が起動し、重要なプロセスが"
            "強制終了されるリスクがあります。`sar -B 1 10` で pgscank/pgsteal の値を"
            "定期的に監視してください。",
        ]
    )


def _oom_kill(ev: Evidence) -> str:
    in_cgroup = ev.get("cgroup_limit")
    detected, grounds = (
        _recorded_kill(ev) if "kernel_line" in ev else _suspected_kill(ev)
    )
    if in_cgroup:
        lasting = (
            "[恒久対処] ホスト全体のメモリ不足ではないため、メモリの増設では直りません。"
            "(1) 上限が処理に対して小さすぎる場合は上げてください (systemd のサービスは "
            "`MemoryMax`、Docker は `--memory`、Kubernetes は `resources.limits.memory`)。"
            "(2) 上限が妥当な場合は、プロセスの使うメモリ (ワーカー数・キャッシュ・"
            "JVM の -Xmx など) を上限に収めてください。(3) メモリリークの疑いがある場合は "
            "MEM-LEAK-01 の結果も合わせて確認してください。"
        )
        impact = (
            "[影響予測] 同じ処理をするたびに上限に達し、強制終了が繰り返される"
            "可能性があります。その間、サービスの可用性が失われます。"
        )
    else:
        lasting = (
            "[恒久対処] (1) `systemd` の `MemoryMax` でプロセスのメモリ上限を設定し、"
            "単一プロセスがシステム全体のメモリを枯渇させないようにしてください。"
            "(2) `OOMScoreAdjust` で重要なプロセスの OOM スコアを下げ (負の値)、"
            "先に終了させるべきでないプロセスを保護してください。"
            "(3) スワップ設計を見直し、適切なスワップ領域を確保することで OOM Killer の"
            "発動を遅らせられます。(4) メモリリークの疑いがある場合は MEM-LEAK-01 の"
            "結果も合わせて確認してください。"
        )
        impact = (
            "[影響予測] OOM Kill が再発すると、サービスの可用性が失われます。"
            "プロセスが頻繁に OOM Kill される場合はシステム全体の安定性が低下し、"
            "連鎖的な障害につながるリスクがあります。メモリ増設またはワークロードの"
            "削減が根本対処として必要です。"
        )
    return "\n".join(
        [
            detected,
            grounds,
            "[暫定対処] `journalctl -k -b all | grep -i oom` でカーネルの OOM ログを"
            "確認してください。`dmesg | grep -i 'killed process'` でも同様の情報が"
            "得られます。対象プロセスが自動再起動される設定になっているか確認し、"
            "再起動後も同じプロセスが消えていないか監視してください。",
            lasting,
            impact,
        ]
    )


def _oom_process(ev: Evidence) -> str:
    script = ev["script"]
    return (
        _inert(ev["process_name"])
        + (f" {_inert(script)}" if script else "")
        + f" (PID {_inert(ev['pid'])})"
    )


def _recorded_kill(ev: Evidence) -> tuple[str, str]:
    """[検出] and [根拠] of a kill the recorded kernel log names."""
    detected = (
        f"[検出] カーネルの OOM Killer が {local_minute(ev['killed_at'])} に "
        f"{_oom_process(ev)} を強制終了しました"
    )
    facts = []
    if ev["last_rss_bytes"]:
        facts.append(f"最終 RSS {_inert(ev['last_rss_mb'])} MB")
    if ev["lifetime_minutes"] is not None:
        facts.append(f"生存期間 {_inert(ev['lifetime_minutes'])} 分")
    if facts:
        detected += f" ({'、'.join(facts)})"
    detected += "。"
    if ev["cgroup_limit"]:
        where = f" {_inert(ev['cgroup'])}" if ev["cgroup"] else ""
        detected += (
            f"コンテナやサービスのメモリ上限 (cgroup{where}) に達したためで、"
            "ホスト全体のメモリが尽きたのではありません。"
        )
    elif ev["crisis_indicator"]:
        detected += (
            "その前後の危機指標: "
            f"{_inert(ev['crisis_indicator'])}={_inert(ev['crisis_value'])}。"
        )
    if "kills_not_shown" in ev:
        detected += (
            "記録したカーネルログには、ここに示していない強制終了がほかに "
            f"{_inert(ev['kills_not_shown'])} 件あります。"
        )
    grounds = f"[根拠] 記録したカーネルログ: {_inert(ev['kernel_line'])}"
    if ev["last_seen"] is None:
        grounds += (
            " (直前のプロセスの記録にこの PID はありません。記録の間隔より短い時間で"
            "終わったか、記録が途切れていた間の強制終了です。名前と RSS は"
            "カーネルログのものです)"
        )
    return detected, grounds


def _suspected_kill(ev: Evidence) -> tuple[str, str]:
    """[検出] and [根拠] of a program that vanished during a memory crisis."""
    mem_total = ev["mem_total_mb"]
    lifetime = _inert(ev["lifetime_minutes"])
    last_rss = _inert(ev["last_rss_mb"])
    crisis = f"{_inert(ev['crisis_indicator'])}={_inert(ev['crisis_value'])}"
    what = (
        "メモリが足りないときのプロセスの消滅"
        if "oom_daemon" in ev
        else "OOM Killer によるプロセス強制終了"
    )
    detected = (
        f"[検出] {what}を検出 — "
        f"{_oom_process(ev)} が消滅 (最終 RSS {last_rss} MB / 推定合計メモリ "
        f"{_inert(mem_total)} MB、生存期間 {lifetime} 分"
    )
    if "program_lifetime_minutes" in ev:
        detected += (
            "、同じプログラムの最初のプロセスから "
            f"{_inert(ev['program_lifetime_minutes'])} 分"
        )
    detected += f")。消滅直前の危機指標: {crisis}。"
    if "journal_line" in ev:
        detected += "カーネルログ照合: 一致 (confidence=HIGH)。"
    if "oom_daemon" in ev:
        daemon = _inert(ev["oom_daemon"])
        detected += (
            "カーネルが数えた強制終了の回数は、この前後で増えていません。"
            f"このホストで動いていた {daemon} が終了させたか、普通に終わったものです。"
            f"`journalctl | grep -i -- {_shq(ev['oom_daemon'])}` で確かめてください。"
        )

    min_lifetime = f"{ev['min_lifetime_minutes']:g}"
    grounds = (
        "[根拠] proc_samples の最終タイムスタンプが window 終端より "
        f"{_inert(ev['gap_to_window_end_s'])}秒 早く途絶えており、記録継続中に"
        "プロセスが消えたことを示す。"
        "同じプログラムのプロセスは、その後の記録に 1 つもない (再起動されていない)。"
    )
    if "program_lifetime_minutes" in ev:
        grounds += (
            f"このプロセスの生存期間は {lifetime}分 だが、同じプログラムは最初の"
            f"プロセスから {_inert(ev['program_lifetime_minutes'])}分 >= "
            f"{min_lifetime}分 記録されていた長命のプログラムで"
        )
    else:
        grounds += f"生存期間 {lifetime}分 >= {min_lifetime}分 の長命プロセスで"
    grounds += (
        f"最終 RSS {last_rss} MB >= メモリ合計の 1%。消滅前後の sys_samples に "
        f"{crisis} (危機指標) を確認。"
    )
    if "journal_line" in ev:
        grounds += (
            " journalctl のカーネルログ (過去の起動を含む) に一致行を確認: "
            f"{_inert(ev['journal_line'])}"
        )
    return detected, grounds


def _service_restart(ev: Evidence) -> str:
    unit = ev["unit"]
    restarts = ev["restarts"]
    maybe_clean = ev["restarts_maybe_clean"]
    clean = ev["restarts_clean"]
    failed = ev["failed_count"]
    failed_at_start = ev["failed_at_start"]
    results = ev["results"]

    detected = f"[検出] サービス「{_inert(unit)}」は"
    if ev["crash_loop"]:
        detected += (
            "再起動ループに陥っています。1時間に最大 "
            f"{_inert(ev['max_restarts_per_hour'])} 回、systemd が自動再起動しました。"
        )
    elif restarts:
        detected += f"systemd によって {_inert(restarts)} 回自動再起動されました。"
    if maybe_clean:
        detected += (
            f"このうち {_inert(maybe_clean)} 回は、正常に終了した後の再起動だった"
            "可能性があります。"
        )
    if clean:
        detected += f"正常に終了した後の自動再起動が {_inert(clean)} 回ありました。"
    if failed:
        detected += f"記録中に failed 状態へ {_inert(failed)} 回遷移しました。"
    if failed_at_start:
        detected += "記録を始めて最初の確認の時点で、既に failed 状態でした。"
    if ev["still_failed"]:
        detected += "期間の最後の確認でも failed 状態のままです。"
    if results:
        detected += f"systemd が示した終了理由: {_join(results, ', ')}。"

    grounds = (
        "[根拠] systemd が数える自動再起動回数 (NRestarts) の増加と failed 状態を "
        "5 分間隔で記録。"
    )
    if restarts > maybe_clean or clean:
        grounds += (
            "Restart=on-failure などのサービスは、異常終了したときにだけ自動再起動"
            "されます。Restart=always のサービスと RestartForceExitStatus= のある"
            "サービスは正常に終了したときも再起動されるため、systemd がジャーナルに"
            "残す「Failed with result」の行で、異常終了の後の再起動を見分けています。"
        )
    if maybe_clean:
        grounds += (
            f"{_inert(maybe_clean)} 回の再起動は、「Failed with result」の行を"
            "確かめられず見分けられないため、異常終了の後として数えました (記録した"
            "ユーザーがジャーナルを読めなかったか、ユニットの LogLevelMax= が warning "
            "より低くこの行が残らない場合です。ジャーナルを読むには root または "
            "systemd-journal / adm グループが必要)。"
        )
    if failed_at_start:
        grounds += "最初の確認で既に failed だったのは、それより前に起きた停止です。"
    if results:
        grounds += (
            "終了理由の目安: exit-code=プログラムがエラー終了、signal / core-dump="
            "クラッシュ、oom-kill=メモリ不足で強制終了、timeout=起動・停止が"
            "タイムアウト、watchdog=応答停止、start-limit-hit=再起動の回数制限に到達。"
        )

    stopgap = (
        f"[暫定対処] `systemctl status -- {_shq(unit)}` と "
        f"`journalctl -u {_shq(unit)} -n 100 --no-pager` で、異常終了の直前に"
        "出ているエラーメッセージを確認してください。"
    )
    if "oom-kill" in results:
        stopgap += (
            " oom-kill の場合はメモリ不足が原因です "
            "(MEM-PRESSURE-01 / OOM-KILL-01 も確認してください)。"
        )
    if maybe_clean:
        stopgap += (
            f"異常終了の記録は `journalctl -u {_shq(unit)} | grep 'Failed with result'`"
            " で確認できます (`LogLevelMax=` が warning より低いユニットでは、この行は"
            "残りません)。"
        )
    if clean:
        stopgap += (
            "終了するたびに再起動する設計のサービス (ログイン画面の getty など) では、"
            "正常終了の後の再起動は異常ではありません。設計どおりでなければ、"
            "すぐに終了してしまう原因 (設定や入力の誤り) をログで確認してください。"
        )

    return "\n".join(
        [
            detected,
            grounds,
            stopgap,
            "[恒久対処] 異常終了している場合は、ログのエラー内容 (設定誤り・接続先の"
            "装置や DB に繋がらない・ファイル権限・依存サービスの起動順) を解消して"
            "ください。依存先の起動待ちが原因の場合は unit ファイルの `After=` / "
            "`Requires=` を見直してください。再起動で一時的に復旧していても根本原因は"
            "残っています。",
            "[影響予測] 再起動のたびにサービスが数秒〜数十秒停止し、その間の通信・"
            "データ収集が欠落します。"
            + (
                "再起動ループは systemd の回数制限 (start-limit) に達すると完全停止に"
                "至ります。"
                if ev["crash_loop"]
                else ""
            ),
        ]
    )


def _swap_thrash(ev: Evidence) -> str:
    samples = _inert(ev["thrash_event_count"])
    episodes = _inert(ev["episode_count"])
    total = humanize_duration(round(ev["duration_minutes"] * 60))
    longest = humanize_duration(round(ev["longest_episode_minutes"] * 60))
    return "\n".join(
        [
            f"[検出] スワップスラッシングを検出 — swap_in と swap_out が {samples} "
            f"サンプルで同時発生し ({episodes} 回、合計 {total})、psi_mem_full10 "
            f"最大 {_inert(ev['peak_psi_mem_full10'])}%。メモリの内容がスワップと"
            "物理メモリの間で双方向に入れ替わり、システムが著しく低速化しています",
            "[根拠] sys_samples の swap_in > 0 かつ swap_out > 0 かつ psi_mem_full10 > 0"
            f" が同一サンプルで同時発生: {samples} 件。swap_in 累計 "
            f"{_inert(humanize_bytes(ev['swap_in_total_bytes']))}、swap_out 累計 "
            f"{_inert(humanize_bytes(ev['swap_out_total_bytes']))}。発生 {episodes} 回 "
            f"(最長 {longest}、合計 {total})。"
            "5 分以上空いた発生は別の回として数えています。",
            "[暫定対処] 即座に `free -h` でメモリ残量を確認してください。"
            "`ps -eo pid,comm,rss --sort=-rss | head -10` で最大消費プロセスを特定し、"
            "不要なものを停止してください。緊急の場合は "
            "`sudo sync && sudo sysctl vm.drop_caches=3` でページキャッシュを解放"
            "できますが、一時的な措置です。",
            "[恒久対処] スラッシングは物理メモリが根本的に不足しているサインです。"
            "(1) メモリ増設が最も確実な解決策です。(2) 大量メモリを消費するプロセスの"
            "設定を見直してください (例: JVM の -Xmx、データベースのバッファプール"
            "サイズ)。(3) `vmstat 1` で si/so 列を長期モニタリングして発生パターンを"
            "把握してください。",
            "[影響予測] スラッシング中はシステム全体のスループットが数十〜数百分の1に"
            "低下します。psi_mem_full10 が高い状態では全タスクが I/O 待ちになり、"
            "最終的に OOM Killer が起動してプロセスが強制終了されます。"
            "現在の状況は緊急対応が必要なレベルです。",
        ]
    )


def _thermal(ev: Evidence) -> str:
    peak = _inert(ev["peak_temp_c"])
    ratio = ev["median_freq_ratio"]
    return "\n".join(
        [
            f"[検出] CPU が高温 ({peak}°C) の下でクロックが最大の {ratio * 100:.0f}% "
            "まで低下しています（サーマルスロットリングの疑い、"
            f"{_inert(ev['sample_count'])} サンプル）。",
            "[根拠] thermal_samples の CPU 温度と「現在クロック / 最大クロック」比を"
            "同じ時刻の記録どうしで突き合わせて判定。温度が "
            f"{_inert(ev['temp_threshold_c'])}°C 以上で比が "
            f"{_inert(ev['freq_throttle_ratio'])} を下回る記録が "
            f"{ev['min_duration_seconds']:g} 秒以上 "
            f"({_inert(ev['min_consecutive_samples'])} 回以上) 続いた期間 "
            "(記録が途切れた前後は続いたと数えない) は計 "
            f"{_inert(ev['duration_minutes'])} 分、その間の比の中央値は {ratio:.2f}、"
            f"最高温度は {peak}°C。これは需要(PSI)ではなく物理的な熱制限を示します。",
            "[暫定対処] 筐体内の埃・ファン動作・吸排気を確認してください。"
            "`sensors` で温度、`grep MHz /proc/cpuinfo` でクロックを継続監視します。"
            "負荷の高いプロセスを一時停止すると発熱が下がります。",
            "[恒久対処] (1) ヒートシンク/ファンの清掃・交換、(2) 設置環境の通気・"
            "周囲温度の改善、(3) 電源/性能プロファイル(governor)の見直し、"
            "(4) 高温が続くなら筐体・冷却設計の再検討。",
            "[影響予測] スロットリングが続くと体感速度の低下・処理遅延が慢性化し、"
            "さらに高温が進むと保護停止やハードウェア劣化に至る可能性があります。",
        ]
    )


def _thread_leak(ev: Evidence) -> str:
    pid = _pid_or_placeholder(ev)
    span = f"{ev['span_hours']:.1f}"
    r2 = f"{ev['r2']:.3f}"
    if ev["thread_max_source"] == "this_host":
        days = ev["days_to_thread_max"]
        limit = (
            f"このホストの上限は {_inert(ev['thread_max_estimate'])} です "
            "(チェック時に取得)。"
        )
        if days is not None:
            limit += f"現在の増加率では約{days:.1f}日後に到達する見込みです。"
        else:
            limit += (
                "現在のスレッド数は上限に達しているため、到達日数は計算できません。"
            )
    else:
        limit = (
            "上限は記録に含まれず、記録したホストでのチェックと確認できなかった "
            "(別のホストでのチェック、ホスト名の変更、記録にホスト名がない、の"
            "いずれか) ため、到達日数は計算できません。記録したホストで "
            "`cat /proc/sys/kernel/threads-max` を実行して確認してください。"
        )
    return "\n".join(
        [
            "[検出] " + _leaking_process(ev) + "でスレッドリーク疑い — スレッド数が "
            f"{ev['slope_threads_per_h']:.1f} スレッド/時 の速度で増加中 "
            f"(観測時間 {span}時間、R²={r2})" + _leak_spread(ev),
            "[根拠] proc_rollup_1m の threads_max に対する線形回帰: "
            f"slope={ev['slope_threads_per_h']:.2f} threads/h、R²={r2}、"
            f"サンプル数={_inert(ev['n'])}、観測期間={span}時間。"
            "直線に沿って増え続けています。",
            "[暫定対処] "
            + _find_leaking_process(ev)
            + f"`grep Threads /proc/{pid}/status` で現在のスレッド数を確認してください。"
            f"スレッド数が異常に多い場合は `systemctl status {pid}` でこのプロセスを"
            "動かしているサービスを確かめ、`sudo systemctl restart <サービス名>` で"
            "再起動してスレッドを解放してください。",
            "[恒久対処] 開発チームに「threads_max の時系列グラフ"
            f"({span}時間分)」を提供し、原因コードの特定を依頼してください。"
            "`pstack <PID>` または `gstack <PID>` でスレッドスタックトレースを取得し、"
            "終了していないスレッドのパターンを探してください。スレッドプールの設定"
            "(最大スレッド数・アイドルタイムアウト)を見直し、join() または detach() の"
            "漏れがないか確認してください。",
            "[影響予測] スレッド数が増加し続けるとシステム全体のスレッド数の上限 "
            "(`/proc/sys/kernel/threads-max`) に到達します。"
            + limit
            + " スレッド枯渇するとプロセスは新しいスレッドの生成に失敗し、リクエスト"
            "処理やバックグラウンドタスクが停止します。メモリ消費も増大します。",
        ]
    )


def _unclean_shutdown(ev: Evidence) -> str:
    count = _inert(ev["count"])
    if ev["kind"] == "host_down":
        return "\n".join(
            [
                f"[検出] 記録中にホストが正常な停止処理なしで再起動しました ({count} 回)。"
                "電源断・カーネルパニック・強制リセット・ハードウェアウォッチドッグの"
                "いずれかが疑われます。",
                "[根拠] 記録セッション履歴で、停止記録のないまま別の起動 (boot) の記録が"
                "始まっています。OS の正常なシャットダウンでは記録プロセスに停止シグナルが"
                "届き、停止が記録されます。"
                + "".join(
                    f" 最終生存確認 {_int(e['last_alive'])} → "
                    f"次の起動 {_int(e['next_boot'])} (UNIX 時刻)。"
                    for e in ev["events"]
                ),
                "[暫定対処] `journalctl --list-boots` で起動履歴を確認し、"
                "`journalctl -b -1 -e` で直前の起動の最後のログ (パニック・I/O エラー・"
                "温度異常の有無) を確認してください。`last -x | head -20` でも shutdown "
                "記録の有無を確認できます。同時刻に KERNEL-ERROR-01 / THERMAL-01 / "
                "FS-READONLY-01 が出ていないかも確認してください。",
                "[恒久対処] ログに何も残っていない場合は電源系 (停電・瞬停・ブレーカー・"
                "電源ユニット・ケーブル) が最有力です。UPS の導入と電源ユニットの点検を"
                "検討してください。カーネルパニックが疑われる場合は kdump を有効にして"
                "原因を記録してください。",
                "[影響予測] 異常停止のたびに書き込み中のデータが失われ、ファイルシステムや"
                " DB が破損する可能性があります。頻発する場合は生産設備との通信断・"
                "データ欠落につながります。",
            ]
        )
    return "\n".join(
        [
            f"[検出] 記録プロセス (procdiag record) が停止処理なしで終了しました ({count}"
            " 回)。ホスト自体は稼働を続けていました。",
            "[根拠] 記録セッション履歴で、停止記録のないまま同じ起動 (boot) の中で次の"
            "記録が始まっています。SIGKILL (kill -9)・OOM Killer・記録プロセス自身の"
            "異常終了が考えられます。",
            "[暫定対処] `journalctl -u procdiag-record -n 100` と "
            "`journalctl -k -b all | grep -i oom` で、記録プロセスが強制終了された理由を"
            "確認してください。",
            "[恒久対処] OOM Killer が原因の場合はメモリ不足 (MEM-PRESSURE-01 / "
            "OOM-KILL-01) への対処を、手動停止が原因の場合は `systemctl stop` など"
            "正規の停止手順を使ってください。",
            "[影響予測] 記録が途切れた区間は診断できません。観測品質の「欠測」として"
            "扱われます。",
        ]
    )


def _zombie(ev: Evidence) -> str:
    by_status = ev["method"] == "status"
    slope = ev["slope_per_h"]
    span = f"{ev['span_hours']:.1f}"
    if by_status:
        series = (
            "プロセス走査ごとに記録したゾンビ状態 (Z) のプロセス数 (proc_counts、"
            f"現在 {ev['current_zombies']:.0f} 個) の時系列"
        )
    else:
        series = (
            "proc_samples の cpu_pct=0・rss=0・スレッド数 1 以下の組み合わせ "
            "(ゾンビはこう記録されるが、カーネルスレッドも同じになるため、名前に「/」を"
            "含むもの (kworker/0:1 など) は除いた) をゾンビの近似指標とした、各タイム"
            "スタンプでの該当プロセス数の時系列 (旧形式の DB のため近似)"
        )
    return "\n".join(
        [
            f"[検出] ゾンビプロセスが増加傾向にあります — 推定ゾンビ数が {slope:.2f} "
            f"プロセス/時 の速度で増加中 (観測時間 {span}時間)",
            f"[根拠] {series}に線形回帰を適用: slope={slope:.3f} /h、"
            f"R²={ev['r2']:.3f}、サンプル数={_inert(ev['n'])}、観測期間={span}時間。"
            + (
                ""
                if by_status
                else "※近似のため誤検知の可能性があります"
                f"(confidence={_inert(ev['confidence'])})。"
            ),
            "[暫定対処] `ps aux | grep Z` でゾンビプロセスを確認してください。"
            "ゾンビプロセスはすでに終了しており、親プロセスが wait() を呼び出していない"
            "状態です。親プロセスを特定し(`ps -o ppid= -p <ZOMBIE_PID>`)、親プロセスを"
            "再起動してゾンビを回収させてください。",
            "[恒久対処] ゾンビプロセスを生成している親プロセスのコードを確認し、"
            "子プロセスの終了を適切に待機するよう修正してください。Python では "
            "`os.waitpid()` や `subprocess.wait()`、signal.SIGCHLD のハンドラを確認して"
            "ください。`SIGCHLD` を `SIG_IGN` に設定するか、`SA_NOCLDWAIT` フラグを"
            "使うと自動回収できます。また、親プロセスを SIGHUP や SIGTERM で再起動するか、"
            "それが難しい場合は親プロセスを停止することでゾンビを消去できます。",
            "[影響予測] ゾンビプロセス自体はリソース(CPU・メモリ)をほとんど消費しませんが、"
            "PID テーブルの枠を占有します。PID 上限(`/proc/sys/kernel/pid_max`、通常 "
            "32768 または 4194304)に到達するとシステムは新しいプロセスを起動できなく"
            "なります。増加傾向が継続する場合、最終的にシステムが不安定になる恐れが"
            "あります。",
        ]
    )


PROPOSALS: dict[str, Callable[[Evidence], str]] = {
    "CPU-PERIODIC-01": _cpu_periodic,
    "CPU-SATURATION-01": _cpu_saturation,
    "CPU-SINGLECORE-01": _cpu_singlecore,
    "DISK-FULL-01": _disk_full,
    "DISK-GROWTH-01": _disk_growth,
    "DISK-INODE-01": _disk_inode,
    "DISK-JOURNAL-01": _disk_journal,
    "FD-LEAK-01": _fd_leak,
    "FS-READONLY-01": _fs_readonly,
    "IO-BOTTLENECK-01": _io_bottleneck,
    "KERNEL-ERROR-01": _kernel_error,
    "MEM-LEAK-01": _mem_leak,
    "MEM-PRESSURE-01": _mem_pressure,
    "OOM-KILL-01": _oom_kill,
    "SERVICE-RESTART-01": _service_restart,
    "SWAP-THRASH-01": _swap_thrash,
    "THERMAL-01": _thermal,
    "THREAD-LEAK-01": _thread_leak,
    "UNCLEAN-SHUTDOWN-01": _unclean_shutdown,
    "ZOMBIE-01": _zombie,
}
