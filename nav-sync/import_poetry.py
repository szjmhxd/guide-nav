#!/usr/bin/env python3
"""把 byj233/ChinesePoetryLibrary 语料整理成导航页可用的短句语料，并批量打场景标签。

用法：
  python import_poetry.py --input tang.json songci.json --output poetry_corpus.json

特点：
  * 流式读取 JSON 数组（大文件不整体载入内存），自动去重、过滤过短/过长的内容。
  * 保留数据集自带的 AI tags（写景、思乡、送别等），再补充场景/意象标签。
  * 按关键词 + AI tags 打分，把每首诗归到 12 类中国画场景之一并匹配中国传统色。
  * 可选 --llm-endpoint：对缺少 tags 的条目批量调用 OpenAI 兼容接口补标签（--llm-key 从环境变量读取，
    不落盘、不打印），未提供时完全离线运行。
  * 输出字段：i(id) t(标题) a(作者) d(朝代) q(正文) g(tags) s(scene) c(theme)
"""
import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.request
from pathlib import Path

SCENE_LABELS = {
    "mountain": "山水", "river": "江河", "bamboo": "翠竹", "blossom": "花木", "lotus": "荷花",
    "moon": "明月", "snow": "冰雪", "waterfall": "瀑布", "willow": "杨柳", "rain": "烟雨",
    "autumn": "秋色", "spring": "春光",
}
SCENE_THEME = {
    "mountain": "石青", "river": "水墨", "bamboo": "竹月", "blossom": "桃花", "lotus": "杏黄",
    "moon": "月白", "snow": "留白", "waterfall": "黛蓝", "willow": "藕荷", "rain": "山茶",
    "autumn": "秋香", "spring": "松花",
}
# (scene, weight, regex) —— 正文/标题中的意象打分
SCENE_RULES = [
    ("waterfall", 6, re.compile(r"瀑布|飞流直下|水帘|百丈泉|银河落|泻千尺|落九天")),
    ("bamboo", 5, re.compile(r"竹|笋|筠|修篁|翠篁|箨|湘妃泪")),
    ("lotus", 5, re.compile(r"荷花|莲花|莲|荷|藕|芙蓉|菱歌|采莲|水芝|红衣")),
    ("snow", 4, re.compile(r"雪|霜|冰|寒江|玉沙|琼枝|银装|玉龙|飞琼|六花")),
    ("rain", 4, re.compile(r"雨|霖|烟雨|潇潇|风雨|细雨|霖铃|甘霖|一蓑烟雨")),
    ("willow", 4, re.compile(r"杨柳|垂柳|柳|杨花|柳絮|灞桥|柳丝|长条")),
    ("autumn", 4, re.compile(r"秋|枫|落木|梧桐|重阳|黄花|砧|鸿雁|菊|芦花|蒹葭")),
    ("moon", 4, re.compile(r"月|蟾|婵娟|桂魄|玉兔|银汉|星河|嫦娥|清辉|玉盘")),
    ("blossom", 4, re.compile(r"梅花|桃花|杏花|梨花|樱花|海棠|兰花|桂花|牡丹|杜鹃|蔷薇|花|红杏|暗香|疏影")),
    ("waterfall", 0, None),
    ("river", 3, re.compile(r"江|河|湖|海|潮|浪|溪|潭|洲|渡|水|舟|帆|船|渔|钓|波")),
    ("spring", 3, re.compile(r"春|东风|燕|莺|芳草|绿柳|桃李|杏花雨|踏青")),
]
# AI tags 直接指向场景
TAG_SCENE = {
    "山水": "mountain", "写景": "mountain", "山": "mountain", "山岳": "mountain", "田园": "mountain",
    "江河": "river", "江": "river", "河": "river", "湖": "river", "海": "river", "水": "river",
    "竹": "bamboo", "竹子": "bamboo", "咏竹": "bamboo",
    "花": "blossom", "梅花": "blossom", "桃花": "blossom", "杏花": "blossom", "梨花": "blossom",
    "菊花": "blossom", "兰花": "blossom", "牡丹": "blossom", "咏物": "blossom", "咏梅": "blossom",
    "荷花": "lotus", "莲花": "lotus", "莲": "lotus",
    "月亮": "moon", "月": "moon", "月夜": "moon", "夜景": "moon", "中秋": "moon", "七夕": "moon",
    "雪": "snow", "冰雪": "snow", "冬日": "snow", "冬天": "snow", "边塞": "snow",
    "瀑布": "waterfall",
    "柳": "willow", "柳树": "willow", "杨柳": "willow", "送别": "willow", "惜别": "willow",
    "雨": "rain", "春雨": "rain", "秋雨": "rain", "风雨": "rain", "下雨": "rain",
    "秋天": "autumn", "秋": "autumn", "秋景": "autumn", "重阳": "autumn", "怀古": "autumn", "思乡": "autumn",
    "春天": "spring", "春": "spring", "春景": "spring", "春日": "spring", "节日": "spring", "春节": "spring",
}
# 情绪/题材标签影响配色
MOOD_THEMES = [
    (("边塞", "爱国", "壮志", "战争", "军旅", "豪放"), "赭石"),
    (("节日", "喜庆", "元宵", "春节", "端午"), "朱砂"),
    (("爱情", "闺怨", "相思", "悼亡"), "藕荷"),
    (("怀古", "哲理", "忧国忧民"), "水墨"),
    (("田园", "闲适", "隐居"), "松花"),
    (("送别", "羁旅", "思乡", "孤独"), "黛蓝"),
]
SCENE_ORDER = ["waterfall", "bamboo", "lotus", "snow", "rain", "willow", "autumn", "moon", "blossom", "spring", "river", "mountain"]


