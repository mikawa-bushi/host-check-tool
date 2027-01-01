# host-check-tool

This package ships **`procdiag`** — a local-first Linux host-resource diagnosis
tool. **「なぜこの PC が重い・落ちる・ディスクが満杯か」**に答える。

CPU・メモリ・ディスクの使用状況を一定期間低負荷で記録し、**決定論的な検出ルール**に
基づいて運用レベルの改善提案を日本語レポートとして出力する。リアルタイム監視
ダッシュボードではなく**「記録 → 診断 → 提案」の事後診断ワークフロー**であり、
工場のエッジ PC・ラインサーバーなど IT 人材が常駐しない環境を主用途とする。

- **オフライン・閉域網ファースト** — 外部通信ゼロ。レポートは CDN 参照なしの単一 HTML
- **まず 1 コマンドで診断** — `procdiag quick` が、いまの状態の網羅チェック (CPU・メモリ・
  ディスク (容量/inode/読み取り専用化)・サービス・カーネル異常・温度など)、1 時間の記録、
  その記録の診断を続けて行う。記録なしの網羅チェックだけなら `procdiag snapshot` (数秒)
- **3 コマンドで傾向診断** — `pip install` → `procdiag init` → `procdiag record`
- **決定論的な診断** — 20 の検出ルールが、それぞれ決まった文面で提案を生成 (LLM 非依存)。
  出力は機械可読 (JSON) で、外部での活用は利用者に委ねる
- **観測者効果の最小化と透明性** — 自身のオーバーヘッドを計測・報告し、
  予算超過時は自動減速する

