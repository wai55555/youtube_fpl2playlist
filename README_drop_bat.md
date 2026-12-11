# ドラッグ＆ドロップ用 bat の使い方

## 置き場所

`make_playlists_drop.bat` と `make_playlists.py` を、
`client_secret.json` のあるフォルダ（例: `C:\github\youtube_fpl2playlist`）に置く。
`.venv` がそのフォルダにあればそれを使い、無ければ通常の `python` を使う。

同梱の `make_playlists.py` は最新版（作成直後の 404 再試行、終了時のプレイリスト URL 表示、
任意のファイル名の .md に対応）に差し替えること。

## 使い方

1. 曲リストの .md ファイル（1つでも複数でも可）を `make_playlists_drop.bat` のアイコンへ
   ドラッグ＆ドロップする。
2. 別のフォルダの .md は bat のフォルダへ自動でコピーされる。
3. ファイルごとに `search → create` を順に実行する
   （matches.csv がファイルごとに入れ替わるため、複数ファイルでも混ざらない）。
4. 終了時にプレイリスト URL が画面に表示される。画面はキー入力待ちで止まるので、
   URL を確認してから閉じる。

引数なしで bat をダブルクリックした場合は、そのフォルダにある全 .md を対象に
`search → create` を一括実行する。

## 注意

- プレイリスト名は .md のファイル名（拡張子なし）になる。
- 既に作成済みのプレイリストは `create_state.json` により再利用され、二重作成されない。
  `create_state.json` と `token.pickle` は消さないこと。
- quota（既定 10,000 units/日）に当たると途中で止まる。翌日以降に同じ操作をすれば続きから再開する。
- 曲ごとに検索結果を確認・修正したい場合は、従来どおり手動で
  `search` 後に matches.csv を編集してから `create` すること（この bat は無確認で create まで進む）。
