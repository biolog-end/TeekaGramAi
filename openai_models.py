"""Каталог моделей OpenAI для интерфейса. Данные - общая библиотека openai_budget.

Цены, reasoning и состав бесплатных дневных групп (предложение data sharing в аккаунте)
хранятся в openai_budget для всех программ; здесь только подписи для выпадающего списка.
"""

import ai_router
import openai_budget as ob

CATALOG_UPDATED = ob.PRICES_CHECKED
DEFAULT_MODEL = ob.DEFAULT_MODEL
MEMORY_MODEL = ob.LIGHT_MODEL
RETIRED_MODELS = ob.RETIRED_MODELS

FREE_TIER_GROUPS = {group: {'limit': info['limit'], 'label': info['label'], 'models': set(info['models'])}
                    for group, info in ob.DEFAULT_GROUPS.items()}

MODELS = [{'id': row['id'], 'label': row['label'], 'input_price': row['price']['input'],
           'output_price': row['price']['output'], 'reasoning': row['reasoning'], 'note': row['note'],
           'rank': row['rank']} for row in ob.models()]
_BY_ID = {m['id']: m for m in MODELS}


def get_model_info(model_id):
    return _BY_ID.get(ob.base_model(model_id))


def supports_reasoning(model_id):
    """Принимает ли модель параметр reasoning. Для незнакомых - по имени: o-серия и gpt-5+."""
    return ob.supports_reasoning(model_id)


def temperature_mode(model_id):
    """'always', 'none' (только без reasoning) или None - подтверждённая поддержка temperature."""
    mode = ob.temperature_mode(model_id)
    return 'none' if mode == 'without_reasoning' else mode


def free_tier_group(model_id):
    """'large' | 'small' | None - к какой бесплатной дневной группе относится модель."""
    return ob.group_for(model_id)


def is_text_model(model_id):
    return ob.is_text_model(model_id)


def selector_rank(model_id):
    group = free_tier_group(model_id)
    rank = (_BY_ID.get(ob.base_model(model_id)) or {}).get('rank', 999)
    return ({'large': 0, 'small': 1}.get(group, 3), rank)


def format_price(info):
    if not info:
        return "цена неизвестна"
    inp, out = info.get("input_price"), info.get("output_price")
    group = free_tier_group(info["id"])
    free = f" · бесплатно {FREE_TIER_GROUPS[group]['label']}" if group in FREE_TIER_GROUPS else ""
    if inp is None or out is None:
        return "цена неизвестна" + free
    return f"${inp:.2f} / ${out:.2f} за 1M{free}"


def build_selector_options(live_model_ids=None):
    """Каталог, затем модели из API, которых в каталоге нет."""
    options = []
    for info in MODELS:
        group = free_tier_group(info["id"])
        options.append({
            "id": info["id"], "label": info["label"], "price": format_price(info),
            "free_tier": group is not None, "status": "stable", "note": info.get("note", ""),
            "known": True, "provider": "openai",
            "tier": "strong" if group == "large" else ("light" if group == "small" else "paid"),
            "rank": selector_rank(info["id"])[1],
        })
    known = set(_BY_ID)
    for raw in live_model_ids or []:
        if not is_text_model(raw):
            continue
        model_id = ob.base_model(raw)
        if not model_id or model_id in known:
            continue
        known.add(model_id)
        options.append({
            "id": model_id, "label": model_id, "price": "цена неизвестна", "free_tier": False,
            "status": "live", "note": "Платная: вне предложения вашего аккаунта. Найдена через API; цена ещё не проверена.",
            "known": False, "provider": "openai", "tier": "paid", "rank": 999,
        })
    return options


def fetch_live_model_ids(client):
    """Текстовые модели OpenAI, доступные ключу. Ошибку глушит - это не критично."""
    return ai_router.catalog.live_models('openai', client) if client is not None else []
