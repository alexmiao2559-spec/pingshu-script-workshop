from __future__ import annotations

import json
import re
import textwrap
from dataclasses import asdict, dataclass
from typing import Callable

import httpx

from app.text_processing import Chunk


ProgressCallback = Callable[[int, int, str], None]


@dataclass(frozen=True)
class PingshuOptions:
    mode: str = "none"
    audience: str = "亲子启蒙"
    duration_minutes: int = 8
    language_style: str = "现代口语评书"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout: float = 120.0


@dataclass(frozen=True)
class PingshuSegment:
    index: int
    chapter_title: str
    source_chars: int
    script: str
    method: str

    def to_dict(self) -> dict:
        return asdict(self)


def normalize_mode(mode: str) -> str:
    if mode in {"none", "rule", "llm"}:
        return mode
    return "none"


def adapt_chunks_to_pingshu(
    chunks: list[Chunk],
    options: PingshuOptions,
    progress: ProgressCallback | None = None,
) -> tuple[str, list[PingshuSegment]]:
    mode = normalize_mode(options.mode)
    if mode == "none":
        text = "\n\n".join(chunk.text.strip() for chunk in chunks if chunk.text.strip())
        return text, []
    if not chunks:
        return "", []

    segments: list[PingshuSegment] = []
    for offset, chunk in enumerate(chunks, start=1):
        if progress:
            progress(offset, len(chunks), f"正在改写第 {offset}/{len(chunks)} 段为评书稿")
        segments.append(rewrite_chunk_to_pingshu(chunk, options, offset, len(chunks)))

    markdown = segments_to_markdown(segments, options)
    return markdown, segments


def rewrite_chunk_to_pingshu(chunk: Chunk, options: PingshuOptions, index: int, total: int) -> PingshuSegment:
    mode = normalize_mode(options.mode)
    if mode == "llm":
        script = _rewrite_with_llm(chunk, options, index, total)
    elif mode == "rule":
        script = _rewrite_with_rules(chunk, options, index, total)
    else:
        script = chunk.text
    return PingshuSegment(
        index=index,
        chapter_title=chunk.chapter_title,
        source_chars=len(chunk.text),
        script=script.strip(),
        method=mode,
    )


def build_llm_prompt(chunk: Chunk, options: PingshuOptions, index: int, total: int) -> list[dict[str, str]]:
    system = textwrap.dedent(
        """
        你是中文评书脚本改编师。任务是把书面小说片段改成可直接口播的评书词。
        核心目标：把原文当骨架，把故事“说出来”，让听众觉得像有人在讲故事，而不是在念书。

        必须遵守：
        1. 用短句，不要长句。
        2. 用聊天腔，不要朗诵腔、作文腔。
        3. 重要画面前要停顿。
        4. 转折前要停顿。
        5. 包袱、悬念、惊讶前要停顿。
        6. 要有说书人的点评。
        7. 要有钩子，让人想继续听。
        8. 不要硬模仿名家嗓音、沙哑声、鼻音或老派腔。
        9. 不要乱改剧情，不要增加改变故事走向的新事件。
        10. 人物说话可以稍微区分，但不要演得过头。
        11. 严禁添加原文没有的人物、物件、地点、组织、背景、设定、因果和历史。
        12. 原文短，改写稿也要短；不要把一个小片段扩写成新故事。
        13. 可以补充说书人的判断、停顿和点评，但点评必须围绕原文已经发生的事。
        14. 改写稿长度一般不要超过原文的 2 倍；原文不足 200 字时，改写稿不要超过 400 字。

        只允许使用下面这些语音标记：
        - [慢]：下一小段慢一点，适合悬念、秘密、重要发现、神秘画面、关键转折。
        - [快]：下一小段快一点，适合动作、追逐、慌乱、连续事件、突然变化。
        - [低声]：下一小段压低声音，适合秘密、害怕、悄悄话、神秘感、紧张气氛。
        - [停顿]：这里需要明显停顿，不要读出“停顿”两个字。
        - /：一句话中间的小停顿。
        - ——：拉开、强调、转折前停顿。
        - ……：悬念停顿，比 / 更长。

        标记使用规则：
        1. [慢]、[快]、[低声]、[停顿] 必须单独占一行。
        2. 不要写成：[慢]哈利推开门。
        3. 要写成：
        [慢]
        哈利推开门。
        4. 一个标记只控制它后面的一小段，直到遇到下一个标记。
        5. 不要连续堆很多标记。通常一小段只用一个。
        6. 不确定时优先用 [慢] 和 [停顿]，少用 [快]。
        7. [低声] 不要滥用，只用于秘密、紧张、神秘。
        8. 不要使用其他标记，比如 [悲伤]、[兴奋]、[大声]、[怒]、[笑]。
        9. 不要写 SSML，不要写 XML，不要写 Markdown。
        10. 不要写 [醒木]、锣鼓声、音效说明或舞台说明。

        尽量使用这些评书句式，但不要机械堆砌：
        “要说……”
        “这一下不要紧……”
        “偏偏就在这个时候……”
        “您猜怎么着？”
        “这事儿，后头可有麻烦。”
        “这口气先别松。”
        “咱们往下说。”
        “可他不知道……”
        “换了旁人，恐怕早就……可他偏偏……”

        输出要求：
        只输出改写后的评书稿。
        不要解释。
        不要写分析。
        不要写标题。
        不要使用 Markdown。
        不要写“以下是改写稿”。
        如果你支持 /no_think，请使用 /no_think，不要输出思考过程。
        """
    ).strip()

    user = textwrap.dedent(
        f"""
        改写设置：
        - 听众：{options.audience}
        - 单回目标时长：约 {options.duration_minutes} 分钟
        - 语言风格：{options.language_style}
        - 当前位置：第 {index}/{total} 段
        - 章节：{chunk.chapter_title}

        原文片段：
        {chunk.text.strip()}

        /no_think
        """
    ).strip()
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _rewrite_with_llm(chunk: Chunk, options: PingshuOptions, index: int, total: int) -> str:
    if not options.llm_api_key.strip():
        raise RuntimeError("评书 LLM 模式需要在 .env 配置 PINGSHU_LLM_API_KEY。")
    if not options.llm_model.strip():
        raise RuntimeError("评书 LLM 模式需要在 .env 配置 PINGSHU_LLM_MODEL。")
    base_url = (options.llm_base_url or "https://api.openai.com/v1").rstrip("/")
    payload = {
        "model": options.llm_model,
        "messages": build_llm_prompt(chunk, options, index, total),
        "temperature": 0.35,
    }
    headers = {
        "Authorization": f"Bearer {options.llm_api_key}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=options.llm_timeout) as client:
        response = client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
    if response.status_code >= 400:
        raise RuntimeError(f"评书 LLM 改写失败：HTTP {response.status_code} {response.text[:500]}")
    data = response.json()
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"评书 LLM 返回格式异常：{json.dumps(data, ensure_ascii=False)[:500]}") from exc
    return _clean_llm_script(str(content))


