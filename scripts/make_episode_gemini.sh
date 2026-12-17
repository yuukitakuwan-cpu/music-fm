#!/usr/bin/env bash
# Gemini 版（ロング・2人掛け合い）で1回分を作って feed.xml を更新する（git 操作はしない）。
#   bash scripts/make_episode_gemini.sh <回番号> "<タイトル>" "<アーティスト>" "<アルバム>" <AppleMusicURL> <collectionId> ["特記事項"]
# 事前に apple_music_check.py で配信確認済みであること。
set -euo pipefail
cd "$(dirname "$0")/.."
N="$1"; TITLE="$2"; ARTIST="$3"; ALBUM="$4"; URL="$5"; CID="$6"; SPECIAL="${7:-}"
NNN=$(printf '%03d' "$N")
bash scripts/setup_voicevox.sh   # BGM合成とフォールバック用
python3 scripts/gemini_episode.py research "$N" --artist "$ARTIST" --album "$ALBUM" --apple-url "$URL" --collection-id "$CID" --special "$SPECIAL"
python3 scripts/gemini_episode.py script "$N" --special "$SPECIAL"
echo "[make_episode_gemini] 台本: transcripts/$NNN.txt を確認してから音声化します" >&2
OUT="$(mktemp -d)/ep.mp3"
python3 scripts/gemini_episode.py voice "$N" "$OUT"
python3 scripts/publish.py add --mp3 "$OUT" --title "$TITLE" --description-file "transcripts/$NNN.desc.txt" --number "$N"
python3 -c "import xml.dom.minidom as m; m.parse('feed.xml'); print('[make_episode_gemini] feed.xml OK')"
