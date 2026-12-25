# Тестирование v1.7.0 (hook-режим)

## Автотесты

```
python -m unittest discover -s tests -v
```

Ожидаемый результат: **1110 тестов, OK** (было 353 в v1.6.1). Полный прогон не
пишет в боевой журнал, не трогает реальный буфер обмена, экран и игры.

| Набор | Что проверяет |
| --- | --- |
| `test_hook_cleaning.py` | `TextEvent`, нормализация, теги Ren'Py, фильтры (русский, UI, ссылки, код, сервисные фразы), склейка/дедупликация, настройки `hook_*` |
| `test_hook_clipboard.py` | `ClipboardSource`: игнор старого буфера, sequence, защита по целевому процессу/активному окну/окну доверия, свои процессы, сбои ридера, `reset()` |
| `test_hook_renpy.py` | шаблон `.rpy` (вызов setup, отсутствие Py3-only конструкций), `detect_renpy_game`, установка/удаление, резервные копии и восстановление, несколько игр, безопасность, `RenpyHookServer`: токен, hello, line, мусор, лимиты, порт 0 |
| `test_hook_screen.py` | `ScreenRegionSource`: интервал, изменение текста, пустой кадр, сбои, `reset`; `region_select`: протяжка, мультимонитор, `parse_result`, обработчики Tk на фейковом окне; Win32-прототипы `_configure_user32` и видимость игры под своим оверлеем |
| `test_hook_overlay_mask.py` | исключение оверлея из захвата (`WDA_EXCLUDEFROMCAPTURE`), запасная маска карточки в снимке, список масок (лаунчер/панель задач), `Overlay.get_bounds()`, ограничение области окном игры, `game_window_visible`, передача `mask_provider`/`region_provider`/`visibility_check` из runtime |
| `test_hook_manager.py` | опрос источников, сбои, таймауты, склейка, дубли, приоритет источников, `reset`, `flush` |
| `test_hook_runtime.py` | сборка источников по настройкам, порядок, ошибки конфигурации, старт/стоп; источник авто-OCR остаётся активным, если окно игры на старте вне области |
| `test_hook_integration.py` | `main.py`: hook-цикл, классический цикл, `speaker` в промпте и `translate`, `--select-region` |
| `test_overlay.py` | окно и стили оверлея, видимость на экране, click-through; режим «поверх текста»: совпадение окна с областью в DPI- и non-DPI-процессе, автоподбор шрифта, отсутствие автоскрытия, живые переключения, fallback без области |
| `test_launcher.py` | режимы захвата, установка/удаление хука (моки), выбор области (включая скрытие/возврат лаунчера), позиция «Поверх текста игры» и подсказки, персистентность, GUI-тесты |
| `test_launcher_modules.py` | новые модули `brain/launcher_*`: темы, ярлыки, проверка/загрузка Ollama (API и CLI), управление Ren'Py-хуком и цель буфера, 68 тестов |
| `test_packaging.py` | `requirements.txt` без `pystray`/`numpy`, `numpy` только в EasyOCR, состав Windows OCR, сообщение `build.ps1` про пустую `data\`, UTF-8 BOM |
| остальные | регрессии v1.6.x: перевод, лор, провайдеры, OCR, оверлей, веб-поиск |

## Живые проверки

### Ren'Py 8.5.2 (синтетический проект на рантайме AQUA)
- Установлен настоящий мод (`install_hook`) во временную папку данных.
- Запущен `RenpyHookServer`; игра: `define e = Character("Eileen")`, две реплики.
- Получено: `hello`, `{"speaker": "Eileen", "text": "Hello from the RenPy 8 hook test."}`,
  `{"speaker": "", "text": "Narrator line from the test."}`.
- `uninstall_hook()` удалил `.rpy` и `.rpyc`.

### Ren'Py 7.3.5 (синтетический проект на рантайме Milk outside a Bag of Milk)
- Тот же сценарий; игра запускалась с `RENPY_SKIP_MAIN_MENU=1` (в синтетическом
  проекте нет меню), потому что exe Ren'Py 7 запускает игру дочерним процессом.
- Получено: `hello` + обе реплики с говорящими; мод (Python 2.7-совместимый)
  отработал без ошибок.

### AQUA 8.5.2 (настоящая игра пользователя)
- `detect_renpy_game` → `AQUA.exe`, `8.5.2.26010301`.
- Установка хука во временную папку данных, запуск игры, `hello` + первая
  реплика; затем `uninstall_hook()` — файлы `.rpy`/`.rpyc` удалены, игра не
  изменена.
- Игра запускалась с `RENPY_SKIP_MAIN_MENU=1`, чтобы сразу попасть в сюжет.

### Авто-OCR
- Реальный снимок области 1280×720 через `grab_region()` + `WinOCR` распознал
  текст экрана (проверка связки Pillow + Windows OCR).
- Сквозной прогон `main.py --no-overlay` с включённым авто-OCR: тестовое окно
  Tk с английским текстом в области `[200, 200, 1000, 200]`; в журнале
  `[Hook:screen] Текст: …` и `Перевод: …` (Ollama `translategemma:4b`).
- **Найдено и исправлено живым тестом:** `PIL.ImageGrab.grab(include_layered_windows=False)`
  всё равно захватывал слоистый Tk-оверлей (DWM композитит его в экран), и
  авто-OCR переводил собственный перевод по кругу. Теперь `Overlay` вызывает
  `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` (Windows 10 2004+):
  проверка «снимок до/после показа карточки» дала 0 изменившихся пикселей в
  области карточки (только курсор). На старых Windows остаётся запасная маска
  прямоугольника карточки в `ScreenRegionSource`.
- Повторный сквозной прогон с включённым оверлеем (`overlay_position=top-left`,
  окно 1000×500 поверх области): OCR стабильно читает только текст игры,
  строки «ГАДЖЕТ БУДУЩЕГО» и перевода в журнале OCR отсутствуют, зацикливания
  нет.
- Настоящее полноэкранное окно выбора области проверено автоматической
  протяжкой мышью: `python main.py --select-region <json>`, протяжка
  (300, 300) → (900, 600) дала `{"region": [300, 300, 600, 300]}` — координаты
  физические, DPI-масштаб 125% учтён.

### Сквозной `main.py` с Ren'Py-хуком
- Временная папка данных с копией `settings.json` (Ollama, оверлей выключен),
  настоящий `install_hook()` в синтетическую Ren'Py 8-игру, запуск
  `python main.py --no-overlay`, затем игры.
- В журнале: `Ren'Py-хук: слушаю 127.0.0.1:…`, `Ren'Py-хук подключился.`,
  `[Hook:renpy] Текст: Eileen: …`, `Перевод: …`, затем вторая реплика
  рассказчика; фоновый лор отработал. Хук удалён после теста.

### Сквозной `main.py` с буфером обмена
- `hook_clipboard_enabled=true`, цель пуста; через PowerShell в буфер положена
  английская строка. В журнале: `[Hook:clipboard] Текст: …` и `Перевод: …`.
  Содержимое буфера после теста восстановлено вручную.

### Сборка v1.7.0 и замороженный exe
- `build.bat` → `BUILD_EXIT=0`: `dist\GadgetOfTheFuture\GadgetOfTheFuture.exe`,
  `dist\GadgetOfTheFuture-v1.7.0.zip` (23.63 МБ), `.sha256`
  `0c91857f934f7e4d361bcab9a267894507fc60f169bca343e9e7aea1c6417a29`.
  `winrt` на месте, `torch`/`easyocr` отсутствуют.
- В ZIP нет `settings.json`, `memory.json`, `characters.json`, `glossary.json`,
  `gadget.log`, `renpy_hook.json` — внутри одна папка `GadgetOfTheFuture/`:
  exe, `_internal`, `config.py`, `README.txt`, `LICENSE` и пустая `data/`.
  `zipfile.testzip()` — без ошибок (1153 записи).
- Замороженный лаунчер открывается: заголовок «Гаджет Будущего — лаунчер v1.7.0».
- `GadgetOfTheFuture.exe --select-region <json>` открыл полноэкранное окно;
  протяжка (350, 350) → (850, 650) дала `{"region": [350, 350, 500, 300]}`.
- `GadgetOfTheFuture.exe --run-translator --no-overlay` + Ren'Py-хук в
  синтетической игре: в журнале `Ren'Py-хук: слушаю 127.0.0.1:…`,
  `Ren'Py-хук подключился.`, `[Hook:renpy] Текст: Eileen: …`, `Перевод: …`,
  затем фоновый лор. Значит, `brain.hooks.*` попали в exe.
