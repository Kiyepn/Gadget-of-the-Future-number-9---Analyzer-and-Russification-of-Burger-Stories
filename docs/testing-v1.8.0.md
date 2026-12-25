# Тестирование v1.8.0 (TextractorCLI, выборы, kind/engine/meta, OCR-кадр)

Дата прогона: 25.12.2026. Репозиторий: `C:\Users\Mr Kiyepon\Desktop\GadgetOfTheFuture`.

## Автотесты

```
python -m unittest discover -s tests -v
```

Ожидаемый результат: **1047 тестов, OK** (в v1.7.0 было 916; +131).
Последний полный прогон: `Ran 1047 tests in 49.523s — OK`.

| Набор | Тестов | Что проверяет |
| --- | ---: | --- |
| `test_hook_kinds.py` (новый) | 19 | `TextEvent.kind/engine/meta`, `with_text`, `normalize_kind`; choice обходит UI/min_chars/own-UI, но не русский; `kind` в ключе дедупликации; выбор/наррация не схлопываются с репликой; маршрутизация main: choice/narration не запускают лор, choice не пишет память; промпт choice; настройки `hook_textractor_*` |
| `test_local_server.py` (новый) | 23 | `LocalJsonHookServer`: loopback, токен, hello/ack, очередь, лимиты; `kind`, `engine`, `meta` (санитайз, ограничения, неизвестный kind → dialogue); старый протокол; `RenpyHookServer` как совместимый наследник |
| `test_hook_textractor.py` (новый) | 50 | `parse_textractor_line` (meta, hex PID, Unicode/японский, без meta, мусор, обрезка); `parse_tasklist_csv`/`find_pid_by_exe`; `TextractorSource` на fake-CLI: attach/detach, PID/finder/process, маска hook, очередь, reset, EOF, stop, ошибки exe/PID/popen/pipe |
| `test_hook_clipboard.py` | 63 | прежние 52 + 11 на helper-trust: Luna/Textractor при цели-игре; цель-helper с пустым/helper-владельцем; чужой владелец/свои процессы отклоняются |
| `test_hook_renpy.py` | 121 | прежние + выборы `display_menu`, интерполяция, `{w}/{p}/{nw}/{fast}/{done}`, `engine/kind/meta`, fake-execution мода; серверные поля |
| `test_hook_runtime.py` | 23 | прежние + сборка `TextractorSource` по настройкам, путь/папка exe, отсутствие CLI/процесса, порядок источников |
| `test_hook_screen.py` | 91 | прежние + frame signature/changed, пропуск OCR на том же кадре, шум не запускает OCR, `reset`/ошибка OCR/смена кадра |
| `test_launcher.py` + `test_launcher_modules.py` | 120 + 68 | без изменений; проходят после правки подсказок |
| `test_packaging.py` | 5 | состав requirements, BOM build.ps1, финальное сообщение про пустую `data\` |

Целевые прогоны:

```
python -m unittest tests.test_hook_renpy tests.test_local_server
  → Ran 144 tests in ... OK
python -m unittest tests.test_hook_textractor tests.test_hook_clipboard
  → Ran 113 tests in ... OK
python -m unittest tests.test_hook_kinds tests.test_hook_runtime tests.test_hook_screen
  → OK