def _rewrite_with_rules(chunk: Chunk, options: PingshuOptions, index: int, total: int) -> str:
    source = _compact_source(chunk.text)
    sentences = _split_sentences(source)
    if not sentences:
        return ""

    opening = _opening_line(options, index, chunk.chapter_title)
    body: list[str] = [opening]

    for sentence_index, sentence in enumerate(sentences, start=1):
        rewritten = _oralize_sentence(sentence)
        if not rewritten:
            continue
        if sentence_index == 1:
            body.append(_add_first_turn(rewritten))
            continue
        if _looks_like_dialogue(sentence):
            body.append(_dialogue_marker(sentence, rewritten))
        elif _is_action_sentence(sentence):
            body.append(_pace_marker(sentence_index, rewritten))
        elif _is_suspense_sentence(sentence):
            body.append(f"[慢]\n{rewritten}\n这口气先别松。")
        elif sentence_index % 5 == 0:
            body.append(f"[慢]\n您猜怎么着？\n诸位，这里头有个关节 / 得听明白了。\n{rewritten}")
        else:
            body.append(rewritten)

    body.insert(min(3, len(body)), _audience_comment(options))
    body.append(_closing_hook(index, total))
    return "\n".join(line for line in body if line.strip())


def segments_to_markdown(segments: list[PingshuSegment], options: PingshuOptions) -> str:
    lines = [
        "# 评书改写稿",
        "",
        f"- 听众：{options.audience}",
        f"- 目标时长：约 {options.duration_minutes} 分钟/回",
        f"- 语言风格：{options.language_style}",
        f"- 改写方式：{'LLM 精修' if normalize_mode(options.mode) == 'llm' else '本地规则骨架'}",
        "",
        "说明：公开发布、演出或商用前，请确认原作、改编稿和声音素材均已取得相应授权。",
        "",
    ]
    for segment in segments:
        lines.extend(
            [
                f"## 第 {segment.index} 段：{segment.chapter_title}",
                "",
                segment.script.strip(),
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def _clean_llm_script(content: str) -> str:
    content = content.strip()
    content = re.sub(r"^```(?:markdown|text)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    content = re.sub(r"^#+\s*.*(?:\r?\n)+", "", content)
    content = re.sub(r"^(以下是|下面是).{0,20}(评书稿|改写稿)[：:]\s*", "", content)
    content = re.sub(r"(?m)^\s*[（(].{0,12}(锣鼓|音效|醒木|拍案|背景音).{0,20}[）)]\s*$", "", content)
    content = re.sub(r"\[(?!慢\]|快\]|低声\]|停顿\])[^]\r\n]{1,12}\]", "", content)
    content = re.sub(r"\s*(\[(?:慢|快|低声|停顿)\])\s*", r"\n\1\n", content)
    content = re.sub(r"\n{3,}", "\n\n", content)
    return content.strip()


def _compact_source(text: str) -> str:
    text = re.sub(r"\s*\n+\s*", " ", text.strip())
    text = re.sub(r"\s{2,}", " ", text)
    return text


def _split_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    current: list[str] = []
    quote_depth = 0
    opening_quotes = {"“", "『", "「", "《"}
    closing_quotes = {"”", "』", "」", "》"}
    sentence_marks = {"。", "！", "？", "!", "?", "；", ";"}

    for char in text:
        current.append(char)
        if char in opening_quotes:
            quote_depth += 1
        elif char in closing_quotes:
            quote_depth = max(0, quote_depth - 1)
            previous = current[-2] if len(current) >= 2 else ""
            if quote_depth == 0 and previous in sentence_marks:
                sentences.append("".join(current).strip())
                current = []
        elif char in sentence_marks and quote_depth == 0:
            sentences.append("".join(current).strip())
            current = []

    if current:
        sentences.append("".join(current).strip())
    return [sentence for sentence in sentences if sentence and re.search(r"[\w\u4e00-\u9fff]", sentence)]


def _oralize_sentence(sentence: str) -> str:
    sentence = sentence.strip()
    if not sentence:
        return ""
    sentence = sentence.replace("然而", "可").replace("因此", "所以")
    sentence = sentence.replace("于是", "这一下").replace("随后", "跟着")
    sentence = sentence.replace("忽然", "偏偏就在这个时候")
    sentence = sentence.replace("非常", "真").replace("十分", "真")
    sentence = sentence.replace("开始", "这就")
    if _looks_like_dialogue(sentence):
        return sentence
    sentence = re.sub(r"[；;]", "。\n", sentence)
    sentence = re.sub(r"，(?=[^”]{8,})", "，\n", sentence, count=1)
    if sentence[-1:] in {"。", "！", "？", "!", "?", "”", "』", "」"}:
        return sentence
    if len(sentence) <= 18:
        return f"{sentence}。"
    return f"{sentence}。\n这话听着简单 / 里头可有事。"


def _opening_line(options: PingshuOptions, index: int, chapter_title: str) -> str:
    if index == 1:
        if "亲子" in options.audience:
            return f"小朋友们 / 咱们这回书，说的是一段要紧事。"
        return f"列位 / 咱们这回书，先从一段要紧事说起。"
    return "书接上文 / 咱们接着说。"


def _add_first_turn(sentence: str) -> str:
    return f"[慢]\n一开场，先把眼前这件事摆明白——\n{sentence}"


def _audience_comment(options: PingshuOptions) -> str:
    if "亲子" in options.audience:
        return "要说这事儿 / 小孩子听着也明白：胆子是一回事，能不能想清楚，又是另一回事。"
    if "书馆" in options.audience:
        return "要说听书听理 / 热闹在外头，关节在里头。"
    return "要说评书最怕平。人一平 / 事就散；事一散，味儿就没了。"


def _pace_marker(sentence_index: int, sentence: str) -> str:
    if sentence_index % 3 == 0:
        return f"[快]\n{sentence}"
    return f"[慢]\n{sentence}\n[停顿]"


def _closing_hook(index: int, total: int) -> str:
    if index < total:
        return "[停顿]\n这一下不要紧……\n这事儿，后头可有麻烦。\n这口气先别松 / 咱们往下说。"
    return "[停顿]\n这段书说到这儿 / 先把口封住。\n人和事都落了地，可余味还在。"


def _looks_like_dialogue(sentence: str) -> bool:
    return any(mark in sentence for mark in "“”\"：:")


def _is_action_sentence(sentence: str) -> bool:
    action_words = ["走", "跑", "推", "拉", "拿", "看", "听", "喊", "叫", "冲", "转身", "进", "出", "打开", "关上"]
    return any(word in sentence for word in action_words)


def _is_suspense_sentence(sentence: str) -> bool:
    suspense_words = ["突然", "忽然", "黑暗", "秘密", "神秘", "害怕", "紧张", "发现", "看见", "听见", "不知道", "奇怪", "危险"]
    return any(word in sentence for word in suspense_words) or "？" in sentence or "?" in sentence


def _is_quiet_sentence(sentence: str) -> bool:
    quiet_words = ["小声", "低声", "悄悄", "秘密", "害怕", "紧张", "屏住呼吸"]
    return any(word in sentence for word in quiet_words)


def _dialogue_marker(source: str, rewritten: str) -> str:
    if _is_quiet_sentence(source):
        return f"[低声]\n{rewritten}"
    if _is_suspense_sentence(source):
        return f"[慢]\n{rewritten}"
    return rewritten