- `GadgetOfTheFuture.exe --overlay-test --seconds 2` отработал (в журнале
  «Тест оверлея v1.7.0»).
- `GadgetOfTheFuture.exe --run-translator --no-overlay` с тестовым окном
  (`python.exe` в тестовом `renpy_hook.json`) и областью `[0, 0, 1500, 800]`:
  журнал `Авто-OCR: область ограничена окном игры python.exe: (0, 0, 1018, 547)`,
  OCR прочитал только текст окна, перевод получен; рабочий стол/лаунчер не
  попали. Значит, исправления авто-OCR вошли в exe.
- `GadgetOfTheFuture.exe --run-translator` с `overlay_position="region"` и
  областью `[1120, 150, 960, 400]`: окно оверлея `(1120, 150, 2080, 550)`,
  аффинити `0x11`; авто-OCR прочитал изменившийся текст под оверлеем, в журнале
  два перевода. Значит, режим «поверх текста» вошёл в exe.
- Замечание: `build.ps1` требует UTF-8 BOM (Windows PowerShell 5.1); BOM
  восстановлен после правок.
- `build.ps1` теперь сам ищет рабочий Python 3 (`GADGET_PYTHON`, затем `python`
  из PATH и типовые места установки): в этой сессии `python` из PATH вёл на
  заглушку Microsoft Store, из-за чего первая сборка упала на `pip`. Повторная
  сборка обычным `build.bat` прошла с `BUILD_EXIT=0`.

### Повторный прогон после замечаний пользователя (23:40–23:58)
Первый прогон на AQUA выявил два дефекта; оба воспроизведены по журналу
`data/gadget.log` и исправлены до публикации.

