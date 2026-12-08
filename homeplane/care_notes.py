"""从聊天文本提取可陈述的照护记录，保留消息时间和原句。"""

import re


CLOCK = re.compile(r"^(?:[「【\[])?((?:[01]?\d|2[0-3])[:：][0-5]\d)(?:[」】\]])?\s*")
COMPLETED = re.compile(r"^(?:刚刚|刚才|刚|已经|已)\s*")
FEED = re.compile(r"^(?:喂(?:了)?奶|喝(?:了)?奶|配方奶|瓶喂|母乳|奶)\s*([0-9]{1,3})\s*(?:ml|毫升)\s*(?:了)?[。！!]?\s*$",
                  re.I)
NAPPY = re.compile(r"^(?:更换(?:了)?|换(?:了)?)(?:一片)?(?:尿不湿|纸尿裤|尿布|尿片)\s*(?:成功|了)?[。！!]?\s*$")
COMFORT = re.compile(r"^(?:安抚(?:了)?|(?:抱)?哄睡(?:了)?|哄睡着(?:了)?|安抚后睡着(?:了)?)[。！!]?\s*$")


def care_message_lines(message):
    for original in message.splitlines():
        line = original.strip()
        if not line:
            continue
        timestamp = CLOCK.match(line)
        rest = line[timestamp.end():].lstrip(" 　-·：:") if timestamp else line
        done = COMPLETED.match(rest)
        if done:
            rest = rest[done.end():]
        feeding = FEED.fullmatch(rest)
        if feeding:
            yield dict(kind="feeding", line=line, amount_ml=int(feeding[1]))
        elif timestamp or done or "了" in rest:
            if NAPPY.fullmatch(rest):
                yield dict(kind="diaper_change", line=line)
            elif COMFORT.fullmatch(rest):
                yield dict(kind="soothing", line=line)
