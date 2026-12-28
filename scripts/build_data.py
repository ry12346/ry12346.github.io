""".cache/ の生データから data/*.json を生成する。

  python scripts/fetch_sources.py   # 先に取得
  python scripts/build_data.py

マスタの土台は Qookka 公開設定 cfg.json（IDが主キー）。
ステータス・成長値・数値入り効果文・発動確率は外部ページから名前で突き合わせて補う。
"""
import difflib
import html as htmllib
import unicodedata
import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache"
OUT = ROOT / "data"

JST = timezone(timedelta(hours=9))
GRADE = {5: "S", 4: "A", 3: "B", 2: "C", 1: "D"}
DESC_MATCH = 0.7  # 外部の効果文を採用する、公式の説明文との最低類似度（別の効果文は0.5以下、言い回し違いは0.7〜0.85）
MAIN_KINDS = {"主动", "被动", "指挥", "突击", "兵种", "阵法"}
STAT_KEYS = [("武勇", "bu"), ("知略", "chi"), ("統率", "tou"), ("速度", "spd"), ("政務", "sei"), ("魅力", "mi")]

# cfg.json の multi_lang に日本語が無い名前の補正（中国語簡体 → 日本語）
NAME_FIXES = {
    "百战炼磨": "百戦錬磨",
    "千军辟易·拓": "千軍辟易・拓",
    "临时枪之铃": "臨時槍之鈴",
    "士气高扬": "士気高揚",
    "速战": "速戦",
    # multi_lang の訳は「斬り」だが、ゲーム内の名称は「薙ぎ払い」（効果文が一致）
    "挥砍": "薙ぎ払い",
    # multi_lang の訳は「三河武士隊」だが、ゲーム内の戦法名は「三河武士」
    "三河武士队": "三河武士",
    # 設定ファイルでは「先鋒誘致」（挑発を付与）だが、PK2 で「三方挟撃」（敵軍全体の速度低下）として発表された。
    # 公式ニュース #410 に「先鋒誘致を採用した…」とあるのは旧名のままの記述と判断（一門で確認）
    "诱敌深入": "三方挟撃",
}


def is_season_variant(cn_name: str) -> bool:
    """時勢英傑（シーズンごとに強化される武将）の強化版戦法。cfg では「信义贯彻-军略」のように「-军略」が付く"""
    return cn_name.endswith("-军略")


TROOP_NAMES = ("足軽", "騎兵", "弓兵", "鉄砲", "兵器")


def troop_bonus_from_traits(traits: list) -> list:
    """特性の「部隊の足軽・弓兵レベル+2」「部隊の足軽レベルが2増加」から兵種ボーナスを作る（兵種ごとに一番大きい値）"""
    best: dict = {}
    for t in traits or []:
        m = re.search(r"部隊の((?:足軽|騎兵|弓兵|鉄砲|兵器)(?:[・と](?:足軽|騎兵|弓兵|鉄砲|兵器))*)レベル(?:が)?\s*\+?\s*(\d+)", t.get("effect", ""))
        if not m:
            continue
        for troop in re.split(r"[・と]", m.group(1)):
            best[troop] = max(best.get(troop, 0), int(m.group(2)))
    return [{"troop": troop, "value": f"+{best[troop]}"} for troop in TROOP_NAMES if troop in best]


def text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"[☀-➿\U0001f300-\U0001faff️]", "", htmllib.unescape(s))  # 装飾の絵文字
    return re.sub(r"[ \t\r\f\v]+", " ", s).strip()


# 外部サイトとcfgで表記が違う名前（外部の表記 → cfgの日本語名）
ALIASES = {
    "出奇制勝": "奇策制勝",
    "薩摩鉄砲隊": "薩摩鉄砲兵",
    "三河武士隊": "三河武士",
    "網紀粛正": "綱紀粛正",
    "弾嵐雨霞": "弾嵐雨霰",
    "雷神切り": "雷神斬り",
}
VARIANTS = str.maketrans({"髙": "高", "熙": "煕", "簞": "箪", "訚": "誾", "凛": "凜", "溪": "渓"})


def norm_raw(name: str) -> str:
    return re.sub(r"[\s・·･]", "", name).translate(VARIANTS)


def norm(name: str) -> str:
    """名前照合用の正規化（中黒・空白・異体字のゆれを吸収）"""
    name = norm_raw(name)
    return ALIASES.get(name, name)


def put(out: dict, name: str, value) -> None:
    """別名で入ってきた行が、正式名で入っている行を上書きしないようにする"""
    key = norm(name)
    if key not in out or norm_raw(name) == key:
        out[key] = value