def normalize_text(text):
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)


def stream_json_array(path, chunk_size=1024 * 1024):
    """流式解析 JSON 数组，逐条 yield。"""
    dec = json.JSONDecoder()
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        buf = ""
        pos = 0
        started = False
        while True:
            if not started:
                idx = buf.find("[")
                if idx >= 0:
                    started = True
                    pos = idx + 1
                elif len(buf) > 4096:
                    raise ValueError("文件开头未找到 JSON 数组")
            chunk = f.read(chunk_size)
            if chunk:
                if not started:
                    buf += chunk
                    continue
                buf = buf[pos:] + chunk
                pos = 0
            while True:
                n = len(buf)
                while pos < n and (buf[pos] in " \r\n\t," or buf[pos] == "\ufeff"):
                    pos += 1
                if pos >= n:
                    break
                if buf[pos] == "]":
                    return
                if buf[pos] != "{":
                    # 数组里若混入非对象，跳到下一个 '{'
                    nxt = buf.find("{", pos)
                    if nxt < 0:
                        pos = n
                        break
                    pos = nxt
                try:
                    obj, end = dec.raw_decode(buf, pos)
                except json.JSONDecodeError:
                    break
                pos = end
                yield obj
            if not chunk:
                return
            if pos > chunk_size:
                buf = buf[pos:]
                pos = 0


def classify(text, ai_tags):
    scores = {s: 0 for s in SCENE_ORDER}
    hay = text
    for scene, weight, rx in SCENE_RULES:
        if rx is None:
            continue
        hits = rx.findall(hay)
        if hits:
            # 重复出现只给轻微加成，避免长诗靠一个词堆高分
            scores[scene] += weight * 10 + min(len(hits) - 1, 3) * 2
    for tag in ai_tags:
        ts = TAG_SCENE.get(tag)
        if ts:
            scores[ts] += 16
        for key, scene in (("月", "moon"), ("柳", "willow"), ("雨", "rain"), ("雪", "snow"), ("竹", "bamboo"),
                           ("莲", "lotus"), ("荷", "lotus"), ("梅", "blossom"), ("花", "blossom"), ("秋", "autumn"),
                           ("春", "spring"), ("江", "river"), ("水", "river"), ("山", "mountain"), ("瀑布", "waterfall")):
            if key in tag:
                scores[scene] += 6
    # 优先级微调：诗意更具体的场景先选
    priority = {"waterfall": 3, "bamboo": 2, "lotus": 2, "snow": 2, "blossom": 2, "willow": 1, "moon": 1, "autumn": 1, "spring": 1, "rain": 1, "river": 0, "mountain": 0}
    best = max(SCENE_ORDER, key=lambda s: (scores[s] + priority.get(s, 0), SCENE_ORDER.index(s)))
    return best if scores[best] > 0 else "mountain"


def pick_theme(scene, ai_tags):
    for keys, theme in MOOD_THEMES:
        if any(k in ai_tags for k in keys):
            return theme
    return SCENE_THEME.get(scene, "石青")