```

## Что проверено и как

### Оффлайн-пауза / модель / персонажи (v1.7.0 → сохранено)

- `OfflinePauseTests`: пустая выдача DuckDuckGo не ставит `_OFFLINE_UNTIL`;
  `fetch_character_lore` продолжает fallback-запросы; `RequestException` ставит
  паузу. 286 тестов web/llm/lore/characters — OK.
- `_unknown_terms_from_model`: модель из `settings["ollama_model"]`,
  fallback `config.MODEL_NAME`, `deepseek` → `[]`.
- `analyze_character`: `ALICE:` при сохранённой `Alice` поток не создаёт.

### kind / выборы / маршрутизация

- `TextEvent(text="Yes\nNo", kind="choice")` доходит до перевода с
  `kind="choice"`; `llm_engine.translate` для choice не вызывает
  `save_memory`, а `_build_translation_prompt` добавляет инструкцию
  `CHOICE MENU ... keep the same line breaks`.
- `main._process_hook_event`: choice → лог «Выбор: …», `analyze_character` не
  вызывается; narration → лог «Текст: …», лор не вызывается, память пишется;
  dialogue → прежняя форма вызова `translate(text)` и лор работает.
- `_overlay.show_translation(..., kind, engine, meta)`; choice
  `_auto_hide_ms = 0` (ждёт выбора игрока), старые вызовы с 2 аргументами
  работают.
- `CleaningPipeline`: `choice` не отсеивается как UI (`Back`, `No`,
  `Options`) и не требует `min_chars`; `kind` входит в ключ; одинаковый текст
  choice и dialogue — два события; повтор choice в окне дедупликации —
  `duplicate`.

### Ren'Py-мод (fake-harness, без настоящего Ren'Py)

- `render_hook_script()` — Python-2/3-совместимый шаблон; тесты проверяют
  отсутствие f-строк/nonlocal и исполняют мод в `_FakeRenpy`-окружении.
- `display_menu`: подписи выбираемых пунктов (`value is not None`),
  `[var]`-подстановка, снятие тегов, одно событие `kind="choice"`,
  `speaker=""`, `engine="renpy"`, `meta.mode`.
- `{nw}`+`{fast}`: промежуточный фрагмент не уходит при паре; одиночный
  `{nw}` уходит по таймауту; `{fast}` без пары — полный текст; `{done}`
  обрезает хвост.
- `{w}`, `{p}` удаляются; реплика уходит целиком.
- **Не проверено живым Ren'Py 7/8**: в окружении нет поднятого Ren'Py-проекта;
  сигнатуры проверены по исходникам Ren'Py 8.5.2 (AQUA) и fake-harness.

### TextractorCLI

- Протокол взят из открытого `textractor-py` (`attach -P<pid>\n`,
  UTF-16-LE, формат `[handle:pid:addr:ctx:ctx2:name:hookcode:dll:function] text`).
- `TextractorSource.start()`: проверяет exe, PID (явный/`tasklist`),
  запускает fake-Popen, пишет attach, читает строки; `poll()` отдаёт
  `TextEvent` с meta; фильтр hook (`fnmatchcase`); `stop()` → detach,
  закрывает stdin, terminate, join.
- **Живого TextractorCLI и Steins;Gate в окружении нет** — протокол не
  проверен на настоящей сборке CLI. Если формат строк другой, нужен лог
  `[Hook:textractor]` / консоли.

### LunaTranslator / clipboard

- В `Downloads\LunaTranslator_x64_v12.1.4.4` найдены `LunaTranslator.exe`,
  `LunaHook*.dll` и `textio/textoutput/clipboard.py`; в
  `userconfig/config.json` сейчас `"textoutputer": {"clipboard": {"use": false,
  "origin": true, "trans": false}}`. Для работы: включить `use: true`
  (вывод оригинала в буфер).
- Юнит-тесты helper-trust подтверждают: цель-игра + owner/foreground
  `LunaTranslator.exe` → accept; цель `LunaTranslator.exe` + owner пуст/helper
  + foreground `Game.exe` → accept; чужой owner → reject; свои процессы →
  reject.
- Живой прогон LunaTranslator + Steins;Gate не выполнялся (не запускались
  пользовательские приложения/игра).

### Авто-OCR: frame skip

- `FrameChangeSkipTests` (PIL): одинаковый кадр → OCR вызывается один раз;
  изменённый → снова; одиночный шумный пиксель → OCR не перезапускается;
  `reset()` → OCR снова; ошибка OCR не кэширует кадр; `frame_signature` для
  не-PIL = None (старое поведение).
- Порог `FRAME_DIFF_THRESHOLD = 1.5` (средняя разница 0..255 на 32×32).

## Сборка v1.8.0

- `build.bat` → `BUILD_EXIT=0`.
- `dist\GadgetOfTheFuture\GadgetOfTheFuture.exe` (v1.8.0, Lightweight).
- `dist\GadgetOfTheFuture-v1.8.0.zip` — **24 758 505 байт (23.61 МБ)**, 1153
  записи, `testzip() == None`, одна папка `GadgetOfTheFuture/`, пустая `data/`.
- SHA-256: `4e9f160ca92c54c078005182e370b8961040dbf9ff2934109d10ede2a1555cff`
  (совпадает с `.sha256`).
- В `build\GadgetOfTheFuture\Analysis-00.toc` есть `brain.hooks.local_server`,
  `brain.hooks.textractor`; новых missing-module предупреждений нет.
- Замороженный лаунчер: окно с заголовком «Гаджет Будущего — лаунчер v1.8.0»;
  закрылось штатно, exit 0, stderr пуст.
- Замороженный переводчик `--run-translator --no-overlay`: стартовал с
  версией 1.8.0, Windows OCR и hook-источниками (в текущих настройках dist —
  буфер обмена + авто-OCR области); ошибок импорта `local_server`/`textractor`
  нет. Смоук использовал реальные настройки dist, поэтому в `gadget.log`
  добавились строки запуска 15:01; `memory.json`/`settings.json` не менялись,
  провайдер — локальная Ollama (ключ DeepSeek пуст).
- Пользовательские данные в `dist\...\data\` сохранены (settings 903 Б,
  memory, characters, glossary, web_cache, gadget.log 54 146 Б); в ZIP их нет.
- `requirements.txt` не менялся в этой итерации (pystray/numpy убраны в
  коммите 928fbd7); BOM `build.ps1` сохранён; `test_packaging.py` — OK.

## Не выполнено / следующий шаг

1. Живой Ren'Py-прогон: установить новый мод в AQUA/синтетический проект,
   проверить выборы, `[var]`, `{nw}`/`{fast}` на реальном рантайме.
2. Живой TextractorCLI + Steins;Gate: скачать CLI, указать
   `hook_textractor_process=Game.exe`, проверить, что строки и H-коды
   соответствуют парсеру; при необходимости добавить/поправить фильтр
   служебных строк.
3. LunaTranslator: включить вывод оригинала в буфер и проверить цепочку
   `LunaTranslator → буфер → гаджет` на Steins;Gate.
4. RPG Maker MV/MZ-плагин, TyranoScript, XUnity HTTP-endpoint —
   после подтверждения первых трёх пунктов.