![Python Version](https://img.shields.io/badge/Python-3.10%2B-blue)
![License](https://img.shields.io/badge/License-MIT-yellow)

## Quick Start

```bash
# インストール (閉域網の PC へは docs/offline-install.md の手順で)
pip install host-check-tool

# これだけで診断: いまの状態の確認 → 1 時間の記録 → 診断
# 結果は画面に出る。記録の診断と最初の snapshot の結果は ./procdiag-quick-<日時>/report.html にも書き出す。
# Ctrl-C で記録を早めに終えても診断する
procdiag quick
```

1 時間の記録で評価できるのは、短い記録で判断できるルールだけ (リーク系は 6 時間、
慢性メモリ圧迫は 24 時間以上、確実に評価するには 48 時間の記録が必要)。未評価のルールと、あと何時間の記録が必要かは
診断結果に表示される。長期の傾向まで診断するには、記録を続ける:

```bash
# 記録なしで、いまの状態をその場でチェック (数秒)
procdiag snapshot

# 設定と data/ ディレクトリを生成
procdiag init

# 記録開始前にホストの観測能力 (PSI/cgroup/権限/容量) を確認
procdiag doctor

# 記録を開始 (Ctrl-C で安全に停止)
procdiag record

# 別のターミナルから — または記録停止後に実行
procdiag check

# 提案どおり対策したら記録を続け、対策の前後を数値で比べる
procdiag compare --at "2026-10-28 09:00"

# HTML レポートを書き出す (拡張子が .json なら JSON)
procdiag check -o report.html

# 記録 DB・レポート・現在の状態を 1 つの tar.gz に (USB で持ち出して解析)
procdiag bundle
```

## コマンドリファレンス

| コマンド | 内容 |
|---|---|
| `procdiag quick` | 初めての人向け。snapshot・短い記録 (既定 1 時間)・診断を 1 回で行い、HTML レポートを書き出す (Ctrl-C で記録を早めに終えても診断する) |
| `procdiag snapshot` | 記録なしで現在のホスト状態を網羅チェック (warning/critical で exit 1)。「記録状況」で見る DB は `--db` で選べる |
| `procdiag init [DIR]` | `config.py` と `data/` を生成 |
| `procdiag record` | 常駐ループで CPU/メモリ/ディスクを記録 |
| `procdiag check` | 記録済みデータに診断ルールを実行し改善提案を出力 (`-o report.html` / `-o report.json` でファイルに) |
| `procdiag compare` | 対策の前後 (1 つの DB の 2 期間、または 2 つの DB) を同じルール・しきい値で比べる |
| `procdiag usage` | いつ忙しかったか、何が CPU・メモリ・ディスクを使っていたかを、記録から表示する (既定は最後の 24 時間。`--since` / `--until` で選べる)。診断はしない |
| `procdiag status` | 記録期間・サンプル数・自己負荷・直近イベントを表示 (生サンプルが期限切れで 1 分集計だけ残った DB も期間を示す。サイズは `-wal` を含む) |
| `procdiag doctor` | 記録開始前にホストの観測能力 (PSI/cgroup/権限/センサ等) と、設定が書かれたとおり使われるか (自動減速の `throttle_factor`) を診断 |
| `procdiag explain [RULE\|sampler]` | ルールまたはサンプラーの詳細を表示 (引数なしでルールをカテゴリ別、サンプラーを Tier 別に一覧表示) |
| `procdiag export` | 記録データを CSV または JSON でエクスポート |
| `procdiag prune` | 保持ポリシーの手動実行 (記録中にも実行できる) |
| `procdiag bundle` | 記録 DB・レポート・snapshot・doctor を 1 つの tar.gz に (コマンドラインは既定で削除) |
| `procdiag service print` | systemd ユニットファイルを表示 |
| `procdiag service install` | user systemd ユニットを配置 |
| `procdiag mcp` | AI エージェントがこのホストの状態と診断を調べるための MCP サーバー (読み取り専用) |

主要オプション:

```
procdiag record --duration 24h --config config.py --db data/procdiag.db
procdiag check  -o findings.json   # 拡張子で形式を決める (.html/.htm → HTML、.json → JSON。--format が優先)
procdiag check  --only MEM-LEAK-01,DISK-FULL-01
procdiag check  --since "2026-10-01 00:00"   # 期間を選ぶ (既定は生データの残っている期間)
procdiag compare --at "2026-10-28 09:00" --format json
procdiag usage  --since "2026-10-28 14:00" --until "2026-10-28 14:30"   # その時間に何が使っていたか
procdiag status --config /etc/procdiag/config.py   # DB の場所は config の db_path から
```

`check` / `usage` / `status` / `export` / `prune` / `bundle` は `--config` を受け取り、
DB の場所 (`db_path`) と保持期間などを設定ファイルから解決する (`--db` 指定が優先)。
`db_path` の相対パスは、設定ファイルのあるフォルダからの位置になる (どのフォルダで実行しても同じ DB)。
`~` はホームフォルダに展開する。設定ファイルが無いときの既定は、カレントフォルダの `./procdiag.db` である。
以前の版は、設定ファイルの相対パスもカレントフォルダから読んでいた。設定ファイルのフォルダに DB が無く、
カレントフォルダからの以前の位置に DB があるときは、その DB を使い、両方のパスを警告に 1 行出す (`doctor` も警告する)。
`db_path` をその絶対パスに書き換えるか、DB を設定ファイルのフォルダに移すと、警告は消える。
`check` は使った DB を観測品質の備考にも書くので、保存したレポートや JSON からも分かる。
設定の DB を開かない `snapshot` / `quick` と、DB を 2 つ指定した `compare`、`--db` を指定したときは、警告しない。
`--db` の相対パスはカレントフォルダからの位置、空の値 (`--db ""` / `--config ""`) はエラーになる
(値が空の `--only` / `--skip` / `-o` / `--out` / `--before` / `--after` / `--raw` / `--rollup` と、`init` の `DIR` も同じ)。
`status` / `check` / `export` / `bundle` など読むだけのコマンドは、読む前に DB のそばに `-wal` / `-shm` が無かったときだけ、
読み終えるときに SQLite に消させる。読む前からあるもの (記録が使っているもの) は消さない。
読むコマンドが 2 つ重なって動き、先に始めた側が先に終わったときは、空の `-wal` と `-shm` が残ることがある
(データは入っていない)。記録が止まるときに読むコマンドが DB を開いていたときは、`-wal` に記録のデータが残る
(DB 本体だけでは表が無いこともある)。`status` / `check` は DB と `-wal` を合わせて読むので全部読めるが、
DB を別の場所へ写すときは `-wal` と `-shm` も一緒に写す。次に `record` を始めると、DB に取り込まれて消える。

`--config` を省くと、カレントフォルダの `config.py` を読む。ただし、他のユーザーが書き換えられるファイル
(自分と root 以外の所有、誰でも書き込める、誰でも書き込めるフォルダにあって sticky ビットが無い) は実行せず、
終了コード `4` で終わる。たとえば他人が置いた `/tmp/config.py` は、`/tmp` で `procdiag` を実行しても動かない。
そのファイルを使うときは `--config` で明示する。
設定ファイルが `sys.exit()` を呼んだときも、そのまま終了せず、設定ファイルの誤りとして終了コード `4` で終わる。

記録時間が短いと、長期の観測が必要なルール (リーク系は 6 時間、慢性メモリ圧迫は 24 時間以上)
は評価されない。`check` はその場合「評価範囲: 20 ルール中 N 件のみ評価」と未評価の
ルール・必要な残り時間を表示する (JSON では `skipped_rules`)。ルールの一部だけ記録が足りないとき
(記録が 6 時間に届かないマウントの満杯までの残り日数の予測など) も、同じ未評価の行に
`DISK-FULL-01 (残り日数の予測: / あと 4.0h)` と出し、診断の見出しは「評価できた範囲では」になる
(JSON は `skipped_rules` の `part`・`subject`)。使用率の判定は行うので、90% を超えれば所見は出る。
生データの残る期間 (既定 48 時間) だけでは足りないとき、1 分集計やフォルダの記録で判定するルールは、それより前の
記録も使う (慢性メモリ圧迫は 14 日前まで、ほかは 2 日前まで)。1 日 8 時間だけ動く PC や、`retention.raw` を短くした
ホストでも評価でき、どこからの記録を使ったかは備考に出る。それでも足りず、記録を続けても届くとは限らないときは
「あと N 時間」ではなく `MEM-PRESSURE-01 (直近 14 日に 24.0h 必要、記録は 13.8h)` のように出し、`--since` で期間を
広げるなどの対処を示す。`--until` で終わった期間を選んだときも同じ (JSON は `skipped_rules` の `within`)。
ルールの一部を、記録を続けても判定できないとき (走査が時間内に終わらず、完了した走査が 2 回に
満たないディレクトリがある DISK-GROWTH-01 など) も、見出しは「評価できた範囲では」になり、評価範囲の行に
そのルール名を出す (詳しい理由は観測品質の備考。JSON は `unjudged_rules`)。
生データの保持期間 (既定 48 時間)を過ぎた期間や古い版の DB のように、ルールが読む表・列・行が無い場合も「記録なしで未評価」
として理由とともに表示する (JSON では `uncovered_rules`)。PSI の無いカーネル、ジャーナルを
読めない権限、systemd や温度センサの無いホストなど、記録時に観測できなかったものに頼るルールは
「記録時に PSI (/proc/pressure) を観測できず未評価」のように示し、観測品質の備考に理由を出す。0.3 以前の版で記録した期間も、
その版が記録していなかったもの (カーネルログ・サービスの再起動など) は同じ扱いにする。

## 対策の効果を確かめる (compare)

`check` の提案どおりに対策したら、記録を続けたうえで `procdiag compare` で前後を比べる。
両方の期間に同じルール・同じしきい値 (`--config` の `rules.overrides` を含む) を当て、検出ごとに
解消 / 改善 / 変化なし / 悪化 / 新規 / 判定不能 を示す。リーク系のルール (MEM-LEAK-01 /
FD-LEAK-01 / THREAD-LEAK-01 / ZOMBIE-01) は検出が消えた期間でも同じ計算で値を測るので、
前後の数値が並ぶ。

```
# 1 つの DB を対策した時刻で分ける (修正前 = 修正後と同じ長さの直前の期間。最低 24 時間)
procdiag compare --at "2026-10-28 09:00"

# 期間を明示する (START..END は END を含まない。片側は省略可)
procdiag compare --before 2026-10-20..2026-10-27 --after "2026-10-28 09:00.."

# 2 つの DB (対策前に持ち出した DB と、対策後に記録し直した DB。既定はそれぞれの全期間)
procdiag compare before.db after.db --format json -o compare.json
```

出力例:

```
修正前: 2026-10-21 09:00 〜 2026-10-28 08:59  168.0 時間 (うち生データ 0.0 時間)
修正後: 2026-10-28 09:00 〜 2026-11-04 08:59  168.0 時間 (うち生データ 48.0 時間)
時刻はこのホストのローカルタイム (JST +0900)

✔ 解消  [MEM-LEAK-01]      myapp            RSS 増加率 38.0 → 0.2 MB/h

修正前の未評価:
  CPU-SATURATION-01, IO-BOTTLENECK-01, SWAP-THRASH-01: 期間内に sys_samples の記録がありません
結果: 解消 1 件。修正前に検出された問題はすべて解消しました。
```

- 時刻はオフセットなしならこのホストのローカルタイム、`+09:00` や `Z` 付きならその時刻帯。
- 修正後の値がしきい値の半分以下なら「解消」。しきい値は下回ったがそこまで下がっていないときは
  「改善 (しきい値未満)」とし、修正後の値と R² を示す (0.9 MB/h でも直線的に増え続けていれば
  リークは残っている)。修正前から 20% 以上下がっていなければ「変化なし」または「悪化」。
  修正後の値がしきい値以上なのに R² が低くて検出されなかったときは、20% 以上下がっていても
  「改善 (しきい値以上)」とする。「変化なし」「悪化」「改善 (しきい値以上)」は、修正後も問題が
  残っているものとして終了コード 1 にする。
- リーク系以外のルール (サービスの再起動、カーネルのエラーなど) で検出が消えたときは、
  修正後の期間が修正前の期間と同じ長さ以上のときだけ「解消」とする。1 日に数回しか起きない
  問題は、短い期間ではたまたま起きないことがあるため。修正後が短いときは「判定不能」とし、
  あと何時間記録すれば比べられるかを示す。`--at` の修正前は修正後に記録のあった時間と同じ長さ
  (最低 24 時間) なので、修正後を 24 時間記録すれば比べられる。`--at` は修正前の期間を決めるので `--before`
  と同時に指定できず、案内は記録を続けることだけになる。2 つの DB (や `--before` / `--after`) では
  `--before` で修正前を修正後と同じ長さに絞れる。修正前の方が短く、修正後にだけ検出されたものも
  「新規」ではなく「判定不能」とする。
- リーク系のルールは対象のプロセスを (名前, コマンドライン) で突き合わせる。修正前と同じ
  コマンドラインのプロセスが修正後に無く、同じ名前のプロセスが 1 つだけあるときは、その値を
  並べて示すが、別のプログラムかもしれないので「判定不能」とする (JSON の `why` は `paired_by_name`、
  修正前の識別子は `identity`、修正後のは `after_identity`)。記録を続けても判定できないので、結果の行は
  「行に示した両方の値から判断してください」と案内する。
- 記録時間不足 (満杯までの残り日数の予測が 6 時間に届かないマウントも含む)・生データの保持期間外・DB の版が古い・記録時に観測できなかった (ジャーナルを
  読めなかったなど)・対象のプロセスが動いていない、など片側で判定できないものは「判定不能」とし
  理由を示す。「解消」とは表示しない。期間の一部しか観測できなかったときは、観測できた時間どうしで
  比べる。
- ディスクやフォルダを見るルール (DISK-FULL-01 / DISK-INODE-01 / DISK-GROWTH-01 / DISK-JOURNAL-01 /
  FS-READONLY-01) で検出が消えても、そのディスクやフォルダを修正後に測っていなければ「判定不能」とする
  (外した USB メモリ、読み取り専用のままのディスク、`watch_dirs` から外したフォルダ、読めない・走査が時間内に終わらないフォルダなど)。
  修正前に測っていなかったものの検出も「新規」ではなく「判定不能」とする。
- 生データだけを読むルール (CPU-SATURATION-01 など) は、期間の長さではなく生データの残っている時間どうしで
  比べる。生データは毎時まとめて削除されるので、1 時間までの差は同じ長さとみなす。
- 検出の行が 1 件も無く、両方の期間で記録時間が足りず動かなかったルール (MEM-LEAK-01 など) があるときは、
  「どちらの期間にも問題は検出されませんでした」とは言わず、終了コード 3 で「判定できません」と出す
  (JSON は `notes` の `not_comparable`)。片側だけで動かなかったルールや、行がある比較は、これまでどおり
  行と「修正前の未評価」「修正後の未評価」で示す。
- 記録ホスト・DB の版・記録時の設定が 2 つの DB で違うときは「注意:」で知らせる。
- `--format` は `text` と `json`。JSON は `"format": "procdiag-compare/1"` を持ち、キー名は固定 (キーは足すことがある)。
  `-o` / `--output` でファイルに書き出せる。`--format` を省略すると、拡張子が `.json` なら JSON、それ以外は text で書く
  (`check -o` と同じ。HTML は未対応)。ファイルには色コードを入れない (`check -o` も同じ)。

## 終了コード

`procdiag check` はスクリプト・CI に組み込めるよう
終了コードで結果を返す:

| コード | 意味 |
|---|---|
| `0` | critical / warning / info の Finding なし (評価できたルールの範囲では正常。未評価のルールがあるかどうかは出力の「評価範囲」の行で分かる) |
| `1` | critical / warning の Finding あり |
| `2` | info レベルの Finding のみ (`--exit-zero-on-info` で 0 に畳める) |
| `3` | 観測データなし (DB にサンプルが1件もない＝記録が回っていない、または `--since` / `--until` の期間に記録がない) |
| `4` | 前提条件エラー (DB ファイルが無い・開けない、設定ファイルが無い・読み込めない、出力先に書けない、コマンドラインの誤り等)。`1` の異常検出と区別される |

どのコマンドも、Ctrl-C で中断したときは `130` で終わる (click の `Aborted!` と `1` ではない。`1` は異常検出と読まれるため)。
`record` と `quick` の記録中の Ctrl-C は、これまでどおり安全に止めて終わる。
引数なしの `procdiag` と `procdiag service` はヘルプを出して `0` で終わる (click の版によらない)。

`procdiag quick` も同じ番号を返す。診断のほか、最初の snapshot に warning / critical があるときも `1` になる。
`--duration` が不正なとき、`--out` が空でないディレクトリのとき、出力先を使えないとき、レポートを書けなかったときは `4`。レポートを書けなかったときは、診断の結果より `4` を優先する。

`procdiag compare` も同じ番号を使う (優先順位は 1 > 3 > 2 > 0):

| コード | 意味 |
|---|---|
| `0` | 修正後に critical / warning が残っておらず、修正前の critical / warning はすべて「解消」か「改善 (しきい値未満)」と判定できた |
| `1` | 修正後に critical / warning が残っている (修正後も検出された、または値が「変化なし」「悪化」「改善 (しきい値以上)」)、または新たに出た |
| `2` | 修正後に info のみ残る (`--exit-zero-on-info` で 0 に畳める) |
| `3` | どちらかの期間に記録が無い、修正前の critical / warning が修正後に判定不能 (理由は行ごとに出る。記録時間不足なら記録を続ければ判定できるが、名前だけで突き合わせた行と、測っていないディスク・フォルダの行は続けても判定できない)、または検出の行が無く、両方の期間で記録時間が足りず動かなかったルールがある |
| `4` | 前提条件エラー (期間指定の誤り・1 つの DB で期間が重なる・DB が無い・DB の版が新しすぎる・DB が壊れている・出力先に書けない・コマンドラインの誤り・設定ファイルが無い・読み込めない) |

`procdiag usage` は、表示できたら `0`、期間に記録が無ければ `3`、前提を満たせないときは `4` で終わる。
`status` / `export` / `bundle` / `prune` / `record` / `init` も、前提を満たせないときは理由を 1 行で示して `4` で終わる。
DB が開けない (新しい版・壊れている・SQLite でない・ディレクトリ)、`-o` / `--output` / `--out` の出力先が無い・書けない・ディレクトリ、
`prune` の `--raw` / `--rollup` の形式が違う、`init` の作成先に作れない、などである。
ただし `record` は、記録を始めるときに DB を開けない・作れない (DB のフォルダを作れない・書けない) と、理由を 1 行で示して `1` で終わる。
DB の置き場が `/etc/fstab` にあるディスクの上で、そのディスクがまだマウントされていないときも、システムのディスクに記録しないよう `1` で終わる。
後からつながるディスクのように時間がたてば直ることがあり、systemd のユニットは `1` なら再起動するためである。
DB のフォルダが無いだけなら、フォルダを作って記録する。
コマンドラインの書き間違い (未知のコマンドやオプション、値の抜け、`--format` の誤り、余分な引数) も `4` で、
`check` の `2` (info のみ) とは区別される。出力先は診断の前に確かめる。
出力ファイルは書き終えてディスクに同期してから置くので、途中で失敗しても壊れたファイルは残らず、電源が落ちても空のファイルにならない。

記録を止めた後の DB は、書き込めないフォルダ (root が記録した DB・読み取り専用の USB) にあっても `check` / `status` / `export` / `bundle` で読める。
ディスクが満杯でも同じように読める (`bundle` は、一時フォルダと出力先に空きのあるディスクを `TMPDIR` と `--out` で指定する)。
記録が動いている間も、DB と `-wal` / `-shm` を読めれば、書き込めないフォルダの DB を別のユーザーで読める。
記録が `-wal` にデータを残したまま止まり、`-shm` も無い DB (異常終了のあと持ち出した DB など) だけは、
DB のあるフォルダに書き込めないか空きが無いと、古い内容を見せずに終了コード 4 になる。書き込めるユーザーで実行するか、
DB を `-wal` ごと、書き込めて空きのあるフォルダへ写す。
`procdiag export | head` のように読み手が先に閉じたときは、何も表示せず `141` (シェルが SIGPIPE で終えたときの値) で終わる。
標準出力の書き込み先のディスクが満杯のときなど、出力を書けなかったときは、「エラー: 標準出力に書き込めません」と 1 行で示して `4` で終わる。
`--format json` は、標準出力の文字コードが UTF-8 でないとき (EUC-JP のロケールなど) は、ASCII 以外の文字を `\uXXXX` で書く。

## systemd 運用

```bash
# 設定と記録の置き場をホームフォルダに作る (sudo は付けない)
procdiag init ~/procdiag

# ユーザー systemd として配置
procdiag service install --config ~/procdiag/config.py

# 有効化
systemctl --user daemon-reload
systemctl --user enable --now procdiag-record.service

# ログアウト後も継続する場合
sudo loginctl enable-linger $USER
```

`sudo` で作ったフォルダ (`/etc/procdiag` など) は root のもので、user ユニットはそこに記録できない。

system ユニット (root) として配置する場合:

```bash
sudo "$(command -v procdiag)" init /etc/procdiag
procdiag service print --system --config /etc/procdiag/config.py | sudo tee /etc/systemd/system/procdiag-record.service
```

`--config` と `--db` の相対パスは、コマンドを実行したフォルダからの絶対パスにして ExecStart に書く
(systemd は `$HOME` や `/` から起動するため)。空白や `%` `$` を含むパスも、systemd の引用規則に合わせて書く。
`--duration` の形式 (`60s` / `24h` / `90d`) が違うときは、ユニットを書かずに終了コード `4` で終わる。
`--config` も `--db` も付けない system ユニットは、`/var/lib/procdiag/procdiag.db` に記録する
(フォルダは systemd が `StateDirectory=` で作る)。読むときは `procdiag status --db /var/lib/procdiag/procdiag.db` とする。
user ユニットは `--config` を付ける運用を勧める。付けないとホームフォルダの `config.py` と `./procdiag.db` を使う。

ユニットの CPU の上限は CPU 1 個の 25% (`CPUQuota=25%`) である。ふだんの平均は 1% を目安に自動で抑える。
0.7.0 までのユニットの `CPUQuota=2%` は、プロセスの多いホストで 1 秒ごとの記録を止めるので、ユニットを作り直す。

`procdiag record` が終了コード `4` (設定ファイルの誤り・オプションの誤り・DB として使えないファイル: ディレクトリ、
壊れた DB、新しい版の DB、他のソフトの SQLite ファイル) で終わったときは、再起動しても直らないので、ユニットは再起動しない (`RestartPreventExitStatus=4`)。
理由は `journalctl -u procdiag-record` に 1 行で残る。それ以外の失敗は 10 秒後に再起動する。
記録を始めるときに DB を開けない・作れない (DB のフォルダを作れない・書けない) とき、DB に書けない (ディスク満杯など) ときは
終了コード `1` で、再起動の対象である。DB を後からつながるディスクに置くときは、そのディスクのマウントポイントを `/etc/fstab` に書いておく
(USB メモリなら `nofail` を付ける)。マウントされる前に始まったユニットは、システムのディスクに記録せず `1` で終わり、マウントされた後の再起動で記録を始める。
`/etc/fstab` のマウントポイントと DB の置き場は、同じパスの書き方にそろえる。片方だけシンボリックリンクを通したパス (`/mnt` が `/var/mnt` へのリンクのときの `/mnt/usb` と `/var/mnt/usb` など) で書くと、見分けられないことがある。
`/etc/fstab` に無いディスク (デスクトップが自動でマウントする USB メモリなど) は見分けられない。そのマウントポイントに書き込めるユーザー (root など) で動かすと、
マウントされる前のフォルダに記録を始めてしまう。

以前の README の手順 (`--config /etc/procdiag/config.py` と、`./procdiag.db` のような相対パスの `db_path`) で作ったユニットは、
ユニットの作業フォルダ (user ユニットはホームフォルダ、system ユニットは `/`) の `procdiag.db` に記録していた。
更新後もその DB に記録を続け、`journalctl` に警告を 1 行出す。`db_path` をその絶対パスに書き換えると警告は消える。

## AI エージェントから使う (MCP)

`procdiag mcp` は MCP サーバーである。Claude Code などの MCP クライアントにつなぐと、エージェントが
このホストの状態と記録の診断を直接調べられる。

```bash
claude mcp add procdiag -- procdiag mcp --db /abs/path/procdiag.db
```

JSON で設定するクライアントには、次のように書く。

```json
{
  "mcpServers": {
    "procdiag": {
      "command": "procdiag",
      "args": ["mcp", "--db", "/abs/path/procdiag.db"]
    }
  }
}
```

`procdiag` が見つからないときは、`command -v procdiag` で出る絶対パスを書く。
しきい値などの設定も使うときは `--config /abs/path/config.py` を付ける。

エージェントが使えるのは `snapshot`・`check`・`usage`・`compare`・`status`・`doctor`・`explain` で、どれも読み取り専用である。
記録は始められないので、先に人が `procdiag record` を動かしておく。記録が無くても `snapshot` は使える。
結果にはホスト名・プロセス名・パスが入り、クライアントを通して AI のサービスに送られることがある。
くわしくは [docs/procdiag.md](docs/procdiag.md) の「mcp」を参照。

## 設定

`procdiag init` で生成される `config.py` を編集する。
各項目は読み込むときに確かめるため、項目名の打ち間違いや型の誤りは起動時にエラーになる (誤りは 1 件 1 行で、どの項目の何が誤りかを示す)。
`config` を作ったあとに `config.sampling.system_interval = 2` のように書き換えた値も、同じように確かめる。
間隔・しきい値・容量などの数値に NaN や inf は書けない (`rules.overrides` で書けないのは NaN だけ)。
ただし、0.6 が通した `budget.throttle_factor` の NaN / inf だけは、断らずに 1.1 として使い、警告を出す。
`db_path` と `watch_dirs` の相対パスは、この `config.py` のあるフォルダからの位置である。`~` はホームフォルダに展開する。

```python
config = ProcdiagConfig(
    db_path="./data/procdiag.db",
    sampling=SamplingConfig(
        system_interval=1.0,    # Tier1: PSI + CPU/Mem/IO (秒)
        cgroup_interval=5.0,    # Tier2a: cgroup v2 統計
        process_interval=10.0,  # Tier2b: プロセス走査
        disk_interval=60.0,     # Tier3: ディスク使用量
        watch_dirs=[
            WatchDir(path="/var/log", time_budget_sec=10),
            WatchDir(path="/var/log/journal"),  # DISK-JOURNAL-01 用
        ],
    ),
    retention=RetentionConfig(raw="48h", rollup="90d"),
)
```

現場ごとに判定のしきい値を変えたい場合は `rules.overrides` で上書きできる。
調整できる項目と既定値は `procdiag explain <RULE-ID>` で確認できる。存在しない
ルール ID や項目名を書くと起動時にエラーになる。

```python
rules=RulesConfig(
    overrides={
        "CPU-SATURATION-01": {"psi_threshold": 30.0},  # CPU 待ち 30% 超を飽和とみなす
        "DISK-FULL-01": {"warning_days": 14},          # 満杯 14 日前から警告
    },
),
```

`max_findings` (OOM-KILL-01) / `top_n` (IO-BOTTLENECK-01) / `max_samples` (KERNEL-ERROR-01) のように、0 以下では所見や根拠が消える項目に
0 以下を書いても、起動時にはエラーにしない (0.6 までの設定で記録が止まらないように)。その項目だけ既定値で評価し、
同じルールの他の上書きは使う。`check` は何を使わなかったかを観測品質の備考に、`compare` は「注意:」に出す (実行しなかったルールの分は言わない)。
`rules.disabled` も同じで、存在しないルール ID を書くと起動時にエラーになる。
`check` / `compare` の `--only` / `--skip` では、ルール ID を `procdiag explain` の一覧どおり
大文字で書く。存在しない ID を書いたとき、`rules.disabled` で無効にしたルールを `--only` に
書いたとき、実行するルールが 1 つも残らないときは、診断せずに終了コード 4 で終わる。
ルール ID を複数書くときは `,` で区切る (`;` や空白は区切りにならない)。
`extra_rules` のモジュールや entry point のプラグインが読み込めないときは、そのルールを評価していないことを、
診断結果の観測品質の備考 (画面・HTML・JSON) に出す。ID の重複で登録できなかったときも同じ。

## 依存関係

- Python 3.10+
- psutil — OS メトリクス取得
- click — CLI フレームワーク
- 標準ライブラリのみ (sqlite3, signal, threading, …)

numpy・pandas・rich は**不要**。外部ネットワーク通信ゼロ。

## 詳細ドキュメント

設計・アーキテクチャ・ルールカタログは [docs/procdiag.md](https://github.com/mikawa-bushi/host-check-tool/blob/main/docs/procdiag.md) を参照。

## ライセンス

MIT