# 数据集里混有一批被截断成三字的鉴赏短语（如「孤寂感」「对仗工」「虚实结」），过滤掉，保留规范标签
TRUNCATED_SUFFIX = set("感情结抒工言胸衬典交手")
KEEP_3 = {"送别诗", "抒情诗", "宫廷诗", "边塞诗", "田园诗", "咏史诗", "闺怨诗", "山水诗", "咏物诗", "叙事诗", "写景诗", "哲理诗", "爱国诗", "思乡诗", "怀古诗", "羁旅诗", "干谒诗", "题画诗", "应制诗", "乐府诗", "游仙诗", "悼亡诗", "讽刺诗", "爱情诗", "友谊诗", "闲适诗", "山水情"}


def clean_tags(raw):
    out = []
    for t in raw if isinstance(raw, list) else []:
        s = re.sub(r"\s+", "", str(t or ""))
        if not s or len(s) > 10:
            continue
        if len(s) == 3 and s not in KEEP_3 and s[-1] in TRUNCATED_SUFFIX:
            continue
        if s not in out:
            out.append(s)
    return out


def normalize_poem(obj, max_chars, min_chars):
    if not isinstance(obj, dict):
        return None
    title = str(obj.get("title") or "").strip()[:60]
    author = str(obj.get("author") or "").strip()[:36]
    dynasty = str(obj.get("dynasty") or "").strip()[:10]
    content = normalize_text(obj.get("content") or "")
    compressed = re.sub(r"\s+", "", content)
    if len(compressed) < min_chars or len(compressed) > max_chars:
        return None
    if not title or not content:
        return None
    # 过滤谚语、偈颂、铭箴等非诗词体裁（如《张果引谚》），保证「每日诗词」可读性
    if re.search(r"(谚|谣|谶|偈|颂|赞|铭|箴|咒|祝|祭文|青词)", title):
        return None
    tags = clean_tags(obj.get("tags"))
    scene = classify(title + content + "".join(tags), tags)
    theme = pick_theme(scene, tags)
    scene_tag = SCENE_LABELS.get(scene, "山水")
    all_tags = tags[:10]
    if scene_tag not in all_tags:
        all_tags.append(scene_tag)
    return {
        "i": str(obj.get("id") or obj.get("poetry_id") or hashlib.md5(compressed.encode("utf-8")).hexdigest()[:12]),
        "t": title,
        "a": author or "佚名",
        "d": dynasty or "古代",
        "q": content,
        "g": all_tags[:12],
        "s": scene,
        "c": theme,
    }


def quality_score(p):
    q = re.sub(r"\s+", "", p["q"])
    score = 0
    if 16 <= len(q) <= 64:
        score += 20
    elif len(q) <= 80:
        score += 10
    if len(p["g"]) >= 3:
        score += 10
    if p["a"] not in ("", "佚名"):
        score += 6
    if p["t"] and not re.match(r"^(无题|句|杂诗)", p["t"]):
        score += 4
    if "\n" in p["q"]:
        score += 4
    return score


def llm_enrich(entries, endpoint, model, key_env, limit):
    """可选：调用 OpenAI 兼容接口为缺少标签的条目补 tags（失败不阻塞）。"""
    key = os.environ.get(key_env or "NAV_LLM_KEY", "")
    if not endpoint:
        return 0
    if not key:
        print("[import] 未设置 LLM 密钥环境变量，跳过 AI 补标签", file=sys.stderr)
        return 0
    todo = [e for e in entries if len(e["g"]) <= 1][:limit] if limit else [e for e in entries if len(e["g"]) <= 1]
    done = 0
    for idx in range(0, len(todo), 20):
        batch = todo[idx:idx + 20]
        lines = "\n".join(f"{i+1}. 《{e['t']}》{e['a']}：{e['q'].replace(chr(10), ' / ')}" for i, e in enumerate(batch))
        prompt = (
            "为下面每首古诗词给出 2~5 个中文题材/意象标签（如 山水、思乡、送别、边塞、明月、梅花、春雨），"
            "只输出 JSON 数组，元素形如 {\"n\":序号,\"tags\":[\"…\"]}，不要解释：\n" + lines
        )
        body = json.dumps({
            "model": model or "gpt-4o-mini",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
        }).encode("utf-8")
        req = urllib.request.Request(endpoint, data=body, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + key,
            "User-Agent": "nav-sync-import/1.0",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read(512 * 1024).decode("utf-8", "replace"))
            content = data["choices"][0]["message"]["content"]
            m = re.search(r"\[[\s\S]*\]", content)
            arr = json.loads(m.group(0)) if m else []
            by_n = {int(x.get("n")): x.get("tags") for x in arr if isinstance(x, dict)}
            for i, e in enumerate(batch):
                extra = clean_tags(by_n.get(i + 1) or [])
                if extra:
                    merged = e["g"][:-1] + extra
                    scene = classify(e["t"] + e["q"] + "".join(merged), merged)
                    e["s"] = scene
                    e["c"] = pick_theme(scene, merged)
                    scene_tag = SCENE_LABELS.get(scene, "山水")
                    e["g"] = list(dict.fromkeys(merged + [scene_tag]))[:12]
                    done += 1
        except Exception as exc:
            print(f"[import] LLM 批次 {idx//20+1} 失败：{exc}", file=sys.stderr)
        time.sleep(0.2)
    return done


