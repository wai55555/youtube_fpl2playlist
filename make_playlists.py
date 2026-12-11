#!/usr/bin/env python3
"""
fpl エクスポート (.md) -> YouTube プレイリスト作成スクリプト

設計（quota 節約が要点）:
  * 検索は YouTube Data API の search.list を使わない。
    search.list は 1回 100 units（公式 Quota Calculator）と高く、
    441曲で 44,100 units かかり、既定の 10,000 units/日 を大きく超える。
    代わりに yt-dlp の ytsearch（API quota 消費ゼロ）で候補を探す。
  * Data API はプレイリスト作成・追加だけに使う。
    playlists.insert = 50 units、playlistItems.insert = 50 units/曲。
    全441曲でも 5*50 + 441*50 = 22,300 units なので、
    既定 quota では約3日に分けて実行する必要がある。
    -> state ファイルで再開可能にし、--daily-budget でその日の上限を守って止まる。

使い方:
  python make_playlists.py parse            # md -> tracks.json（確認用）
  python make_playlists.py search           # yt-dlp で検索 -> matches.csv
  # matches.csv を目視確認し、必要なら video_id 列を手で直す
  python make_playlists.py create --dry-run # 作成計画と quota 見積もりだけ表示
  python make_playlists.py create           # OAuth 認証して実際に作成（再開可能）
  python make_playlists.py all              # parse -> search -> create を一括

オプション例:
  --only 00000004          そのファイルだけ対象
  --limit 20               先頭20曲だけ（試行用）
  --privacy public|unlisted|private   既定 private
  --title-prefix "fpl "    プレイリスト名の接頭辞
  --daily-budget 9500      1回の実行で使う units の上限（既定 9500）

認証:
  Google Cloud Console で YouTube Data API v3 を有効化し、
  OAuth クライアント（デスクトップアプリ）の JSON を
  client_secret.json という名前でこのスクリプトと同じ場所に置く。
  初回 create 時にブラウザが開き、token.pickle に認証が保存される。
"""

from __future__ import annotations

import argparse
import csv
import json
import pickle
import re
import sys
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

BASE = Path(__file__).resolve().parent
TRACKS_JSON = BASE / "tracks.json"
MATCHES_CSV = BASE / "matches.csv"
MATCHES_JSON = BASE / "matches.json"
SEARCH_CACHE = BASE / "search_cache.json"
CREATE_STATE = BASE / "create_state.json"
CLIENT_SECRET = BASE / "client_secret.json"
TOKEN_PICKLE = BASE / "token.pickle"

SCOPES = ["https://www.googleapis.com/auth/youtube"]

# Data API quota costs (developers.google.com/youtube/v3/determine_quota_cost)
COST_PLAYLIST_INSERT = 50
COST_PLAYLIST_ITEM_INSERT = 50
COST_LIST = 1

PENALTY_WORDS = ["live", "cover", "karaoke", "remix", "nightcore",
                 "slowed", "reverb", "8d", "instrumental cover"]


# ---------------------------------------------------------------- tracks ----
@dataclass
class Track:
    source: str          # 例: 00000001
    index: int
    title: str
    artist: str
    album: str
    duration_sec: int | None
    query: str = ""

    @property
    def key(self) -> str:
        return f"{self.source}:{self.index}"


def parse_duration(text: str) -> int | None:
    m = re.match(r"^\s*(\d+):(\d{2})\s*$", text or "")
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def clean_title_from_filename(filename: str) -> str:
    """タイトルが 'Soundtrack' 等で実タイトルがファイル名側にある場合の救済。"""
    name = filename.split("|")[-1]
    name = re.sub(r"\.(mp3|flac|ogg|mpc|spc|vgz|cue)$", "", name, flags=re.I)
    name = re.sub(r"^\s*\d+-\d+\s*", "", name)         # 1-02 形式（ディスク-曲番）
    name = re.sub(r"^\s*\d+[-_. ]+", "", name)         # 先頭の曲番
    name = name.replace("_", " ")
    return re.sub(r"\s+", " ", name).strip(" ")


