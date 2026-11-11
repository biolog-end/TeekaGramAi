"""Поставщики API: Gemini и OpenAI.

Провайдер выводится из имени модели, поэтому в настройках чата по-прежнему хранится
одна строка model_name, а старые чаты работают без миграции.
"""

import ai_router

import gemini_models
import openai_models

PROVIDERS = ai_router.PROVIDERS
LABELS = ai_router.LABELS


def budget():
    """Общая библиотека дневного бюджета OpenAI (openai_budget) или None, если не установлена."""
    try:
        import openai_budget
        return openai_budget
    except ImportError:
        return None


def provider_for_model(model_name):
    """'gpt-5-mini' → 'openai', 'gemini-2.5-flash' (и всё незнакомое) → 'gemini'."""
    return ai_router.provider_for(model_name)


def default_model(provider):
    return openai_models.DEFAULT_MODEL if provider == "openai" else gemini_models.DEFAULT_MODEL


def memory_model_for(model_name):
    """Модель для сжатия памяти - того же провайдера, что и модель чата,
    иначе память умирает, как только у второго провайдера нет ключей."""
    return ai_router.light_model(provider_for_model(model_name))


# Модели памяти по умолчанию: самая умная бесплатная GPT (пул 250 тыс. токенов в день),
# самая умная из пула 2,5 млн, затем Gemini Flash-Lite - их квота не нужна чату.
DEFAULT_MEMORY_CHAIN = ['gpt-5.4', 'gpt-5.4-mini', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite']


def memory_chain():
    """Цепочка памяти по умолчанию - одна для всех чатов, от модели чата не зависит."""
    return list(DEFAULT_MEMORY_CHAIN)


def is_retired(model_name):
    return ai_router.is_retired(model_name)
