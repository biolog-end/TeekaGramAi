import os
import sys
import logging
from logging.handlers import RotatingFileHandler
import atexit
import argparse
import threading
import webbrowser
import json
from pathlib import Path

# Должно выполниться до импортов, выбирающих файлы ключей/кэша.
_boot_parser = argparse.ArgumentParser(add_help=False)
_boot_parser.add_argument('--instance')
_boot_args, _ = _boot_parser.parse_known_args()
if _boot_args.instance:
    os.environ['TEEKA_INSTANCE_ID'] = _boot_args.instance

from flask import Flask
from dotenv import load_dotenv
load_dotenv()
if os.getenv('TEEKA_INSTANCE_ID', 'main') != 'main':
    # Профиль инстанса лежит в общей БД, миграцию для него уже прогнал основной процесс.
    import sqlite3 as _sqlite3
    _shared_db = Path(__file__).resolve().parent / 'data' / 'teeka_shared.db'
    if _shared_db.exists():
        try:
            _conn = _sqlite3.connect(str(_shared_db), timeout=5, isolation_level=None)
            _conn.row_factory = _sqlite3.Row
            _row = _conn.execute(
                "SELECT data FROM instances WHERE id = ?",
                (os.environ['TEEKA_INSTANCE_ID'],)).fetchone()
            _conn.close()
            if _row:
                _profile = json.loads(_row['data'])
                if _profile.get('number') is not None:
                    os.environ['INSTANCE_NUMBER'] = str(_profile['number'])
        except Exception:
            pass
from colorama import Fore, Style, init
from werkzeug.routing import BaseConverter
import gemini_budget

from app_state import telegram_ready_event
import db
# Создаём БД и мигрируем JSON ДО всего остального: settings_manager, character_utils,
# sticker_store и т.д. при импорте не трогают данные, но при первом вызове - трогают.
db.ensure_schema()
db.migrate_from_json()

from settings_manager import load_global_settings, load_accounts
from bot_logic import start_telegram_thread, stop_telegram_thread
import telegram_utils
from telegram_utils import cleanup_old_cache_files, MEDIA_CACHE_DIR
from gemini_utils import init_gemini_client

import web_routes
import character_utils
import instance_paths
import instance_manager
import instance_routes

init(autoreset=True)

INSTANCE_NUMBER = int(os.getenv('INSTANCE_NUMBER', 1))
TELAGRAMM_API_ID = os.getenv('TELAGRAMM_API_ID')
TELAGRAMM_API_HASH = os.getenv('TELAGRAMM_API_HASH')

ACCOUNTS_JSON_FILE = 'БД аккаунтов'   # только для текста в консоли
LAST_ACCOUNT_FILE = 'data/last_account.txt'   # плоский файл, 18 байт - не стоит таблицы
DEFAULT_SESSION_NAME = 'kadzu'


class SignedIntConverter(BaseConverter):
    """Кастомный конвертер URL для положительных и отрицательных чисел.

    Нужен, потому что id групп в Telegram отрицательные.
    """
    regex = r'-?\d+'
    def to_python(self, value): return int(value)
    def to_url(self, value): return str(value)


logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s')

app = Flask(__name__)
app.config['SESSION_COOKIE_NAME'] = f'telegram_bot_session_{INSTANCE_NUMBER}'
if instance_paths.IS_MANAGED:
    app.config['SESSION_COOKIE_NAME'] = f'telegram_bot_session_{instance_paths.INSTANCE_ID}'
app.url_map.converters['sint'] = SignedIntConverter
app.secret_key = os.urandom(24)


@app.context_processor
def inject_instance_number():
    """Передаёт номер инстанса в контекст всех шаблонов."""
    row = instance_manager.profile(instance_paths.INSTANCE_ID) if instance_paths.IS_MANAGED else None
    return dict(instance_number=INSTANCE_NUMBER, instance_name=row['name'] if row else 'Основной инстанс',
                is_managed_instance=instance_paths.IS_MANAGED, instance_manager_url=instance_paths.manager_url(),
                gemini_profile_date='.'.join(reversed(gemini_budget.PROFILE_DATE.split('-'))),
                default_live_model=gemini_budget.DEFAULT_LIVE_MODEL, default_tts_model=gemini_budget.DEFAULT_TTS_MODEL)


