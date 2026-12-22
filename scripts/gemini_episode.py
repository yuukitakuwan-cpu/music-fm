#!/usr/bin/env python3
"""Gemini で「調査 → 2人の掛け合い台本 → 自然な会話音声」を作る（音楽の発掘FM ロング版）。

前提:
  - Gemini API キーが環境のネットワークシークレットとして generativelanguage.googleapis.com に
    x-goog-api-key ヘッダーで登録されていること（プロキシが自動で付与。コード側はキーを持たない）。
    ローカルで動かす場合は環境変数 GEMINI_API_KEY でも可。
  - アルバムの選定と Apple Music 配信確認は従来どおり（apple_music_check.py）。

使い方:
  python3 scripts/gemini_episode.py models
      # 使えるモデル一覧（テキスト / TTS）を表示
  python3 scripts/gemini_episode.py research N --artist "..." --album "..." --apple-url URL --collection-id ID
      # Google 検索付きで調査 → transcripts/NNN.research.json（事実＋出典）
  python3 scripts/gemini_episode.py script N
      # 調査結果・収録曲・お便りから 2人の台本 → transcripts/NNN.dialogue.json / NNN.txt / NNN.desc.txt
  python3 scripts/gemini_episode.py voice N OUT.mp3
      # Gemini TTS（2話者）で音声化。失敗したら VOICEVOX の 2 声でフォールバック
  python3 scripts/gemini_episode.py all N --artist ... --album ... --apple-url ... --collection-id ... OUT.mp3

設定は podcast.json の "gemini"（モデル名・話者名・声）。
"""
import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
CONF = json.load(open(os.path.join(ROOT, "podcast.json"), encoding="utf-8"))
G = CONF.get("gemini", {})
BASE = "https://generativelanguage.googleapis.com/v1beta"
JST = dt.timezone(dt.timedelta(hours=9))
TR = os.path.join(ROOT, "transcripts")
# Gemini 音声のチャンクを保存しておき、途中で失敗しても再実行時にそこから再開する（repo 外）
CACHE = os.environ.get("MUSICFM_CACHE", os.path.expanduser("~/.cache/music-fm/gemini_tts"))


# ---------------------------------------------------------------- API
def call(path, body=None, method="POST", timeout=600):
    headers = {"Content-Type": "application/json"}
    if os.environ.get("GEMINI_API_KEY"):
        headers["x-goog-api-key"] = os.environ["GEMINI_API_KEY"]
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for i in range(5):
        req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:500]
            last = f"HTTP {e.code}: {msg}"
            if e.code in (429, 500, 502, 503, 504):
                time.sleep((30 if e.code == 429 else 10) * (i + 1))
                continue
            raise RuntimeError(last)
        except (urllib.error.URLError, TimeoutError) as e:
            last = str(e)
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"Gemini API failed: {last}")


def text_of(resp):
    parts = resp["candidates"][0]["content"].get("parts", [])
    return "".join(p.get("text", "") for p in parts)


def extract_json(s):
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    s = m.group(1) if m else s
    s = s[s.find("{"): s.rfind("}") + 1]
    return json.loads(s)


def nnn(n):
    return f"{int(n):03d}"


# ---------------------------------------------------------------- models
def cmd_models(_a):
    res = call("/models?pageSize=200", method="GET")
    for m in res.get("models", []):
        meth = ",".join(m.get("supportedGenerationMethods", []))
        print(m["name"].replace("models/", ""), "|", m.get("displayName", ""), "|", meth)


# ---------------------------------------------------------------- research
def tracklist(collection_id):
    q = urllib.parse.urlencode({"id": collection_id, "entity": "song", "country": "JP"})
    with urllib.request.urlopen(f"https://itunes.apple.com/lookup?{q}", timeout=30) as r:
        res = json.load(r)["results"]
    head = res[0]
    tracks = [{"no": x.get("trackNumber"), "disc": x.get("discNumber"), "title": x.get("trackName")}
              for x in res[1:] if x.get("wrapperType") == "track"]
    return {"collection": head.get("collectionName"), "artist": head.get("artistName"),
            "release_date": head.get("releaseDate", "")[:10], "copyright": head.get("copyright"),
            "track_count": head.get("trackCount"), "tracks": tracks}


