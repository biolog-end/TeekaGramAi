"""Обнаружение утечки внутренних рассуждений (chain-of-thought) и промпта в ответе модели.

Иногда думающая модель (особенно при высокой температуре, например 1.5–2.0 с включённым
thinking) ломает границу скрытого канала размышлений и отдаёт внутренний монолог прямо в
видимый текст ответа. Этот модуль ловит такие ответы до того, как они попадут в Telegram.

Правила намеренно строгие, чтобы не задевать обычные реплики персонажей (в том числе
англоязычных): одиночные срабатывания разрешены только для однозначно служебных маркеров
(теги <thought>, заголовки «Thinking Process:», синтаксис шаблонов команд бота вроде
`{split}` в бэктиках или `react(ID)`), а для косвенных признаков рассуждений требуется
совпадение минимум двух независимых категорий.
"""

import re

# 1. Однозначные маркеры утечки (достаточно одного совпадения).

_XML_THOUGHT_RE = re.compile(
    r'</?(?:thought|thinking|think|reasoning|scratchpad|internal_monologue)\b[^>]{0,80}>',
    re.IGNORECASE,
)

_THOUGHT_HEADER_RE = re.compile(
    r'(?im)^[ \t]*(?:\*{1,2}|#{1,4}[ \t]+)?'
    r'(?:thinking process|thought process|internal monologue|chain of thought|'
    r'reasoning process|step-by-step reasoning)[ \t]*\*{0,2}[ \t]*:'
)

# В живом ответе {split} пишется голым разделителем, никогда в бэктиках или кавычках.
_QUOTED_SPLIT_RE = re.compile(r'([`"\'])\{split\}\1')

# Команды протокола бота, оформленные как markdown-код (например `answer(ID)`, `react(...)`).
_BACKTICK_PROTOCOL_RE = re.compile(
    r'`(?:react|answer|sticker|image|voice)\s*\([^`\n]{0,80}`',
    re.IGNORECASE,
)

# Шаблоны-заглушки команд вместо реальных числовых ID / кодовых имён.
_PLACEHOLDER_PROTOCOL_RE = re.compile(
    r'(?i)(?:'
    r'react\s*\(\s*(?:id|\.\.\.|…|msg_?id|message_?id|номер)\s*\)'
    r'|answer\s*(?:\[[^\]\n]{0,80}\])?\s*(?:<[^>\n]{0,80}>)?\s*\(\s*(?:id|\.\.\.|…|msg_?id|message_?id|номер)\s*\)'
    r'|(?:sticker|image)\s*\(\s*(?:\.\.\.|…|codename|кодовое_имя)\s*\)'
    r'|voice\s*\(\s*(?:\.\.\.|…|текст сообщения|your text)\s*\)'
    r')'
)

# 2. Косвенные признаки рассуждений (нужно >= 2 разных категорий).

_META_PLANNING_RE = re.compile(
    r'(?im)^[ \t]*(?:[-*•][ \t]+)?(?:\*{0,2})(?:'
    r"let'?s[ \t]+(?:check|review|look at|analyze|re-?read)[ \t]+(?:the[ \t]+)?"
    r'(?:rules?|constraints?|prompt|instructions?|latest messages?|messages?|context|history|tone|style|react|emoji)\b'
    r"|let'?s[ \t]+(?:draft|craft|make sure we don'?t|keep it fresh|reply to)\b"
    r'|now[ \t]+(?:we|i)[ \t]+need[ \t]+to[ \t]+(?:reply|respond|answer)\b'
    r'|we[ \t]+already[ \t]+reacted[ \t]+to[ \t]+\d+'
    r'|(?:rules and constraints|constraints and rules|key rules|response plan|'
    r'draft(?:ing)?(?: response| reply)?|final (?:response|reply|answer|message|draft))[ \t]*\*{0,2}[ \t]*:'
    r'|(?:проверим правила|давай проверим правила|разбор (?:сообщений|правил|контекста)|'
    r'анализ (?:запроса|контекста|сообщений)|черновик ответа|финальный ответ|план ответа|ограничения стиля)\b'
    r')'
)

