# Voice input — архитектура по факту кода

**Снято с:** `main` @ `e2cf109`, 2026-12-03. Только чтение кода, без правок.
**Соседний документ:** [voice-input.md](voice-input.md) — история внедрения, env, чеклист. Здесь — как пайплайн устроен сейчас.

Пометки: **[факт]** — прочитано в коде или получено запуском тестов. **[вывод]** — следует из кода, но запуском не проверено. **[предположение]** — догадка о причинах или поведении в проде.

## Путь одного голосового сообщения

```
Telegram voice/audio
  → run_bot.py: MessageHandler(filters.VOICE | filters.AUDIO)
  → VoiceHandler.handle_voice_message            handlers/voice_handler.py
      → extract_incoming_audio, resolve_audio_file   voice/audio_download.py
      → build_user_whisper_prompt                    voice/whisper_context.py
      → transcribe (в asyncio.to_thread)             voice/transcription.py
      → проверка интерактивных состояний (см. ниже)
      → VoiceInterpreter.interpret                   voice/interpreter.py
            replace_spoken_numbers                   voice/number_words.py
            regex fast path → иначе LLM JSON         prompts/voice_command.txt
      → VoiceRouter.route                            voice/router.py
            → VoiceDialogManager (не хватает слотов) voice/dialog.py
            → CommandExecutor                        services/command_executor.py
                  → TransactionService.create_transaction
```

Все пути ниже — от `telegram_bot/`, если не указано иное.

## 1. Вход и загрузка аудио

- Регистрация: `management/commands/run_bot.py:205-210`, фильтр `filters.VOICE | filters.AUDIO`. **[факт]**
- `voice_enabled()` (`voice/config.py`) читает `VOICE_ENABLED`, по умолчанию `False`. Выключено — бот отвечает текстом и выходит. **[факт]**
- `extract_incoming_audio` разбирает `message.voice` (всегда `.ogg`), `message.audio` и `message.document` с аудио-расширением. **[факт]**
- `resolve_audio_file`: файл больше 20 MB по `file_size` → `ValueError`. Иначе `bot.get_file` → временная папка `finhub_voice_*` → `input<suffix>`. `.ogg/.oga` конвертируются в mp3 64k через `pydub` (нужен `ffmpeg`, он ставится в `Dockerfile:10`). **[факт]**
- Временная папка удаляется в `finally` через `cleanup_paths`. **[факт]**
- Перед распознаванием бот шлёт «🎤 Распознаю…» и потом правит это же сообщение. **[факт]**

## 2. Транскрипция

- `build_user_whisper_prompt`: `WHISPER_PROMPT` + до 40 активных категорий + до 20 активных целей, обрезка до 800 символов. **[факт]**
- `transcribe` вызывается через `asyncio.to_thread`. Модель — `TRANSCRIPTION_MODEL` (по умолчанию `whisper-1`), язык — `WHISPER_LANGUAGE`. `response_format='text'` задаётся только для `whisper-1`. **[факт]**
- До 3 попыток, пауза 1 и 2 секунды, потом `TranscriptionError`. **[факт]**
- Клиент: `voice/openai_client.py`, `httpx` с таймаутом 60 с (connect 20 с), прокси `OPENAI_PROXY_URL`, запасной — `TELEGRAM_PROXY_URL`. **[факт]**
- Пустой транскрипт → «❌ Не удалось распознать речь». Непустой → «🎤 Распознано: «…»». **[факт]**

## 3. Нормализация чисел и валют

Числа — `voice/number_words.py`:

- `replace_spoken_numbers` заменяет русские числительные на цифры: «триста» → `300`, «две тысячи пятьсот» → `2500`, «50 тысяч» → `50000`, «полтора миллиона» → `1500000`. **[факт]**
- В словарях есть единицы, 10–19, десятки, сотни, «тысяча/миллион/млн», «полтора/полторы». Нет «миллиард», «тыс», «к», «половина». **[факт]**
- `_normalize_transcript` (`voice/interpreter.py`) только чистит пробелы и ` `. Регистр и пунктуацию не трогает. **[факт]**

Валюты — `utils/currency_text.py`, каталог в `transactions/currencies.py` (вне `telegram_bot/`):

