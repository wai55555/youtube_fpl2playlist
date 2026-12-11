# fpl (.md) → YouTube プレイリスト作成スクリプト

`00000001.md` 〜 `00000005.md`（foobar2000 の .fpl を変換した曲リスト、全441曲）を
YouTube で検索し、ファイルごとに自分の YouTube アカウントへ
本物のプレイリストとして作成します。

## なぜこの構成か（quota の話）

YouTube Data API v3 の公式 Quota Calculator での単価:

| 操作 | units |
|---|---|
| `search.list`（検索1回） | 100 |
| `playlists.insert`（プレイリスト作成） | 50 |
| `playlistItems.insert`（1曲追加） | 50 |
| 各種 `list` | 1 |

既定 quota は **10,000 units/日**（Google Cloud プロジェクト単位）。

- 検索まで API でやると: 441曲 × 100 = **44,100 units**（4〜5日分）
- そこで検索は **yt-dlp の `ytsearch`**（YouTube の通常検索相当、API quota 消費ゼロ）に分離
- API は作成・追加だけ: 5 × 50 + 441 × 50 = **最大 22,300 units → 約3日**

スクリプトは `create_state.json` に進捗を保存し、`--daily-budget`（既定 9500）で
その日の上限を守って自動停止します。翌日以降に再実行すれば続きから再開します。
既にプレイリストに入っている動画は二重追加しません。

## セットアップ

```powershell
cd youtube-playlists-from-fpl
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Google Cloud 側（初回のみ）

1. https://console.cloud.google.com/ でプロジェクトを作成
2. 「APIとサービス → ライブラリ」で **YouTube Data API v3** を有効化
3. 「認証情報 → 認証情報を作成 → OAuth クライアント ID → デスクトップアプリ」
4. ダウンロードした JSON を **`client_secret.json`** という名前でこのフォルダに置く
5. OAuth 同意画面でテストユーザーに自分の Google アカウントを追加
   （アプリを「本番」にするか、テストユーザ登録が必要です）

## 使い方

```powershell
# 1) md をパース（確認用、tracks.json を出す）
python make_playlists.py parse

# 2) YouTube 検索 → matches.csv（重複曲は検索1回だけ。結果は search_cache.json に保存）
python make_playlists.py search

# 3) matches.csv を目視確認
#    - grade: A=ほぼ確実 / B=たぶん一致 / C=要確認 / D・not_found=見つからず
#    - 違う動画にしたい曲は video_id 列を書き換える
#    - 入れたくない曲は video_id を空にする

# 4) 作成計画と quota 見積もりだけ見る
python make_playlists.py create --dry-run

# 5) 実際に作成（初回はブラウザで OAuth 認証が開く）
python make_playlists.py create
```

### 便利なオプション

```powershell
python make_playlists.py search --only 00000004          # 14曲のファイルだけ試す
python make_playlists.py create --only 00000004
python make_playlists.py create --limit 20               # 先頭20曲だけ
python make_playlists.py create --privacy unlisted       # 限定公開（既定は private）
python make_playlists.py create --title-prefix "fpl-"    # プレイリスト名: fpl-00000001 など
python make_playlists.py all                             # parse→search→create 一括
```

プレイリスト名は既定でファイル名そのまま（`00000001` など）。
同名プレイリストが既にあれば新規作成せず再利用します。

## 照合の仕組み（search）

候補5件を取り、以下でスコアリングして最良を選びます:

- タイトル／アーティストの単語一致
- **長さの一致**（±3秒で高得点、60秒超の差は減点）— ライブ版・別曲の排除に有効
- 公式 Topic チャンネルを加点
- 元タイトルに無い `live / cover / karaoke / remix` 等を含む候補を減点
- score 30 未満は `not_found`（無理に入れない）

パース時の工夫:

- md の表はファイル名欄の `|` が列をずらすため、長さは右端から取得（441曲全て取得確認済み）
- タイトルが `Soundtrack` の行（Cradle 等）はファイル名から実タイトルを復元
- タイトル自体が `xxx.zip|01-曲名` の行（Wizardry 等）は zip 名を文脈に実タイトルで検索

## 既知の限界

- 同人・古いゲーム音楽など YouTube に単曲動画が無い曲は `not_found` になります
  （全集動画しか無い Dyna Brothers 2、ニコニコにしか無い東方同人など）。
  その曲は matches.csv で手動で video_id を入れれば create に反映されます。
- 検索（yt-dlp）は YouTube 側の仕様変更・ブロックの影響を受けます。
  失敗した検索は cache に残らないので、再実行で再試行されます。
- quota はプロジェクト単位です。同じプロジェクトの API キーを他でも使うと
  その分も合算されます。

## ファイル構成

| ファイル | 内容 |
|---|---|
| `make_playlists.py` | 本体 |
| `requirements.txt` | yt-dlp / google-api-python-client / google-auth-oauthlib |
| `0000000X.md` | 入力（曲リスト） |
| `tracks.json` | parse の出力 |
| `matches.csv` / `matches.json` | search の出力（csv が手修正用の正） |
| `search_cache.json` | 検索キャッシュ（消せば再検索） |
| `create_state.json` | 作成の進捗（再開用。消すと最初から判定し直し） |
| `client_secret.json` | 自分で置く OAuth 認証情報（**公開しないこと**） |
| `token.pickle` | 初回認証後に自動生成（**公開しないこと**） |