def core(t: str) -> str:
    """効果文の比較用: 数値・○・記号・空白を除いた骨格"""
    t = unicodedata.normalize("NFKC", t)
    t = re.sub(r"[\d.]+%?(→[\d.]+%?)?|○%?", "", t)
    return re.sub(r"[\s、。,.()（）「」【】:：;；~～・/]", "", t)


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, core(a), core(b)).ratio()


# ---------------------------------------------------------------- Qookka cfg
def load_cfg():
    cfg = json.loads((CACHE / "cfg.json").read_text(encoding="utf-8"))
    ja = {}
    for row in cfg["multi_lang"]:
        if row.get("ja"):
            for k in ("zh-hans", "id"):
                if row.get(k):
                    ja.setdefault(row[k], row["ja"])
    return cfg, ja


def official_tips(s: str) -> str:
    """公式説明文: <font> を外し、Lvで変わる値のプレースホルダ {1%} などを ○ に置き換える"""
    s = re.sub(r"<font[^>]*>(.*?)</font>", r"\1", s)
    s = re.sub(r"\{\d+(%?)\}", lambda m: "○" + m.group(1), s)
    return s.strip()


CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"


def tips_template(s: str):
    """公式説明文の数値欄 {1%} などを ①② に置き換えた報告用テンプレートと、欄の一覧 [(番号, %付きか)]"""
    s = re.sub(r"<font[^>]*>(.*?)</font>", r"\1", s).strip()
    slots = {}
    for n, pct in re.findall(r"\{(\d+)(%?)\}", s):
        slots.setdefault(int(n), bool(pct))
    tmpl = re.sub(r"\{(\d+)(%?)\}", lambda m: CIRCLED[int(m.group(1)) - 1] + m.group(2), s)
    return tmpl, sorted(slots.items())


def format_value(v: str, pct: bool) -> str:
    """報告された値の表記をそろえる: 全角→半角、-> ～ を → に、%欄なら各数値に % を付ける"""
    v = unicodedata.normalize("NFKC", str(v)).strip()
    v = re.sub(r"\s*(->|→|~|～|〜|=>)\s*", "→", v)
    if pct:
        v = re.sub(r"(\d+(?:\.\d+)?)%?", r"\1%", v)
    return v


def fill_template(raw: str, values: dict) -> str:
    raw = re.sub(r"<font[^>]*>(.*?)</font>", r"\1", raw).strip()
    filled = re.sub(r"\{(\d+)(%?)\}", lambda m: format_value(values[m.group(1)], bool(m.group(2))), raw)
    return filled.replace("%%", "%")  # 「{3}%」のように%が欄の外にある書き方への対策


def summarize_generals(names: list, roster: dict):
    """交換に使う武将の一覧を「群雄の★4」「武田家の★5」のようなまとまりで短く表す。
    roster = {武将名: (勢力, 家, 星)}。返り値は (表示用の文, 交換武将の一覧)。
    まとまりの7割以上が含まれ、外れているのが2名以内なら、後から追加された武将が
    元の一覧に載っていないだけとみなして、まとまり全員を交換武将に含める。"""
    if len(names) <= 3:
        return "・".join(names), names
    rest = [n for n in names if n in roster]
    parts, members_all = [], list(names)
    for allow_missing in (False, True):
        for idx in (0, 1):  # 勢力 → 家 の順
            groups = {}
            for n in rest:
                groups.setdefault((roster[n][idx], roster[n][2]), []).append(n)
            for (g, star), members in groups.items():
                total = [n for n, v in roster.items() if (v[idx], v[2]) == (g, star)]
                missing = [n for n in total if n not in members]
                ok = (not missing and len(members) >= 2) or (
                    allow_missing and len(members) >= 4 and len(missing) <= 2 and len(members) >= 0.7 * len(total)
                )
                if not ok:
                    continue
                # 勢力のまとまりが1つの家とまったく同じ顔ぶれなら、家の名前で表す（例: 徳川家の★5）
                fams = {roster[n][1] for n in total}
                label = f"{fams.pop()}の★{star}" if idx == 0 and len(fams) == 1 else f"{g}の★{star}"
                parts.append(label)
                members_all += [n for n in missing if n not in members_all]
                rest = [n for n in rest if n not in members]
    parts += rest + [n for n in names if n not in roster]
    return "・".join(parts), members_all


