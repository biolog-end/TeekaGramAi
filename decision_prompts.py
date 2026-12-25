"""Настройки Gemini Decision по умолчанию: вопросы и подписи вариантов.

Маркеры `{name}` (персонаж), `{chat_name}` (чат или собеседник), `{peer}` (кто звонит)
`{part}` (номер части ответа) и `{duration}` (когда вернётся) подставляет `decision_gate._format`,
`{packs}` (наборы стикеров персонажа) - `settings_manager.generate_sticker_prompt`.
`decision_context_messages` = -1 - столько же сообщений, сколько получает основная модель.
"""

DEFAULT_GROUP_PROMPT = (
    '{name} - участник группового чата «{chat_name}». {name} - живой человек и не обязан '
    'отвечать на каждое сообщение. Прочитав последние сообщения, что {name} сделает сейчас?'
)
DEFAULT_DM_PROMPT = (
    '{name} переписывается в личке с {chat_name}. {name} - живой человек. '
    'Прочитав последние сообщения, что {name} сделает сейчас?'
)
DEFAULT_LABELS = {
    'reply': 'ответит сообщением',
    'react': 'только поставит реакцию, ничего не написав',
    'ignore': 'прочитает и промолчит',
    'leave': 'выйдет из сети и вернётся позже',
    'quit': 'уйдёт из этого разговора насовсем',
}
DEFAULT_REACT_PROMPT = 'Какую реакцию {name} поставит на последнее сообщение?'
# Системная приписка основной модели, когда реакцию ставит она (decision_react_by = model).
DEFAULT_REACT_MODEL_PROMPT = (
    'Сейчас {name} ничего не пишет в чат, а только ставит реакции. Ответь только командами '
    'react(id)[эмодзи], каждую с новой строки: на одно или несколько сообщений переписки, на '
    'которые {name} отреагировал(а) бы. Любой другой текст не будет отправлен.'
)
DEFAULT_LEAVE_PROMPT = '{name} выходит из сети. Через сколько {name} вернётся в этот чат?'
DEFAULT_LEAVE_MINUTES = '5, 15, 30, 60, 180, 480'
# Задание основной модели перед уходом: прощание уходит в чат, потом персонаж уходит.
DEFAULT_LEAVE_FAREWELL_PROMPT = (
    '{name} решает отойти от чата и вернуться {duration}. Напиши от лица {name} одно короткое '
    'сообщение в чат: что отходишь и почему. Причину придумай сам(а) - обычную, жизненную, '
    'подходящую {name} и этому разговору.'
)
DEFAULT_QUIT_FAREWELL_PROMPT = (
    '{name} решает уйти из этого разговора. Напиши от лица {name} одно короткое прощальное '
    'сообщение в чат: что уходишь и почему. Причину придумай сам(а) - обычную, жизненную, '
    'подходящую {name} и этому разговору.'
)
DEFAULT_PACE_PROMPT = 'В каком темпе {name} сейчас переписывается: как быстро печатает и отвечает?'
DEFAULT_STALE_PROMPT = (
    'Ответ {name} в самом конце всё ещё уместен после сообщений, которые пришли, пока он писался?'
)
DEFAULT_LEAK_PROMPT = 'Что такое часть {part} - текст, который {name} собирается отправить в чат?'
# Основной модели вместо списка стикеров: выбирает стикер Decision.
DEFAULT_STICKER_PACKS_PROMPT = (
    'Чтобы прислать стикер, напиши sticker() - подходящий подберётся сам, или '
    'sticker(имя_набора) - подберётся из этого набора. Конкретный стикер ты не выбираешь. '
    'Присылай стикеры, когда они к месту, а не в каждом ответе.\n\n'
    'Наборы стикеров:\n{packs}'
)
DEFAULT_STICKER_FIT_PROMPT = 'Уместен ли сейчас стикер от {name} вместе с этим ответом?'
DEFAULT_STICKER_PROMPT = 'Какой стикер {name} пришлёт вместе с этим ответом?'
# Поле персонажа memory_write_decision_prompt, а не настройка чата.
DEFAULT_MEMORY_WRITE_PROMPT = 'Стоит ли {name} записать что-то из этой переписки в долгую память?'
DEFAULT_CALL_PROMPT = '{peer} звонит {name}. Возьмёт ли {name} трубку прямо сейчас?'

DECISION_DEFAULTS = {
    # Пусто - модель по умолчанию из каталога (gemini_budget.DEFAULT_DECISION_MODEL).
    'decision_model': '',
    # chance - вероятность ответа модели становится шансом; top - самый вероятный вариант.
    'decision_mode': 'top',
    'decision_context_messages': -1,
    'decision_include_personality': True,
    'decision_gate_group': False,
    'decision_gate_dm': False,
    'decision_group_prompt': DEFAULT_GROUP_PROMPT,
    'decision_dm_prompt': DEFAULT_DM_PROMPT,
    'decision_allow_react': True,
    'decision_allow_ignore': True,
    'decision_allow_leave': True,
    'decision_allow_quit': False,
    # Уход (leave/quit) - только когда он самый вероятный, даже в режиме chance.
    'decision_leave_top_only': False,
    # После «промолчать» чат не читается случайное число секунд из диапазона; 0 и 0 - сразу.
    'decision_ignore_pause_s_min': 0,
    'decision_ignore_pause_s_max': 0,
    **{f'decision_label_{key}': label for key, label in DEFAULT_LABELS.items()},
    # decision - эмодзи выбирает Decision, реакция на последнее входящее;
    # model - основная модель ставит реакции сама, по decision_react_model_prompt.
    'decision_react_by': 'decision',
    'decision_react_prompt': DEFAULT_REACT_PROMPT,
    'decision_react_model_prompt': DEFAULT_REACT_MODEL_PROMPT,
    'decision_leave_prompt': DEFAULT_LEAVE_PROMPT,
    'decision_leave_minutes': DEFAULT_LEAVE_MINUTES,
    'decision_leave_offline': True,
    # Пусто - уход молча.
    'decision_leave_farewell_prompt': DEFAULT_LEAVE_FAREWELL_PROMPT,
    'decision_quit_farewell_prompt': DEFAULT_QUIT_FAREWELL_PROMPT,
    'decision_pace_enabled': False,
    'decision_pace_prompt': DEFAULT_PACE_PROMPT,
    # Множитель задержек на краях шкалы темпа: «очень неторопливо» и «очень быстро».
    'decision_pace_slowest': 1.8,
    'decision_pace_fastest': 0.55,
    'decision_stale_check': False,
    'decision_split_check': False,
    'decision_stale_prompt': DEFAULT_STALE_PROMPT,
    'decision_leak_check': False,
    'decision_leak_prompt': DEFAULT_LEAK_PROMPT,
    # Основная модель просит стикер (sticker() или sticker(набор)), какой именно - решает Decision.
    'decision_sticker_pick': False,
    'decision_sticker_packs_prompt': DEFAULT_STICKER_PACKS_PROMPT,
    # Пусто - без проверки, стикер уходит всегда.
    'decision_sticker_fit_prompt': DEFAULT_STICKER_FIT_PROMPT,
    'decision_sticker_prompt': DEFAULT_STICKER_PROMPT,
    'decision_call_check': False,
    'decision_call_prompt': DEFAULT_CALL_PROMPT,
}