app.before_request(instance_routes.access_check)

app.add_url_rule('/api/instances', 'instances_list', instance_routes.list_instances)
app.add_url_rule('/api/instances/create', 'instances_create', instance_routes.create_instance, methods=['POST'])
app.add_url_rule('/api/instances/<instance_id>/<action>', 'instances_action', instance_routes.instance_action, methods=['POST'])
app.add_url_rule('/api/instance/control', 'instance_control', instance_routes.control, methods=['POST'])
app.add_url_rule('/api/instance/shutdown', 'instance_shutdown', instance_routes.shutdown, methods=['POST'])
app.add_url_rule('/login', 'instance_login', instance_routes.login)
app.add_url_rule('/api/login', 'instance_login_status', instance_routes.login_status)
app.add_url_rule('/api/login/submit', 'instance_login_submit', instance_routes.login_submit, methods=['POST'])


# Страницы
app.add_url_rule('/', 'index', web_routes.index)
app.add_url_rule('/chat/<sint:chat_id>', 'chat_page', web_routes.chat_page)

# Живые обновления
app.add_url_rule('/events/<sint:chat_id>', 'events_stream', web_routes.events_stream)
app.add_url_rule('/api/history/<sint:chat_id>', 'history_fragment', web_routes.history_fragment)
app.add_url_rule('/api/auto_mode_status/<sint:chat_id>', 'auto_mode_status', web_routes.auto_mode_status)
app.add_url_rule('/api/auto_activity/<sint:chat_id>', 'auto_activity_route', web_routes.auto_activity_route)

# Генерация и отправка
app.add_url_rule('/generate/<sint:chat_id>', 'generate_reply', web_routes.generate_reply, methods=['POST'])
app.add_url_rule('/send/<sint:chat_id>', 'send_reply', web_routes.send_reply, methods=['POST'])

# Авто-режим
app.add_url_rule('/start_auto_mode/<sint:chat_id>', 'start_auto_mode', web_routes.start_auto_mode, methods=['POST'])
app.add_url_rule('/stop_auto_mode/<sint:chat_id>', 'stop_auto_mode', web_routes.stop_auto_mode, methods=['POST'])
# Отложенные отправки
app.add_url_rule('/api/scheduled/<sint:chat_id>', 'scheduled_list_route', web_routes.scheduled_list_route)
app.add_url_rule('/api/scheduled/<sint:chat_id>', 'scheduled_create_route', web_routes.scheduled_create_route, methods=['POST'])
app.add_url_rule('/api/scheduled/<sint:chat_id>/<task_id>/cancel', 'scheduled_cancel_route', web_routes.scheduled_cancel_route, methods=['POST'])
app.add_url_rule('/api/scheduled/<sint:chat_id>/<task_id>/delete', 'scheduled_delete_route', web_routes.scheduled_delete_route, methods=['POST'])
app.add_url_rule('/api/scattered', 'scattered_status_route', web_routes.scattered_status_route)
app.add_url_rule('/api/scattered/<sint:chat_id>/save', 'scattered_save_route', web_routes.scattered_save_route, methods=['POST'])
app.add_url_rule('/api/scattered/active', 'scattered_active_history_route', web_routes.scattered_active_history_route)

# Медиа и стикеры
app.add_url_rule('/media/<sint:chat_id>/<int:message_id>', 'get_media', web_routes.get_media)
app.add_url_rule('/avatar/<sint:chat_id>', 'get_avatar_route', web_routes.get_avatar_route)
app.add_url_rule('/export/<sint:chat_id>', 'export_chat_route', web_routes.export_chat_route)
app.add_url_rule('/update_sticker_status/<sint:chat_id>', 'update_sticker_status', web_routes.update_sticker_status, methods=['POST'])
app.add_url_rule('/sticker/<int:sticker_id>', 'get_sticker_preview_route', web_routes.get_sticker_preview_route)
app.add_url_rule('/api/stickers/quarantine', 'list_quarantine_route', web_routes.list_quarantine_route)
app.add_url_rule('/api/stickers/quarantine/decision', 'quarantine_decision_route', web_routes.quarantine_decision_route, methods=['POST'])
app.add_url_rule('/api/stickers/find_in_chat/<sint:chat_id>', 'find_stickers_in_chat_route', web_routes.find_stickers_in_chat_route, methods=['POST'])
app.add_url_rule('/api/stickers/describe_from_chat/<sint:chat_id>', 'describe_from_chat_route', web_routes.describe_from_chat_route, methods=['POST'])
app.add_url_rule('/api/stickers/describer_prompt', 'sticker_describer_prompt_route', web_routes.sticker_describer_prompt_route, methods=['POST'])
app.add_url_rule('/api/stickers/prompt/<sint:chat_id>', 'sticker_prompt_route', web_routes.sticker_prompt_route)

