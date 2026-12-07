# レシート家計簿Bot

Discord にレシートの写真を投稿すると、AI（Claude）が品目ごとに読み取り、確認してから SQLite の家計簿に記録する自分専用Bot。
週報・月報を #report に、予算・ペース・確認忘れの通知を #alert に自動で送る。

仕様書: `~/Downloads/レシート家計簿Bot 仕様書.md`（v1.0）

**AIは書いてある数字を読むだけ**。税込換算・値引きの振り分け・検算・集計はすべて Python（`kakeibo/processing.py`, `kakeibo/stats.py`）が行う。

## 構成

| ファイル | 役割 |
| --- | --- |
| `kakeibo/bot.py` | Bot本体・スラッシュコマンド・画像投稿の受付・定期実行 |
| `kakeibo/views.py` | 確認画面（登録／基本情報を修正／品目を修正／破棄）、Modal、プルダウン |
| `kakeibo/ai.py` | Claude API（読み取り・カテゴリ推定・レポートのコメント・/ask） |
| `kakeibo/processing.py` | 外税→税込換算、値引きのひも付け・按分、端数調整、検算 |
| `kakeibo/db.py` | SQLite スキーマ（仕様書5章のテーブル）と操作 |
| `kakeibo/stats.py` | 集計クエリ（確定データのみ） |
| `kakeibo/reports.py` | 週報・月報・予算通知 |
| `kakeibo/charts.py` | matplotlib のグラフ |
| `scripts/backup.py` | DB・画像の毎日バックアップ |
| `deploy/` | systemd のユニット |

## セットアップ

### 1. Discord 側

1. https://discord.com/developers/applications で New Application → Bot
2. **Bot** → Reset Token でトークンを取得
3. **Bot** → Privileged Gateway Intents → **MESSAGE CONTENT INTENT** を ON（画像を貼るだけで読み取る機能に必要。使わないなら `.env` で `UPLOAD_BY_MESSAGE=false`）
4. **OAuth2 → URL Generator**: scopes = `bot`, `applications.commands` / permissions = View Channels, Send Messages, Embed Links, Attach Files, Read Message History, Add Reactions → 出たURLで自分のサーバーに招待
5. 自分のサーバーに `#receipt` `#report` `#alert` を作る
6. Discord の設定 → 詳細設定 → 開発者モード ON にして、サーバーID・自分のユーザーID・各チャンネルIDをコピー

### 2. インストール（Raspberry Pi OS / Ubuntu）

```bash
sudo apt install python3-venv fonts-noto-cjk   # 日本語フォントはグラフ用
git clone <このリポジトリ> ~/receipt-kakeibo-bot   # またはコピー
cd ~/receipt-kakeibo-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env              # トークン・APIキー・IDを入れる
.venv/bin/python -m kakeibo                    # 試しに起動
```

`.env` は `.gitignore` 済み。Git に入れないこと。

### 3. 常駐（systemd）

`deploy/*.service` の `User` とパス、`RequiresMountsFor`（SSDのマウント先）を自分の環境に合わせてから:

```bash
sudo cp deploy/kakeibo-bot.service deploy/kakeibo-backup.service deploy/kakeibo-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kakeibo-bot kakeibo-backup.timer
journalctl -u kakeibo-bot -f      # ログ
```

クラッシュしても 10 秒後に自動で再起動する。バックアップは毎日 3:30（`BACKUP_DIR` に DB を30日分、画像は差分コピー）。

## 使い方

| コマンド | 内容 |
| --- | --- |
| （#receipt に画像を貼る） | 読み取って確認画面を出す |
| `/receipt 画像` | 画像・PDF・ネット注文のスクショを読み取る |
| `/add 金額 内容 [カテゴリ] [支払方法] [日付]` | 手入力（カテゴリ省略でAI推定、日付は `2026-11-09` `11/9` `昨日` など） |
| `/list [件数]` | 最近の登録（📝未確定 / ✅登録済み） |
| `/show ID` | 詳細と元画像 |
| `/delete ID` | 削除（確認ボタン付き） |
| `/summary [年月]` | 月の集計とグラフ（`2026-10` `10` `先月`） |
| `/ask 質問` | 集計結果をもとにAIが答える |
| `/budget カテゴリ 金額` | 月予算（0で解除） |
| `/category list・add・rename・move` | カテゴリの一覧・追加・名前変更・並び替え |
| `/payment list・add・edit` | 支払方法の一覧・追加・変更（例: `/payment add 楽天カード カード`） |
| `/config channel・report_hour・show・report_now` | チャンネル・レポート時刻の設定、レポートの手動送信 |

最初に `/payment add` で自分のカード・QR決済などを登録しておくと、レシートの「VISA」「PayPay」表記からAIが選ぶ。

### 確認画面

- **登録**: 確定して予算チェック（80%・100%・ペース超過を #alert に。同じ通知は `notification_log` で1回だけ）
- **基本情報を修正**: 店名・日付・合計・支払方法・ポイント利用額
- **品目を修正**: プルダウンで品目を選び、品名・定価・数量・値引き・カテゴリを直す。「＋ 品目を追加」もある。品名を空にすると削除
- **破棄**: 未確定データと画像を消す

品目の合計とレシートの合計が合わないときは警告が出る。ボタンはBotを再起動しても使える。

### 計算のルール（仕様書3章）

