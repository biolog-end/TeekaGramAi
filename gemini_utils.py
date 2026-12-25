"""Генерация ответов через общую библиотеку ai_router (Gemini и OpenAI).

Ключи, перебор ключей, учёт квот, сборка запроса под провайдера и разбор ответа живут
в ai_router. Здесь - настройки чата → параметры запроса, generation_log.txt и тексты
ошибок, которые ждут остальные модули: (text, error_message).
"""

import logging
import math
import os
import re

import ai_router
from colorama import Fore, init

import gemini_models
import instance_paths
import key_pool
import openai_models
import providers
from auto_activity import emit

init(autoreset=True)

GENERATION_LOG_FILE = (str(instance_paths.ROOT / 'logs' / f'generation_{instance_paths.INSTANCE_ID}.txt')
                       if instance_paths.IS_MANAGED else "generation_log.txt")
BASE_GEMENI_MODEL = os.getenv("DEFAULT_GEMINI_MODEL", gemini_models.DEFAULT_MODEL)

# Допустимые значения reasoning.effort у OpenAI - общие для o-серии и gpt-5.x.
REASONING_EFFORTS = ('low', 'medium', 'high')
DEFAULT_GEMINI_TIMEOUT_S = 300

# finish_reason Gemini, при которых ответ оборван фильтром, а не закончен моделью.
SAFETY_FINISH_REASONS = ('SAFETY', 'PROHIBITED_CONTENT', 'IMAGE_SAFETY', 'BLOCKLIST', 'SPII')
_SAFETY_ERROR_RE = re.compile(
    r"Заблокировано Gemini|Отказ модели|content_filter|\b(?:" + "|".join(SAFETY_FINISH_REASONS) + r")\b")


def is_safety_error(error_message):
    """Ошибка генерации - это отказ фильтра безопасности (Gemini block / finish_reason,
    OpenAI refusal / content_filter), а не сбой сети или квоты."""
    return bool(error_message) and bool(_SAFETY_ERROR_RE.search(str(error_message)))


def init_gemini_client():
    """Переносит старые ключи инстанса в общее хранилище и проверяет, есть ли чем ходить в API."""
    logging.info("Инициализация общего хранилища ключей ai_router...")
    key_pool.load_keys()
    key_pool.import_from_env()

    status = key_pool.get_status()
    if not status['total']:
        logging.error(Fore.RED + "Ни один провайдер не настроен: нет API-ключей. Генерация недоступна.")
        return None
    per = ', '.join(f"{providers.LABELS[p]} {v['available']}/{v['total']}"
                    for p, v in status['providers'].items() if v['total'])
    logging.info(Fore.GREEN + f"Ключи ai_router: {status['total']} шт. ({per}).")

    retired_reason = gemini_models.is_retired(BASE_GEMENI_MODEL)
    if retired_reason:
        logging.error(Fore.RED + f"Модель по умолчанию '{BASE_GEMENI_MODEL}' больше не работает. {retired_reason}")
    return key_pool