RESEARCH_PROMPT = """あなたは音楽ライター兼ファクトチェッカーです。Google 検索を使って、次のアルバムとアーティストについて
ポッドキャストで深掘りするための「確かな事実」を日本語で集めてください。

アーティスト: {artist}
アルバム: {album}
Apple Music（日本）での情報: {apple}

集めること（分かる範囲で。推測は書かない）:
- アーティストの基本情報（結成年・出身地・メンバーと担当・所属レーベル・主な経歴の節目）
- このアルバムの位置づけ（何枚目か・発売日・レーベル・プロデューサー・制作背景・チャートや評価・タイアップ）
- 収録曲の中で語れる具体的なトピック（シングル曲、代表曲、制作エピソード）※歌詞の引用は禁止
- 関連アーティストや影響関係、日本のメロコア/ロックとのつながり（事実として確認できるものだけ）
- 面白い豆知識（出典があるものだけ）

出力は次の JSON だけにしてください（```json で囲む）:
{{"artist_facts":[{{"fact":"...","source":"URL or 媒体名"}}],
  "album_facts":[{{"fact":"...","source":"..."}}],
  "track_topics":[{{"track":"曲名","fact":"...","source":"..."}}],
  "connections":[{{"fact":"...","source":"..."}}],
  "trivia":[{{"fact":"...","source":"..."}}],
  "uncertain":["情報源で食い違った点や確認できなかった点"]}}
各 fact は 1〜2 文。出典の無い事実は書かないこと。"""


def cmd_research(a):
    info = tracklist(a.collection_id)
    info["apple_music_url"] = a.apple_url
    prompt = RESEARCH_PROMPT.format(artist=a.artist, album=a.album,
                                    apple=json.dumps(info, ensure_ascii=False))
    try:
        resp = call(f"/models/{G.get('text_model', 'gemini-2.5-pro')}:generateContent", {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.2},
        })
    except RuntimeError as e:
        print(f"[gemini] Google検索付き調査に失敗: {str(e)[:120]}\n"
              f"  → Claude が WebSearch と iTunes lookup で調べ、事実JSONを書いて\n"
              f"    python3 scripts/gemini_episode.py research-manual {a.number} --facts-file FACTS.json ... で続行すること",
              file=sys.stderr)
        sys.exit(3)
    facts = extract_json(text_of(resp))
    gm = resp["candidates"][0].get("groundingMetadata", {})
    sources = [{"title": c.get("web", {}).get("title"), "uri": c.get("web", {}).get("uri")}
               for c in gm.get("groundingChunks", []) if c.get("web")]
    out = {"artist": a.artist, "album": a.album, "apple_music_url": a.apple_url,
           "apple_music": info, "facts": facts, "grounding_sources": sources,
           "search_queries": gm.get("webSearchQueries", [])}
    path = os.path.join(TR, f"{nnn(a.number)}.research.json")
    json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    n = sum(len(v) for v in facts.values() if isinstance(v, list))
    print(f"[gemini] research -> {path} ({n} items, {len(sources)} grounding sources)", file=sys.stderr)


def cmd_research_manual(a):
    """Gemini の検索が使えない日：Claude が調べた事実JSON（research と同じ facts 形式）を取り込む"""
    info = tracklist(a.collection_id)
    facts = json.load(open(a.facts_file, encoding="utf-8"))
    out = {"artist": a.artist, "album": a.album, "apple_music_url": a.apple_url,
           "apple_music": info, "facts": facts,
           "grounding_sources": facts.pop("_sources", []), "search_queries": [], "researched_by": "claude"}
    path = os.path.join(TR, f"{nnn(a.number)}.research.json")
    json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[gemini] research (manual) -> {path}", file=sys.stderr)


# ---------------------------------------------------------------- script
def unread_letters():
    p = os.path.join(ROOT, "feedback.md")
    if not os.path.exists(p):
        return []
    s = open(p, encoding="utf-8").read()
    out = []
    for block in re.split(r"\n(?=### )", s):
        if "状態：未読" in block:
            name = re.search(r"ラジオネーム：(.+)", block)
            body = block.split("本文：", 1)[-1].split("\n## ")[0]
            out.append({"radio_name": name.group(1).strip() if name else "",
                        "body": "\n".join(l.strip() for l in body.strip().splitlines())})
    return out