- `detect_currency_mention` возвращает код, только если во фразе названа ровно одна валюта. Две или ни одной — `None`. **[факт]**
- `parse_leading_amount` разбирает «500 кофе», «50000д кофе», «1500 руб такси». **[факт]**
- LLM по промпту возвращает сумму без валюты. Валюту интерпретатор дописывает сам через `detect_currency_mention` по транскрипту. **[факт]**
- Итоговая валюта выбирается при исполнении, в `CommandExecutor.execute_create_transaction`: названная пользователем (если она в его списке валют ввода) → единственная валюта ввода → иначе вопрос кнопками `entry_currency_<code>`, состояние `pending_currency_entry`. **[факт]**

## 4. Разбор: regex, затем LLM

`VoiceInterpreter.interpret` — синхронный, из хендлера вызывается через `sync_to_async`.

Кандидаты: сначала текст с цифрами вместо слов, потом исходный. Для каждого `_try_regex_fast_path` проверяет по порядку: **[факт]**

1. `looks_like_advisor_question` (`voice/period_parser.py`) → `ASK_ADVISOR`. Фраза, которая начинается с суммы, вопросом не считается.
2. `BUDGET_VOICE_RE` → `SET_BUDGET` («лимит 5000 продукты», «бюджет на кафе 5000», «лимит на транспорт»).
3. `GOAL_CREATE_RE` / `GOAL_DEPOSIT_RE` / `GOAL_WITHDRAW_RE` → `MANAGE_GOAL`.
4. `TextCommandParser.parse` (`utils/text_parser.py`) по исходной фразе и двум «сжатым» вариантам: «добавь 500 рублей в категорию мобильный» → «500р мобильный», «получил 5000 зарплата» → «+5000 зарплата». Результат `amount_category` или `amount_only` → `CREATE_TRANSACTION`.

Regex-путь всегда ставит `confidence=1.0`. **[факт]**

Если regex не сработал — `_interpret_with_llm`: **[факт]**

- `client.chat.completions.create`, модель `VOICE_LLM_MODEL` (по умолчанию `gpt-4o-mini`), `response_format` = `json_schema`, `strict: False`.
- Системный промпт — `prompts/voice_command.txt` с подставленными категориями и целями пользователя.
- До 3 попыток с паузой. Нет `OPENAI_API_KEY` или все попытки упали → `UNKNOWN`, `success=False`.
- `_payload_to_command` приводит JSON к `ParsedVoiceCommand` и сам ищет категорию и цель через `CategoryResolver` / `GoalResolver`. Неполным командам (нет суммы, но есть категория или цель) confidence поднимается минимум до 0.6, чтобы они ушли в диалог, а не в отказ.

Сопоставление имён:

- `voice/category_resolver.py`: точное имя → словарь синонимов `CATEGORY_SYNONYMS` (0.95) → `SequenceMatcher`. Автовыбор при score ≥ 0.85 и отрыве ≥ 0.15 от второго. Кандидаты от 0.55, максимум 3. Статусы `MATCHED / AMBIGUOUS / UNKNOWN`. **[факт]**
- `voice/goal_resolver.py`: те же пороги, без синонимов. **[факт]**

Модель результата — `ParsedVoiceCommand` в `voice/intents.py`. Пороги: `CONFIDENCE_AUTO_SAVE = 0.85`, `CONFIDENCE_CONFIRM = 0.5`. **[факт]**

## 5. Маршрутизация

`VoiceRouter.route` (`voice/router.py`): **[факт]**

| Intent | Что проверяется по порядку | Исход |
|--------|---------------------------|-------|
| `CREATE_TRANSACTION` | `should_reject` → нет суммы или типа → категория названа, но не найдена → `needs_confirmation` | ошибка → диалог → выбор категории → подтверждение → запись |
| `SET_BUDGET` | `should_reject` → нет суммы или категории → категория не найдена | ошибка → диалог → выбор категории → `execute_set_budget` |
| `MANAGE_GOAL` | `should_reject` → нет действия → нет суммы или названия → цель не найдена | ошибка → подсказка → диалог → выбор цели → `execute_manage_goal` |
| `ASK_ADVISOR` | `should_reject` | `execute_ask_advisor` |
| `UNKNOWN` | — | «Не понял команду» |

Исполнители бюджета, целей и консультанта: `services/voice_budget_executor.py`, `services/voice_goal_executor.py`, `services/voice_advisor_executor.py`. Консультант подробно описан в [advisor-analyst.md](advisor-analyst.md).