# Картинки - такая же схема whitelist'а на персонажа, файлы из data/images/.
app.add_url_rule('/api/images/list', 'list_images_route', web_routes.list_images_route)
app.add_url_rule('/api/images/prompt/<sint:chat_id>', 'image_prompt_route', web_routes.image_prompt_route)
app.add_url_rule('/api/images/describe', 'describe_image_route', web_routes.describe_image_route, methods=['POST'])
app.add_url_rule('/update_image_status/<sint:chat_id>', 'update_image_status_route', web_routes.update_image_status_route, methods=['POST'])
app.add_url_rule('/image/<codename>', 'get_image_route', web_routes.get_image_route)

# Настройки
app.add_url_rule('/save_global_settings', 'save_global_settings_route', web_routes.save_global_settings_route, methods=['POST'])
app.add_url_rule('/save_chat_settings/<sint:chat_id>', 'save_chat_settings_route', web_routes.save_chat_settings_route, methods=['POST'])
app.add_url_rule('/reset_chat_settings/<sint:chat_id>', 'reset_chat_settings_route', web_routes.reset_chat_settings_route, methods=['POST'])
app.add_url_rule('/apply_preset/<sint:chat_id>', 'apply_preset_route', web_routes.apply_preset_route, methods=['POST'])
app.add_url_rule('/chat/<sint:chat_id>/set_model', 'set_chat_model_route', web_routes.set_chat_model_route, methods=['POST'])
app.add_url_rule('/api/presets', 'list_presets_route', web_routes.list_presets_route)

# Модели и ключи API
app.add_url_rule('/api/models', 'list_models_route', web_routes.list_models_route)
app.add_url_rule('/api/keys', 'keys_status_route', web_routes.keys_status_route)
app.add_url_rule('/api/keys/save', 'save_keys_route', web_routes.save_keys_route, methods=['POST'])
app.add_url_rule('/api/keys/copy', 'copy_keys_route', web_routes.copy_keys_route, methods=['POST'])
app.add_url_rule('/api/openai/usage', 'openai_usage_route', web_routes.openai_usage_route)
app.add_url_rule('/api/openai/budget', 'openai_budget_route', web_routes.openai_budget_route)
app.add_url_rule('/api/gemini/usage', 'gemini_usage_route', web_routes.gemini_usage_route)
app.add_url_rule('/api/gemini/usage/correct', 'correct_gemini_usage_route', web_routes.correct_gemini_usage_route, methods=['POST'])