# ---------------------------------------------------------------- はてなの真戦Wiki
def parse_hz_general(path: Path):
    h = path.read_text(encoding="utf-8")
    m = re.search(r'<h1>(.*?)<span class="kana">(.*?)</span></h1>', h, re.S)
    if not m:
        return None
    rec = {"slug": path.stem, "name": text(m.group(1)), "kana": text(m.group(2)), "stats": {}}
    t = re.search(r'<table class="table">(.*?)</table>', h, re.S)
    if t:
        for label, key in STAT_KEYS:
            r = re.search(rf"<th>{label}</th><td>([\d.]+)</td><td>([\d.]+)</td>", t.group(1))
            if r:
                rec["stats"][key] = [float(r.group(1)), float(r.group(2))]
    tb = re.search(r'<section class="troop-bonus">\s*<h3>兵種ボーナス</h3>(.*?)</section>', h, re.S)
    rec["troopBonus"] = []
    if tb:
        for tr, val in re.findall(r'<span class="tb-troop">(.*?)</span><span class="tb-val">(.*?)</span>', tb.group(1)):
            rec["troopBonus"].append({"troop": text(tr), "value": text(val)})
    ut = re.search(r'<p class="ut-name">(.*?)</p>\s*<p class="ut-effect">(.*?)</p>', h, re.S)
    if ut:
        rec["uniqueName"] = text(re.sub(r"<span.*?</span>", "", ut.group(1), flags=re.S))
        rec["uniqueEffect"] = text(ut.group(2))
    rec["traits"] = []
    for row in re.findall(r'<div class="tr-row">(.*?)<p class="tr-effect">(.*?)</p>', h, re.S):
        lv = re.search(r'<span class="tr-lv[^"]*">(.*?)</span>', row[0])
        nm = re.search(r'class="tr-name"[^>]*>(.*?)</a>', row[0]) or re.search(r'class="tr-name"[^>]*>(.*?)</span>', row[0])
        if lv and nm:
            rec["traits"].append({"rank": text(lv.group(1)), "name": text(nm.group(1)), "effect": text(row[1])})
    return rec


def parse_hz_tactic(path: Path):
    h = path.read_text(encoding="utf-8")
    m = re.search(r"<h1>(.*?)</h1>", h, re.S)
    eff = re.search(r'<div class="effect-text">(.*?)</div>', h, re.S)
    if not m or not eff:
        return None
    name = text(re.sub(r"<span.*?</span>", "", m.group(1), flags=re.S))
    src = re.search(r'<span class="tac-src-type[^"]*">(.*?)</span>(.*?)</div>', h, re.S)
    teachers = [text(x) for x in re.findall(r'<a href="/wiki/general/[^"]+">(.*?)</a>', src.group(2))] if src else []
    return {
        "name": name,
        "effect": text(eff.group(1)),
        "sourceType": text(src.group(1)) if src else "",
        "teachers": teachers,
    }


# ---------------------------------------------------------------- SLGSIM
def parse_slg_tactics(path: Path):
    h = path.read_text(encoding="utf-8")
    out = {}
    for card in re.findall(r'<a href="/skill/[^"]+" class="tactic-card(.*?)</a>', h, re.S):
        attrs = dict(re.findall(r'data-([a-z-]+)="([^"]*)"', card))
        nm = re.search(r'<h3[^>]*>\s*<span[^>]*>.*?</span><span>(.*?)</span>', card, re.S)
        if not nm:
            continue
        rate = re.search(r"発動確率\s*([^<]+)</span>", card)
        tokens = attrs.get("search", "").split()
        out[norm(text(nm.group(1)))] = {
            "rate": text(rate.group(1)) if rate else "",
            "source": attrs.get("source", ""),
            "kana": tokens[1] if len(tokens) > 1 and re.fullmatch(r"[ぁ-ゖー・]+", tokens[1]) else "",
        }
    # カードの並びとリンク先を対応させて詳細ページのパスを付ける
    for (slug, card) in re.findall(r'<a href="/skill/([^"]+)" class="tactic-card(.*?)</a>', h, re.S):
        nm = re.search(r'<h3[^>]*>\s*<span[^>]*>.*?</span><span>(.*?)</span>', card, re.S)
        if nm:
            out[norm(text(nm.group(1)))]["slug"] = slug
    return out


def parse_slg_skill(path: Path):
    """SLGSIM 戦法詳細ページの本文（最初の効果ブロック）"""
    h = path.read_text(encoding="utf-8")
    m = re.search(r'<div class="text-sm text-secondary leading-relaxed whitespace-pre-line">(.*?)</div>', h, re.S)
    return text(m.group(1)) if m else ""


SLG_STAT = {"bu": "bu", "chi": "chi", "tou": "tou", "spd": "spd", "gov": "sei", "cha": "mi"}