Каждое решение пишется в лог `telegram_bot.voice.metrics` строкой `voice_metric event=… key=value` (`voice/metrics.py`). События: `transcribe`, `interpret` (с `path=regex|llm`), `route`, `dialog_continue`. **[факт]**

## 6. Интерактивные состояния

Проверяются в `VoiceHandler.handle_voice_message` после транскрипции, до разбора. Порядок по коду: **[факт]**

| № | Условие | Что происходит |
|---|---------|----------------|
| 1 | В `context.user_data` есть ключ мастера: `renaming_category_id`, `goal_creation_step`, `goal_deposit_goal_id`, `goal_withdraw_goal_id`, `editing_transaction_amount/date/comment`, `limit_creation`, `waiting_for_budget_amount` | Голосовые ожидания и диалог сбрасываются. Транскрипт кладётся в `user_data['_voice_text_override']`, вызывается `TextHandler.handle_text_message` |
| 2 | `UserState.awaiting_category_creation`, либо `awaiting_category` + `current_amount` (модель в БД) | Транскрипт так же уходит в `TextHandler` как название категории |
| 3 | Есть `user_data['voice_dialog']` | Старше 300 с → «Диалог устарел». Иначе `VoiceDialogManager.continue_dialog` |
| 4 | Есть `voice_pending`, `voice_category_pending` или `voice_goal_pending` | «Есть незавершённая голосовая команда…», новое сообщение не разбирается |
| 5 | Режим «Финансист» (`advisor_armed_until`, 300 с, `services/advisor_mode.py`) | Истёк → сообщение. Фраза начинается с суммы → просьба отправить без кнопки. Иначе вопрос уходит в `execute_ask_advisor(profile='advice')` |
| 6 | Ничего из перечисленного | `VoiceInterpreter.interpret` → `VoiceRouter.route` |

Диалог дозаполнения (`voice/dialog.py`):

- Состояние `VoiceDialogState` (intent, step, slots, transcript, created_at) лежит словарём в `user_data['voice_dialog']`. **[факт]**
- Шаги: `awaiting_amount` → `awaiting_type` → `awaiting_category` → `awaiting_goal`. Тип можно выбрать кнопками `voice_dialog_type_expense|income`. **[факт]**
- Ответ принимается голосом (через п. 3) и текстом (`handlers/text_handler.py:787-810`). «отмена / cancel / стоп» закрывают диалог. **[факт]**
- Сумма в ответе разбирается `_parse_amount`: снимает «да/ок», валютные слова, понимает числительные. Если не вышло — ответ прогоняется через `VoiceInterpreter.interpret` как полная фраза. **[факт]**
- Названная, но не найденная категория или цель выводит из диалога в кнопочный выбор. **[факт]**

Кнопки, все обрабатываются в `handlers/callback_handler.py`: `voice_confirm_yes`, `voice_cancel`, `voice_dialog_type_*`, `voice_cat_pick_<id>`, `voice_cat_all`, `voice_cat_create`, `voice_goal_pick_<id>`. **[факт]**

Persistence для `user_data` в `telegram_bot/` не настроен, поиск по слову `persistence` пуст. **[факт]** Значит, диалог и ожидания живут в памяти процесса и пропадают при рестарте бота, а `UserState` в БД остаётся. **[вывод]**

## 7. Подтверждение

`ParsedVoiceCommand.needs_confirmation` (`voice/intents.py`) — только для `CREATE_TRANSACTION`: **[факт]**

- `amount_only` — без подтверждения, сразу клавиатура категорий.
- confidence ≥ 0.85 и категория найдена — запись без вопроса.
- confidence 0.5–0.85 — `CommandExecutor.prompt_voice_confirmation`: команда кладётся в `user_data['voice_pending']`, кнопки «✅ Да» / «❌ Отмена».
- confidence < 0.5 — отказ через `should_reject`, кроме неполных команд, которые уходят в диалог.

«Да» → `execute_from_voice_pending` → `execute_create_transaction`. «Отмена» → `_handle_voice_cancel` чистит все три ключа и диалог. **[факт]**

Regex-путь даёт 1.0, а ненайденная категория перехватывается раньше. Поэтому на практике подтверждение появляется только после LLM-разбора со средней уверенностью и найденной категорией. **[вывод]**

## 8. Создание транзакции

`CommandExecutor.execute_create_transaction` (`services/command_executor.py`), общий для текста и голоса: **[факт]**

