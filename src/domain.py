"""Editable routing profiles use these same task categories."""
import re

KEYS = ("编程", "推理", "写作", "研究", "长文档", "通用")
_PATTERNS = [
    r"代码|编程|调试|编译|重构|报错|脚本|函数|程序|算法|单元测试|\b(?:debug|fix|code|coding|implement|refactor|function|python|javascript|typescript|sql|stacktrace|compiler|bug)\b",
    r"推理|证明|概率|数学|方程|逻辑|求解|推导|算式|计算|\b(?:prove|proof|reasoning|logic|equation|theorem|probability|calculate|compute|derive)\b|\d\s*[+×÷]\s*\d",
    r"写作|文案|润色|写一|改写|翻译|语气|草拟|起草|邮件|故事|文章|介绍|简介|描述|口号|标语|标题|[一两几三]句话|一段话|\b(?:draft|rewrite|translate|write|story|email|copywriting|polish|introduce|describe|slogan|tagline)\b",
    r"研究|检索|查找资料|调研|调查|查证|文献|搜集|来源|引用|\b(?:research|search|literature|investigate|sources|citations|survey)\b",
    r"长文档|长文|整份|大段|全文|多份|逐章|总结文档|长篇|\b(?:transcript|long[- ]form|chapters|summarize (?:this |the )?document)\b",
]
_PATTERNS = tuple(re.compile(s, re.I) for s in _PATTERNS)


def detect(prompt: str) -> str:
    """Infer a routing hint. The caller can always select a different category."""
    # Long pasted documents often carry the actual request at either end. Keep typing
    # and re-ranking responsive while the dispatch path retains the entire original.
    sample = prompt if len(prompt) <= 20000 else prompt[:12000] + "\n" + prompt[-8000:]
    scores = [len(p.findall(sample)) for p in _PATTERNS]
    if any(scores):
        return KEYS[scores.index(max(scores))]
    return "长文档" if len(prompt) >= 8000 else "通用"