# Звонки
app.add_url_rule('/api/calls/availability', 'calls_availability', web_routes.calls_availability_route)
app.add_url_rule('/api/calls/voices', 'calls_voices', web_routes.calls_voices_route)
app.add_url_rule('/api/calls/voices/<voice>/sample', 'calls_voice_sample', web_routes.calls_voice_sample_route)
app.add_url_rule('/api/calls/models', 'calls_live_models', web_routes.calls_live_models_route)
app.add_url_rule('/api/voice/models', 'voice_models', web_routes.voice_models_route)
app.add_url_rule('/api/voices/custom', 'voices_custom', web_routes.voices_custom_route)
app.add_url_rule('/api/voices/sync', 'voices_sync', web_routes.voices_sync_route, methods=['POST'])
app.add_url_rule('/api/voices/design', 'voices_design', web_routes.voices_design_route, methods=['POST'])
app.add_url_rule('/api/voices/clone', 'voices_clone', web_routes.voices_clone_route, methods=['POST'])
app.add_url_rule('/api/voices/library', 'voices_library', web_routes.voices_library_route)
app.add_url_rule('/api/voices/draft/<sint:chat_id>', 'voices_draft', web_routes.voices_draft_route, methods=['POST'])
app.add_url_rule('/api/voices/<voice_id>/sample', 'voices_sample', web_routes.voices_sample_route)
app.add_url_rule('/api/voices/<voice_id>/delete', 'voices_delete', web_routes.voices_delete_route, methods=['POST'])
app.add_url_rule('/api/calls/active', 'calls_active', web_routes.calls_active_route)
app.add_url_rule('/api/calls/<sint:chat_id>/state', 'calls_state', web_routes.calls_state_route)
app.add_url_rule('/api/calls/<sint:chat_id>/start', 'calls_start', web_routes.calls_start_route, methods=['POST'])
app.add_url_rule('/api/calls/<sint:chat_id>/discard', 'calls_discard', web_routes.calls_discard_route, methods=['POST'])
app.add_url_rule('/api/calls/transcript/<int:call_id>', 'calls_transcript', web_routes.calls_transcript_route)
app.add_url_rule('/api/resolve_user', 'resolve_user', web_routes.resolve_user_route)
app.add_url_rule('/api/recent_chats', 'recent_chats', web_routes.recent_chats_route)
app.add_url_rule('/api/send_text', 'send_text', web_routes.send_text_route, methods=['POST'])

# Шёпот нейросети (одноразовая подсказка на следующий ответ)
app.add_url_rule('/api/whisper/<sint:chat_id>', 'whisper_get_route', web_routes.whisper_get_route, methods=['GET'])
app.add_url_rule('/api/whisper/<sint:chat_id>', 'whisper_set_route', web_routes.whisper_set_route, methods=['POST'])
app.add_url_rule('/api/whisper/<sint:chat_id>/clear', 'whisper_clear_route', web_routes.whisper_clear_route, methods=['POST'])

# Персонажи
app.add_url_rule('/chat/<sint:chat_id>/set_active_character', 'set_active_character', web_routes.set_active_character, methods=['POST'])
app.add_url_rule('/character/create', 'create_character', web_routes.create_character, methods=['POST'])
app.add_url_rule('/api/character/draft/<sint:chat_id>/defaults', 'character_draft_defaults',
                 web_routes.character_draft_defaults_route)
app.add_url_rule('/api/character/draft/<sint:chat_id>', 'character_draft',
                 web_routes.character_draft_route, methods=['POST'])
app.add_url_rule('/character/save/<character_id>/<sint:chat_id>', 'save_character', web_routes.save_character, methods=['POST'])
app.add_url_rule('/character/copy/<character_id>', 'copy_character', web_routes.copy_character_route, methods=['POST'])
app.add_url_rule('/character/delete/<character_id>', 'delete_character', web_routes.delete_character_route, methods=['POST'])
app.add_url_rule('/chat/<sint:chat_id>/update_memory', 'update_memory_route', web_routes.update_memory_route, methods=['POST'])


def check_environment():
    """Проверяет .env до всего остального и объясняет, что делать при проблемах."""
    if TELAGRAMM_API_ID and TELAGRAMM_API_HASH:
        return True

    print(Fore.RED + "\n  Не найдены данные для Telegram API.\n")
    print("  Создайте файл .env рядом с main.py и впишите в него:\n")
    print(Fore.CYAN + "    TELAGRAMM_API_ID=ваш_id")
    print(Fore.CYAN + "    TELAGRAMM_API_HASH=ваш_hash")
    print(Fore.CYAN + "    INSTANCE_NUMBER=1\n")
    print("  Получить id и hash: https://my.telegram.org -> API development tools\n")
    return False


def remember_account(session_file):
    """Запоминает выбранный аккаунт, чтобы в следующий раз предложить его же."""
    try:
        os.makedirs(os.path.dirname(LAST_ACCOUNT_FILE), exist_ok=True)
        with open(LAST_ACCOUNT_FILE, 'w', encoding='utf-8') as f:
            f.write(session_file)
    except IOError as e:
        logging.debug(f"Не удалось запомнить аккаунт: {e}")


