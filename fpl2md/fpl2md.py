#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fpl2md - foobar2000 プレイリスト (.fpl) を Markdown に変換するツール

対応形式:
  * playlists-v1.4 形式 (foobar2000 1.4以降のプロファイル内プレイリスト)
  * 旧 .fpl 形式 (〜1.3 系、ファイル先頭マジック e1a09c91... のもの)
  * 上記で解釈できない場合は文字列スキャンによるフォールバック抽出
    (パスと推定タイトルだけの簡易出力になり、その旨を出力に明記します)

使い方:
  python fpl2md.py playlist.fpl                 # playlist.md を同じ場所に作る
  python fpl2md.py a.fpl b.fpl                   # 複数まとめて変換
  python fpl2md.py playlist.fpl -o list.md       # 出力先を指定 (入力1件のとき)
  python fpl2md.py playlist.fpl --csv            # CSVも一緒に出す
  python fpl2md.py playlist.fpl --filter-nsfw    # NSFWらしい曲名/パスを除外
  python fpl2md.py playlist.fpl --youtube        # YouTube検索リンク列を追加

Windows では fpl2md.bat に .fpl をドラッグ&ドロップしても変換できます。
必要なもの: Python 3.8+ (標準ライブラリのみ、追加インストール不要)
"""

import argparse
import csv
import re
import struct
import sys
import urllib.parse
from pathlib import Path

# ---------------------------------------------------------------------------
# データ構造
# ---------------------------------------------------------------------------

class Track:
    def __init__(self, path, subsong=0, duration=0.0, meta=None, info=None):
        self.path = path or ""
        self.subsong = subsong
        self.duration = duration  # 秒 (不明な場合は 0 以下)
        self.meta = meta or {}    # {小文字キー: [値, ...]} タグ類 (title/artist/...)
        self.info = info or {}    # {小文字キー: 値} 技術情報 (codec/samplerate/...)

    def get(self, key, default=""):
        vals = self.meta.get(key.lower())
        return vals[0] if vals else default

    @property
    def title(self):
        return self.get("title")

    @property
    def display_title(self):
        """タイトルタグが無ければファイル名 (拡張子なし) を表示用タイトルにする"""
        if self.title:
            return self.title
        name = self.filename
        stem = name.rsplit(".", 1)[0] if "." in name else name
        return stem or self.path

    @property
    def filename(self):
        p = self.path
        if p.startswith("file://"):
            p = p[len("file://"):]
        p = p.replace("\\", "/").rstrip("/")
        return p.rsplit("/", 1)[-1] if "/" in p else p

    @property
    def folder(self):
        p = self.path
        if p.startswith("file://"):
            p = p[len("file://"):]
        parts = [x for x in p.replace("/", "\\").split("\\") if x]
        return parts[-2] if len(parts) >= 2 else ""

    @property
    def full_folder(self):
        p = self.path
        if p.startswith("file://"):
            p = p[len("file://"):]
        p = p.replace("/", "\\")
        return p.rsplit("\\", 1)[0] if "\\" in p else ""


# ---------------------------------------------------------------------------
# 文字列プール
# ---------------------------------------------------------------------------

def build_pool(pool_bytes):
    """null終端文字列の並びから {オフセット: 文字列} を作る"""
    strings = {}
    off = 0
    for part in pool_bytes.split(b"\x00"):
        if off > len(pool_bytes):
            break
        strings[off] = part.decode("utf-8", errors="replace")
        off += len(part) + 1
    return strings


# ---------------------------------------------------------------------------
# 本体パーサ (文字列プール + エントリブロック形式)
#
# レイアウト (playlists-v1.4 / 旧形式 共通の骨格):
#   [ヘッダ][文字列プール][エントリ数 int32][エントリ x N]
# エントリ:
#   ヘッダ 56 bytes:
#     int32 x4 (うち 2番目がファイル名のプール内オフセット, 3番目が subsong)
#     int64 ファイルサイズ, int64 ファイル時刻, double 再生時間(秒)
#     float ReplayGain x4, int32 kv_units (続く key-value 部の uint32 個数)
#   key-value 部 (kv_units * 4 bytes):
#     int32 非インターリーブキー数, int32 インターリーブキー数, int32 不明
#     非インターリーブ: (連番, キーオフセット) x キー数, int32 値の数, 値オフセット x 値の数
#     インターリーブ:   (キーオフセット, 値オフセット) x キー数
#   v1.4 形式では各エントリの直後に 8 bytes のハッシュが付く (旧形式には無い)
# ---------------------------------------------------------------------------

def parse_entries(data, pool, entries_pos, trailing_hash):
    count = struct.unpack_from("<I", data, entries_pos)[0]
    if count <= 0 or count > 1_000_000:
        raise ValueError("エントリ数が異常です: %d" % count)
    pos = entries_pos + 4
    tracks = []
    for _ in range(count):
        if pos + 56 > len(data):
            raise ValueError("エントリヘッダでファイルが途切れています")
        (_u0, fileoff, subsong, _fsize, _ftime, duration,
         _rg1, _rg2, _rg3, _rg4, kv_units) = struct.unpack_from("<IIIqqdffffI", data, pos)
        if fileoff not in pool:
            raise ValueError("ファイル名オフセットがプール外です: %d" % fileoff)
        pos += 56
        kv_start = pos
        if kv_start + kv_units * 4 > len(data):
            raise ValueError("key-value 部がファイル範囲外です")
        non, inter, _unk = struct.unpack_from("<III", data, pos)
        pos += 12
        if non < 0 or inter < 0 or non > 10000 or inter > 10000:
            raise ValueError("key-value 部のキー数が異常です")
        pairs = [struct.unpack_from("<II", data, pos + i * 8) for i in range(non)]
        pos += non * 8
        nvals = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if nvals < 0 or nvals > 100000:
            raise ValueError("値の数が異常です")
        vals = [struct.unpack_from("<I", data, pos + i * 4)[0] for i in range(nvals)]
        pos += nvals * 4
        ipairs = [struct.unpack_from("<II", data, pos + i * 8) for i in range(inter)]
        pos += inter * 8
        if pos != kv_start + kv_units * 4:
            raise ValueError("key-value 部の長さが一致しません")

        def s(off):
            return pool.get(off, "")

        meta = {}
        for (_idx, koff), voff in zip(pairs, vals):
            key = s(koff).lower()
            if key:
                meta.setdefault(key, []).append(s(voff))
        info = {}
        for koff, voff in ipairs:
            key = s(koff).lower()
            if key:
                info[key] = s(voff)
        # vgmstream 等は TITLE 等のタグを info 側ではなく meta 側に入れるが、
        # 実装によっては逆もあるため、代表的タグが meta に無ければ info から補う
        for tag in ("title", "artist", "album", "tracknumber", "date", "genre"):
            if tag not in meta and tag in info:
                meta[tag] = [info[tag]]

        tracks.append(Track(pool[fileoff], subsong=subsong,
                            duration=duration, meta=meta, info=info))
        if trailing_hash:
            pos += 8  # v1.4: エントリ末尾のハッシュ
            if pos > len(data):
                raise ValueError("末尾ハッシュでファイルが途切れています")
    return tracks


def parse_fpl_v14(data):
    """playlists-v1.4 形式として解釈する。

    先頭ヘッダの大きさは固定ではない前提で、最初の file:// 文字列の位置を
    プール先頭とみなし、その直前 4 bytes をプールサイズとして検証する。
    """
    first = data.find(b"file://")
    if first < 4:
        # file:// 以外 (http 等) が先頭トラックの場合は最初のプール文字列を探せないので
        # ヘッダ候補を総当たりする
        candidates = range(20, 4096, 4)
    else:
        candidates = [first]
    for pool_start in candidates:
        if pool_start < 4 or pool_start + 4 > len(data):
            continue
        pool_size = struct.unpack_from("<I", data, pool_start - 4)[0]
        pool_end = pool_start + pool_size
        if pool_end + 4 > len(data) or pool_size <= 0:
            continue
        pool = build_pool(data[pool_start:pool_end])
        if 0 not in pool:
            continue
        try:
            return parse_entries(data, pool, pool_end, trailing_hash=True)
        except Exception:
            continue
    raise ValueError("playlists-v1.4 形式として解釈できませんでした")


CLASSIC_MAGIC = bytes.fromhex("e1a09c91f83c7742852c3bcc1401d3f2")


def parse_fpl_classic(data):
    """旧 .fpl 形式 (先頭16 bytes マジック + プールサイズ + プール + エントリ)"""
    if data[:16] != CLASSIC_MAGIC:
        raise ValueError("旧形式のマジックが一致しません")
    pool_size = struct.unpack_from("<I", data, 16)[0]
    pool_start = 20
    pool_end = pool_start + pool_size
    if pool_end + 4 > len(data):
        raise ValueError("プールがファイル範囲外です")
    pool = build_pool(data[pool_start:pool_end])
    # 旧形式は末尾ハッシュなしが基本。失敗したら有りでも試す
    try:
        return parse_entries(data, pool, pool_end, trailing_hash=False)
    except Exception:
        return parse_entries(data, pool, pool_end, trailing_hash=True)


# ---------------------------------------------------------------------------
# フォールバック: 文字列スキャン
# 本体パーサで読めない未知の亜種向け。パス一覧だけは確実に拾い、
# タイトルは「パス直後の文字列」を推定値として使う (先頭トラック等で
# 誤る場合があるため、出力側でフォールバックである旨を明記する)。
# ---------------------------------------------------------------------------

KNOWN_KEYS = {
    "title", "artist", "album", "album artist", "tracknumber", "date",
    "genre", "composer", "performer", "comment", "discnumber",
    "stream_count", "stream_index", "stream_name", "vgmstream_version",
    "samplerate", "channels", "bitspersample", "encoding", "bitrate",
    "codec", "codec_profile", "tool", "tagtype",
}


def parse_fallback(data):
    strs = [p.decode("utf-8", errors="ignore") for p in data.split(b"\x00")]
    tracks = []
    for i, s in enumerate(strs):
        if s.startswith("file://") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", s):
            title = ""
            if i + 1 < len(strs):
                nxt = strs[i + 1]
                if nxt and nxt.lower() not in KNOWN_KEYS and "://" not in nxt:
                    title = nxt
            meta = {"title": [title]} if title else {}
            tracks.append(Track(s, meta=meta))
    if not tracks:
        raise ValueError("パスらしい文字列が見つかりませんでした")
    return tracks


def load_playlist(path):
    """(tracks, 形式名, フォールバックかどうか) を返す"""
    data = Path(path).read_bytes()
    errors = []
    for name, fn in (("playlists-v1.4", parse_fpl_v14), ("旧形式", parse_fpl_classic)):
        try:
            return fn(data), name, False
        except Exception as e:  # 形式違いは次を試す
            errors.append("%s: %s" % (name, e))
    try:
        return parse_fallback(data), "文字列スキャン (フォールバック)", True
    except Exception as e:
        raise RuntimeError("どの形式でも読み取れませんでした (%s / %s)" % ("; ".join(errors), e))


# ---------------------------------------------------------------------------
# NSFW フィルタ (任意指定)
# ファイル名・フォルダ・タイトル等にキーワードが含まれるトラックを除外する。
# 誤爆を避けるため、単なる数字 (例: 曲番 018 の "18") では判定しない。
# ---------------------------------------------------------------------------

DEFAULT_NSFW_WORDS = [
    "r18", "r-18", "r_18", "18禁", "成人向け", "成人", "nsfw", "adult only",
    "eroge", "エロ", "ero voice", "ボイスドラマr18",
]


def is_nsfw(track, words):
    hay = " ".join([
        track.path, track.display_title,
        track.get("artist"), track.get("album"), track.get("genre"),
    ]).lower()
    return any(w.lower() in hay for w in words)


# ---------------------------------------------------------------------------
# 出力
# ---------------------------------------------------------------------------

def fmt_duration(sec):
    if not sec or sec <= 0:
        return ""
    sec = int(round(sec))
    return "%d:%02d" % (sec // 60, sec % 60)


def md_escape(text):
    return (text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def build_markdown(tracks, source_name, fmt_name, fallback,
                   filtered_count=0, youtube=False, extra_words=None):
    lines = []
    lines.append("# %s" % Path(source_name).stem)
    lines.append("")
    lines.append("- 元ファイル: `%s`" % source_name)
    lines.append("- 形式: %s" % fmt_name)
    lines.append("- トラック数: %d 件" % len(tracks))
    uniq = len({t.path for t in tracks})
    lines.append("- ユニークファイル数: %d 件" % uniq)
    folders = sorted({t.full_folder for t in tracks if t.full_folder})
    if len(folders) == 1:
        lines.append("- フォルダ: `%s`" % folders[0])
    elif folders:
        lines.append("- フォルダ数: %d" % len(folders))
    if filtered_count:
        lines.append("- NSFWフィルタで除外: %d 件 (曲名は表示していません)" % filtered_count)
    if fallback:
        lines.append("")
        lines.append("> 注意: このファイルは本体パーサで解釈できなかったため、"
                     "文字列スキャンによる簡易抽出です。タイトルは推定値で、"
                     "先頭トラック等で誤っている場合があります。")
    lines.append("")

    # 値があるタグだけ列にする
    tag_cols = []
    for key, label in (("title", "タイトル"), ("artist", "アーティスト"),
                       ("album", "アルバム"), ("tracknumber", "曲番"),
                       ("date", "年"), ("genre", "ジャンル")):
        if any(t.get(key) for t in tracks):
            tag_cols.append((key, label))
    show_subsong = any(t.subsong and t.subsong > 1 for t in tracks) or \
        len({t.path for t in tracks}) != len(tracks)
    show_duration = any(t.duration and t.duration > 0 for t in tracks)
    show_folder = len(folders) > 1

    headers = ["#"] + [label for _k, label in tag_cols] + ["ファイル名"]
    if show_folder:
        headers.append("フォルダ")
    if show_subsong:
        headers.append("サブソング")
    if show_duration:
        headers.append("長さ")
    if youtube:
        headers.append("YouTube検索")
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "---|" * len(headers))

    for i, t in enumerate(tracks, 1):
        row = [str(i)]
        for key, _label in tag_cols:
            row.append(md_escape(t.display_title if key == "title" else t.get(key)))
        row.append(md_escape(t.filename))
        if show_folder:
            row.append(md_escape(t.folder))
        if show_subsong:
            row.append(str(t.subsong) if t.subsong else "")
        if show_duration:
            row.append(fmt_duration(t.duration))
        if youtube:
            q = (t.get("artist") + " " + t.display_title).strip()
            url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q)
            row.append("[検索](%s)" % url)
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    return "\n".join(lines)


def write_csv(tracks, csv_path):
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["no", "title", "artist", "album", "folder", "filename",
                    "subsong", "duration_sec", "full_path"])
        for i, t in enumerate(tracks, 1):
            w.writerow([i, t.display_title, t.get("artist"), t.get("album"),
                        t.full_folder, t.filename, t.subsong or "",
                        ("%.1f" % t.duration) if t.duration and t.duration > 0 else "",
                        t.path])


# ---------------------------------------------------------------------------
# メイン
# ---------------------------------------------------------------------------

def convert_one(src, out_path, args):
    tracks, fmt_name, fallback = load_playlist(src)
    filtered = 0
    if args.filter_nsfw:
        words = DEFAULT_NSFW_WORDS + (args.nsfw_word or [])
        kept = [t for t in tracks if not is_nsfw(t, words)]
        filtered = len(tracks) - len(kept)
        tracks = kept
    md = build_markdown(tracks, Path(src).name, fmt_name, fallback,
                        filtered_count=filtered, youtube=args.youtube)
    Path(out_path).write_text(md, encoding="utf-8")
    print("OK: %s -> %s (%d tracks, %s%s)" % (
        src, out_path, len(tracks), fmt_name,
        ", NSFW除外 %d" % filtered if filtered else ""))
    if args.csv:
        csv_path = str(Path(out_path).with_suffix(".csv"))
        write_csv(tracks, csv_path)
        print("     CSV: %s" % csv_path)
    return len(tracks)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="foobar2000 .fpl プレイリストを Markdown に変換します")
    ap.add_argument("inputs", nargs="+", help="入力 .fpl ファイル (複数可)")
    ap.add_argument("-o", "--output", help="出力 .md ファイル (入力が1件のときのみ)")
    ap.add_argument("--csv", action="store_true", help="CSVも一緒に出力する")
    ap.add_argument("--filter-nsfw", action="store_true",
                    help="NSFWらしい曲名/パスのトラックを除外する (件数のみ出力に残す)")
    ap.add_argument("--nsfw-word", action="append",
                    help="NSFW判定に追加するキーワード (複数指定可)")
    ap.add_argument("--youtube", action="store_true",
                    help="YouTube検索リンクの列を追加する")
    args = ap.parse_args(argv)

    if args.output and len(args.inputs) > 1:
        print("エラー: -o は入力ファイルが1件のときだけ使えます", file=sys.stderr)
        return 2
    rc = 0
    for src in args.inputs:
        if not Path(src).is_file():
            print("エラー: ファイルがありません: %s" % src, file=sys.stderr)
            rc = 1
            continue
        out = args.output or str(Path(src).with_suffix(".md"))
        try:
            convert_one(src, out, args)
        except Exception as e:
            print("エラー: %s: %s" % (src, e), file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