**Что было в журнале пользователя**
- Ren'Py-хук работал: `[Hook:renpy] Текст: That stupid fucking abno...` и
  переводы реплик AQUA присутствуют.
- Буфер обмена: источник стартовал (`Буфер обмена: захват включён — только из
  «AQUA.exe»`), но ни одного `[Hook] [буфер обмена]` и ни одного отказа
  «посторонний процесс» в журнале нет. Значит, в буфер не попадал текст из игры:
  в AQUA не был включён clipboard voicing (`Shift+C`). Подсказка в лаунчере
  говорила только про защиту и не объясняла, что `Shift+C` нужно нажать.
- Авто-OCR: область `[98, 966, 2001, 471]` включала видимый лаунчер и рабочий
  стол; OCR переводил `gadget.log`, кнопки лаунчера, иконки игр и т.п.

**Проверка причин**
- Синтетический Ren'Py 8.5.2: скрипт включает clipboard voicing и вызывает
  `renpy.display.tts.speak(...)`; буфер получает текст, владелец буфера пустой
  (`owner=''`), что ожидаемо для SDL.
- `ClipboardSource(target_process="AQUA.exe")` с реальным Ren'Py-процессом
  принял два текста: `Clipboard guard probe one.`, `Clipboard guard probe two.`
  (владелец пустой; сработало окно доверия по активному окну AQUA.exe). Значит,
  технически буфер работает; не хватало `Shift+C` и подсказки.
- `find_game_window_rects(["AQUA.exe"])` находит окно AQUA
  `(-9, 51, 2569, 1449)`; лаунчер — `(1671, 209, 818, 1197)`.
- E2E авто-OCR с тестовым окном: область `[0, 0, 1500, 800]` ограничена окном
  игры `(0, 0, 1018, 547)`, OCR прочитал только текст окна; с включённым
  оверлеем — один перевод без самоперевода. Видимость окна игры проверена на
  Waterfox/лаунчере; при перекрытии окна игры OCR пропускает кадр.
- Отдельно: при попытке снять экран AQUA, пока поверх неё были DSH/Waterfox,
  OCR прочитал именно чат, а не игру. Это подтверждает необходимость проверки
  «окно игры на переднем плане»: иначе OCR переводит то, что видно поверх игры.

**Что исправлено**
- Подсказки про `Shift+C`: чекбокс, подсказка под ним, статус при включении,
  журнал, стартовая карточка; через 10 с без текста из игры — предупреждение в
  журнале и подсказка в карточке. Если хук установлен, явно сказано, что буфер
  не обязателен.
- Авто-OCR: лаунчер скрывается на время выбора области; область ограничивается
  окном Ren'Py-игры (и подстраивается, если игру запустили позже); видимые части
  лаунчера и панели задач маскируются; при перекрытии окна игры чужим окном
  кадр пропускается; строки интерфейса гаджета отбрасываются слоем очистки;
  тексты подсказок в лаунчере и окне выбора уточнены.
- Добавлены тесты на маски-списки, ограничение области, динамический
  `region_provider`, `visibility_check`, скрытие/возврат лаунчера и подсказки
  буфера.

### Перевод поверх текста новеллы (21:04–21:12)
Новый режим `overlay_position="region"`: окно оверлея занимает область
`hook_screen_region`.
- Автотесты: `RegionGeometryHelperTests` (перевод physical→Tk, нормализация
  области), `test_region_position_matches_selected_area_and_persists`
  (совпадение окна с областью, автоподбор шрифта, отсутствие автоскрытия),
  fallback без области, живое переключение `update_config`, настройки и UI
  лаунчера. Полный прогон — **1110 тестов, OK**.
- Ручной/живой прогон (debug-скрипт):
  - DPI-неосведомлённый процесс, область `[100, 200, 800, 300]` →
    окно `640x240+80+160` (Tk-координаты), `auto_hide_ms=0`, шрифт 24 px,
    перевод не скрылся после 3 с при `overlay_duration=3`;
  - DPI-осведомлённый процесс (как `main.py`), область `[98, 966, 2001, 471]` →
    окно `2001x471+98+966`, шрифт 40 px, перевод и строка `EN:` помещаются;
  - WDA-аффинити `0x11` у окна; `get_bounds()` возвращает None, значит
    авто-OCR не маскирует область;
  - showcase-снимок: `docs/overlay-over-text-v1.7.0.png` — перевод поверх
    текста макета новеллы.
- E2E с авто-OCR и оверлеем: второй (изменённый) текст прочитан и переведён,
  пока оверлей занимал область; окно оверлея при этом имело аффинити `0x11`.
  В окружении с открытыми DSH/лаунчером первый кадр иногда снимался с
  перекрывающего окна (ограничение видимости, а не режима) — для реальной игры
  её окно должно быть на переднем плане, как и требует подсказка.
- Сборка: см. раздел ниже (хеш и размер обновлены после пересборки).

