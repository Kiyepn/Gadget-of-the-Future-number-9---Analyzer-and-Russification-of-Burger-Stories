# v1.8.0 — TextractorCLI, выборы и типы событий

Промежуточный релиз после код-ревью v1.7.0. Главное: нативные Win32-игры
(Steins;Gate и другие) теперь можно переводить точным текстом через
TextractorCLI или через буфер LunaTranslator; Ren'Py-хук понимает выборы,
интерполяцию и диалоговые теги; авто-OCR не вызывает WinOCR на статичном кадре.
Версия: **1.8.0**.

## 1. TextractorCLI и LunaTranslator (нативные Win32-игры)

- `brain/hooks/textractor.py`: новый `TextSource` поверх `TextractorCLI.exe`.
  Запускает CLI, пишет `attach -P<pid>`, читает UTF-16-LE stdout, разбирает
  строки `[handle:pid:addr:ctx:ctx2:name:hookcode:dll:function] text`, отдаёт
  `TextEvent(source="textractor", engine="textractor", kind="dialogue",
  meta={"hook","name","dll","function","pid"})`. PID берётся явно или ищется
  по имени exe через `tasklist`; есть маска H-кода (`HSN-*`, `HW-4*14`).
  Гаджет **не внедряет DLL** — только запускает CLI, который делает это сам.
- Настройки в `data/settings.json`:
  ```json
  "hook_textractor_enabled": true,
  "hook_textractor_path": "",
  "hook_textractor_process": "Game.exe",
  "hook_textractor_pid": 0,
  "hook_textractor_hook": ""
  ```
  `hook_textractor_path` — путь к `TextractorCLI.exe` или папке (пусто — поиск
  рядом с лаунчером, в `data/` и `PATH`). Для Steins;Gate Steam процесс —
  `Game.exe`. `hook_textractor_hook` — необязательный фильтр; пусто — все хуки.
- **LunaTranslator через буфер (проще):** включи в LunaTranslator вывод
  *исходного* текста в буфер обмена и в гаджете чекбокс «Ловить текст из
  буфера обмена». `clipboard.py` теперь доверяет `LunaTranslator.exe`,
  `LunaTranslator_admin.exe`, `LunaTranslator_debug.exe`, `Textractor.exe`,
  `TextractorCLI.exe` — даже если цель защиты задана как exe игры и фокус не на
  игре. При цели = самому LunaTranslator принимается текст от helper'а или с
  пустым владельцем. Свои процессы по-прежнему отклоняются.
- TextractorCLI в архив не входит (сторонний GPL-проект); LunaTranslator уже
  установлен у пользователя в `Downloads\LunaTranslator_x64_v12.1.4.4`.
- Живого прогона с реальным TextractorCLI/Steins;Gate не было (CLI в окружении
  отсутствует): протокол проверен тестами и fake-CLI.

## 2. Выборы, интерполяция и метаданные Ren'Py

- `TextEvent` получил `kind` (`dialogue` / `choice` / `narration`),
  `engine` (`renpy`, `textractor`, …) и `meta` (например, `{"mode":"nvl"}`).
- Ren'Py-мод перехватывает `display_menu` (экранные и legacy-меню) и отправляет
  все выбираемые пункты одного меню одним событием `kind="choice"` (по строке
  на пункт). Выборы **не попадают в память диалога и лор**; карточка держится
  до следующей реплики. `narration` (who пуст) пишется в память, но лор не
  запускает.
- Мод подставляет `[переменные]` через `renpy.exports.substitute(...,
  translate=False)` (fallback — `renpy.substitutions.substitute`, затем
  исходный текст): `[player_name]` больше не уходит в модель как есть.
- `{w}`, `{p}` и их варианты с `=…` убираются, реплика переводится целиком.
  Пара `"…{nw}"` + `"…{fast}…"` придерживается до 0.8 с: промежуточный
  фрагмент отбрасывается, уходит полная вторая реплика. Одиночный `{nw}` по
  таймауту всё же отправляется. Текст после `{done}` игнорируется.
- Каждое сообщение несёт `engine="renpy"`, `kind` и `meta={"mode":"adv"|"nvl"}`.

## 3. Общий локальный сервер

- `brain/hooks/local_server.py` — `LocalJsonHookServer`: loopback 127.0.0.1,
  токен через `hmac.compare_digest`, hello/ack, очередь, лимиты, таймауты.
  `renpy_server.py` стал совместимым наследником.
- Сервер принимает `kind`, `engine`, `meta` (meta — только простые значения,
  ≤16 ключей, ≤4096 символов JSON); неизвестный/пустой kind → `dialogue`;
  старый протокол без новых полей работает. Это база для будущих движков
  (RPG Maker, Unity и т.п.).

## 4. Авто-OCR: пропуск неизменного кадра

- `frame_signature()` — уменьшенная 32×32 grayscale-копия; `frame_changed()` —
  средняя попиксельная разница > 1.5. Если кадр не изменился, WinOCR не
  вызывается. Смена области, `reset()`/пауза и ошибка OCR сбрасывают отпечаток.
  На не-PIL grabber поведение прежнее.
- Предобработка (grayscale/контраст/инверсия) в эту итерацию не входит.

## Что не входит

- Плагин RPG Maker MV/MZ и TyranoScript.
- HTTP-endpoint для XUnity.AutoTranslator / Unity.
- Frida/C++-инъекции в основной exe (не добавлялись; идея остаётся внешним
  R&D-инструментом).
- Живой тест на настоящем Ren'Py 7/8 и на реальном TextractorCLI + Steins;Gate:
  мод проверен исполняемым fake-harness и compile-проверками, Textractor — тестами
  протокола.

## Проверка и артефакты

- Полный прогон: **1047 тестов, OK** (было 916; +131).
- Сборка: `build.bat` → `BUILD_EXIT=0`; `dist\GadgetOfTheFuture\GadgetOfTheFuture.exe`.
- ZIP: `dist\GadgetOfTheFuture-v1.8.0.zip`, **23.61 МБ** (24 758 505 байт),
  1153 записи, `testzip() == None`, без данных пользователя.
  SHA-256: `4e9f160ca92c54c078005182e370b8961040dbf9ff2934109d10ede2a1555cff`.
- Замороженный лаунчер v1.8.0 открылся (заголовок «Гаджет Будущего — лаунчер
  v1.8.0») и закрылся штатно, exit 0, пустой stderr.
- В `Analysis-00.toc` присутствуют `brain.hooks.local_server` и
  `brain.hooks.textractor`; `requirements.txt` не менялся по составу.
- Пользовательские данные в `dist\...\data\` сохранены (settings, memory,
  characters, glossary, web_cache, gadget.log), в ZIP их нет.