def build_query(track: Track, filename: str) -> str:
    title = track.title
    context = ""
    # タイトルが汎用語/ファイル名そのものならファイル名から復元を試みる
    if title.strip().lower() in ("soundtrack", "") or ".zip|" in title:
        if ".zip|" in title:
            # 'xxx.zip|01-曲名' 形式: zip 名側を文脈として残す
            base = title.split("|")[0]
            context = re.sub(r"\.zip$", "", base).strip(" ()（）[]")
        rescued = clean_title_from_filename(filename or title)
        if rescued:
            title = rescued
    parts = [p for p in (track.artist, title, track.album, context) if p and p.strip()]
    # アーティスト欄に余分な共演表記がある場合はそのまま（検索側で緩く当てる）
    return " ".join(parts)


def parse_md(path: Path) -> list[Track]:
    """md の表を読む。

    注意: ファイル名/フォルダ欄には '|' がエスケープされずに含まれている
    （例: 'xxx.zip|01-曲名.mp3'）ため、単純な列位置では右側の列がずれる。
    そのため長さは右端から、タイトル等は左端から取り、
    タイトル自体が 'xxx.zip|曲名' 形式の行は結合して復元する。
    """
    tracks: list[Track] = []
    header: list[str] | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        # md 側では '|' が '\|' とエスケープされている場合があるため末尾の '\' を落とす
        cells = [c.strip().rstrip("\\").strip()
                 for c in line.strip().strip("|").split("|")]
        if header is None:
            if cells and cells[0] == "#":
                header = cells
            continue
        if not cells or set(cells[0]) <= set("-: "):   # 罫線行
            continue
        try:
            idx = int(cells[0])
        except ValueError:
            continue

        has_sub = "サブソング" in header
        tail = 3 if has_sub else 2                     # フォルダ,[サブソング],長さ
        duration = parse_duration(cells[-1])           # 右端アンカー

        if len(cells) > len(header) and cells[1].endswith(".zip"):
            # タイトル自体が 'xxx.zip|01-曲名' の行（ファイル名がタイトル欄に入っているケース）
            title = cells[1] + "|" + cells[2]
            artist = album = ""
        else:
            title = cells[1] if len(cells) > 1 else ""
            artist = cells[2] if len(cells) > 2 else ""
            album = cells[3] if len(cells) > 3 else ""

        # ファイル名はジャンル（左から7列目）以降〜末尾 tail の手前までを結合
        filename = "|".join(cells[7:len(cells) - tail]) if len(cells) > 7 + tail else ""

        t = Track(source=path.stem, index=idx, title=title, artist=artist,
                  album=album, duration_sec=duration)
        t.query = build_query(t, filename)
        tracks.append(t)
    return tracks


def load_tracks(only: str | None, limit: int | None) -> list[Track]:
    files = [f for f in sorted(BASE.glob("*.md"))
             if f.name.upper() not in ("README.MD", "GOOGLE_CLOUD_SETUP.MD")]
    if only:
        files = [f for f in files if f.stem == only]
    tracks: list[Track] = []
    for f in files:
        tracks.extend(parse_md(f))
    if limit:
        tracks = tracks[:limit]
    return tracks


# ---------------------------------------------------------------- search ----
def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[^\w\sぁ-んァ-ヶ一-龠]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def score_candidate(track: Track, cand: dict) -> float:
    score = 0.0
    cand_title = normalize(cand.get("title", ""))
    cand_chan = normalize(cand.get("channel") or cand.get("uploader") or "")

    eff_title = (clean_title_from_filename(track.title)
                 if ".zip|" in track.title else track.title)
    title_tokens = set(normalize(eff_title).split())
    artist_tokens = set(normalize(track.artist).split())
    if title_tokens:
        hit = sum(1 for t in title_tokens if t in cand_title)
        score += 45 * hit / len(title_tokens)
    if artist_tokens:
        hay = cand_title + " " + cand_chan
        hit = sum(1 for t in artist_tokens if t in hay)
        score += 20 * hit / len(artist_tokens)

    # 長さの一致は同名異曲・ライブ版の排除に効く
    cd = cand.get("duration")
    if track.duration_sec and cd:
        diff = abs(cd - track.duration_sec)
        if diff <= 3:
            score += 25
        elif diff <= 10:
            score += 15
        elif diff <= 30:
            score += 5
        elif diff > 60:
            score -= 25

    if "topic" in cand_chan:                            # 公式 Topic チャンネル
        score += 10
    orig = normalize(track.title + " " + track.album)
    for w in PENALTY_WORDS:
        if w in cand_title and w not in orig:
            score -= 20
    return round(score, 1)