def taste_memo():
    p = os.path.join(ROOT, "feedback.md")
    s = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    return s.split("## 選曲メモ", 1)[-1][:1500] if "## 選曲メモ" in s else ""


SCRIPT_PROMPT = """あなたは日本のラジオ構成作家です。リスナーたった1人のための朝のポッドキャスト番組
「音楽の発掘FM」の、{minutes}分ほどの台本を書いてください。

# 出演
- {mc}（MC）: 明るく元気で、ちょっといたずらっぽい女性DJ。リスナーを「きみ」と呼ぶ友達口調（タメ口）。
- {asst}（アシスタント）: 音楽にとても詳しい女性アシスタント。落ち着いていて、調べてきた事実や背景をわかりやすく話す。
  MCとは仲良しで、ツッコミ合いもある。{mc}のことは「{mc}ちゃん」、リスナーは「きみ」。

# 今日の放送
- 日付: {date}（日本時間・朝7時ごろに聴かれる）。第{number}回。
- 今日の一枚: {artist}『{album}』
- Apple Music: {apple_url}
- 特記事項: {special}

# リスナーの好み（選曲メモ）
{taste}

# お便り（未読。あれば番組前半の「お便りコーナー」でラジオネームを呼んで本文をそのまま読み上げ、2人でリアクションする）
{letters}

# 使ってよい事実（これ以外の事実・数字・エピソードは一切作らないこと）
{facts}

# 収録曲（Apple Music の実データ）
{tracks}

# 構成
1. オープニング（季節・曜日のあいさつ、2人の軽いトーク）
2. （お便りがあれば）お便りコーナー
3. 今日の一枚の紹介：アーティストの物語 → アルバムの背景 → 2〜3曲のおすすめと聴きどころ
4. リスナーの好み（哀愁・疾走感・ボーカルの懸命さ・青春）とどうつながるか
5. エンディング（Apple Music のリンクは説明欄にあること、感想募集、「いってらっしゃい」）
区切りの位置には {{"speaker":"JINGLE"}} を入れる（3〜4回）。

# ルール
- 歌詞は1行も引用しない（曲名はOK）。
- 事実は上の「使ってよい事実」と収録曲データだけ。曖昧なものは言い切らない。
- 2人の掛け合いは自然に。1回の発言は長くても3文まで。相づち・笑い・驚きも入れて会話らしく。
- 合計の文字数は {chars_min}〜{chars_max} 字（全発言の合計）。
- 固有名詞は正しい表記のまま書いてよい（英語名もそのまま）。

# 出力（```json で囲んだ JSON のみ）
{{"lines":[{{"speaker":"{mc}","text":"..."}},{{"speaker":"JINGLE"}},{{"speaker":"{asst}","text":"..."}}],
  "description":"エピソード説明文（2〜4行の紹介＋おすすめ曲。URLやクレジットは書かない）",
  "recommended_tracks":["曲名","曲名"]}}"""


def fmt_facts(r):
    f = r.get("facts", {})
    lines = []
    for k in ("artist_facts", "album_facts", "track_topics", "connections", "trivia"):
        for x in f.get(k, []):
            t = (f"[{x.get('track')}] " if x.get("track") else "") + x.get("fact", "")
            lines.append(f"- {t}（出典: {x.get('source', '')}）")
    if f.get("uncertain"):
        lines.append("※確認できなかった/食い違った点（言い切らない）: " + " / ".join(f["uncertain"]))
    return "\n".join(lines)