### Дедупликация OCR-«дрожания» (21:25–21:31)
По журналу пользователя (`data/gadget.log`, 21:24:35–21:25:10) один и тот же
диалог переводился повторно:
- `"But in this case, by 'unknown' ..."O Rintaro` →
  `"..."C Rintaro` → `"..."U Rintaro` — 4 перевода и 4 веб-поиска одной реплики;
- `"Hey, Mayuri. Can I use these paper cups?"O` → `"Hey, Mayuri. Can I use these
  paper` → `"Hey, Mayuri. Can I use these paper CUPS?"O` — 7 переводов за 17 с.

Причина: `CleaningPipeline` сравнивал ключи точно, а OCR-«дрожание» меняет
регистр/пунктуацию/хвост/имя говорящего и обрезает последнюю строку. Плюс
дедупликация смотрела только на последнюю выданную реплику и только в пределах
`hook_dedupe_window` (15 с), а строка висела дольше.

Исправлено:
- `ScreenRegionSource` не отдаёт событие, если новый OCR-текст — вариация
  предыдущего (`same_utterance_key`: префикс или `SequenceMatcher ≥ 0.90` для
  длинных строк); канонизируется более полный вариант;
- `CleaningPipeline` помнит все варианты текущей реплики (`_current_keys`):
  для OCR совпадение с любым из них — дубль **без ограничения по времени**;
  после выдачи другой реплики набор вариантов сбрасывается, поэтому
  `Yes.` → `No.` → `Yes.` на экране снова переводится;
- кандидат в ожидании сохраняет самый полный вариант; таймер стабильности
  сбрасывается только при существенном удлинении (набор текста), а не при
  восстановлении OCR-хвоста;
- короткие реплики (`Yes.`/`No.`) сравниваются только точно.

Тесты: `SameUtteranceKeyTests` (4), `PipelineTests` (+5), `ScreenRegionSource`
(+2); полный прогон — **1110 тестов, OK**. Живой прогон: те же варианты, что в
журнале, через `ScreenRegionSource` + `CleaningPipeline` дают один перевод;
новая строка переводится сразу. В журнале больше нет серии одинаковых
`[Hook] [авто-OCR области]` на одну реплику.
- Замороженный exe (`--run-translator --no-overlay`), тестовое окно с
  `Hey, Mayuri. Can I use these paper cups?`: через несколько секунд текст
  заменён на `...paper CUPS?` (регистр), затем на `Hey, Mayuri. Can I use these
  paper` (обрезанный хвост). В журнале остался **один** `[Hook:screen]` и один
  `Перевод:`; после смены на `Sure, take as many as you want.` появился второй.
  Это тот же сценарий, что был в журнале пользователя, но в замороженной сборке.

### Повторный тест: короткая реплика с O/C (21:37–21:43)
После первой версии дедупликации пользователь всё ещё видел повторы:
`"Um, sure. I guess so." O` → `C` → `O` → `C` — 5 переводов короткой строки.
Причина: сходство для коротких текстов (< 24 символов) не применялось, а
одиночная буква после закрывающей кавычки — шум мигающего индикатора «далее»
(OCR читает его как O/C/U).

Исправлено:
- `strip_ocr_tail_noise` убирает одиночную букву после закрывающей кавычки или
  точки (`"..." O` / `"..."C`, `Yes. O`); обычный текст и имя после кавычек не
  затрагиваются;
- `clean_event` (OCR) и `ScreenRegionSource` используют очищенный текст, поэтому
  короткая реплика получает одинаковый ключ и дедуплицируется точно;
- тесты: `test_short_ocr_tail_noise_is_one_line`, тесты
  `SameUtteranceKeyTests`, `test_ocr_short_line_tail_letter_is_not_emitted` (+4);
полный прогон — **1110 тестов, OK**.
- Замороженный exe, точный сценарий из журнала: `"Um, sure. I guess so." O` →
  `C` → `O` — один `[Hook:screen]`, один `Перевод:`; после смены на
  `Sure, take as many as you want.` — второй перевод. В журнале переведённый
  текст без хвостовой буквы: `"Um, sure. I guess so."`.

Попутно: `build.ps1` при пересборке терял `renpy_hook.json`, `hook-backups/` и
`gadget.log` — из-за этого в журнале 21:37 появилось `Ren'Py-хук не установлен`,
хотя `.rpy` в AQUA остался. Теперь эти файлы сохраняются и возвращаются после
ZIP (в архив не попадают). Состояние хука AQUA восстановлено (порт 52656).

### Размер текста в «поверх текста» (21:53)
Жалоба: ползунок «Размер текста» не меняет перевод. Причина: в `_draw_region`
размер считался как `max(overlay_font_size, 10% высоты области)`; при высоте
469 px авторазмер давал 40 px, поэтому значения 18–30 не влияли.

Исправлено: в режиме «поверх текста» `font_size = clamp(overlay_font_size,
11..40)`; автоуменьшение срабатывает только если текст не помещается в
область; строка `EN:` использует `font_size - 5` и скрывается при нехватке
места. Изменение применяется на лету через `update_config`.

