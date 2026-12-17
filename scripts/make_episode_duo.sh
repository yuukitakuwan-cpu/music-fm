#!/usr/bin/env bash
# 2人掛け合い版（台本: Claude / 声: Gemini TTS、失敗分は VOICEVOX）で1回分を作って feed.xml を更新する。git 操作はしない。
#   bash scripts/make_episode_duo.sh <回番号> "<タイトル>"
# 前提: transcripts/NNN.txt（「ナツ：…」「ミオ：…」「[jingle]」の行）と transcripts/NNN.desc.txt があること。
set -euo pipefail
cd "$(dirname "$0")/.."
N="$1"; TITLE="$2"
NNN=$(printf '%03d' "$N")
bash scripts/setup_voicevox.sh   # BGM合成とフォールバック用
python3 scripts/gemini_episode.py from-text "$N"
OUT="$(mktemp -d)/ep.mp3"
python3 scripts/gemini_episode.py voice "$N" "$OUT"
python3 scripts/publish.py add --mp3 "$OUT" --title "$TITLE" --description-file "transcripts/$NNN.desc.txt" --number "$N"
python3 -c "import xml.dom.minidom as m; m.parse('feed.xml'); print('[make_episode_duo] feed.xml OK')"