def read_last_account():
    try:
        with open(LAST_ACCOUNT_FILE, 'r', encoding='utf-8') as f:
            return f.read().strip()
    except (IOError, OSError):
        return None


def choose_account(account_arg=None, use_last=False):
    """Выбирает аккаунт: по аргументу, по единственному варианту или вопросом в консоли.

    Args:
        account_arg: номер (1, 2, ...) или часть имени аккаунта из accounts.json.
        use_last: батник запускает прошлый аккаунт без вопроса; при первом запуске - первый.
    """
    accounts = load_accounts()
    if not accounts:
        print(Fore.YELLOW + f"  Файл '{ACCOUNTS_JSON_FILE}' не найден или пуст. "
                            f"Использую сессию по умолчанию: '{DEFAULT_SESSION_NAME}'")
        return DEFAULT_SESSION_NAME

    account_list = list(accounts.items())

    # Аккаунт задан аргументом: сначала как номер, потом как кусок имени.
    if account_arg is not None:
        arg = str(account_arg).strip()
        if arg.isdigit():
            index = int(arg) - 1
            if 0 <= index < len(account_list):
                name, session_file = account_list[index]
                print(Fore.GREEN + f"  Аккаунт выбран аргументом: '{name}'")
                return session_file
            print(Fore.RED + f"  Номер аккаунта '{arg}' вне диапазона 1-{len(account_list)}.")
        else:
            matches = [(n, s) for n, s in account_list if arg.lower() in n.lower()]
            if len(matches) == 1:
                print(Fore.GREEN + f"  Аккаунт выбран аргументом: '{matches[0][0]}'")
                return matches[0][1]
            if len(matches) > 1:
                print(Fore.RED + f"  Под '{arg}' подходит несколько аккаунтов: "
                                 f"{', '.join(n for n, _ in matches)}")
            else:
                print(Fore.RED + f"  Аккаунт '{arg}' не найден.")

    if use_last:
        last = read_last_account()
        name, session_file = next(((n, s) for n, s in account_list if s == last), account_list[0])
        print(Fore.GREEN + f"  Выбран аккаунт: '{name}' (автоматически)")
        return session_file

    # Единственный аккаунт - спрашивать не о чем.
    if len(account_list) == 1:
        name, session_file = account_list[0]
        print(Fore.GREEN + f"  Аккаунт один, выбран автоматически: '{name}'")
        return session_file

    last = read_last_account()
    default_index = next((i for i, (_, s) in enumerate(account_list) if s == last), None)

    print(Fore.CYAN + "\n  Выберите аккаунт:")
    for i, (name, _) in enumerate(account_list):
        mark = Fore.YELLOW + "  (прошлый раз)" + Style.RESET_ALL if i == default_index else ""
        print(f"    {Fore.GREEN}{i + 1}{Style.RESET_ALL}: {name}{mark}")

    hint = f" [Enter = {default_index + 1}]" if default_index is not None else ""
    while True:
        try:
            choice = input(f"  Номер (1-{len(account_list)}){hint}: ").strip()
            if not choice and default_index is not None:
                index = default_index
            else:
                index = int(choice) - 1
            if 0 <= index < len(account_list):
                print(Fore.GREEN + f"  Выбран аккаунт: '{account_list[index][0]}'")
                return account_list[index][1]
            print(Fore.RED + "  Такого номера нет.")
        except ValueError:
            print(Fore.RED + "  Нужно ввести число.")
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)


def setup_file_logging():
    """Дублирует консольный лог в logs/app_<инстанс>.log - консоль закрывается
    вместе с окном, а ошибки отправки и Gemini нужно смотреть постфактум."""
    try:
        os.makedirs('logs', exist_ok=True)
        handler = RotatingFileHandler(f'logs/app_{INSTANCE_NUMBER}.log', maxBytes=5_000_000,
                                      backupCount=3, encoding='utf-8')
        handler.setFormatter(logging.Formatter(
            '%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s'))
        logging.getLogger().addHandler(handler)
    except OSError as e:
        logging.warning(f"Файловый лог недоступен: {e}")


def open_browser_when_ready(url, delay=1.5):
    """Открывает интерфейс в браузере, когда сервер уже поднялся."""
    threading.Timer(delay, lambda: webbrowser.open(url)).start()