1. Определяет валюту (п. 3). Если спросил кнопками — продолжит из `apply_entry_currency`.
2. `amount_category` с найденной категорией → `TransactionService(user).create_transaction` (`services/transaction_service.py`): знак суммы по типу, дата `vietnam_today()`, пересчёт в базовую валюту.
3. `amount_category` без объекта категории → `UserState.awaiting_category = True`, клавиатура категорий.
4. `amount_only` → то же: сумма в `UserState.current_amount`, клавиатура частых категорий.
5. `send_transaction_created`: «🎤 Распознано», сумма → категория, дата, пометка о трате из цели, `ActionKeyboard`, затем проверка превышения лимитов.

## 9. Ошибки

| Где | Что ловится | Что видит пользователь |
|-----|-------------|------------------------|
| `voice_handler` | `TranscriptionError` | «❌ Не удалось распознать аудио» + текст причины |
| `voice_handler` | `ValueError` (файл > 20 MB и любой другой `ValueError` из цепочки) | «❌ » + текст исключения как есть |
| `voice_handler` | прочие исключения | `BaseHandler.handle_error` + «❌ Ошибка обработки голосового сообщения» |
| `transcription._transcribe_one` | любая ошибка OpenAI, 3 попытки | текст из `format_openai_error` (регион, доступ к модели) |
| `interpreter._interpret_with_llm` | любая ошибка, 3 попытки | «Не удалось разобрать команду: …» через роутер |
| `command_executor._handle_amount_category` | любая ошибка создания | «Ошибка создания транзакции: …» |
| `router` | `should_reject`, `UNKNOWN` | «Не понял команду…» с транскриптом |

Все строки — **[факт]** по коду.

## 10. Тесты

Запуск: `python manage.py test <метки>`, SQLite in-memory. CI-конфигурации в репозитории нет (`.github/workflows` отсутствует). **[факт]**

| Файл / класс | Что покрывает |
|--------------|---------------|
| `tests.py::ParsedVoiceCommandTests` | пороги автосохранения, подтверждения, отказа |
| `tests.py::VoiceInterpreterRegexTests` | regex fast path, сжатие фраз, отказ LLM без ключа |
| `tests.py::OpenAIProxyConfigTests` | выбор прокси, тексты ошибок OpenAI |
| `tests.py::CategoryResolverTests` | точное имя, синонимы, fuzzy, неоднозначность |
| `tests.py::VoiceDialogManagerTests` | слоты, таймаут, разбор суммы и типа |
| `tests.py::VoiceBudgetPhase3Tests` | лимиты голосом |
| `tests.py::VoiceGoalPhase4Tests` | цели голосом |
| `tests.py::NumberWordsTests` | числительные |
| `tests.py::VoiceWhisperContextTests` | подсказка Whisper |
| `tests.py::VoiceRouterMockE2ETests` | разбор + недостающие слоты (роутер напрямую не вызывается) |
| `test_goal_eta.py::AdvisorQuestionRoutingTests` | вопрос консультанту против записи суммы |
| `test_advisor_analyst.py` | режим «Финансист», сброс `voice_dialog` |
| `test_category_archive.py` | `CategoryResolver` и архивные категории |
| `transactions/test_currency.py::LeadingAmountTests`, `TextParserCurrencyTests` (вне `telegram_bot/`) | `parse_leading_amount`, валюта в `TextCommandParser` |

Прогон 2026-12-03 на этой ветке, 10 классов из `telegram_bot/tests.py` (все `Voice*`, `ParsedVoiceCommandTests`, `CategoryResolverTests`, `NumberWordsTests`, `OpenAIProxyConfigTests`): 53 теста, все прошли. Окружение — Python 3.13 локально, а не 3.11 из проекта. **[факт]**

Не покрыто тестами (поиск по `telegram_bot/test*.py` и `*/test*.py` пуст): `VoiceHandler.handle_voice_message`, `voice/audio_download.py`, `voice/transcription.py`, `VoiceRouter.route`, `CommandExecutor.send_transaction_created`, кнопки `voice_*`. **[факт]**

## Наблюдения (без правок)

Найдено при чтении. Ничего не исправлялось: голосом параллельно занимается Codex.

