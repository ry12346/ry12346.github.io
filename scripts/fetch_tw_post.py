"""台湾版の公式コミュニティの記事を、URLを指定して取り込む。

  python scripts/fetch_tw_post.py URL [URL ...]
  python scripts/fetch_tw_post.py --file 本文.txt --report 結果.md   # Issue の本文から（GitHub Actions）

台湾版のニュース（大名錄・編成の紹介など）は、Facebook の公式ページの投稿に
短縮URLで載っている。行き先は Qookka の公式コミュニティ
（general.qookkagames.com/…#/dynamic-details?id=24桁の16進）の記事。
記事IDは連番ではないので新着を自動では探せない。渡されたURLだけを1件ずつ取る。

短縮URLはリダイレクトをたどって元のURLに戻す。Facebook の外部リンク（l.php?u=…）もほどく。
本文はコミュニティの記事詳細 API（ログイン不要）から取る。

data/news_tw.json（一覧）と data/news/tw-{記事ID}.json（本文）に書く。
日本版の data/news.json は fetch_news.py が毎日作り直すので、台湾版は別のファイルにしている。
"""
import html as htmllib
import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fetch_news import sanitize, summary

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "data" / "news_tw.json"
BODY_DIR = ROOT / "data" / "news"
JST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (shinsen-portal tw news import)"
HOSTS = ("qookkagames.com", "sialiagamesinc.com.tw")  # 台湾・香港版の運営のドメイン
API = {
    "qookkagames.com": ["https://p11386-platform.qookkagames.com/sns/web/api"],
    "sialiagamesinc.com.tw": [
        "https://p11386-platform.sialiagamesinc.com.tw/sns/web/api",
        "https://p11386-platform.qookkagames.com/sns/web/api",
    ],
}
THREAD_ID = re.compile(r"[?&]id=([0-9a-f]{24})\b")

# 繁体字の題名を、日本版と同じ種類に分ける（大名錄を武将より先に見る）
CATEGORIES = [
    ("大名録・戦況", r"大名[錄録]|戰況|戦況|結果公開|戰報"),
    ("メンテナンス", r"維護|維修|更新公告|修復|修正"),
    ("武将・戦法", r"武將|武将|戰法|戦法|兵裝|配將|陣容|編制|編成|攻略|解析"),
    ("シーズン", r"賽季|評定|開幕|劇本"),
    ("イベント", r"活動|慶|祭|募集|獎|贈|禮"),
]


class Fail(Exception):
    pass


def category(title: str) -> str:
    title = unicodedata.normalize("NFKC", title)
    for name, pattern in CATEGORIES:
        if re.search(pattern, title):
            return name
    return "お知らせ"


def allowed(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def unwrap_facebook(url: str) -> str:
    """Facebook の外部リンク（l.facebook.com/l.php?u=…）を元のURLにする"""
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or "").endswith("facebook.com") and parts.path == "/l.php":
        u = urllib.parse.parse_qs(parts.query).get("u", [""])[0]
        return u or url
    return url


def find_thread(url: str):
    m = THREAD_ID.search(url)
    return (m.group(1), url) if m and allowed(url) else None


def resolve(url: str):
    """URL（短縮URL可）から (記事ID, 元のURL) を返す"""
    url = unwrap_facebook(url)
    hit = find_thread(url)
    if hit:
        return hit
    host = urllib.parse.urlsplit(url).hostname or ""
    if host.endswith("facebook.com") or host.endswith("fb.me") or host.endswith("fb.watch"):
        raise Fail("Facebook の投稿そのもののURLです。投稿の本文に書かれている短縮URLを貼ってください")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # リダイレクトは urllib がたどる
            final = r.geturl()
            page = r.read(300_000).decode("utf-8", "replace") if not find_thread(final) else ""
    except Exception as e:  # noqa: BLE001
        raise Fail(f"URLを開けませんでした（{e}）") from None
    hit = find_thread(unwrap_facebook(final))
    if hit:
        return hit
    # 中継ページ（「移動します」画面）の中に行き先が書かれている短縮URLもある
    for cand in re.findall(r"https?://[^\s\"'<>]+", htmllib.unescape(page)):
        hit = find_thread(cand.replace("\\/", "/"))
        if hit:
            return hit
    raise Fail(f"台湾版の公式コミュニティの記事ではありませんでした（行き先：{final[:120]}）")