def cmd_script(a):
    n = nnn(a.number)
    r = json.load(open(os.path.join(TR, f"{n}.research.json"), encoding="utf-8"))
    mc, asst = G.get("mc_name", "ナツ"), G.get("assistant_name", "ミオ")
    minutes = G.get("minutes", 9)
    cpm = G.get("chars_per_minute", 330)
    letters = unread_letters()
    prompt = SCRIPT_PROMPT.format(
        minutes=minutes, mc=mc, asst=asst,
        date=dt.datetime.now(JST).strftime("%Y年%-m月%-d日（%a）").replace("Mon", "月").replace("Tue", "火")
        .replace("Wed", "水").replace("Thu", "木").replace("Fri", "金").replace("Sat", "土").replace("Sun", "日"),
        number=int(a.number), artist=r["artist"], album=r["album"], apple_url=r["apple_music_url"],
        special=a.special or "なし",
        taste=taste_memo() or "核は哀愁のあるメロディックパンク。",
        letters=json.dumps(letters, ensure_ascii=False) if letters else "なし",
        facts=fmt_facts(r), tracks=json.dumps(r["apple_music"]["tracks"], ensure_ascii=False),
        chars_min=int(cpm * (minutes - 1)), chars_max=int(cpm * (minutes + 1)))
    resp = call(f"/models/{G.get('text_model', 'gemini-2.5-pro')}:generateContent", {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.8},
    })
    d = extract_json(text_of(resp))
    json.dump(d, open(os.path.join(TR, f"{n}.dialogue.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    # 人が読める台本
    with open(os.path.join(TR, f"{n}.txt"), "w", encoding="utf-8") as f:
        f.write(f"# 音楽の発掘FM 第{int(a.number)}回 {r['artist']}『{r['album']}』（Gemini台本）\n")
        for ln in d["lines"]:
            f.write("[jingle]\n" if ln.get("speaker") == "JINGLE" else f"{ln['speaker']}：{ln['text']}\n")
    # 説明文
    desc = d.get("description", "").strip()
    with open(os.path.join(TR, f"{n}.desc.txt"), "w", encoding="utf-8") as f:
        f.write(f"{desc}\n\n今日の一枚：{r['artist']}『{r['album']}』\nApple Music：{r['apple_music_url']}\n")
        if d.get("recommended_tracks"):
            f.write("おすすめ：" + "「" + "」「".join(d["recommended_tracks"]) + "」\n")
        srcs = [s for s in r.get("grounding_sources", []) if s.get("uri")][:5]
        if srcs:
            f.write("\n参考：" + " / ".join(s.get("title") or "web" for s in srcs) + "\n")
        f.write("\n感想はラジオネームを添えて送ってね。番組で読み上げて、次の選曲に活かします。\n")
        f.write(f"\n出演：{mc}（MC）・{asst}（アシスタント）\n台本・音声：Google Gemini（AI生成）\n")
    total = sum(len(l.get("text", "")) for l in d["lines"])
    print(f"[gemini] script -> {n}.dialogue.json ({len(d['lines'])} lines, {total} chars, letters={len(letters)})",
          file=sys.stderr)
    return d


def cmd_from_text(a):
    """Claude が書いた掛け合い台本 transcripts/NNN.txt（「ナツ：…」「ミオ：…」「[jingle]」）を dialogue.json に変換"""
    n = nnn(a.number)
    mc, asst = G.get("mc_name", "ナツ"), G.get("assistant_name", "ミオ")
    lines, bad = [], []
    for raw in open(os.path.join(TR, f"{n}.txt"), encoding="utf-8"):
        t = raw.strip()
        if not t or t.startswith("#"):
            continue
        if t == "[jingle]":
            lines.append({"speaker": "JINGLE"})
            continue
        m = re.match(r"^(\S+?)[：:]\s*(.+)$", t)
        if m and m.group(1) in (mc, asst):
            lines.append({"speaker": m.group(1), "text": m.group(2)})
        else:
            bad.append(t)
    if bad:
        sys.exit("[gemini] 話者のない行があります（「ナツ：」「ミオ：」で始めること）:\n  " + "\n  ".join(bad[:5]))
    json.dump({"lines": lines}, open(os.path.join(TR, f"{n}.dialogue.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    total = sum(len(l.get("text", "")) for l in lines)
    print(f"[gemini] from-text -> {n}.dialogue.json ({len(lines)} lines, {total} chars)", file=sys.stderr)


# ---------------------------------------------------------------- voice
def chunks(lines, limit):
    cur, size = [], 0
    for ln in lines:
        if ln.get("speaker") == "JINGLE":
            if cur:
                yield cur
            yield "JINGLE"
            cur, size = [], 0
            continue
        if size + len(ln["text"]) > limit and cur:
            yield cur
            cur, size = [], 0
        cur.append(ln)
        size += len(ln["text"])
    if cur:
        yield cur


def wav_to_pcm(b):
    """Gemini TTS は WAV（RIFF）で返し、データの後ろに C2PA（来歴メタデータ）を付ける。
    data チャンクだけを取り出す（ヘッダーやメタデータを音として鳴らさない）。生 PCM ならそのまま返す"""
    import struct
    if b[:4] != b"RIFF":
        return b
    pos, fmt = 12, None
    while pos + 8 <= len(b):
        cid, size = b[pos:pos + 4], struct.unpack("<I", b[pos + 4:pos + 8])[0]
        if cid == b"fmt ":
            fmt = struct.unpack("<HHIIHH", b[pos + 8:pos + 24])
        if cid == b"data":
            if fmt and (fmt[1] != 1 or fmt[2] != 24000 or fmt[5] != 16):
                raise RuntimeError(f"unexpected wav format {fmt}")
            return b[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
    raise RuntimeError("no data chunk in wav")


def tts_request(parts, speech_config):
    resp = call(f"/models/{G.get('tts_model', 'gemini-3.8-flash-tts')}:generateContent", {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech_config},
    })
    audio = b""
    for p in resp["candidates"][0]["content"]["parts"]:
        d = p.get("inlineData")
        if d:
            audio += wav_to_pcm(base64.b64decode(d["data"]))
    if not audio:
        raise RuntimeError("no audio in response")
    if len(audio) % 2:
        audio = audio[:-1]
    return audio


def gemini_tts_line(text, voice):
    """1発言を1話者で合成（声が途中で入れ替わらないよう、発言ごとに声を固定する）"""
    return tts_request([{"text": text}],
                       {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}})


def trim_silence(pcm, thresh=250, pad=0.06):
    """発言の前後の長すぎる無音を詰める（間は後でこちらで入れる）"""
    import numpy as np
    a = np.frombuffer(pcm, dtype="<i2")
    idx = np.where(np.abs(a) > thresh)[0]
    if len(idx) == 0:
        return pcm
    p = int(24000 * pad)
    return a[max(0, idx[0] - p): min(len(a), idx[-1] + p)].tobytes()


def voicevox_line(text, speaker):
    import subprocess
    import tts
    subprocess.run(["bash", os.path.join(ROOT, "scripts", "setup_voicevox.sh")], check=True,
                   stdout=subprocess.DEVNULL)
    tts.load_user_dict()
    v = CONF.get("voice", {})
    return tts.read_pcm(tts.synth_line(text, speaker, v.get("speed", 1.06), v.get("pitch", 0),
                                       v.get("intonation", 1.1), v.get("pause_scale", 1.15)))


def pan(mono, p):
    """モノラル→ステレオ。p=-1 左 … +1 右（等パワー）"""
    import math
    import numpy as np
    a = np.frombuffer(mono, dtype="<i2").astype(np.float32)
    ang = (p + 1) * math.pi / 4
    st = np.empty(len(a) * 2, dtype=np.float32)
    st[0::2], st[1::2] = a * math.cos(ang), a * math.sin(ang)
    return np.clip(st, -32768, 32767).astype("<i2").tobytes()


def cmd_voice(a):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    import tts
    n = nnn(a.number)
    d = json.load(open(os.path.join(TR, f"{n}.dialogue.json"), encoding="utf-8"))
    mc, asst = G.get("mc_name", "ナツ"), G.get("assistant_name", "ミオ")
    voice = {mc: G.get("mc_voice", "Laomedeia"), asst: G.get("assistant_voice", "Gacrux")}
    panpos = {mc: -G.get("pan", 0.3), asst: G.get("pan", 0.3)}
    model = G.get("tts_model", "gemini-3.8-flash-tts")
    lines = d["lines"]
    os.makedirs(os.path.join(CACHE, n), exist_ok=True)

    def render(ln):
        key = hashlib.sha1(f"{model}|{voice[ln['speaker']]}|{ln['text']}".encode()).hexdigest()[:16]
        cache = os.path.join(CACHE, n, key + ".pcm")
        if os.path.exists(cache):
            return open(cache, "rb").read(), "gemini"
        err = None
        for attempt in range(3):  # 「音声なし」などの一時的な失敗もあるので、何度か取り直してから予備に回す
            try:
                pcm = trim_silence(gemini_tts_line(ln["text"], voice[ln["speaker"]]))
                open(cache, "wb").write(pcm)
                return pcm, "gemini"
            except Exception as e:
                err = e
                time.sleep(5 * (attempt + 1))
        if not a.allow_fallback:
            raise err
        print(f"\n[gemini] TTS failed ({str(err)[:120]}); VOICEVOX for: {ln['text'][:20]}", file=sys.stderr)
        spk = G.get("fallback_mc_speaker", 29) if ln["speaker"] == mc else G.get("fallback_assistant_speaker", 14)
        return voicevox_line(ln["text"], spk), "voicevox"

    speech = [l for l in lines if l.get("speaker") != "JINGLE"]
    done = {}
    with ThreadPoolExecutor(max_workers=G.get("tts_parallel", 4)) as ex:
        for i, res in enumerate(ex.map(render, speech)):
            done[id(speech[i])] = res
            print(f"\r[gemini] voice {i + 1}/{len(speech)}", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)

    def sil(sec):
        return b"\x00\x00\x00\x00" * int(24000 * sec)

    out, used, jingle = bytearray(), set(), None
    prev = None
    for ln in lines:
        if ln.get("speaker") == "JINGLE":
            jingle = jingle or tts.jingle_pcm()
            out += sil(0.3) + pan(jingle, 0) + sil(0.4)
            prev = None
            continue
        pcm, eng = done[id(ln)]
        used.add(eng)
        # 話者が替わるときは少し短め、同じ人が続けるときは少し長めの間（会話らしいテンポ）
        out += sil(0.22 if prev and prev != ln["speaker"] else 0.32)
        out += pan(pcm, panpos[ln["speaker"]])
        prev = ln["speaker"]
    v = CONF.get("voice", {})
    tts.finalize(bytes(out), a.out, polish=G.get("polish", 0), bgm_volume=v.get("bgm_volume", 0.12), channels=2)
    desc_p = os.path.join(TR, f"{n}.desc.txt")
    if os.path.exists(desc_p):
        desc = open(desc_p, encoding="utf-8").read()
        vv = CONF["voice"]["credit"] + "、" + G.get("fallback_assistant_credit", "VOICEVOX:冥鳴ひまり")
        if used == {"gemini"}:
            credit = "音声：Google Gemini（AI生成）"
        elif "gemini" in used:
            credit = "音声：Google Gemini（AI生成）／一部 " + vv
        else:
            credit = "音声：" + vv
        keep = [l for l in desc.rstrip().splitlines() if not l.startswith(("音声：", "台本・音声："))]
        open(desc_p, "w", encoding="utf-8").write("\n".join(keep).rstrip() + "\n\n" + credit + "\n")
    print(f"[gemini] wrote {a.out} ({len(out) / 4 / 24000:.0f}s voice, engines={sorted(used)})", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models")
    for name in ("research", "all"):
        p = sub.add_parser(name)
        p.add_argument("number")
        p.add_argument("--artist", required=True)
        p.add_argument("--album", required=True)
        p.add_argument("--apple-url", required=True)
        p.add_argument("--collection-id", required=True)
        p.add_argument("--special", default="")
        if name == "all":
            p.add_argument("out")
            p.add_argument("--no-fallback", dest="allow_fallback", action="store_false")
    p = sub.add_parser("research-manual")
    p.add_argument("number")
    p.add_argument("--artist", required=True)
    p.add_argument("--album", required=True)
    p.add_argument("--apple-url", required=True)
    p.add_argument("--collection-id", required=True)
    p.add_argument("--facts-file", required=True)
    p = sub.add_parser("from-text")
    p.add_argument("number")
    p = sub.add_parser("script")
    p.add_argument("number")
    p.add_argument("--special", default="")
    p = sub.add_parser("voice")
    p.add_argument("number")
    p.add_argument("out")
    p.add_argument("--no-fallback", dest="allow_fallback", action="store_false")
    a = ap.parse_args()
    if a.cmd == "models":
        cmd_models(a)
    elif a.cmd == "research":
        cmd_research(a)
    elif a.cmd == "research-manual":
        cmd_research_manual(a)
    elif a.cmd == "from-text":
        cmd_from_text(a)
    elif a.cmd == "script":
        cmd_script(a)
    elif a.cmd == "voice":
        cmd_voice(a)
    else:
        cmd_research(a)
        cmd_script(a)
        cmd_voice(a)


if __name__ == "__main__":
    main()