1. **`send_transaction_created` обращается к несуществующей переменной.** `services/command_executor.py:1296` вызывает `base_currency_of(telegram_user)`, но параметра `telegram_user` у функции нет (сигнатура на строках 1251-1258), глобальной переменной с таким именем в модуле тоже нет. Строка появилась в `7a52a09` (#58). **[факт]** По правилам Python это `NameError` после того, как сообщение «✅ …» уже отправлено и транзакция сохранена. В `_handle_amount_category` его поймает `except Exception`, и пользователь следом получит «Ошибка создания транзакции: name 'telegram_user' is not defined». Проверка превышения лимита при этом не выполнится. **[вывод, запуском не проверено]** Затрагивает и текстовый ввод: функция общая.
2. **Конвертация OGG → MP3 блокирует event loop.** `resolve_audio_file` — `async`, но `convert_to_supported_format` (pydub + ffmpeg) вызывает напрямую, без `asyncio.to_thread`. **[факт]** Это расходится с правилом 6 из `AGENTS.md`. На коротких голосовых задержка, скорее всего, незаметна. **[предположение]**
3. **Разбор идёт в общем sync-потоке.** `sync_to_async(_interpret)` в `voice_handler.py` использует `thread_sensitive=True` по умолчанию, а внутри — LLM-вызов с `time.sleep` между попытками. **[факт]** Пока он идёт, остальные `sync_to_async`-вызовы ORM ждут очереди. **[вывод]**
4. **Документы с аудио до хендлера не доходят.** `extract_incoming_audio` умеет `message.document`, но фильтр в `run_bot.py` — только `VOICE | AUDIO`. **[факт]**
5. **Ветка «файл больше 25 MB» недостижима из бота.** `_transcribe_large` со сжатием и нарезкой есть, но `resolve_audio_file` отсекает всё больше 20 MB раньше. **[факт]**
6. **Мастера, которых нет в `_is_interactive_state`.** В списке нет ключей долгов (`debt_draft`, `debt_payment_id`), `pending_currency_entry`, `pending_book_currency`. `TextHandler` при этом отдаёт текст в `RecurringHandler.maybe_text`, `DebtsHandler.maybe_text` и проверяет `PENDING_KEY` из `services/book_currency.py`. **[факт]** Ключи мастера повторов не сверялись. Голос в этих состояниях пойдёт в разбор как новая команда, а не как ответ мастеру. **[вывод]**
7. **Порядок состояний в докстринге и в коде разный.** Докстринг `voice/dialog.py` ставит `voice_dialog` выше `awaiting_category`. В `voice_handler.py` `awaiting_category` проверяется раньше. **[факт]**
8. **Валюты в regex заданы двумя способами.** `NATURAL_VOICE_RE` использует `CURRENCY_WORD` из каталога. Доходные, бюджетные и целевые regex, а также `_parse_amount` в диалоге держат зашитый список «руб / vnd / донг». **[факт]** Фразы с другой валютой каталога в этих ветках, вероятно, уйдут в LLM или разберутся с хвостом в названии. **[предположение]**
9. **Обычная фраза может не попасть в regex.** В логе прогона тестов «запиши расход триста рублей на продукты» ушла в LLM fallback. **[факт]**
10. **`ValueError` показывается пользователю как есть.** Ветка `except ValueError` в `voice_handler.py` рассчитана на лимит 20 MB, но ловит любой `ValueError` из цепочки, включая роутер и исполнители. **[факт]**
11. **Клиент OpenAI создаётся на каждый вызов.** `get_openai_client` каждый раз строит новый `httpx.Client` и не закрывает его. **[факт]**
12. **В диалоге возможны несколько LLM-вызовов на один ответ.** `_apply_reply` вызывает `VoiceInterpreter.interpret` для каждого кандидата из `voice_text_parse_candidates`. **[факт]**
13. **`voice-input.md` отстал от кода.** Там `SET_BUDGET` и `MANAGE_GOAL` помечены как stub, хотя реализованы. В таблице модулей нет `dialog.py`, `category_resolver.py`, `goal_resolver.py`, `number_words.py`, `whisper_context.py`, `metrics.py`, `period_parser.py`. Подсказка Whisper и метрики числятся в backlog, хотя сделаны. Команда тестов перечисляет 2 класса из 10. **[факт]**
14. **Этот файл пока нигде не упомянут.** По условию задачи другие файлы не менялись, поэтому ссылок из `AGENTS.md`, `docs/README.md` и `state.md` нет. **[факт]**