def fetch_thread(thread_id: str, url: str) -> dict:
    host = urllib.parse.urlsplit(url).hostname or ""
    bases = next((v for k, v in API.items() if host == k or host.endswith("." + k)), API["qookkagames.com"])
    body = json.dumps({"count": 10, "thread_id": thread_id, "page": 1}).encode()
    last = None
    for base in bases:
        req = urllib.request.Request(
            f"{base}/thread/get_thread_detail",
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": UA, "Origin": f"https://{host}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        for t in data.get("thread_info") or []:
            if t.get("_id") == thread_id:
                return t
        last = data.get("message") or "記事が見つかりません"
    raise Fail(f"記事を取得できませんでした（{last}）")


def to_item(t: dict, thread_id: str, url: str):
    content = sanitize(t.get("content") or "")
    title = re.sub(r"\s+", " ", t.get("title") or "").strip() or "（題名なし）"
    when = datetime.fromtimestamp(int(t.get("created_at") or 0), JST)
    images = len(re.findall(r"<img", content))
    text = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", content))).strip()
    parts = urllib.parse.urlsplit(url)
    item = {
        "id": f"tw-{thread_id}",
        "title": title,
        "date": when.strftime("%Y-%m-%d"),
        "category": category(title),
        "images": images,
        "textOnly": images == 0,
        "imageOnly": len(text) < 20 and images > 0,
        "summary": summary(content),
        "empty": not text and images == 0,
        "url": f"https://{parts.hostname}{parts.path}#/dynamic-details?id={thread_id}",
        "region": "台湾版",
        "text": text,
    }
    return item, content


def urls_in(text: str):
    found = []
    for u in re.findall(r"https?://[^\s<>\"'「」（）()]+", text or ""):
        u = u.rstrip(".,、。)]）")
        if u not in found:
            found.append(u)
    return found


def main():
    args = sys.argv[1:]
    report = None
    if "--report" in args:
        i = args.index("--report")
        report = Path(args[i + 1])
        del args[i : i + 2]
    text = ""
    if "--file" in args:
        i = args.index("--file")
        text = Path(args[i + 1]).read_text(encoding="utf-8")
        del args[i : i + 2]
    urls = urls_in(" ".join(args) + "\n" + text)

    BODY_DIR.mkdir(parents=True, exist_ok=True)
    items = {x["id"]: x for x in json.loads(INDEX.read_text(encoding="utf-8"))} if INDEX.exists() else {}
    done, failed, seen = [], [], set()
    for u in urls:
        try:
            thread_id, origin = resolve(u)
            if thread_id in seen:
                continue
            seen.add(thread_id)
            item, content = to_item(fetch_thread(thread_id, origin), thread_id, origin)
        except Fail as e:
            failed.append((u, str(e)))
            continue
        status = "更新" if item["id"] in items else "追加"
        items[item["id"]] = item
        (BODY_DIR / f"{item['id']}.json").write_text(json.dumps({"id": item["id"], "html": content}, ensure_ascii=False), encoding="utf-8")
        done.append((status, item))

    if done:
        data = sorted(items.values(), key=lambda x: (x["date"], x["id"]), reverse=True)
        INDEX.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    lines = []
    if not urls:
        lines.append("URLが見つかりませんでした。Facebook の投稿に書かれている短縮URL、または台湾版の公式コミュニティの記事のURLを貼ってください。")
    for status, x in done:
        lines.append(f"- {status}：{x['date']} [{x['category']}] {x['title']}（画像 {x['images']} 枚）→ https://ry12346.github.io/news.html#{x['id']}")
    for u, why in failed:
        lines.append(f"- 失敗：{u}\n  {why}")
    if done and any(x["category"] in ("大名録・戦況", "武将・戦法") for _, x in done):
        lines += ["", "編成・大名錄の数値を反映するときは、Claude に「この台湾版の記事を反映して」と頼んでください（画像を読んで data/formations.json などに入れます）。"]
    out = "\n".join(lines)
    print(out)
    if report:
        report.write_text(out, encoding="utf-8")
    if failed or not urls:
        sys.exit(1)


if __name__ == "__main__":
    main()