_PROMPT_REFERENCE_RE = re.compile(
    r'(?i)(?:'
    r'\bthe (?:system )?prompt says\b'
    r'|\baccording to the (?:system )?prompt\b'
    r'|\bsystem (?:prompt|instruction)s?\b'
    r'|\b(?:character|persona) (?:rules|constraints|instructions|prompt)\b'
    r'|\b(?:rules and constraints|constraints and rules)\b'
    r'|\b(?:системный промпт|системная инструкция|в промпте сказано|по инструкции промпта|правила персонажа)\b'
    r')'
)

# Список реплик из чата с сырыми Telegram ID в скобках: `- User (121395): "..."`.
_MESSAGE_ID_ROSTER_RE = re.compile(
    r'(?m)^[ \t]*[-*•][ \t]+.{1,80}\((?:ID:[ \t]*)?\d{4,10}\)[ \t]*:'
)

_RULE_BULLET_RE = re.compile(
    r'(?im)^[ \t]*[-*•][ \t]+(?:'
    r'no (?:intro words?|colons?|semicolons?|dashes?|emojis?)\b'
    r'|avoid repeating\b'
    r'|never (?:start|use)\b'
    r'|emojis? only\b'
    r'|quotes? only\b'
    r'|use (?:`[^`\n]+`|react|answer|sticker|\{split\})\b'
    r'|не используй\b'
    r'|избегай повторений\b'
    r'|без вводных слов\b'
    r'|только эмодзи\b'
    r')'
)

_QUOTED_SNIPPET_RE = re.compile(r'"([^"\n]{18,160})"|«([^»\n]{18,160})»')


def _normalize(value: str) -> str:
    return re.sub(r'\s+', ' ', (value or '').casefold().replace('ё', 'е')).strip()


def _prompt_rules_section(system_prompt: str) -> str:
    """Часть системного промпта с личностью/правилами без стенограммы текущего чата."""
    if not system_prompt:
        return ''
    cut = system_prompt.find('### Сейчас:')
    head = system_prompt[:cut] if cut != -1 else system_prompt
    return _normalize(head)


def _has_prompt_echo(text: str, system_prompt: str) -> bool:
    """Ответ цитирует в кавычках длинный фрагмент правил из системного промпта."""
    rules = _prompt_rules_section(system_prompt)
    if len(rules) < 20:
        return False
    for match in _QUOTED_SNIPPET_RE.finditer(text):
        snippet = _normalize(match.group(1) or match.group(2) or '')
        if len(snippet) >= 18 and snippet in rules:
            return True
    return False


def detect_thought_leak(text: str, system_prompt: str = '') -> str | None:
    """Возвращает короткое описание причины утечки рассуждений, либо None для обычного ответа."""
    if not text or not isinstance(text, str):
        return None

    if _XML_THOUGHT_RE.search(text):
        return 'теги рассуждений (<thought>/<thinking>)'
    if _THOUGHT_HEADER_RE.search(text):
        return 'заголовок рассуждений (Thinking Process)'
    if _QUOTED_SPLIT_RE.search(text):
        return 'служебная команда {split} в кавычках/бэктиках'
    if _BACKTICK_PROTOCOL_RE.search(text):
        return 'команды протокола бота в markdown-разметке'
    if _PLACEHOLDER_PROTOCOL_RE.search(text):
        return 'шаблоны команд протокола (ID/codename/...)'

    signals = []
    if _META_PLANNING_RE.search(text):
        signals.append('мета-планирование ответа')
    if _PROMPT_REFERENCE_RE.search(text):
        signals.append('упоминание промпта/правил')
    if _MESSAGE_ID_ROSTER_RE.search(text):
        signals.append('разбор сообщений с ID')
    if len(_RULE_BULLET_RE.findall(text)) >= 2:
        signals.append('список ограничений стиля')
    if system_prompt and _has_prompt_echo(text, system_prompt):
        signals.append('цитирование системного промпта')

    if len(signals) >= 2:
        return ' + '.join(signals[:3])
    return None