def parse_slg_generals(path: Path):
    """SLGSIM 武将一覧: Lv50の値とよみ。※Wikiと1割ほど食い違うので kenbo が無いときだけ使う"""
    h = path.read_text(encoding="utf-8")
    out = {}
    for a, body in re.findall(r'(<a href="/hero/[^"]+" class="hero-card[^>]*>)(.*?)</h3>', h, re.S):
        d = dict(re.findall(r'data-([a-z-]+)="([^"]*)"', a))
        name = text(re.search(r"<h3[^>]*>(.*)", body, re.S).group(1))
        kana = next((t for t in d.get("search", "").split() if re.fullmatch(r"[ぁ-ゖー]+", t)), "")
        lv50 = {ours: int(float(d[k])) for k, ours in SLG_STAT.items() if d.get(k, "").replace(".", "").isdigit()}
        out[norm(name)] = {"kana": kana, "lv50": lv50 if len(lv50) == 6 and any(lv50.values()) else None}
    return out


KENBO_STAT = [("武勇", "bu"), ("知略", "chi"), ("統率", "tou"), ("速度", "spd"), ("政務", "sei"), ("魅力", "mi")]
# kenbo の data-limited → 表示名（シーズン限定武将・イベント限定パック）
KENBO_LIMITED = {"S2": "S2限定", "S3": "S3限定", "event": "花舞絢爛"}  # PK・PK2 は限定武将ではない（PKシーズンで登場した武将）
KENBO_RANK = {"主特性": "無凸", "ランク1": "1凸", "ランク2": "2凸", "ランク3": "3凸", "ランク4": "4凸", "ランク5": "5凸"}


def parse_kenbo_busho(path: Path):
    """kenbo 武将データベース: Lv50の値（Wikiと一致することを確認済み）と凸別特性"""
    h = path.read_text(encoding="utf-8")
    out = {}
    for attrs, row in re.findall(r"<tr (data-faction[^>]*)>(.*?)</tr>", h, re.S):
        name = re.search(r'data-busho-name="([^"]*)"', attrs)
        if not name:
            continue
        tds = {lab: text(v) for lab, v in re.findall(r'<td data-label="([^"]*)"[^>]*>(.*?)</td>', row, re.S)}
        lv50 = {key: int(tds[lab]) for lab, key in KENBO_STAT if tds.get(lab, "").isdigit()}
        traits = []
        for label, tname, eff in re.findall(
            r'<div class="tokusei-slot-label">(.*?)</div>\s*<button[^>]*data-name="([^"]*)" data-effect="([^"]*)"', row, re.S
        ):
            traits.append({"rank": KENBO_RANK.get(text(label), text(label)), "name": htmllib.unescape(tname), "effect": htmllib.unescape(eff)})
        lim = re.search(r'data-limited="([^"]*)"', attrs)
        out[norm(name.group(1))] = {
            "lv50": lv50 if len(lv50) == 6 else None,
            "traits": traits,
            "limited": KENBO_LIMITED.get(lim.group(1), "") if lim else "",
        }
    return out


def parse_kenbo_senpo(path: Path):
    """kenbo 戦法データベース: 発動率と効果（数値はLv10の値のみ）"""
    h = path.read_text(encoding="utf-8")
    out = {}
    for kind, row in re.findall(r'<tr data-kind="([^"]*)"[^>]*>(.*?)</tr>', h, re.S):
        tds = {lab: text(v) for lab, v in re.findall(r'<td data-label="([^"]*)"[^>]*>(.*?)</td>', row, re.S)}
        if not tds.get("戦法名"):
            continue
        desc = tds.get("効果", "")
        if tds.get("大将技") and tds["大将技"] not in ("-", "－"):
            desc += "\n大将技：" + tds["大将技"]
        rate = tds.get("発動率", "")
        source = {"koyu": "固有戦法", "denju": "伝授戦法", "jiken": "事件戦法"}.get(kind, "")
        put(out, tds["戦法名"], {"rate": rate if re.search(r"\d", rate) else "", "desc": desc, "source": source})
    return out