def main():
    parser = argparse.ArgumentParser(description="Запуск Telegram AI бота.")
    parser.add_argument('--account', help='Номер или имя аккаунта (пропускает вопрос в консоли).')
    parser.add_argument('--auto-account', action='store_true', help='Запустить прошлый или первый аккаунт без вопроса.')
    parser.add_argument('--port', type=int, help='Порт веб-интерфейса. По умолчанию 5000 + INSTANCE_NUMBER.')
    parser.add_argument('--no-browser', action='store_true', help='Не открывать браузер автоматически.')
    parser.add_argument('--instance', help='ID дополнительного инстанса из меню.')
    args = parser.parse_args()

    instance_profile = instance_manager.profile(instance_paths.INSTANCE_ID) if instance_paths.IS_MANAGED else None
    flask_port = args.port or (instance_profile['port'] if instance_profile else 5000 + INSTANCE_NUMBER)
    url = f"http://127.0.0.1:{flask_port}"

    print(Fore.CYAN + "\n  ===== TeekaGramAi =====")
    print(f"  Инстанс #{INSTANCE_NUMBER}")

    if not check_environment():
        sys.exit(1)

    setup_file_logging()
    initialize_gemini()
    character_utils.ensure_voice_command()
    character_utils.ensure_peer_commands()
    character_utils.ensure_command_prompts()

    global_settings = load_global_settings()
    if global_settings.get('media_cleanup_enabled', True):
        cleanup_days = global_settings.get('media_cleanup_days', 7)
        logging.info(f"Очистка кэша медиа при старте (файлы старше {cleanup_days} дней).")
        cleanup_old_cache_files(directory=MEDIA_CACHE_DIR, max_age_days=cleanup_days)

    if instance_paths.IS_MANAGED:
        row = instance_manager.profile(instance_paths.INSTANCE_ID)
        if row is None:
            logging.error('Профиль инстанса не найден. Создайте его в основном окне.')
            sys.exit(1)
        selected_session = row['session']
        account_name = row['account_name']
    else:
        selected_session = choose_account(args.account, use_last=args.auto_account and not args.account)
        remember_account(selected_session)
        account_name = next((name for name, session in load_accounts().items() if session == selected_session), selected_session)
    try:
        instance_manager.initialize(flask_port, selected_session, account_name)
    except ValueError as error:
        logging.error(str(error)); sys.exit(1)

    Path(selected_session).parent.mkdir(parents=True, exist_ok=True)
    start_telegram_thread(selected_session)
    atexit.register(stop_telegram_thread)
    # Планировщик сам ждёт подключения Telegram перед отправкой.
    import scheduled_sends
    scheduled_sends.start()

    if not instance_paths.IS_MANAGED:
        logging.info("Ожидание подключения к Telegram...")
        telegram_ready_event.wait()
        if not telegram_utils.client or not telegram_utils.client.is_connected():
            logging.error("Telegram не подключился. Проверьте сообщение об ошибке выше, сеть и вход в аккаунт.")
            sys.exit(1)
        logging.info(Fore.GREEN + "Telegram готов. Запускаю веб-сервер.")

    print(Fore.GREEN + f"\n  Интерфейс: {url}")
    print(Fore.CYAN + "  Остановить: Ctrl+C\n")

    if not args.no_browser:
        open_browser_when_ready(url)

    # use_reloader обязан оставаться выключенным: иначе поднимется второй поток
    # Telethon и подерётся за файл сессии.
    from werkzeug.serving import make_server
    app.debug = not instance_paths.IS_MANAGED
    server = make_server('127.0.0.1' if instance_paths.IS_MANAGED else '0.0.0.0', flask_port, app, threaded=True)
    instance_manager.set_server(server)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        server.server_close()
        try: stop_telegram_thread()
        finally: instance_manager.shutdown(parallel=True)


def initialize_gemini():
    """Готовит пул API-ключей Gemini."""
    if not init_gemini_client():
        logging.error(Fore.RED + "Gemini недоступен - генерация работать не будет. "
                                 "Добавьте ключи в веб-интерфейсе.")


if __name__ == '__main__':
    main()
