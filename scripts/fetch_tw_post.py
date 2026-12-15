"""台湾版の公式の記事を、URLまたは画像を指定して取り込む。

  python scripts/fetch_tw_post.py URL [URL ...]
  python scripts/fetch_tw_post.py --file 本文.txt --issue 番号 --title 題名 --created 日時 --report 結果.md
      # Issue の本文から（GitHub Actions）

台湾版のニュース（大名錄・編成の紹介など）は、Facebook の公式ページの投稿に
短縮URLで載っている。行き先は Qookka の公式コミュニティ
（general.qookkagames.com/…#/dynamic-details?id=24桁の16進）の記事。
記事IDは連番ではないので新着を自動では探せない。渡されたURLだけを1件ずつ取る。

短縮URLはリダイレクトをたどって元のURLに戻す。Facebook の外部リンク（l.php?u=…）もほどく。
本文はコミュニティの記事詳細 API（ログイン不要）から取る。

短縮URLが無く、Facebook に画像だけが載っている投稿もある。Facebook は自動では読めない
（ログインが要り、規約でも自動の収集を禁じている）ので、画像を保存して Issue に貼ってもらう。
Issue に貼った画像（github.com/user-attachments/…）を落として WebP に縮め、
data/news/tw-img/ に置いて1件の記事にする。id は tw-i{Issue番号}。
題名は Issue の題名から「台湾版」を除いたもの。日付は本文の「日付：12/12」か、Issue を作った日。

data/news_tw.json（一覧）と data/news/tw-{記事ID}.json（本文）に書く。
日本版の data/news.json は fetch_news.py が毎日作り直すので、台湾版は別のファイルにしている。
"""
import io
import os
import hashlib
import html as htmllib
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fetch_news import sanitize, summary

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "data" / "news_tw.json"
BODY_DIR = ROOT / "data" / "news"
IMG_DIR = BODY_DIR / "tw-img"
FB_PAGE = "https://www.facebook.com/Nobunaga.Shinsen.TW/"
ATTACH = re.compile(
    r"https://(?:github\.com/user-attachments/assets/[0-9A-Za-z-]+"
    r"|(?:private-)?user-images\.githubusercontent\.com/[^\s)\]\"'<>]+)"
)
MAX_WIDTH = 1280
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
    ("武将・戦法", r"武將|武将|戰法|戦法|兵裝|配將|配隊|陣容|隊伍|編制|編成|共存|推薦|PVP|攻略|解析"),
    ("シーズン", r"賽季|評定|開幕|劇本"),
    ("イベント", r"活動|慶|祭|募集|獎|贈|禮"),
]


class Fail(Exception):
    pass


def category(title: str) -> str:
    title = unicodedata.normalize("NFKC", title)
    for name, pattern in CATEGORIES:
        if re.search(pattern, title, re.I):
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
        raise Fail("Facebook の投稿そのもののURLです。投稿の中の短縮URLか、投稿の画像を貼ってください")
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
        "source": "community",
        "text": text,
    }
    return item, content