Тест `test_region_font_size_follows_user_setting_live`: 14 → 30 → 40 → 18 px,
`debug_hwnd_info()["font_size"]` совпадает с настройкой; существующий тест
геометрии теперь ждёт ровно заданный 14 px (а не авторазмер). Полный прогон —
**1110 тестов, OK**.
- Живой прогон на текущей области пользователя `[619, 970, 1258, 469]`:
  `overlay_font_size` 18 → 30 → 40 дал `font_size` 18 / 30 / 40; окно осталось
  `1258x469+619+970`; скриншот при 40 px — перевод занимает область, `EN:`
  скрывается, потому что не помещается. Изменение применяется на лету.

### Границы Ren'Py-хука: Steins;Gate (22:06)
Пользователь попробовал поставить хук в **Steins;Gate** (Steam, appid 412830) и
получил отказ. Проверено: игра лежит в
`C:\Program Files (x86)\Steam\steamapps\common\STEINS;GATE`; там `Game.exe`,
`USRDIR/`, `.mpk` (в т.ч. `script.mpk`), `bink2w32.dll`, `languagebarrier/` —
это MAGES. engine, а не Ren'Py (нет `renpy/` и `.rpa`). Ren'Py-хук добавляет
`.rpy`-мод в `game/` и с другим движком работать не может; это не ошибка
установки. Для Steins;Gate/Unity и других игр — авто-OCR области (и при желании
«Поверх текста»); true-хук для MAGES. потребовал бы отдельного
LanguageBarrier-плагина/разбора `script.mpk`.

UI уточнён: кнопка «Установить Ren'Py-хук…», подсказка в карточке
`HOOK_SCOPE_HINT`, ошибка при выборе не-Ren'Py папки упоминает Steins;Gate и
авто-OCR. Тест `test_hook_scope_hint_explains_renpy_only_and_auto_ocr`;
полный прогон — **1110 тестов, OK**.

### Исправления после код-ревью (25.12.2026)
Полный прогон после всех изменений: **1110 тестов, OK** (46.6 с; было 813).
Добавлено 103 теста.

1. **Оффлайн-пауза DuckDuckGo.** `OfflinePauseTests` (11 тестов):
   `search_duckduckgo` с пустыми `_instant_answer`/`_html_search` не меняет
   `_OFFLINE_UNTIL`; `fetch_character_lore` при пустом первом запросе реально
   делает второй запрос и возвращает лор; `Timeout`/`ConnectionError` из
   Instant Answer и HTML ставят паузу, и следующий поиск уже не ходит в сеть;
   битый JSON (`JSONDecodeError`) паузой не считается. Прогон:
   `tests.test_web_search tests.test_providers tests.test_lore tests.test_perf
   tests.test_characters` — 286 тестов, OK.
2. **Модель unknown-check.** Тесты в `test_providers.py`: при
   `USE_MODEL_UNKNOWN_CHECK=True` и `settings={"provider":"ollama",
   "ollama_model":"qwen2.5:7b"}` в `make_provider` уходит именно `qwen2.5:7b`;
   пустая/отсутствующая модель → `config.MODEL_NAME`; `deepseek` → `[]`;
   `_get_web_context` и `_build_translation_prompt` пробрасывают `settings`;
   сквозной `translate(settings=...)`. Старый тест, ждавший
   `config.MODEL_NAME`, обновлён.
3. **Регистр персонажей.** `test_lore.py` (+6) и `test_characters.py` (+2):
   `ALICE:` при сохранённой `Alice` не создаёт поток; новый `Bob`
   анализируется; in-flight/retry сравниваются без учёта регистра, ключи
   состояния сохраняют исходное написание; `_lore_release("ALICE")` снимает
   `"Alice"` из in-flight.
4. **Авто-OCR при окне вне области.** `test_screen_region_outside_game_window_stays_enabled`:
   источник создан, `errors == []`, стартовая область — выбранная,
   `provider()` возвращает `None`, пока окно вне области, и пересечение
   `(100, 1400, 500, 20)` после перемещения окна — без перезапуска.
5. **Win32.** `Win32PrototypeTests` (Windows): после `_configure_user32` и после
   вызовов `find_own_window_rects`, `find_game_window_rects`,
   `game_window_visible` у функций заданы `argtypes`/`restype`;
   `GameWindowVisibilityTests`: `game_window_visible` видит игру под своим
   оверлеем (проверка исправленного разбора HWND). Прогон hook-наборов — 152
   теста, OK; `test_hook_overlay_mask` и `test_overlay` вместе — 43, OK.
6. **Лаунчер.** `tests.test_launcher` — 120 тестов, OK (не изменялся);
   `tests.test_launcher_modules` — 68 новых тестов, OK; всего 188. Живой
   смоук замороженного exe: окно открылось с заголовком «Гаджет Будущего —
   лаунчер v1.7.0», закрылось штатно, `exit code 0`, пустой stderr.
   В `Analysis-00.toc` все четыре `brain.launcher_*` присутствуют.
7. **Сборка и зависимости.** `requirements.txt` без `pystray`/`numpy`;
   `requirements-easyocr.txt` с `numpy`; `test_packaging.py` — 5 тестов, OK.
   `build.bat` → `BUILD_EXIT=0`, в финальном сообщении
   `dist\GadgetOfTheFuture\data\ (пустая)`, `.gitkeep` в ZIP нет.
   ZIP: 1153 записи, `testzip() == None`, 24 773 634 байт (23.63 МБ), SHA256
   `0c91857f934f7e4d361bcab9a267894507fc60f169bca343e9e7aea1c6417a29`.