def main():
    ap = argparse.ArgumentParser(description="整理 ChinesePoetryLibrary 并批量打场景标签")
    ap.add_argument("--input", nargs="+", required=True, help="本地 ChinesePoetryLibrary JSON 文件（tang.json/songci.json 等）")
    ap.add_argument("--output", default=str(Path(__file__).resolve().parent / "poetry_corpus.json"))
    ap.add_argument("--per-scene", type=int, default=450, help="每个场景最多保留多少首（默认 450，共约 5000）")
    ap.add_argument("--min-chars", type=int, default=10)
    ap.add_argument("--max-chars", type=int, default=92)
    ap.add_argument("--seed", type=int, default=20261228)
    ap.add_argument("--llm-endpoint", default="", help="可选：OpenAI 兼容 chat/completions 地址，为标签不足的条目补标签")
    ap.add_argument("--llm-model", default="gpt-4o-mini")
    ap.add_argument("--llm-key-env", default="NAV_LLM_KEY")
    ap.add_argument("--llm-limit", type=int, default=0)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    seen = set()
    buckets = {s: [] for s in SCENE_ORDER}
    seen_count = {}
    total = 0
    kept = 0
    for path in args.input:
        if not Path(path).exists():
            print(f"[import] 找不到文件：{path}", file=sys.stderr)
            continue
        print(f"[import] 读取 {path} …", file=sys.stderr)
        for obj in stream_json_array(path):
            total += 1
            p = normalize_poem(obj, args.max_chars, args.min_chars)
            if not p:
                continue
            key = re.sub(r"\s+", "", p["q"])
            if key in seen:
                continue
            seen.add(key)
            kept += 1
            bucket = buckets[p["s"]]
            cap = args.per_scene
            # 蓄水池采样，保证大文件上均匀取到各类诗
            if len(bucket) < cap:
                bucket.append(p)
            else:
                j = rng.randrange(seen_count.get(p["s"], len(bucket)))
                if j < cap:
                    bucket[j] = p
            seen_count[p["s"]] = seen_count.get(p["s"], 0) + 1
            if total % 10000 == 0:
                print(f"[import] 已扫描 {total} 条，候选 {kept} 条", file=sys.stderr)
    entries = []
    for s in SCENE_ORDER:
        bucket = buckets[s]
        bucket.sort(key=lambda p: (-quality_score(p), rng.random()))
        entries.extend(bucket)
    rng.shuffle(entries)
    if args.llm_endpoint:
        n = llm_enrich(entries, args.llm_endpoint, args.llm_model, args.llm_key_env, args.llm_limit)
        print(f"[import] LLM 补标签 {n} 首", file=sys.stderr)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "source": "byj233/ChinesePoetryLibrary",
        "generatedAt": time.strftime("%Y-%m-%d"),
        "count": len(entries),
        "scenes": {s: sum(1 for e in entries if e["s"] == s) for s in SCENE_ORDER},
    }
    out.write_text(json.dumps({"meta": meta, "poems": entries}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[import] 扫描 {total} 条，有效去重 {kept} 条，输出 {len(entries)} 条 -> {out} ({out.stat().st_size/1024:.0f} KB)")
    print("[import] 场景分布：" + "，".join(f"{SCENE_LABELS[s]} {meta['scenes'][s]}" for s in SCENE_ORDER))


if __name__ == "__main__":
    main()