def is_facebook(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return any(host == h or host.endswith("." + h) for h in ("facebook.com", "fb.me", "fb.watch"))


def download(url: str) -> bytes:
    """Issue に貼られた画像を落とす。公開リポジトリならそのまま取れる。
    取れなければトークンを付けて転送先だけ聞き、転送先（S3）にはトークンを送らずに取る"""
    def get(req):
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read(25_000_000)

    try:
        return get(urllib.request.Request(url, headers={"User-Agent": UA}))
    except urllib.error.HTTPError as e:
        token = os.environ.get("GH_TOKEN")
        if e.code not in (401, 403, 404) or not token:
            raise

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    req = urllib.request.Request(url, headers={"User-Agent": UA, "Authorization": f"token {token}"})
    try:
        urllib.request.build_opener(NoRedirect).open(req, timeout=30)
        raise Fail("画像の転送先が分かりませんでした")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location")
        if e.code not in (301, 302, 303, 307, 308) or not loc:
            raise
    return get(urllib.request.Request(loc, headers={"User-Agent": UA}))


def save_image(data: bytes, stem: str) -> str:
    """WebP に縮めて保存し、ファイル名を返す（Pillow が無ければそのまま保存）"""
    kind = (
        "png" if data[:8] == b"\x89PNG\r\n\x1a\n" else
        "jpg" if data[:3] == b"\xff\xd8\xff" else
        "gif" if data[:4] == b"GIF8" else
        "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else ""
    )
    if not kind:
        raise Fail("画像ではないファイルが貼られています")
    try:
        from PIL import Image
    except ImportError:
        name = f"{stem}.{kind}"
        (IMG_DIR / name).write_bytes(data)
        return name
    im = Image.open(io.BytesIO(data))
    im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
    if im.width > MAX_WIDTH:
        im = im.resize((MAX_WIDTH, round(im.height * MAX_WIDTH / im.width)), Image.LANCZOS)
    name = f"{stem}.webp"
    im.save(IMG_DIR / name, "WEBP", quality=82, method=6)
    return name


def post_date(body: str, created: str) -> str:
    m = re.search(r"日付\s*[：:]\s*(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})", body or "")
    now = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(JST) if created else datetime.now(JST)
    if not m:
        return now.strftime("%Y-%m-%d")
    y = int(m.group(1) or now.year)
    d = datetime(y, int(m.group(2)), int(m.group(3)))
    if not m.group(1) and d.date() > now.date():  # 年が無く、Issue の日より先なら去年
        d = d.replace(year=y - 1)
    return d.strftime("%Y-%m-%d")


def image_post(images, body: str, issue: str, title: str, created: str, fb_url: str):
    """Issue に貼られた画像から1件の記事を作る"""
    key = issue or hashlib.sha1(" ".join(images).encode()).hexdigest()[:10]
    item_id = f"tw-i{key}"
    date = post_date(body, created)
    title = re.sub(r"^\s*台湾版\s*[：:・\-–—]?\s*", "", title or "").strip()
    title = title or f"Facebook の投稿（{int(date[5:7])}/{int(date[8:10])}）"
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for n, url in enumerate(images, 1):
        try:
            data = download(url)
        except Fail:
            raise
        except Exception as e:  # noqa: BLE001
            raise Fail(f"{n}枚目の画像を取れませんでした（{e}）") from None
        files.append(save_image(data, f"{item_id}-{n}"))
    for old in IMG_DIR.glob(f"{item_id}-*"):  # 前に取り込んだときの余った画像を消す
        if old.name not in files:
            old.unlink()
    content = "<p>" + "".join(f'<img src="data/news/tw-img/{f}" loading="lazy" alt="">' for f in files) + "</p>"
    item = {
        "id": item_id,
        "title": title,
        "date": date,
        "category": category(title),
        "images": len(files),
        "textOnly": False,
        "imageOnly": True,
        "summary": "",
        "empty": False,
        "url": fb_url or FB_PAGE,
        "region": "台湾版",
        "source": "facebook",
        "text": "",
    }
    return item, content


def urls_in(text: str):
    found = []
    for u in re.findall(r"https?://[^\s<>\"'「」（）()\[\]]+", text or ""):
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
    opt = {}
    for name in ("--file", "--issue", "--title", "--created"):
        if name in args:
            i = args.index(name)
            opt[name] = args[i + 1]
            del args[i : i + 2]
    text = Path(opt["--file"]).read_text(encoding="utf-8") if "--file" in opt else ""
    all_urls = urls_in(" ".join(args) + "\n" + text)
    images = [u for u in all_urls if ATTACH.match(u)]
    fb_urls = [u for u in all_urls if is_facebook(unwrap_facebook(u)) and u not in images]
    urls = [u for u in all_urls if u not in images and u not in fb_urls]
    if fb_urls and not images:
        urls += fb_urls  # 画像が無いなら、Facebook のURLは「短縮URLを貼って」と案内する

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
    if images:
        try:
            item, content = image_post(images, text, opt.get("--issue", ""), opt.get("--title", ""), opt.get("--created", ""), fb_urls[0] if fb_urls else "")
            status = "更新" if item["id"] in items else "追加"
            items[item["id"]] = item
            (BODY_DIR / f"{item['id']}.json").write_text(json.dumps({"id": item["id"], "html": content}, ensure_ascii=False), encoding="utf-8")
            done.append((status, item))
        except Fail as e:
            failed.append(("貼られた画像", str(e)))

    if done:
        for x in items.values():  # 種類の分け方を直したときに、前の記事にも当てる
            x["category"] = category(x["title"])
        data = sorted(items.values(), key=lambda x: (x["date"], x["id"]), reverse=True)
        INDEX.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    lines = []
    if not urls and not images:
        lines.append("URLも画像も見つかりませんでした。Facebook の投稿に書かれている短縮URLか、投稿の画像を貼ってください。")
    for status, x in done:
        lines.append(f"- {status}：{x['date']} [{x['category']}] {x['title']}（画像 {x['images']} 枚）→ https://ry12346.github.io/news.html#{x['id']}")
    for u, why in failed:
        lines.append(f"- 失敗：{u}\n  {why}")
    if any(x["source"] == "facebook" and x["category"] == "お知らせ" for _, x in done):
        lines += ["", "種類が「お知らせ」になりました。Issue の題名に「大名錄」「編成」などを入れて保存し直すと、種類が付きます。"]
    if done and any(x["category"] in ("大名録・戦況", "武将・戦法") for _, x in done):
        lines += ["", "編成・大名錄の数値を反映するときは、Claude に「この台湾版の記事を反映して」と頼んでください（画像を読んで data/formations.json などに入れます）。"]
    out = "\n".join(lines)
    print(out)
    if report:
        report.write_text(out, encoding="utf-8")
    if failed or not (urls or images):
        sys.exit(1)


if __name__ == "__main__":
    main()
