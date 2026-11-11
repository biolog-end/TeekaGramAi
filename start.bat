@echo off
chcp 65001 > nul
title TeekaGramAi
cd /d "%~dp0"

:: Запуск одного бота. Первый запуск сам поставит зависимости.
:: Аргументы пробрасываются в main.py, например:  start.bat --account 2

if not exist ".env" (
    echo.
    echo   Нет файла .env - создаю шаблон.
    echo.
    > .env echo INSTANCE_NUMBER=1
    >> .env echo TELAGRAMM_API_ID=
    >> .env echo TELAGRAMM_API_HASH=
    echo   Откройте .env и впишите API_ID и API_HASH.
    echo   Взять их тут: https://my.telegram.org  ^-^>  API development tools
    echo.
    notepad .env
    pause
    exit /b 1
)

python --version > nul 2>&1
if errorlevel 1 (
    echo.
    echo   Python не найден. Установите его с python.org
    echo   и обязательно поставьте галочку "Add Python to PATH".
    echo.
    pause
    exit /b 1
)

:: Проверяем сами импорты: метка могла пропасть, а зависимости уже установлены.
python -c "import flask, telethon, dotenv, colorama, PIL, aiohttp, emoji, openai, imageio_ffmpeg, pytgcalls, scipy; from google import genai; import telethon.tl.types; assert hasattr(telethon.tl.types, 'InputGroupCallSlug'), 'telethon_old'" > nul 2>&1
if errorlevel 1 (
    echo.
    echo   Первый запуск: устанавливаю зависимости, это займёт минуту...
    echo.
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo   Не удалось установить зависимости. Смотрите ошибку выше.
        pause
        exit /b 1
    )
    :: Старый SDK конфликтует с новым - убираем, если остался.
    python -m pip uninstall -y google-generativeai > nul 2>&1
)

:: Общие библиотеки нейросетей - одна копия на все проекты пользователя:
:: учёт квот Gemini и OpenAI и хранилище ключей с перебором ключей и моделей.
call :ensure_lib openai_budget openai-budget "0,2" || exit /b 1
call :ensure_lib gemini_budget gemini-budget "0,3" || exit /b 1
call :ensure_lib ai_router ai-router "0,1" || exit /b 1

python main.py --auto-account %*
set "APP_EXIT_CODE=%ERRORLEVEL%"
if "%APP_EXIT_CODE%"=="0" exit /b 0

echo.
echo   Программа остановлена с ошибкой %APP_EXIT_CODE%. Смотрите сообщение выше.
pause
exit /b %APP_EXIT_CODE%

:: Локальная копия в %USERPROFILE% важнее копии с GitHub; старая версия обновляется.
:ensure_lib
python -c "import sys, %1 as m; sys.exit(tuple(map(int, m.__version__.split('.')[:2])) < (%~3))" > nul 2>&1
if not errorlevel 1 exit /b 0
if exist "%USERPROFILE%\%1\pyproject.toml" (
    echo   Ставлю общую библиотеку %1...
    python -m pip install -e "%USERPROFILE%\%1" -q
) else (
    echo   Ставлю общую библиотеку %1 с GitHub...
    python -m pip install --upgrade "git+https://github.com/biolog-end/%2.git" -q
)
if errorlevel 1 (
    echo   Не удалось установить %1. Смотрите ошибку выше.
    pause
    exit /b 1
)
exit /b 0
