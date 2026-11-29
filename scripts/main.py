import html
import json
import os
import re
import urllib.request
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import types

# 5chスマホゲーム板のURL設定
BOARD_BASE_URL = "https://krsw.5ch.io/test/read.cgi/gamesm"
BOARD_SUBBACK_URL = "https://krsw.5ch.io/gamesm/subback.html"
FALLBACK_THREAD_ID = "1795777624"  # 一覧取得失敗時の保険用スレID

SOURCE_FILE = "scripts/source.txt"
POSTS_FILE = "docs/posts.json"
JST = timezone(timedelta(hours=9))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}


def fetch_html(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=20) as res:
        raw = res.read()
        for enc in ("utf-8", "cp932", "shift_jis", "euc-jp"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")


def find_outlanders_threads():
    """subback.htmlから「アウトランダーズ」を含むスレッド一覧を新しい順（ID降順）に取得"""
    found = []
    try:
        subback_html = fetch_html(BOARD_SUBBACK_URL)
        # 例: <a href="1795777624/l50">【MHO】モンスターハンターアウトランダーズ Part12</a>
        matches = re.findall(r'<a href="(\d+)(?:/[^"]*)?">([^<]+)</a>', subback_html)
        for thread_id, title in matches:
            if "アウトランダーズ" in title:
                found.append((int(thread_id), f"{BOARD_BASE_URL}/{thread_id}/", html.unescape(title)))
    except Exception as e:
        print(f"Failed to fetch subback.html: {e}")

    # スレッドIDの大きい順（最新スレ優先）にソート
    found.sort(key=lambda x: x[0], reverse=True)

    # 見つからなかった場合や保険として既存スレを追加
    ids = {x[0] for x in found}
    if int(FALLBACK_THREAD_ID) not in ids:
        found.append((int(FALLBACK_THREAD_ID), f"{BOARD_BASE_URL}/{FALLBACK_THREAD_ID}/", "fallback"))

    return [url for _, url, _ in found]


def parse_5ch_thread(thread_html):
    """5chのHTMLからレス番号・名前・日時・本文を抽出してテキスト化"""
    posts_text = []

    blocks = re.findall(
        r'<div class="(?:post|thread)"[^>]*data-id="(\d+)"[^>]*>(.*?)</div>\s*</div>',
        thread_html,
        re.DOTALL,
    )

    if blocks:
        for num, block in blocks:
            name_m = re.search(r'class="name"[^>]*>(.*?)</(?:span|div)>', block, re.DOTALL)
            date_m = re.search(r'class="date"[^>]*>(.*?)</(?:span|div)>', block, re.DOTALL)
            msg_m = re.search(r'class="(?:message|escaped)"[^>]*>(.*?)</div>', block, re.DOTALL)
            if msg_m:
                name = re.sub(r"<[^>]+>", "", name_m.group(1)).strip() if name_m else "名無しですよ、名無し！"
                date = re.sub(r"<[^>]+>", "", date_m.group(1)).strip() if date_m else ""
                body = msg_m.group(1).replace("<br>", "\n").replace("<br />", "\n")
                body = html.unescape(re.sub(r"<[^>]+>", "", body)).strip()
                posts_text.append(f"{num}: {name} {date}\n{body}")
    else:
        dt_dd = re.findall(r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", thread_html, re.DOTALL)
        for dt, dd in dt_dd:
            header = html.unescape(re.sub(r"<[^>]+>", "", dt)).strip()
            body = dd.replace("<br>", "\n").replace("<br />", "\n")
            body = html.unescape(re.sub(r"<[^>]+>", "", body)).strip()
            posts_text.append(f"{header}\n{body}")

    return "\n\n".join(posts_text)


def get_candidate_threads():
    """最新スレから順にHTMLを取得し、(解析テキスト, スレURL) のリストを返す"""
    thread_urls = find_outlanders_threads()
    candidates = []

    for url in thread_urls[:3]:  # 最新スレ〜最大3スレ分まで確認
        try:
            raw_html = fetch_html(url)
            parsed_text = parse_5ch_thread(raw_html)
            if len(parsed_text) > 300:
                print(f"Fetched thread ({len(parsed_text)} chars): {url}")
                candidates.append((parsed_text, url))
        except Exception as e:
            print(f"Failed to fetch {url}: {e}")

    if not candidates and os.path.exists(SOURCE_FILE):
        with open(SOURCE_FILE, "r", encoding="utf-8") as f:
            candidates.append((f.read().strip(), f"{BOARD_BASE_URL}/{FALLBACK_THREAD_ID}/"))

    return candidates


def load_existing_posts():
    if not os.path.exists(POSTS_FILE):
        return []
    try:
        with open(POSTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def extract_used_titles(posts):
    return [p.get("title", "") for p in posts[:40] if p.get("title")]


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set.")

    candidates = get_candidate_threads()
    if not candidates:
        print("No thread text available. Exiting.")
        return

    existing_posts = load_existing_posts()
    used_titles = extract_used_titles(existing_posts)
    client = genai.Client(api_key=api_key)

    response_schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "title": types.Schema(type=types.Type.STRING),
            "comments": types.Schema(
                type=types.Type.ARRAY,
                min_items=10,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "num": types.Schema(type=types.Type.STRING),
                        "name": types.Schema(type=types.Type.STRING),
                        "date": types.Schema(type=types.Type.STRING),
                        "body": types.Schema(type=types.Type.STRING),
                        "highlight": types.Schema(
                            type=types.Type.STRING,
                            enum=["red", "blue", "bold", "none"],
                        ),
                    },
                    required=["num", "name", "body", "highlight"],
                ),
            ),
        },
        required=["title", "comments"],
    )

    # 最新スレから順に、10レス以上の新しい話題が作れるスレを探す
    for raw_thread_text, source_url in candidates:
        prompt = f"""
あなたは『FGO攻略まとめ隊（fgo.news）』のような人気ゲーム系5chまとめサイトの熟練編集者です。
以下のスレッド本文から、まだ記事化されていない「1つの明確な話題」だけを抽出し、読者がテンポよく読めるまとめ記事JSONを作成してください。

【絶対厳守ルール】
1. **必ず10レス以上（10〜18レス）を収録すること**：
   - `comments` 配列の要素数は **必ず10個以上** にすること（9個以下は絶対不可）。
   - 1つの話題を中心に、その前後の反応・議論・オチまで含めて10〜18レスになるよう構成すること。
2. **1レス目とタイトルの完全一致**：
   - `comments` の **1番目（先頭）** には、必ずその話題の起点（質問・報告・ネタ振り）となるレスを置くこと。
   - `title` は **1レス目の内容・主張をそのまま反映した見出し** にすること（20〜30文字程度、問いかけやリアクション調）。
3. **既存タイトルとの重複禁止**：
   - 以下の既存タイトルと話題が被らないようにすること。
     - 既存タイトル一覧: {json.dumps(used_titles, ensure_ascii=False)}
4. **fgo.news風の文字強調（highlight）を必ず設定**：
   - 各レスの `highlight` は必ず以下の4種類から選び、記事全体の4〜5割にメリハリをつけること：
     - `"red"`：一番の核心・重要攻略情報・衝撃レス（大文字・赤太字）
     - `"blue"`：記事のオチ・秀逸なボケやツッコミ・笑い（中大文字・青太字）
     - `"bold"`：話の要点・共感を集める意見（黒太字）
     - `"none"`：通常の繋ぎレス（通常文字）

【スレッド本文】
{raw_thread_text[-40000:]}
"""
        try:
            response = client.models.generate_content(
                model="gemini-3.8-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=response_schema,
                    temperature=0.4,
                ),
            )
            new_article = json.loads(response.text.strip())
            comments = new_article.get("comments", [])

            if new_article.get("title") and len(comments) >= 10:
                now_str = datetime.now(JST).strftime("%Y/%m/%d %H:%M")
                formatted_post = {
                    "id": datetime.now(JST).strftime("%Y%m%d%H%M%S"),
                    "title": new_article["title"].strip(),
                    "date": now_str,
                    "source_url": source_url,
                    "comments": comments,
                }

                updated_posts = [formatted_post] + existing_posts
                os.makedirs(os.path.dirname(POSTS_FILE), exist_ok=True)
                with open(POSTS_FILE, "w", encoding="utf-8") as f:
                    json.dump(updated_posts, f, ensure_ascii=False, indent=2)

                print(f"Successfully added article ({len(comments)} comments) from {source_url}: {formatted_post['title']}")
                return
            else:
                print(f"Skipped {source_url}: generated only {len(comments)} comments (need >= 10).")
        except Exception as e:
            print(f"Error processing {source_url}: {e}")

    raise RuntimeError("Could not generate a new article with at least 10 comments from any candidate thread.")


if __name__ == "__main__":
    main()