## Ручной чек-лист перед публикацией

1. **Лаунчер.**
   - [ ] Открывается; карточка «Захват текста» видна; режим по умолчанию «Хуки».
   - [ ] Переключение «Хуки» ↔ «Win+Shift+S» сохраняется после перезапуска
         лаунчера.
   - [ ] Тема меняется; карточка «Захват текста» не пропадает и сохраняет
         состояние.
2. **Ren'Py-хук на AQUA.**
   - [ ] «Установить Ren'Py-хук…» → выбрать `AQUA-1.0-pc` → статус «установлен —
         AQUA.exe (Ren'Py 8.5.2)», режим переключился на «Хуки».
   - [ ] Запустить переводчик, затем AQUA; в журнале `[Hook:renpy] Текст: …`,
         в оверлее — перевод; имя говорящего не «плывёт».
   - [ ] «Удалить хук» → статус «не установлен», `game/zz_gadget...rpy` и `.rpyc`
         исчезли.
3. **Буфер обмена.**
   - [ ] Включить чекбокс; в статусе/подсказке есть напоминание про `Shift+C`.
   - [ ] В Ren'Py нажать `Shift+C`; реплика попала в перевод.
   - [ ] Включить буфер с целью AQUA.exe, но не нажимать `Shift+C`: через 10 с
         в журнале появляется предупреждение, в карточке (если перевода ещё нет)
         — подсказка.
   - [ ] Скопировать текст в браузере/лаунчере — он не должен переводиться
         (если цель — exe игры).
   - [ ] Если хук не установлен, цель пуста: текст из браузера может попасть,
         но ссылки/код/русский отсеиваются.
4. **Авто-OCR области.**
   - [ ] Запустить игру, поднять её окно; «Выбрать область…» → лаунчер исчез,
         выделить только диалог; окно закрылось, лаунчер вернулся, область
         отобразилась, чекбокс включился.
   - [ ] В игре (можно без Ren'Py) текст переводится после стабилизации.
   - [ ] Оставить одну реплику на экране 20–30 с (или дать OCR «дрожать»):
         в журнале один `[Hook] [авто-OCR области]` и один `Перевод:` на неё;
         при смене реплики новый текст переводится.
   - [ ] Перекрыть окно игры браузером/лаунчером: OCR не переводит чужое окно
         (в журнале — предупреждение о пропущенном кадре), после возврата игры
         на передний план снова переводит диалог.
   - [ ] Карточка перевода не перекрывает область (или перенесена вверх).
   - [ ] «Сбросить» выключает авто-OCR и очищает область.
5. **Перевод поверх текста новеллы.**
   - [ ] «Оформление» → «Позиция» → «Поверх текста игры (по области)»: при
         выбранной области появляется подсказка с её координатами; без области
         — предупреждение.
   - [ ] В игре перевод занимает ровно выбранную область, шрифт крупный,
         перевод не исчезает по таймеру, `F7` скрывает/показывает, `F6`
         повторяет.
   - [ ] Ползунок «Размер текста» (например, 18 → 30 → 40) меняет размер
         перевода на лету; при нехватке места текст уменьшается сам.
   - [ ] При включённом авто-OCR под оверлеем читается следующая реплика
         (текст под оверлеем меняется → перевод обновляется).
   - [ ] На 100% прозрачности оригинал под переводом не виден; при меньшей —
         просвечивает.
6. **Классический режим.**
   - [ ] Переключить на «Win+Shift+S»; `Win+Shift+S` + выделение → перевод
         работает как в 1.6.1.
7. **Сборка (когда будем публиковать).**
   - [ ] `build.bat` собирает exe; в `_internal` есть `brain/hooks/renpy_mod.py`
         (или соответствующие модули), `winrt` на месте, `torch`/`easyocr` нет.
   - [ ] `GadgetOfTheFuture.exe --select-region <json>` открывает окно выбора.
   - [ ] Установка/удаление хука из собранного exe работает.
   - [ ] ZIP v1.7.0 (папка `GadgetOfTheFuture/`) содержит только exe,
         `_internal`, `config.py`, `README.txt`, `LICENSE`, пустую `data/`.

## Замечания

- Полный прогон может печатать в stderr сообщения Tk `invalid command name …`
  после уничтожения тестовых окон — это шум `after`-колбэков, на результат не
  влияет.
- `test_overlay.py::test_overlay_card_is_actually_visible_on_screen` временно
  снимает `WDA_EXCLUDEFROMCAPTURE` перед `ImageGrab` и сразу возвращает его:
  иначе исключение из захвата (v1.7.0) скрывает карточку и от собственного
  тестового снимка. Само исключение проверяется в `test_hook_overlay_mask.py`.
- Тесты Ren'Py-сокета используют эфемерные порты и реальный loopback; внешняя
  сеть не используется.

---

## TextractorCLI, выборы, kind/engine/meta, OCR-кадр (обновление v1.7.0)

Дата прогона: 25.12.2026. Репозиторий: `C:\Users\Mr Kiyepon\Desktop\GadgetOfTheFuture`.

## Автотесты

```
python -m unittest discover -s tests -v
```

Ожидаемый результат: **1110 тестов, OK** (было 1085; +25).
Последний полный прогон: `Ran 1110 tests in 46.602s — OK`.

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

## Сборка v1.7.0

- `build.bat` → `BUILD_EXIT=0`.
- `dist\GadgetOfTheFuture\GadgetOfTheFuture.exe` (v1.7.0, Lightweight).
- `dist\GadgetOfTheFuture-v1.7.0.zip` — **24 773 634 байт (23.63 МБ)**, 1153
  записи, `testzip() == None`, одна папка `GadgetOfTheFuture/`, пустая `data/`.
- SHA-256: `0c91857f934f7e4d361bcab9a267894507fc60f169bca343e9e7aea1c6417a29`
  (совпадает с `.sha256`).
- В `build\GadgetOfTheFuture\Analysis-00.toc` есть `brain.hooks.local_server`,
  `brain.hooks.textractor`; новых missing-module предупреждений нет.
- Замороженный лаунчер: окно с заголовком «Гаджет Будущего — лаунчер v1.7.0»;
  закрылось штатно, exit 0, stderr пуст.
- Замороженный переводчик `--run-translator --no-overlay`: стартовал с
  версией 1.7.0, Windows OCR и hook-источниками (в текущих настройках dist —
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

---

## Исправления после повторного код-ревью (v1.7.0)

Полный прогон после всех изменений: **1110 тестов, OK** (46.602 с; было 1085;
+25 — `test_screen_foreground.py` (14), runtime (5), launcher/selector/settings
(по 1), `test_hook_integration.py` (3 — старый скриншот в буфере)).
Целевые прогоны:

- `tests.test_hook_cleaning tests.test_providers tests.test_hook_integration
  tests.test_hook_kinds tests.test_packaging` → 195 OK (до добавления новых
  тестов и правки фейков);
- `tests.test_hook_integration` → 21 OK; launcher-подмножества
  (`RegionSelectionTests`, `RenpyHookInstallTests`, `RenpyHookUninstallTests`,
  `RegionSelectLaunchTests`) → 30 OK;
- `tests.test_review_fixes_170` → 38 OK.

Проверено тестами:

1. `PROVIDERS`: `OCR_PROVIDERS == {"windows","easyocr"}`, переводческие —
   `{"ollama","deepseek"}`; `_create_ocr("easyocr")` вызывает `_finish_easyocr`
   без warning; `windows` вызывает `_create_windows_ocr` без warning; неизвестный
   провайдер по-прежнему предупреждает и откатывается.
2. `_INFLIGHT_TRANSLATIONS`: `PermissionError`/`ValueError` в `make_provider`,
   исключение в `_build_translation_prompt` → счётчик 0; после ошибки
   `_seconds_since_activity()` > 5 (лор не заблокирован); успешный перевод
   счётчик освобождает.
3. `build.ps1`: нет литерала `$Version = "v…"`; есть чтение
   `brain\version.py`/`__version__`; `Remove-Item -LiteralPath {` отсутствует,
   есть конвейер `Get-ChildItem … | Remove-Item -Force`; BOM на месте.
4. `TranslationError`: подкласс `str`, `is_translation_error` для
   `[Ошибка…]`/`[Модель не смогла…]`; main показывает статус `error`, не
   перевод; `_LAST_TRANSLATION` не меняется; лор не запускается (hook и image).
5. Кавычки: `"Hello"`, `«Привет»`, `“Hi”`, `「こんにちは」`; `"Hello" and "Bye"`
   и непарные не трогаются; choice `"Yes"\n"No"` → `Yes\nNo`; модель `"Привет"`
   → `Привет`; `""` → ошибка без записи в память.
6. `save_settings`: частичное сохранение сохраняет ручные `hook_textractor_*`
   и unknown-ключи; 3-way merge с `base` сохраняет внешнюю правку и применяет
   изменение пользователя; явное изменение после внешней правки побеждает;
   `api_key` не теряется; битый JSON диска не ломает сохранение;
   `TranslatorLauncher._save_settings` передаёт `base` и обновляет baseline;
   без baseline — старый вызов одним аргументом.
7. `web_cache`: последовательные save merge; 8 потоков × 10 записей — все 80
   ключей на диске, временных файлов не осталось, JSON валиден.
8. Лор: `format_characters_for_prompt` с `Alice`/`Bob`/`Я` не содержит
   рассказчика; только `{"Я"}` → пустая строка.
9. Промпты: exact-система не содержит `OCR scanner`/`INPUT ANALYSIS`, содержит
   `EXACT INPUT`; OCR-система содержит OCR-инструкцию; choice-промпт содержит
   `CHOICE MENU`; `translate(..., prompt_mode="exact")` передаёт exact-систему
   провайдеру; `_translator_with_provider` пробрасывает `prompt_mode`.
10. Версия: `brain.version.__version__ == "1.7.0"`; в README/CHANGELOG/
    packaging/доках нет нумерации 1.8; README ссылается на ZIP v1.7.0.

Сборка после исправлений: `build.bat` → `BUILD_EXIT=0`; ZIP
`dist\GadgetOfTheFuture-v1.7.0.zip` — 24 773 634 байт (23.63 МБ), 1153 записи,
`testzip() == None`, SHA-256
`0c91857f934f7e4d361bcab9a267894507fc60f169bca343e9e7aea1c6417a29`;
в `Analysis-00.toc` есть `brain.text_utils` и `brain.translation_result` (а также
`local_server`/`textractor`). Устаревший архив с нумерацией 1.8 удалён.

Живые прогоны текста/мода не повторялись (только тесты/fake-harness). Смоук
лаунчера после пересборки: заголовок «Гаджет Будущего — лаунчер v1.7.0»,
закрытие штатное, exit 0, stderr пуст. Смоук переводчика выполнялся до этих
правок; после пересборки проверены ZIP/TOC и версия.

---

## Авто-OCR: цель — окно игры (исправление после живого лога)

Разбор лога 25.12.2026 16:50–16:51: область `[14, 793, 1914, 323]`, Ren'Py-хук
не установлен, `hook_screen_process` не задан. `ScreenRegionSource` получал
пустой список exe игры и снимал всю полосу: OCR прочитал иконки рабочего стола
(`AQUA LAUNCH`, `STEINS;GATE`, `Gadget...`), текст DSH/браузера и
`release-notes`; новелла не переводилась.

Исправление и проверка:

1. `hook_screen_process` — новый ключ (по умолчанию `""`), санитайз ≤120
   символов; используется также `hook_textractor_process` и не-helper
   `hook_clipboard_process`; LunaTranslator/Textractor целью не считаются.
2. `region_select.detect_game_target()` до создания окна выбора опрашивает
   `foreground_game_info()` (лаунчер скрыт); `target_exe`/`target_title`
   пишутся в JSON; `parse_result` по-прежнему возвращает только регион.
3. Лаунчер при выборе области сохраняет `hook_screen_process` и пишет
   «Игра для авто-OCR: Game.exe» в статус/журнал.
4. Runtime: без известной игры источник не создаётся, ошибка содержит
   «не задана игра» и `hook_screen_process`; с целью — `region_provider`
   обрезает область окном игры, `visibility_check` требует наличия окна игры
   (раньше при отсутствии окна возвращал True — OCR читал рабочий стол).
5. `foreground_game_info`/`foreground_game_rect`: активное окно-игра
   определяется по exe; лаунчер/оверлей, DSH, браузеры, мессенджеры
   (включая AyuGram), explorer, панель задач, PowerToys/CmdPal, LunaTranslator,
   Textractor и т.п. отвергаются; `GetForegroundWindow` добавлен в прототипы.
6. Пользовательские настройки `dist\...\data\settings.json`: добавлено
   `"hook_screen_process": "Game.exe"` (регион сохранён).
7. Старый скриншот в буфере (например, копия из DSH) больше не OCR-ится при
   старте: `_hook_capture_loop` и `_capture_loop` берут текущий
   `GetClipboardSequenceNumber()` до первого опроса и обновляют его на
   паузе/продолжении; новые снимки после запуска обрабатываются как раньше.

Тесты (1110, OK): `tests/test_screen_foreground.py` — 14 (определение
foreground-игры, отказы для лаунчера/DSH/браузеров/AyuGram/системы, `clip_region_to_rect`,
`detect_game_target`, пропуск кадра без grab/OCR); `tests/test_hook_runtime.py`
— 28 (без игры — ошибка и нет источника; `hook_screen_process`/Textractor
клипают область; helper не цель; известная игра без окна → visibility False);
`tests/test_launcher.py` — сохранение `target_exe`; `tests/test_hook_screen.py`
— запись `target_exe`/`target_title` в JSON выбора; `tests/test_hook_kinds.py`
— санитайз `hook_screen_process`; `tests/test_hook_integration.py` +3 — старый
скриншот в буфере игнорируется, новый после запуска обрабатывается,
`_capture_loop` тоже не OCR-ит старый снимок.

Сборка после исправления: `build.bat` → `BUILD_EXIT=0`;
`dist\GadgetOfTheFuture-v1.7.0.zip` — 24 773 634 байт (23.63 МБ), 1153 записи,
`testzip() == None`, SHA-256
`0c91857f934f7e4d361bcab9a267894507fc60f169bca343e9e7aea1c6417a29`.
`packaging/README-USER.txt` в ZIP содержит новые инструкции про цель
авто-OCR. Живой смоук после пересборки (игра закрыта, цель `Game.exe`, старый
скриншот DSH лежал в буфере): в `gadget.log` нет `OCR:`/`Перевод:`, есть
предупреждение «активное окно — не игра ... кадр пропущен; подними игру на
передний план». Живой повторный тест на самой Steins;Gate не выполнялся (игра
была закрыта): логика проверена тестами; для пользователя цель `Game.exe` уже
прописана в dist-настройках.