def parse_temperature(value):
    """Пусто - выбор модели; иначе конечное число в диапазоне 0–2."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Температура должна быть числом от 0 до 2 или пустым полем.') from exc
    if isinstance(value, bool) or not math.isfinite(result) or not 0 <= result <= 2:
        raise ValueError('Температура должна быть от 0 до 2.')
    return result


def build_generation_config(settings, model_name, cache_key=None):
    """Параметры запроса ai_router из настроек чата - общие для ручной генерации и авто-режима.

    cache_key - стабильный ключ чата для prompt-кэша OpenAI (prompt_cache_key): один и тот
    же префикс с одним ключом попадает на тот же кэш-сервер. Температуру и reasoning под
    конкретную модель согласует ai_router; что модель не принимает, он пропускает.
    """
    config = {'timeout_s': DEFAULT_GEMINI_TIMEOUT_S}
    temperature = parse_temperature(settings.get('temperature'))
    if temperature is not None:
        config['temperature'] = temperature
    thinking = bool(settings.get('enable_thinking', False))

    if providers.provider_for_model(model_name) == 'openai':
        if thinking:
            if openai_models.supports_reasoning(model_name):
                effort = str(settings.get('reasoning_effort') or 'high').lower()
                config['thinking'] = effort if effort in REASONING_EFFORTS else 'high'
            else:
                logging.info(f"Модель '{model_name}' не принимает reasoning - параметр пропущен.")
        if settings.get('enable_google_search', False):
            logging.info("Поиск в Google доступен только моделям Gemini - параметр пропущен.")
        if cache_key:
            config['cache_key'] = str(cache_key)
        config['allow_paid'] = bool(settings.get('allow_paid_overage', False))
        return config

    if model_name.removeprefix('models/').startswith('gemma-4-'):
        # У Gemma 4 без явного уровня размышления включены всегда.
        config['thinking'] = thinking
    elif thinking:
        if gemini_models.supports_thinking(model_name):
            config['thinking'] = True
        else:
            logging.info(f"Модель '{model_name}' не поддерживает thinking - параметр пропущен.")
    if settings.get('enable_google_search', False):
        config['search'] = True
    return config


def estimate_gemini_input(system_prompt, history):
    """Предварительная оценка TPM; после ответа заменяется prompt_token_count Google."""
    messages = ai_router.normalize_messages(history)
    return ai_router.request.estimate_gemini_input(messages, system_prompt)


def _write_request_log(model_name, provider, system_prompt, history, params):
    try:
        with open(GENERATION_LOG_FILE, 'w', encoding='utf-8') as log_f:
            shown = {k: v for k, v in params.items() if k != 'stop_event'}
            log_f.write(f"Model: {model_name}\nProvider: {provider}\nParams: {shown}\n")
            if system_prompt:
                log_f.write("=" * 30 + " SYSTEM INSTRUCTION " + "=" * 30 + f"\n{system_prompt}\n")
            log_f.write("=" * 30 + " CONTENTS " + "=" * 30 + "\n")
            for message in history:
                parts = message.get('parts') or []
                text = "\n".join(p['text'] for p in parts if p.get('text'))
                media = "[MEDIA DATA PRESENT]" if any('text' not in p for p in parts) else ""
                log_f.write(f"--- {str(message.get('role', 'user')).upper()} ---\n{text}\n{media}".strip() + "\n\n")
    except Exception as log_e:
        logging.warning(f"Не удалось записать лог: {log_e}")


def _log_response(api_error, result, attempts=()):
    """Дописывает в generation_log.txt, чем закончился запрос: без этого в файле
    только промпт, и причину пустого ответа (SAFETY, MAX_TOKENS) или полный отчёт
    Google о квоте не увидеть."""
    try:
        with open(GENERATION_LOG_FILE, 'a', encoding='utf-8') as log_f:
            log_f.write("\n" + "=" * 30 + " RESPONSE " + "=" * 30 + "\n")
            if api_error:
                log_f.write(f"ERROR: {api_error}\n")
                for attempt in attempts:
                    log_f.write(f"attempt: {attempt.model} [{attempt.kind}] {attempt.message}\n")
                    if attempt.detail:
                        log_f.write(f"  detail: {attempt.detail}\n")
                return
            usage = result.usage or {}
            log_f.write(f"model: {result.model} ({result.provider}), key: {result.key_label}\n"
                        f"finish_reason: {result.finish_reason}\n"
                        f"usage: {usage}\n"
                        f"cached_input_tokens: {usage.get('cached_tokens')}\n"
                        f"text_len: {len(result.text or '')}\n"
                        f"thoughts_len: {len(result.thoughts or '')}\n")
            for note in result.notes:
                log_f.write(f"note: {note}\n")
    except Exception as e:
        logging.debug(f"Не удалось дописать ответ в лог генерации: {e}")


def _progress_bridge(progress, model_name):
    """События ai_router → журнал авто-режима ('request' / 'fallback')."""
    if not progress:
        return None

    def handle(event):
        if event['type'] == 'attempt':
            emit(progress, 'request', f"{event['text']} Ожидаю ответ.", model=event.get('model', model_name))
        elif event['type'] in ('skip', 'failure', 'retry'):
            emit(progress, 'fallback', event['text'], model=event.get('model', model_name))
    return handle


def generate_chat_reply_original(model_name, system_prompt, chat_history, config=None, request_timeout_s=None,
                                 chain=None, **rotation_options):
    """Ответ модели на историю чата Telegram.

    Args:
        model_name: модель Gemini или OpenAI; пусто - модель по умолчанию.
        system_prompt: системная инструкция.
        chat_history: [{'role': 'user'|'model', 'parts': [{'text': …} | {'image_base64', 'mime_type'} …]}].
        config: параметры ai_router из build_generation_config (или None).
        chain: лесенка моделей - её перебирает сам ai_router (generate(chain=…)): ошибка, квота
            или пустой ответ - следующая модель. Тогда model_name не нужен.
        rotation_options: try_all_keys_on_error, stop_event, progress.

    Returns:
        tuple: (generated_text | None, error_message | None)
    """
    if not chat_history:
        logging.warning("История чата пуста. Нечего отправлять модели.")
        return None, "История чата пуста."
    chain = [model for model in (chain or []) if model]
    model_name = (chain[0] if chain else model_name) or BASE_GEMENI_MODEL
    provider = providers.provider_for_model(model_name)
    target = {'chain': chain} if len(chain) > 1 else {'model': model_name}
    label = ' → '.join(chain) if len(chain) > 1 else model_name

    history = list(chat_history)
    if history[-1].get('role') == 'model':
        # API не принимает историю, которая заканчивается репликой модели.
        history.append({"role": "user", "parts": [{"text": "[собеседник молчит]"}]})

    params = dict(config) if isinstance(config, dict) else {}
    params.pop('provider', None)
    if 'allow_paid_overage' in params:
        params['allow_paid'] = bool(params.pop('allow_paid_overage'))
    if params.pop('strict_free_budget', False):
        params['strict_budget'] = True
    if request_timeout_s is not None:
        params['timeout_s'] = float(request_timeout_s)
    progress = rotation_options.pop('progress', None)
    if rotation_options.pop('try_all_keys_on_error', False):
        params['try_all_keys'] = True
    if rotation_options.get('stop_event') is not None:
        params['stop_event'] = rotation_options.pop('stop_event')

    _write_request_log(label, provider, system_prompt, history, params)
    logging.info(Fore.MAGENTA + f"Отправка запроса на ГЕНЕРАЦИЮ ответа ({providers.LABELS[provider]}, "
                                f"модель: {label}) [История: {len(history)}]...")
    try:
        result = ai_router.generate(**target, messages=history, system=system_prompt or None,
                                    on_event=_progress_bridge(progress, model_name), **params)
    except ai_router.RouterError as exc:
        error = exc.message
        if (params.get('search') and model_name.removeprefix('models/').startswith(('gemini-3', 'gemini-4'))
                and any(a.kind in ('quota', 'zero_quota') for a in exc.attempts)):
            error += (' В запросе включён Google Search: для Gemini 3.x и 4 он недоступен на бесплатном '
                      'тарифе API. Если проект бесплатный, выключите «Поиск в Google» в настройках '
                      'чата и повторите запрос.')
        _log_response(error, None, exc.attempts)
        logging.error(Fore.RED + f"Не удалось получить ответ от '{label}': {error}")
        return None, error
    except Exception as exc:
        logging.error(Fore.RED + f"Неожиданная ошибка при вызове модели '{label}': {exc}", exc_info=True)
        error = f"Ошибка модели '{label}': {exc} (Проверьте логи и generation_log.txt)"
        _log_response(error, None)
        return None, error

    _log_response(None, result)
    for note in result.notes:
        logging.info(note)
    logging.info(Fore.GREEN + f"Ответ успешно сгенерирован '{result.model}' (ключ «{result.key_label}»).")
    return result.text, None
