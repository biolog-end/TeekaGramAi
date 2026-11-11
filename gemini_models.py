"""Каталог моделей Gemini для интерфейса. Данные - общая библиотека gemini_budget.

Цены, квоты и возможности обновляются в gemini_budget сразу для всех программ; здесь
только подписи для выпадающего списка. Список дополняется живым `models.list()`,
поэтому новые модели появятся в интерфейсе, даже если каталог устарел.
"""

import ai_router
import gemini_budget as gb

CATALOG_UPDATED = gb.PROFILE_DATE
RETIRED_MODELS = gb.RETIRED_MODELS
DEFAULT_MODEL = gb.DEFAULT_CHAT_MODEL
MEMORY_MODEL = gb.LIGHT_CHAT_MODEL


def _row(info):
    free_tier = gb.has_free_quota(info['id']) if info['in_profile'] else None
    return {'id': info['id'], 'label': info['label'], 'family': info['family'],
            'input_price': info['price']['input'], 'output_price': info['price']['output'],
            'free_tier': free_tier, 'thinking': info['thinking'] is not None, 'status': info['status'],
            'note': info['note'], 'search': info['search'], 'tier': info['tier'], 'rank': info['rank']}


MODELS = [_row(info) for info in gb.models(task='chat')]
_BY_ID = {m['id']: m for m in MODELS}


def get_model_info(model_id):
    """Словарь с описанием модели или None, если её нет в каталоге."""
    return _BY_ID.get(gb.base_model(model_id)) if model_id else None


def is_retired(model_id):
    """Текст объяснения, если модель отключена Google, иначе None."""
    return gb.is_retired(model_id) if model_id else None


def is_text_model(model_id):
    """Подходит ли модель для текстовой переписки (а не озвучка/картинки/агенты)."""
    return gb.is_text_model(model_id)


def supports_thinking(model_id):
    return gb.supports_thinking(model_id)


def format_price(info):
    """Короткая подпись с ценой для выпадающего списка."""
    if not info:
        return "цена неизвестна"
    inp, out = info.get("input_price"), info.get("output_price")
    if inp is None or out is None:
        return "цена неизвестна"
    return f"${inp:.2f} / ${out:.2f} за 1M"


def build_selector_options(live_model_ids=None):
    """Каталог, затем модели, которые API вернул, но которых нет в каталоге. Отключённые исключены."""
    options = []
    for info in MODELS:
        access_note = ("Доступ новых проектов ограничен"
                       if info['id'].startswith('gemini-2.5-') and info['id'] != 'gemini-2.5-pro' else "")
        free_tier = info['free_tier']
        labels = ["Есть Free Tier" if free_tier is True else "Только платный тариф"
                  if free_tier is False else "Нет в вашей таблице бесплатных квот"]
        if access_note:
            labels.append(access_note)
        if info['search'] == 'paid':
            labels.append("Google Search: платный проект")
        if info['status'] == 'preview':
            labels.append("Preview")
        options.append({
            "id": info["id"], "label": info["label"], "price": format_price(info),
            "free_tier": free_tier, "quota_tracked": bool(free_tier),
            "status": info["status"], "note": info["note"], "access_note": access_note,
            "availability_labels": labels, "known": True,
            "tier": (info['tier'] if free_tier else "paid" if free_tier is False else "unknown"),
            "rank": info['rank'],
        })

    known = set(_BY_ID)
    for raw in live_model_ids or []:
        model_id = (raw or "").replace("models/", "").strip()
        if not model_id or model_id in known or is_retired(model_id) or not is_text_model(model_id):
            continue
        known.add(model_id)
        options.append({
            "id": model_id, "label": model_id, "price": "цена неизвестна", "free_tier": None,
            "status": "live", "note": "Найдена через API, в каталоге цен нет.",
            "access_note": "Доступ и квоты проекта не подтверждены",
            "availability_labels": ["Бесплатный тариф не подтверждён"],
            "known": False, "tier": "unknown", "rank": 999,
        })
    return options


def fetch_live_model_ids(client):
    """Текстовые модели, которые API отдаёт этому ключу. Ошибку глушит - это не критично."""
    return ai_router.catalog.live_models('gemini', client) if client is not None else []