- 金額は税込で記録。品目ごとに 定価 / 値引き / 支払額
- 外税レシートは品目ごとの税率（8%/10%）で税込に換算し、レシート合計との端数（数円）は金額が最大の品目で調整
- 内税レシートで合計が合わないときは、読み間違いの可能性があるので自動調整せず警告
- 「値引 −50」など品目の値引きは直前の品目にひも付け、クーポンなど全体の値引きは各品目へ金額比で按分（元の値引き行も名前付きで `discounts` に残す）
- ネット注文は入力元 `online`、送料・手数料は独立した品目、日付は注文日

### キュー取り込み（シャロ経由・枠切れ時の自動退避）

- `QUEUE_DIR`（既定 `~/kakeibo-queue`）に置かれた画像を、Bot が2分ごとにファイル名順に取り込む
- Discord への直接投稿（#receipt への画像貼り付け・`/receipt`）が無料枠の回数制限に当たった場合も、画像をこのキューに自動保存し、リセット後に読み込む。制限中はAPIを叩かず、投稿画像をそのままキューに入れる。503 など一時的な障害でも同様にキューへ退避する
- 取り込むと通常の投稿と同じ読み取りを行い、確認画面を #receipt に Bot 自身が出す（`on_message` は bot 投稿を無視するため、Webhook 転送では処理できないことへの対応）
- 処理済みは `done/`、読み取り不能は `failed/` へ移動する
- エラーの種類は例外クラスで判定する（`QuotaError` = 日次の回数制限 / `RateLimitError` = 分あたりの制限 / `TransientAIError` = 5xx・接続エラー・タイムアウト。Gemini の 429 は quotaId の PerDay / PerMinute で振り分ける）
- 日次の回数制限（QuotaError）に当たったらその場で止め、次回の日次リセット（太平洋時間 0時 + 5分）以降に自動で再開する。残件数と再開時刻は #receipt に通知する
- 分あたりの制限（RateLimitError）ではファイルをキューに残して70秒後に、503 などの一時的なエラー（TransientAIError）では10分後に自動で再試行する（どちらも失敗扱いにしない）
- 書き込み途中のファイルを避けるため、更新から30秒以上経ったファイルだけを対象にする

### 自動レポート

- 週報: 毎週月曜 `REPORT_HOUR` 時（既定6時）に前週（月〜日）
- 月報: 毎月1日に前月（円グラフ・日別推移・支払方法別・上位5店・AIの分析と提案）
- 未確定が24時間残っていたら #alert でリマインド
- Botが止まっていても、その日のうちに起動すれば送る（二重送信はしない）

## AI まわり

`.env` の `AI_PROVIDER` で、Gemini（無料枠）と Claude（有料）を切り替えられる。指示文・出力形式・計算はどちらも同じ。

**Gemini（`AI_PROVIDER=gemini`）**
- APIキーは https://aistudio.google.com の「Get API key」で作る（カード登録なし）
- モデルは `scripts/setup_env.py` が、キーで使える Flash 系から実際に読み取り形式が通るものを選んで `GEMINI_MODEL` に書く
- **無料枠では、送ったレシート画像や集計が Google の製品改善に使われ、人が見ることもある**（有料枠に切り替えると使われない）
- 回数制限に当たると「無料枠の回数制限に達しました」と返す。制限の値は Google AI Studio の自分のプロジェクトで確認できる

**Claude（`AI_PROVIDER=claude`）**
- モデルは処理ごとに `.env` で変更できる
  - `MODEL_EXTRACT`（レシート読み取り）: `claude-sonnet-5-5`
  - `MODEL_LIGHT`（`/add` のカテゴリ推定・週報のまとめ）: `claude-haiku-5-5`
  - `MODEL_ANALYSIS`（月報の分析・`/ask`）: `claude-sonnet-5-5`
  - 読み取りが Haiku でも十分なら `MODEL_EXTRACT=claude-haiku-5-5` にするとさらに安くなる
- 読み取りは JSON Schema の構造化出力。画像は送る前に長辺 1568px の JPEG に縮小して料金を節約（元画像は `DATA_DIR/images/` に保存）
- Haiku 以外のモデルではサーバー側フォールバック（`fallbacks: "default"`）を有効にしてある（Haiku には無い）。安全分類器がまれに誤って断ったとき、APIが推奨モデルで自動的にやり直す。不要なら `kakeibo/ai.py` の `fallbacks` と `betas` を外す
- AIのレポートコメントには生データではなく SQL の集計値だけを渡す

## テスト

```bash
.venv/bin/python -m pytest -q
```

## 後のフェーズ（未実装）

- 注文メールの自動取り込み（Gmail API など）
- Web ダッシュボード（Streamlit / Blazor）

## このRaspberry Piでの設置状況（2026-11-10）

sudo なしで動かすため、systemd の**ユーザーサービス**（`deploy/user/`）で設置済み。linger を有効にしたので、ログインしていなくても起動時に動く。

| 項目 | 場所 |
| --- | --- |
| コード・venv | `~/receipt-kakeibo-bot`（`teruna@raspberrypi`） |
| DB・画像 | `/mnt/disk1/kakeibo`（SnapRAID の d1 に直接。mergerfs 越しだと SQLite の WAL が不安定なため `/mnt/pool` ではなくディスクのパスを使う） |
| バックアップ | `/mnt/pool/backup/kakeibo`（mergerfs のプール。毎日 3:30、Piの時刻はロンドン時間） |
| 設定 | `~/receipt-kakeibo-bot/.env`（権限600。AIは Gemini `gemini-3.6-flash`） |

`.env` を埋めたら:

```bash
systemctl --user enable --now kakeibo-bot
journalctl _SYSTEMD_USER_UNIT=kakeibo-bot.service -f   # このPiでは --user のログが残らないのでこちら
```

コードを更新したら `systemctl --user restart kakeibo-bot`。