# ---------------------------------------------------------------- build
def main():
    cfg, ja = load_cfg()
    tr = lambda v: NAME_FIXES.get(v) or ja.get(v) or v

    hz_gen = {}
    for p in sorted((CACHE / "hz" / "general").glob("*.html")):
        r = parse_hz_general(p)
        if r:
            hz_gen[norm(r["name"])] = r
    hz_tac = {}
    for p in sorted((CACHE / "hz" / "tactic").glob("*.html")):
        r = parse_hz_tactic(p)
        if r:
            hz_tac[norm(r["name"])] = r
    slg = parse_slg_tactics(CACHE / "slg" / "tactics.html") if (CACHE / "slg" / "tactics.html").exists() else {}
    slg_gen = parse_slg_generals(CACHE / "slg" / "generals.html") if (CACHE / "slg" / "generals.html").exists() else {}
    ken_gen = parse_kenbo_busho(CACHE / "kenbo" / "busho.html") if (CACHE / "kenbo" / "busho.html").exists() else {}
    ken_tac = parse_kenbo_senpo(CACHE / "kenbo" / "senpo.html") if (CACHE / "kenbo" / "senpo.html").exists() else {}
    kana_file = json.loads((OUT / "kana.json").read_text(encoding="utf-8")) if (OUT / "kana.json").exists() else {}
    kana_fix = {norm(k): v for k, v in kana_file.get("読み", {}).items()}
    kana_unsure = {norm(k) for k in kana_file.get("要確認", [])}
    hero_kana = {norm(k): v for k, v in kana_file.get("武将の読み", {}).items()}
    overrides = json.loads((OUT / "overrides.json").read_text(encoding="utf-8")) if (OUT / "overrides.json").exists() else {}
    # 一門メンバーの報告（scripts/import_reports.py で取り込む）: {戦法名: {発動率, 数値: {番号: 値}, 読み}}
    official_data = json.loads((OUT / "official.json").read_text(encoding="utf-8")) if (OUT / "official.json").exists() else {}
    official_tac = {norm(k): v for k, v in official_data.get("戦法", {}).items()}
    # 公式ニュースの値の上に、メンバーの報告を項目ごとに重ねる（数値は番号ごと）
    tactic_ov = {k: dict(v) for k, v in official_tac.items()}
    for k, v in overrides.get("戦法", {}).items():
        merged = tactic_ov.setdefault(norm(k), {})
        for field, val in v.items():
            if field == "数値":
                merged["数値"] = {**merged.get("数値", {}), **val}
            else:
                merged[field] = val
    official_heroes = {norm(k): v for k, v in official_data.get("武将", {}).items()}

    # ---- 戦法
    skills = {}
    by_cn = {}
    for s in cfg["skill"]:
        if s["skill_kind"] not in MAIN_KINDS or s["grade"] < 3:  # C・D戦法は収録しない
            continue
        if is_season_variant(s["name"]):  # 時勢英傑の強化版（「〇〇-军略」）は入手できる戦法ではない
            continue
        name = tr(s["name"])
        rec = {
            "id": s["id"],
            "name": name,
            "kana": "",
            "kanaUnsure": False,
            "grade": GRADE.get(s["grade"], str(s["grade"])),
            "kind": tr(s["skill_kind"]),
            "effectTypes": [tr(e) for e in s["effect_type_list"]],
            "troops": [tr(a) for a in s["arm_limit"]],
            "target": tr(s["target_tips"]),
            "summary": tr(s["short_tips"]),
            "desc": official_tips(tr(s["tips"])),
            "template": tips_template(tr(s["tips"]))[0],
            "slots": [{"n": n, "pct": pct} for n, pct in tips_template(tr(s["tips"]))[1]],
            "_raw": tr(s["tips"]),
            "_rateSrc": set(),
            "confirmed": False,
            "confirmedBy": "",
            "reported": {},
            "needsCheck": [],
            "descHasValues": False,
            "valuesNote": "",
            "rate": "",
            "rateUnsure": False,
            "source": "",
            "owners": [],
            "teachers": [],
            "officialOnly": True,  # 外部ソースのどれにも載っていない（未実装の可能性）
            "_cands": [],  # 数値入り効果文の候補 (出典, 文, Lv10のみか)
        }
        w = hz_tac.get(norm(name))
        if w:
            rec["_cands"].append(("wiki", w["effect"], False))
            rec["teachers"] = list(dict.fromkeys(w["teachers"]))  # 伝授元（事件戦法なら交換に使う武将）
            rec["officialOnly"] = False
            if w["sourceType"] in ("武将伝授", "事件戦法"):
                rec["source"] = {"武将伝授": "伝授戦法", "事件戦法": "事件戦法"}[w["sourceType"]]
        sl = slg.get(norm(name))
        if sl:
            rec["rate"] = sl["rate"]
            if sl["rate"]:
                rec["_rateSrc"].add("SLGSIM")
            rec["source"] = sl["source"] or rec["source"]
            rec["kana"] = sl["kana"]
            rec["officialOnly"] = False
        if norm(name) in ken_tac:
            rec["officialOnly"] = False
        skills[s["id"]] = rec
        by_cn.setdefault(s["name"], s["id"])

    # ---- 武将
    heroes = []
    unmatched_hz = set(hz_gen)
    for h in sorted(cfg["hero"], key=lambda x: x["sort"]):
        if h["name"].startswith("军略_"):
            continue
        name = tr(h["name"])
        sid = by_cn.get(h["born_skill"])
        rec = {
            "id": h["id"],
            "name": name,
            "kana": "",
            "star": h["star"],
            "cost": h["cost"],
            "faction": tr(h["camp"]),
            "family": tr(h["family"]),
            "uniqueSkillId": sid,
            "uniqueSkill": skills[sid]["name"] if sid else tr(h["born_skill"]),
            "stats": None,  # {key: [Lv1, 成長値]}
            "lv50": None,  # Lv1・成長値が無い武将のみ: {key: Lv50の値}
            "troopBonus": [],
            "traits": [],
            "limited": "",  # シーズン限定・イベント限定の区分（例: S2限定、PK2限定）
        }
        key = norm(name)
        w = hz_gen.get(key)
        if w:
            unmatched_hz.discard(key)
            rec["kana"] = w["kana"]
            rec["stats"] = w["stats"] or None
            rec["troopBonus"] = w["troopBonus"]
            rec["traits"] = w["traits"]
            if sid and w.get("uniqueEffect"):
                skills[sid]["_cands"].append(("wiki武将", w["uniqueEffect"], False))
                skills[sid]["officialOnly"] = False
            if sid and not skills[sid]["rate"] and w.get("uniqueEffect"):
                r = re.search(r"発動確率\s*(\d+%(?:→\d+%)?)", w["uniqueEffect"])
                if r:
                    skills[sid]["rate"] = r.group(1)
                    skills[sid]["_rateSrc"].add("Wiki")
        if key in official_heroes:  # 公式ニュースの Lv1・成長値を最優先
            rec["stats"] = {k2: official_heroes[key][label] for label, k2 in STAT_KEYS if label in official_heroes[key]}
            rec["statsOfficial"] = True
            if official_heroes[key].get("特性"):  # 公式の解説画像の特性（1〜4番目が無凸・1凸・3凸・5凸）
                rec["traits"] = official_heroes[key]["特性"]
        if not rec["stats"]:
            # Lv1・成長値はどこにも無いので Lv50 の値だけ持つ（kenbo を優先。SLGSIM は Wiki と1割ほど食い違うため）
            rec["lv50"] = (ken_gen.get(key) or {}).get("lv50") or (slg_gen.get(key) or {}).get("lv50")
        rec["limited"] = (official_heroes.get(key) or {}).get("限定") or (ken_gen.get(key) or {}).get("limited", "")
        if not rec["traits"] and key in ken_gen:
            rec["traits"] = ken_gen[key]["traits"]
        if rec["traits"]:
            # 兵種ボーナスは特性の「部隊の足軽レベル+2」などから作る。Wiki の兵種ボーナス欄は、同じページの特性と合わないものが多い（例：柴田勝家は 馬術Ⅲ=+3 なのに +2）
            rec["troopBonus"] = troop_bonus_from_traits(rec["traits"])
        if not rec["kana"] and key in slg_gen:
            rec["kana"] = slg_gen[key]["kana"]
        rec["kana"] = hero_kana.get(key, rec["kana"])
        if sid:
            skills[sid]["owners"].append(name)
            if not skills[sid]["source"]:
                skills[sid]["source"] = "固有戦法"
            if key in hz_gen or key in ken_gen or key in slg_gen:  # 外部ソースに載っている武将の固有戦法なら実装済み
                skills[sid]["officialOnly"] = False
        if rec["star"] >= 4 and rec["cost"] > 2:  # 星1〜3・コスト2の武将は一覧に載せない
            heroes.append(rec)

    # 数値入り効果文の候補: Wiki → Wiki武将ページ → SLGSIM詳細 → kenbo（Lv10の値のみ）
    by_name = {norm(s["name"]): s for s in skills.values()}
    for key, sl in slg.items():
        s = by_name.get(key)
        p = CACHE / "slg" / "skill" / f"{sl.get('slug')}.html"
        if s and p.exists():
            desc = parse_slg_skill(p)
            if desc:
                s["_cands"].append(("SLGSIM", desc, False))
    for key, s in by_name.items():
        k = ken_tac.get(key)
        if not k:
            continue
        if k["desc"]:
            s["_cands"].append(("kenbo", k["desc"], True))
        if not s["source"] and k["source"]:
            s["source"] = k["source"]
        if k["rate"]:
            lv10 = lambda r: (re.findall(r"(\d+(?:\.\d+)?)%", r) or [None])[-1]
            if not s["rate"]:
                s["rate"] = k["rate"]
                s["_rateSrc"].add("kenbo")
            elif lv10(s["rate"]) == lv10(k["rate"]):
                s["_rateSrc"].add("kenbo")
            else:
                # SLGSIM と kenbo で食い違う: kenbo の方が公式の効果文とよく一致するので kenbo を採り、要確認にする
                s["rate"], s["rateUnsure"] = k["rate"], True

    # 公式の説明文（数値は○）に最も近い候補を採用する。
    # 外部サイトには別の効果文や途中で切れた文が混じっているため（例: SLGSIMの越後先手組）、
    # 類似度が DESC_MATCH 未満なら採用しない。Lv1→Lv10 が分かる候補は、ほぼ同等なら優先する。
    rejected = []
    for s in skills.values():
        official = s["desc"]
        scored = [(similarity(official, cand), i, src, cand, lv10) for i, (src, cand, lv10) in enumerate(s["_cands"])]
        if scored:
            top = max(x[0] for x in scored)
            near = [x for x in scored if x[0] >= top - 0.05 and x[0] >= DESC_MATCH]
            near.sort(key=lambda x: (x[4], x[1]))  # Lv1→Lv10 の候補を優先、次に出典の優先順
            if near:
                _, _, src, cand, lv10 = near[0]
                s["desc"], s["descHasValues"] = cand, True
                s["valuesNote"] = "数値はLv10の値" if lv10 else ""
                s["_from"] = src
            rejected += [(s["name"], x[2], round(x[0], 2)) for x in scored if x[0] < DESC_MATCH]
        del s["_cands"]
    for s in skills.values():
        if s["kind"] in ("指揮", "受動", "兵種", "陣法"):  # 戦闘中常に発動する種別
            s["rate"], s["rateUnsure"] = "100%", False
        # 読みがな: 手入力の data/kana.json を最優先
        key = norm(s["name"])
        if key in kana_fix:
            s["kana"] = kana_fix[key]
        s["kanaUnsure"] = key in kana_unsure
        # 一門メンバーの報告（ゲーム内で確認した値）は自動取得より優先
        o = tactic_ov.get(key, {})
        rate_ok = False
        if o.get("発動率"):
            s["rate"], s["rateUnsure"], rate_ok = format_value(o["発動率"], True), False, True
        if o.get("読み"):
            s["kana"], s["kanaUnsure"] = o["読み"], False
        if o.get("入手"):
            s["source"] = o["入手"]
        if o.get("伝授元"):  # 報告の「交換：」は取り込み時に伝授元へ入る。official.json の「交換」は表示用の文
            t = o["伝授元"]
            s["teachers"] = t if isinstance(t, list) else [x for x in re.split(r"[・、,，/／\s]+", t) if x]
        if o.get("交換"):
            s["_exchangeText"] = o["交換"]
        if key in tactic_ov:
            s["officialOnly"] = False
        if o.get("対象"):
            s["target"] = o["対象"]
        if o.get("効果"):  # 効果文ごと差し替え（設定ファイルの文と内容が変わったもの）
            s["desc"], s["descHasValues"], s["valuesNote"], s["confirmed"] = o["効果"], True, "", True
            s["confirmedBy"] = "公式" if key in official_tac and "効果" in official_tac[key] else "報告"
        vals = {str(k): v for k, v in o.get("数値", {}).items() if str(v).strip()}
        s["reported"] = vals
        if s["slots"] and all(str(x["n"]) in vals for x in s["slots"]):
            s["desc"], s["descHasValues"], s["valuesNote"], s["confirmed"] = fill_template(s["_raw"], vals), True, "", True
            off_vals = {str(k2): v2 for k2, v2 in official_tac.get(key, {}).get("数値", {}).items()}
            s["confirmedBy"] = "公式" if all(off_vals.get(k2) == v2 for k2, v2 in vals.items()) else "報告"
        # 伝授戦法なのに伝授元が取れていないもの（星3・4武将の固有戦法）は、所持武将を伝授元として表示
        if s["source"] == "伝授戦法" and not s["teachers"] and s["owners"]:
            s["teachers"], s["owners"] = s["owners"], []
        # 未確定の項目
        if not s["officialOnly"]:
            if s["kind"] in ("能動", "突撃") and not rate_ok and (s["rateUnsure"] or len(s["_rateSrc"]) < 2):
                s["needsCheck"].append("発動率")
            if s["slots"] and not s["confirmed"] and (not s["descHasValues"] or s["valuesNote"]):
                s["needsCheck"].append("数値")
            if s["kanaUnsure"]:
                s["needsCheck"].append("読み")
            if not s["source"] or (s["source"] in ("伝授戦法", "事件戦法") and not s["teachers"] and not s.get("_exchangeText")):
                s["needsCheck"].append("伝授元")
        del s["_raw"], s["_rateSrc"]

    # 土地守備軍（NPC）専用の戦法
    npc = {norm(n) for n in official_data.get("守備軍専用", [])}
    for s in skills.values():
        s["npcOnly"] = norm(s["name"]) in npc

    # 戦法の限定区分: 固有の持ち主・伝授元がすべて同じ限定区分の武将なら、その区分を付ける
    hero_limited = {tr(h["name"]): "" for h in cfg["hero"]}
    hero_limited.update({h["name"]: h["limited"] for h in heroes})
    for k, v in ken_gen.items():
        for name in hero_limited:
            if norm(name) == k and not hero_limited[name]:
                hero_limited[name] = v.get("limited", "")
    for key2, s in skills.items():
        o = tactic_ov.get(norm(s["name"]), {})
        people = [n for n in s["owners"] + s["teachers"] if n in hero_limited]
        labels = {hero_limited[n] for n in people}
        s["limited"] = o.get("限定") or (labels.pop() if people and len(labels) == 1 else "")

    # 事件戦法の交換武将は、勢力・家・星のまとまりで短く表す
    roster = {tr(h["name"]): (tr(h["camp"]), tr(h["family"]), h["star"]) for h in cfg["hero"] if not h["name"].startswith("军略_")}
    for s in skills.values():
        s["exchange"] = s.pop("_exchangeText", "")
        if not s["exchange"] and s["source"] == "事件戦法" and s["teachers"]:
            s["exchange"], s["teachers"] = summarize_generals(s["teachers"], roster)

    # 公式ニュースにだけ載っている戦法（設定ファイルにまだ無いもの）
    for i, (name, t) in enumerate(official_data.get("追加戦法", {}).items()):
        if norm(name) in {norm(x["name"]) for x in skills.values()}:
            continue
        skills[f"extra{i}"] = {
            "id": 90000 + i, "name": name, "kana": kana_fix.get(norm(name), t.get("読み", "")), "kanaUnsure": norm(name) in kana_unsure,
            "grade": t["品質"], "kind": t["種別"], "effectTypes": t.get("効果タイプ", []),
            "troops": t.get("兵種", ["騎兵", "弓兵", "鉄砲", "足軽", "兵器"]), "target": t.get("対象", ""),
            "summary": "", "desc": t["効果"], "template": "", "slots": [], "confirmed": True, "confirmedBy": "公式",
            "reported": {}, "needsCheck": [], "descHasValues": True, "valuesNote": "",
            "rate": t.get("発動率", "100%"), "rateUnsure": False, "source": t.get("入手", ""),
            "owners": [], "teachers": t.get("伝授元", []), "officialOnly": False, "exchange": t.get("交換", ""),
            "npcOnly": False,
            "limited": t.get("限定") or ({hero_limited.get(n, "") for n in t.get("伝授元", [])} or {""}).pop() if len({hero_limited.get(n, "") for n in t.get("伝授元", [])}) <= 1 else "",
        }

    chosen_from = {s["name"]: s.pop("_from", "公式") for s in skills.values()}
    skill_list = sorted(skills.values(), key=lambda x: (x["grade"], x["id"]))

    OUT.mkdir(exist_ok=True)
    dump = lambda name, obj: (OUT / name).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    dump("heroes.json", heroes)
    dump("skills.json", skill_list)
    meta = {
        "generatedAt": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "cfgVersion": cfg.get("version"),
        "heroCount": len(heroes),
        "heroWithStats": sum(1 for x in heroes if x["stats"]),
        "heroWithLv50Only": sum(1 for x in heroes if x["lv50"]),
        "skillCount": len(skill_list),
        "skillWithValues": sum(1 for x in skill_list if x["descHasValues"]),
        "skillWithRate": sum(1 for x in skill_list if x["rate"]),
        "skillOfficialOnly": sum(1 for x in skill_list if x["officialOnly"]),
    }
    dump("meta.json", meta)

    # ---- レポート
    print(json.dumps(meta, ensure_ascii=False, indent=1))
    names = {norm(s["name"]) for s in skill_list}
    if unmatched_hz:
        print("Wiki武将のうちcfgに一致しなかった名前:", sorted(hz_gen[k]["name"] for k in unmatched_hz))
    for label, src in (("Wiki戦法", hz_tac), ("SLGSIM戦法", slg), ("kenbo戦法", ken_tac)):
        miss = [k for k in src if k not in names]
        if miss:
            print(f"{label}のうちcfgに一致しなかった名前:", miss)
    print("ステータス未取得:", [x["name"] for x in heroes if not x["stats"] and not x["lv50"]])
    print("読みがな未設定の戦法:", [s["name"] for s in skill_list if not s["kana"]])
    print("公式データのみの戦法:", [s["name"] for s in skill_list if s["officialOnly"]])
    print(f"公式の説明文と一致せず不採用にした効果文（類似度 < {DESC_MATCH}）:", rejected)
    print("数値なし（公式の説明文のまま）:", [s["name"] for s in skill_list if not s["descHasValues"]])


if __name__ == "__main__":
    main()
