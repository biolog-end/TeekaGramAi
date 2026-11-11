"""Ключи Gemini и OpenAI - адаптер общей библиотеки ai_router.

Ключи хранятся в общем хранилище пользователя (~/.ai_router/keys.json): их видят все
инстансы и все программы. Перебор ключей, паузы после 429 и учёт квот делает ai_router,
здесь - только перенос старого data/api_keys.json и форма статуса для интерфейса.
"""

import hashlib
import json
import logging
import os

import ai_router
import gemini_budget

import instance_paths
import providers

API_KEYS_FILE = instance_paths.private_path('api_keys.json')


def _legacy_import():
    """Однократно переносит ключи старого файла инстанса в общее хранилище."""
    try:
        with open(API_KEYS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return
    except (OSError, json.JSONDecodeError) as e:
        logging.error(f"Не удалось прочитать старый {API_KEYS_FILE}: {e}")
        return
    if not isinstance(data, dict):
        return
    legacy_admin = str(data.get('openai_admin_key') or '').strip()
    budget = providers.budget()
    if legacy_admin and budget and not budget.get_admin_key():
        budget.set_admin_key(legacy_admin)
        logging.info("Admin-ключ OpenAI перенесён в общий конфиг openai_budget.")
    items = [{'provider': item.get('provider') or 'gemini', 'key': item.get('key'),
              'label': item.get('label'), 'enabled': item.get('enabled', True)}
             for item in data.get('keys', []) if isinstance(item, dict) and item.get('key')]
    marker = 'teekagram:' + hashlib.sha256(os.path.normcase(os.path.abspath(API_KEYS_FILE)).encode()).hexdigest()[:16]
    added = ai_router.keys.import_once(marker, items, source='TeekaGramAi')
    if added:
        logging.info(f"Ключи из {API_KEYS_FILE} перенесены в общее хранилище ai_router: {added} шт.")


def load_keys():
    """Ключи общего хранилища с секретами (только для серверного кода)."""
    _legacy_import()
    return [{'id': entry['id'], 'label': entry.get('label', ''), 'key': entry['key'],
             'enabled': bool(entry.get('enabled', True)), 'provider': entry['provider']}
            for entry in ai_router.keys.entries()]


def save_keys(keys, openai_admin_key=None):
    """Делает список общего хранилища равным `keys` и снимает паузы - «я всё починил».

    openai_admin_key: None - не трогать, '' - убрать, иначе - записать в openai_budget.
    """
    if openai_admin_key is not None:
        budget = providers.budget()
        if budget:
            budget.set_admin_key(str(openai_admin_key).strip())
        else:
            logging.warning("openai_budget не установлен - Admin-ключ OpenAI некуда сохранить.")
    try:
        for provider in ai_router.PROVIDERS:
            ai_router.keys.replace(provider, [
                {'key': k['key'], 'label': k.get('label', ''), 'enabled': bool(k.get('enabled', True))}
                for k in keys if (k.get('provider') or 'gemini') == provider], source='TeekaGramAi')
        ai_router.reset_pauses()
    except (OSError, ValueError) as e:
        logging.error(f"Не удалось сохранить ключи в хранилище ai_router: {e}")
        return False
    return True


def import_from_env():
    """GOOGLE/GEMINI/OPENAI_API_KEY(S) из .env - однократно на каждый ключ."""
    if instance_paths.IS_MANAGED:
        return False
    added = ai_router.keys.import_env()
    if added:
        logging.info(f"Пул ключей: импортировано {added} шт. из переменных окружения.")
    return bool(added)


def mask_key(key):
    return ai_router.keys.mask(key)


def is_configured(provider=None):
    return any(entry.get('enabled', True) and (provider is None or entry['provider'] == provider)
               for entry in ai_router.keys.entries())


def get_any_client(provider='gemini'):
    return ai_router.any_client(provider)


def get_status():
    """Состояние ключей в форме, которую ждёт интерфейс. Секреты наружу не отдаются."""
    try:
        status = ai_router.status(with_openai_budget=providers.budget() is not None)
        quota_error = '; '.join(status['errors'])
    except Exception as exc:
        logging.exception('Не удалось получить статус ai_router')
        return {'keys': [], 'total': 0, 'available': 0, 'blocked_models': {}, 'using_fallback': False,
                'providers': {p: {'total': 0, 'available': 0} for p in providers.PROVIDERS},
                'gemini_quota_error': f'Статус ключей недоступен: {exc}'}
    items = []
    for key in status['keys']:
        whole = [c for c in key['cooldowns'] if c['model'] == '*']
        reason = whole[0]['reason'] if whole else ('ключ отклонён: ' + key['rejected']['reason']
                                                   if key['rejected'] else '')
        item = {
            'id': key['id'], 'label': key['label'], 'masked': key['masked'], 'enabled': key['enabled'],
            'provider': key['provider'], 'cooling_down': not key['available'] and key['enabled'],
            'cooldown_left_s': max((c['left_s'] for c in whole), default=0),
            'cooldown_reason': reason,
            'model_cooldowns': [{'model': c['model'], 'left_s': c['left_s'], 'reason': c['reason']}
                                for c in key['cooldowns'] if c['model'] != '*'],
            'last_error': key['last_error'],
            'requests_last_minute': key['requests_last_minute'], 'requests_today': key['requests_today'],
            'tokens_today': key['tokens_today'], 'success_count': key['ok'], 'fail_count': key['fail'],
        }
        if key['provider'] == 'openai':
            item['free_tier'] = key.get('free_tier') or {}
        else:
            item['gemini_usage'] = [row for row in key.get('quota', [])
                                    if row['task'] == 'chat' and row['free']]
        items.append(item)
    return {
        'keys': items,
        'total': len(items),
        'available': sum(1 for item in items if item['enabled'] and not item['cooling_down']),
        'providers': {p: {'total': v['total'], 'available': v['available']} for p, v in status['providers'].items()},
        'blocked_models': {m: {'left_s': v['left_s'], 'reason': v['reason']} for m, v in status['blocked_models'].items()},
        'using_fallback': False,
        'gemini_quota_error': quota_error,
    }


def correct_gemini_usage(key_id, model, values):
    """Секрет выбирается на сервере; в браузер уходит только исправленная строка."""
    entry = next((e for e in ai_router.keys.entries('gemini') if e['id'] == key_id), None)
    if not entry:
        raise ValueError('Ключ Gemini не найден в хранилище.')
    return gemini_budget.correct(entry['key'], model, values)


def key_values_for_copy(key_ids):
    """Секреты только явно выбранных ключей, не для статуса/SSE."""
    available = {entry['id']: entry['key'] for entry in ai_router.keys.entries()}
    if any(identity not in available for identity in key_ids):
        raise ValueError('Один из ключей не найден в хранилище.')
    return {identity: available[identity] for identity in key_ids}


# --------------------------------------------------------------------------
# Дневной бюджет OpenAI - общая библиотека openai_budget
# --------------------------------------------------------------------------

BUDGET_MISSING_HINT = ("Библиотека openai_budget не установлена: "
                       "pip install -e %USERPROFILE%\\openai_budget (start.bat делает это сам).")


def get_openai_admin_key():
    budget = providers.budget()
    return budget.get_admin_key() if budget else ''


def openai_admin_key_masked():
    budget = providers.budget()
    return budget.admin_key_masked() if budget else ''


def fetch_openai_org_usage():
    """Потребление организации OpenAI за сегодня (UTC) - свежий снимок + локальный счёт.

    Returns:
        tuple: (status dict из openai_budget.status() | None, error_message | None)
    """
    budget = providers.budget()
    if not budget:
        return None, BUDGET_MISSING_HINT
    _, err = budget.sync(force=True)
    if err:
        return None, err
    return budget.status(), None