def grade_of(score: float) -> str:
    if score >= 70:
        return "A"   # ほぼ確実に一致
    if score >= 50:
        return "B"   # たぶん一致
    if score >= 30:
        return "C"   # 要確認
    return "D"       # 不一致の疑い


def yt_search(query: str, n: int = 5) -> list[dict]:
    from yt_dlp import YoutubeDL  # pip: yt-dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": False, "socket_timeout": 15, "retries": 2}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if e:
            out.append({"id": e.get("id"), "title": e.get("title"),
                        "duration": e.get("duration"),
                        "channel": e.get("channel") or e.get("uploader")})
    return out


def cmd_search(tracks: list[Track], min_score: float) -> list[dict]:
    cache: dict[str, list[dict]] = {}
    if SEARCH_CACHE.exists():
        cache = json.loads(SEARCH_CACHE.read_text(encoding="utf-8"))

    matches: list[dict] = []
    seen_query: dict[str, dict] = {}
    total = len(tracks)
    for i, t in enumerate(tracks, 1):
        qkey = normalize(t.query)
        if qkey in seen_query:                          # 重複曲は検索を再利用
            best = seen_query[qkey]
        else:
            cands = cache.get(qkey)
            if cands is None:
                print(f"[{i}/{total}] search: {t.query}", flush=True)
                try:
                    cands = yt_search(t.query)
                except Exception as e:                  # ネットワーク等
                    # 失敗を cache に残すと再実行でも直らないため保存しない
                    print(f"  ! search failed (再実行で再試行されます): {e}",
                          file=sys.stderr)
                    cands = []
                    scored = []
                    best = {"video_id": "", "video_title": "",
                            "video_duration": None, "score": 0,
                            "grade": "D", "status": "search_error"}
                    seen_query[qkey] = best
                    matches.append({**asdict(t), **best, "video_url": ""})
                    continue
                cache[qkey] = cands
                SEARCH_CACHE.write_text(json.dumps(cache, ensure_ascii=False),
                                        encoding="utf-8")
                time.sleep(0.5)
            scored = sorted(((score_candidate(t, c), c) for c in cands if c.get("id")),
                            key=lambda x: x[0], reverse=True)
            if scored and scored[0][0] >= min_score:
                s, c = scored[0]
                best = {"video_id": c["id"], "video_title": c["title"],
                        "video_duration": c.get("duration"),
                        "score": s, "grade": grade_of(s), "status": "matched"}
            else:
                s = scored[0][0] if scored else 0
                best = {"video_id": "", "video_title": "",
                        "video_duration": None,
                        "score": s, "grade": "D", "status": "not_found"}
            seen_query[qkey] = best
        matches.append({**asdict(t), **best,
                        "video_url": f"https://www.youtube.com/watch?v={best['video_id']}"
                        if best["video_id"] else ""})

    MATCHES_JSON.write_text(json.dumps(matches, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    cols = ["source", "index", "title", "artist", "album", "duration_sec",
            "video_id", "video_title", "video_url", "video_duration",
            "score", "grade", "status", "query"]
    with MATCHES_CSV.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(matches)
    found = sum(1 for m in matches if m["status"] == "matched")
    print(f"\nmatched {found}/{total}  -> {MATCHES_CSV.name} を確認してください。"
          f"\n違う動画にしたい曲は video_id 列を手で書き換えれば create に反映されます。")
    return matches


# ---------------------------------------------------------------- create ----
def get_youtube_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if TOKEN_PICKLE.exists():
        with TOKEN_PICKLE.open("rb") as f:
            creds = pickle.load(f)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CLIENT_SECRET.exists():
                sys.exit(f"{CLIENT_SECRET} がありません。README の手順で "
                         f"OAuth クライアント（デスクトップアプリ）の JSON を置いてください。")
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
            creds = flow.run_local_server(port=0)
        with TOKEN_PICKLE.open("wb") as f:
            pickle.dump(creds, f)
    return build("youtube", "v3", credentials=creds)


def load_matches() -> list[dict]:
    """matches.csv（手修正があればそちら優先）→ matches.json の順で読む。"""
    if MATCHES_CSV.exists():
        with MATCHES_CSV.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            r["index"] = int(r["index"])
        return rows
    if MATCHES_JSON.exists():
        return json.loads(MATCHES_JSON.read_text(encoding="utf-8"))
    sys.exit("matches.csv / matches.json がありません。先に search を実行してください。")


def cmd_create(args) -> None:
    matches = load_matches()
    if args.only:
        matches = [m for m in matches if m["source"] == args.only]
    if args.limit:
        matches = matches[:args.limit]
    todo = [m for m in matches if (m.get("video_id") or "").strip()]
    skipped = len(matches) - len(todo)

    by_source: dict[str, list[dict]] = {}
    for m in todo:
        by_source.setdefault(m["source"], []).append(m)
    for v in by_source.values():
        v.sort(key=lambda m: m["index"])

    est = len(by_source) * COST_PLAYLIST_INSERT + len(todo) * COST_PLAYLIST_ITEM_INSERT
    print(f"対象: {len(todo)}曲 / {len(by_source)}プレイリスト"
          f"（未発見などで除外 {skipped}曲）")
    print(f"quota 見積もり（新規作成の場合の上限）: 約 {est} units"
          f"  ※既定 10,000 units/日。作成済み分は state で再開時に消費しません。")
    if args.dry_run:
        for src, v in by_source.items():
            print(f"  {args.title_prefix}{src}: {len(v)}曲")
        print("--dry-run のため作成はしていません。")
        return

    state = {"playlists": {}, "done": []}
    if CREATE_STATE.exists():
        state = json.loads(CREATE_STATE.read_text(encoding="utf-8"))
    done = set(state["done"])
    used = 0

    def save_state():
        CREATE_STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                                encoding="utf-8")

    def print_playlist_urls():
        urls = [(f"{args.title_prefix}{src}", state["playlists"][src])
                for src in by_source if state["playlists"].get(src)]
        if urls:
            print("プレイリスト URL:")
            for title, pid in urls:
                print(f"  {title}: https://www.youtube.com/playlist?list={pid}")

    yt = get_youtube_service()
    from googleapiclient.errors import HttpError

    # 既存プレイリスト（同名）を再利用する
    existing: dict[str, str] = {}
    token = None
    while True:
        resp = yt.playlists().list(part="snippet", mine=True,
                                   maxResults=50, pageToken=token).execute()
        used += COST_LIST
        for item in resp.get("items", []):
            existing[item["snippet"]["title"]] = item["id"]
        token = resp.get("nextPageToken")
        if not token:
            break

    for src, items in by_source.items():
        title = f"{args.title_prefix}{src}"
        pid = state["playlists"].get(src) or existing.get(title)
        if not pid:
            if used + COST_PLAYLIST_INSERT > args.daily_budget:
                print("quota 予算に達したため停止します。明日以降に再実行すれば続きから再開します。")
                save_state()
                print_playlist_urls()
                return
            resp = yt.playlists().insert(
                part="snippet,status",
                body={"snippet": {"title": title,
                                  "description": f"Imported from {src}.fpl by make_playlists.py"},
                      "status": {"privacyStatus": args.privacy}}).execute()
            pid = resp["id"]
            used += COST_PLAYLIST_INSERT
            print(f"playlist created: {title}  https://www.youtube.com/playlist?list={pid}")
        state["playlists"][src] = pid
        save_state()

        # 既に入っている動画は二重追加しない（state 喪失時の保険）
        # 作成直後のプレイリストは API 側の反映遅れで playlistItems.list が
        # 404 (playlistNotFound) を返すことがあるため、数回待って再試行し、
        # それでも 404 なら「空」とみなして追加に進む（追加側でも 404 なら中断する）。
        in_list: set[str] = set()
        token = None
        list_attempt = 0
        while True:
            try:
                resp = yt.playlistItems().list(part="contentDetails", playlistId=pid,
                                               maxResults=50, pageToken=token).execute()
            except HttpError as e:
                if "playlistNotFound" not in str(e):
                    raise
                list_attempt += 1
                if list_attempt <= 3:
                    wait = 3 * (2 ** (list_attempt - 1))
                    print(f"  プレイリストの反映待ちです ({list_attempt}/3)。{wait}秒後に再試行します。")
                    time.sleep(wait)
                    continue
                print("  ! playlistItems.list が 404 のままです。空のプレイリストとして追加に進みます。")
                break
            used += COST_LIST
            for it in resp.get("items", []):
                in_list.add(it["contentDetails"]["videoId"])
            token = resp.get("nextPageToken")
            if not token:
                break

        for m in items:
            key = f"{src}:{m['index']}:{m['video_id']}"
            if key in done or m["video_id"] in in_list:
                done.add(key)
                continue
            if used + COST_PLAYLIST_ITEM_INSERT > args.daily_budget:
                print(f"quota 予算（{args.daily_budget}）に達したため停止します。"
                      f"今回の消費 約{used} units。再実行で続きから再開します。")
                save_state()
                print_playlist_urls()
                return
            insert_ok = False
            for attempt in range(3):
                try:
                    yt.playlistItems().insert(
                        part="snippet",
                        body={"snippet": {"playlistId": pid,
                                          "resourceId": {"kind": "youtube#video",
                                                         "videoId": m["video_id"]}}}).execute()
                    insert_ok = True
                    break
                except HttpError as e:
                    es = str(e)
                    transient = ("SERVICE_UNAVAILABLE" in es or " 409 " in es
                                 or " 500 " in es or " 502 " in es or " 503 " in es)
                    if transient and attempt < 2:
                        wait = 3 * (attempt + 1)
                        print(f"  一時的な API エラーのため {wait}秒後に再試行します"
                              f" ({attempt + 1}/2): {m['index']}. {m['title']}")
                        time.sleep(wait)
                        continue
                    # 非一時エラー、または再試行を使い切った場合は従来の処理へ
                    e_saved = e
                    break
            else:
                e_saved = None
            if not insert_ok:
                e = e_saved
                if "playlistNotFound" in str(e):
                    print("  ! 追加先プレイリストが API から見つかりません。state を保存して停止します。"
                          "YouTube 側でプレイリストが存在するか確認してから再実行してください。")
                    save_state()
                    print_playlist_urls()
                    return
                if "quota" in str(e).lower():
                    print("YouTube 側の quota 上限に達しました。state を保存して停止します。")
                    save_state()
                    print_playlist_urls()
                    return
                print(f"  ! skip {m['index']}. {m['title']}: {e}")
                continue
            used += COST_PLAYLIST_ITEM_INSERT
            done.add(key)
            state["done"] = sorted(done)
            save_state()
            print(f"  + [{src} #{m['index']}] {m['title']}  (used ~{used})")
            time.sleep(0.3)
    print(f"完了。今回の quota 消費 約{used} units。")
    print_playlist_urls()


# ------------------------------------------------------------------ main ----
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["parse", "search", "create", "all"])
    ap.add_argument("--only", help="対象ファイル（例: 00000004）")
    ap.add_argument("--limit", type=int, help="先頭 N 曲だけ")
    ap.add_argument("--min-score", type=float, default=30.0,
                    help="この score 未満は not_found 扱い（既定 30）")
    ap.add_argument("--privacy", default="private",
                    choices=["private", "unlisted", "public"])
    ap.add_argument("--title-prefix", default="")
    ap.add_argument("--daily-budget", type=int, default=9500)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.command in ("parse", "search", "all"):
        tracks = load_tracks(args.only, args.limit)
        TRACKS_JSON.write_text(json.dumps([asdict(t) for t in tracks],
                                          ensure_ascii=False, indent=1),
                               encoding="utf-8")
        per: dict[str, int] = {}
        for t in tracks:
            per[t.source] = per.get(t.source, 0) + 1
        print("parse:", ", ".join(f"{k}={v}曲" for k, v in sorted(per.items())),
              f" 合計 {len(tracks)}曲 -> {TRACKS_JSON.name}")
        if args.command == "parse":
            return
        cmd_search(tracks, args.min_score)
        if args.command == "search":
            return
    cmd_create(args)


if __name__ == "__main__":
    main()
