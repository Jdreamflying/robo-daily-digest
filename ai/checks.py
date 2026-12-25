"""Cheap checks on a finished draft: are its numbers in the source, and does it read like filler?"""
import re

UNITS = {
    "万亿": 1e12, "十亿": 1e9, "亿": 1e8, "千万": 1e7, "百万": 1e6, "万": 1e4, "千": 1e3,
    "trillion": 1e12, "billion": 1e9, "bn": 1e9, "million": 1e6, "thousand": 1e3,
    "t": 1e12, "b": 1e9, "m": 1e6, "k": 1e3,
}
UNIT = "|".join(sorted(UNITS, key=len, reverse=True))
NUMBER = re.compile(
    rf"(?<![\w.])(?P<value>\d[\d,]*(?:\.\d+)?)(?:\s*(?P<zh>万亿|十亿|亿|千万|百万|万|千)|[\s-]?(?P<en>{UNIT})(?![A-Za-z]))?", re.I,
)
NAME_BEFORE = re.compile(r"[A-Za-z][\w.]*[-\s]?$")
LOOSE_BEFORE = re.compile(r"(?:约|近|超过?|将近|大约|接近|不到|至少|about|nearly|over|than|almost|around|roughly|some)\s*$", re.I)
LOOSE_AFTER = re.compile(r"^\s*(?:多|余|来|左右|上下)")
DATE_AFTER = re.compile(r"^\s*(?:年|月|日|号|点|时|分(?!之)|世纪|代)")
FILLER = re.compile(
    r"值得注意的是|总的来说|综上所述|标志着|里程碑|赋能|引发(?:了)?(?:广泛|业内)?关注|有望|未来可期|"
    r"(?:材料|报道|论文|原文|摘要)(?:中)?(?:并?未|没有)(?:说明|给出|提到|提及|披露|交代)|"
    r"提供了(?:新的?)?思路|显著提升|不仅.{1,30}(?:更|还)|不是.{1,30}而是"
)


MIN_BODY, MAX_BODY, MAX_LEDE, MAX_SENTENCE, MAX_FIGURES = 200, 540, 80, 72, 9


def values(text):
    """Every reading of every number, so 600K, 600,000 and 60 万 compare equal."""
    found = set()
    for match in NUMBER.finditer(re.sub(r"(?<=\d)[  ](?=\d{3}\b)", "", text)):
        number = float(match["value"].replace(",", ""))
        unit = (match["zh"] or match["en"] or "").lower()
        found.add(number)
        if unit:
            found.add(number * UNITS[unit])
        if 0 < number < 1:
            found.add(number * 100)
    # Digits glued to letters still count as evidence, for example "v4.1" or "88x".
    found.update(float(raw) for raw in re.findall(r"\d+(?:\.\d+)?", text))
    return found


def unsupported_numbers(text, source):
    known = values(source)
    missing = []
    for match in NUMBER.finditer(text):
        before, after = text[:match.start()], text[match.end():]
        number = float(match["value"].replace(",", ""))
        unit = (match["zh"] or match["en"] or "").lower()
        if (number <= 10 and number.is_integer() and not unit) or DATE_AFTER.match(after):
            continue
        if NAME_BEFORE.search(before) and not unit and not after.lstrip().startswith("%"):
            continue
        target = number * UNITS.get(unit, 1)
        slack = 0.08 if LOOSE_BEFORE.search(before) or LOOSE_AFTER.match(after) else 0.006
        if not any(abs(candidate - target) <= slack * max(target, 1e-9) for candidate in known):
            missing.append(match[0].strip())
    return list(dict.fromkeys(missing))


def body(locale):
    return "\n".join([locale["title"], locale["lede"], locale["summary"], *locale.get("analysis", []),
                      locale.get("debate", ""), locale.get("caveat", "")])


def problems(article, source):
    """Return plain-language revision notes for the writer; empty means the draft passes."""
    notes = []
    zh, en = article["i18n"]["zh"], article["i18n"]["en"]
    numbers = list(dict.fromkeys(unsupported_numbers(body(zh), source) + unsupported_numbers(body(en), source)))
    if numbers:
        notes.append(f"这些数字在材料里找不到，改成材料里的原数或删掉：{'、'.join(numbers)}")
    filler = list(dict.fromkeys(match[0] for match in FILLER.finditer(body(zh))))
    if filler:
        notes.append(f"去掉这些套话，换成具体事实：{'、'.join(filler)}")
    doubled = list(dict.fromkeys(re.findall(r"被被|(?<!目)的的|(?<!不)了了|是是(?!非)|和和", body(zh))))
    if doubled:
        notes.append(f"有叠字：{'、'.join(doubled)}")
    text = "".join(zh.get("analysis", []))
    if len(text) > MAX_BODY:
        notes.append(f"中文正文 {len(text)} 字，太长。删掉次要的实验和模块，压到 420 字以内，保留最具体的那个细节")
    if text and len(text) < MIN_BODY and len(source) > 4000:
        notes.append(f"中文正文只有 {len(text)} 字，读者看不明白来龙去脉。把关键人物是谁、事情怎么发展补回来，写到 280 字左右")
    if len(zh.get("lede", "")) > MAX_LEDE:
        notes.append(f"lede 有 {len(zh['lede'])} 字，压到 60 字以内，只留最抓人的一点")
    crowded = [sentence for sentence in re.split(r"[。！？\n]", body(zh)) if len(sentence) > MAX_SENTENCE]
    if len(crowded) > 1:
        listed = "；".join(f"「{sentence[:24]}…」" for sentence in crowded[:5])
        notes.append(f"这些句子塞了太多意思，拆成短句，或者删掉其中不影响理解的部分：{listed}")
    figures = [match for match in NUMBER.finditer(text) if len(match["value"]) > 1]
    if len(figures) > MAX_FIGURES:
        notes.append(f"正文有 {len(figures)} 个数字，读者记不住。只留最能说明问题的四五个")
    return notes
