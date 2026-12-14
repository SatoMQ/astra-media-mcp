# GPT-6.3 Astra через XingchiAPI — повторная проверка 14 декабря 2026 года

**Нативный WAV через OpenCode работает на проверенном подключении.** Шлюз принял `input_audio`. Ответ правильно описал направление изменения высоты звука, момент перехода и общую длительность. Частоты модель оценила неверно. Клиентский `video_read` не удалось запустить. Достаточно было добавить объявление инструмента к успешному текстовому запросу, чтобы получить HTTP 400. Серверный режим остаётся непроверенным.

## Пять обращений к модели

Все пять запросов прошли через OpenCode CLI 2.0.20 в режиме `--standalone` с выбранным `xingchiapi/gpt-6.3-astra`. Временный серверный плагин использовал `@opencode/plugin@2.0.20`. Запросы отправлялись по очереди, каждый в новой сессии. Контрольная фраза и `status=completed` были обязательным условием для продолжения. Хук `title` задавал заголовок локально, `retry` запрещал повторы. Перед отправкой плагин резервировал уникальный номер попытки от 1 до 5. По журналу каждому номеру соответствует один запрос `primary` и один HTTP-ответ. Дополнительные локальные проверки сериализации прерывались до сети.

| № | Что передано | Байт JSON | HTTP | Результат |
|---|---|---:|---:|---|
| 1 | Только текст | 243 | 200 | `response.completed`, точное совпадение `ASTRA_OK_731` |
| 2 | WAV и вопрос | 256459 | 200 | `response.completed`, описание изменения тона |
| 3 | Ссылка A и `video_read` в режиме `client`, `parallel_tool_calls=false` | 528 | 400 | `Upstream request failed` |
| 4 | Как № 3 без `parallel_tool_calls` | 500 | 400 | `upstream_error` |
| 5 | Как № 1 с единственным дополнительным полем `tools` | 296 | 400 | `upstream_error` |

Израсходовано 5 из 5 оставшихся попыток, вместе с первой серией — 8 из 8 запросов Responses. В новой серии не было запросов Files API, прямых обращений к OpenAI, пользовательских записей или игровых реплеев. Из медиа передан только синтетический WAV. В № 3–4 передан идентификатор `A` без содержимого MP4. Сервер не запросил ни кадры, ни аудиодорожку.

## Что проверено в исходном тесте

[Первоначальный журнал](compatibility-2026-12-14.md) фиксирует три `403 client_not_allowed` на `POST /v1/responses` и отдельный `404` на `POST /v1/files`. В [provider.py](../provider.py#L10) используется `httpx.Client` с Bearer-авторизацией. Вызов `client.stream()` в [native_api.py](../native_api.py#L59) читает байты HTTP-ответа, сам JSON не включает `stream:true`. Код ожидает единый JSON-ответ. Отдельных журналов запуска OpenAI Python SDK и curl в проекте нет. Эти клиенты повторно не запускались.

| Узел | Сверка с Responses API |
|---|---|
| Маршрут и модель | У обоих клиентов URL `https://api.xingchiapi.com/v1/responses`, в теле `gpt-6.3-astra`. У OpenAI документирован `POST https://api.openai.com/v1/responses`. Различие доменов ожидаемо для шлюза. |
| [Аудио](../native_api.py#L128) | В `user.content` передаётся `input_audio` с единственным источником `audio_url` в виде `data:audio/wav;base64,…`. Допустим также `file_id`. Формат с вложенными `data` и `format` из Chat Completions здесь не нужен. |
| [Клиентское видео](../native_api.py#L514) | `input_video_reference` с `video_id`, одинаковый `execution:client` у ссылки и `video_read`. Для `store:false` код включает `reasoning.encrypted_content`, добавляет полный `output` и затем результаты в порядке вызовов с теми же `call_id`. Сохраняет `compression`. Метаданные идут в `video_metadata_call_output`, кадры и WAV — в `video_read_call_output`. Структура соответствует руководству. Реальное продолжение не состоялось. |
| [Серверное видео](../hosted.py#L135) | Загрузка `multipart/form-data` с `purpose=user_data`, затем `file_id` и `execution:server` у ссылки и инструмента, удаление в `finally`. Ранее загрузка вернула 404. Идентификатора не было, запрос Responses в этом режиме не выполнялся. Причину 404 тело прежнего отчёта не раскрывает. |
| [Методика](../probe.py#L303) | Исходный `--live` начинает с аудио и допускает восемь новых попыток за запуск. Любой 4xx помечается `rejected` без установления причины. Отдельная проверка функции содержит готовое наблюдение и явно просит не читать ролик. Она проверяет вызов функции, её ответ не доказывает чтение медиа. |

В исходной серии использовался `reasoning.effort=high`. Для новой серии выбран `low`, одинаковый во всех пяти запросах. Оба значения перечислены в карточке Astra. Дополнительно изменились клиент, потоковый режим, контекст и состав служебных полей. Совпадение учётных данных отдельных клиентов не проверялось. Из различий между сериями нельзя вывести конкретное правило, вызвавшее 403. Код `client_not_allowed` указывает на ограничение доступа клиента и не устанавливает, какие модальности доступны после авторизации.

## Транспорт OpenCode и границы расширения

В конфигурации XingchiAPI выбран `@opencode/ai/providers/openai-compatible/responses`, `settings.baseURL=https://api.xingchiapi.com/v1`, `settings.transport=http`, `body.store=false`. В каталоге OpenCode модель активна. Провайдер использует стандартную Bearer-авторизацию с настроенным `apiKey`. Плагин не читал ключ и не задавал заголовки идентификации клиента.

В `http.request` до замены тела зарегистрированы имена `authorization`, `content-type`, `content-length`, `user-agent`, `x-opencode-client`, `x-opencode-project`, `x-opencode-session`, `x-session-affinity`, `x-session-id`. Значения и идентификаторы исключены. Это наблюдение на границе хука. Полный состав заголовков после сетевой библиотеки и преобразований шлюза неизвестен.

Адаптер Open Responses формирует потоковый JSON. После удаления инструментов агента в `context` исходное тело содержало `model`, `input`, `store`, `prompt_cache_key`, `include`, `max_output_tokens`, `stream`. Временный хук `http.request` заменял JSON на приведённые ниже данные, сохраняя URL, метод и штатную авторизацию. `http.response` читал копию ответа. Успешные ответы пришли как `text/event-stream`, ошибки — как JSON. Вызовов отдельного сетевого Python-клиента в этой серии не было.

Штатный путь вложений сначала проверяет возможности модели. Для неподдерживаемого MIME он может вставить текстовое предупреждение. Если файл проходит проверку, общий сериализатор преобразует пользовательские медиа, кроме изображений, в `input_file`. Ветка `input_video` для результатов инструментов не реализует протокол `input_video_reference` с `video_read`. В локальной проверке `--file sample.wav` с тем же пакетом и отдельным тестовым провайдером до сети дошла только стадия сериализации с двумя `input_text`. Успех № 2 относится к официальному расширению OpenCode. Обычное прикрепление WAV через `--file` этим результатом не подтверждено.

## Обезличенные запросы и ответы

Ниже исходящие тела на границе HTTP-хука. В № 2 сокращён только base64. Успешные SSE-ответы показаны по полям финального события без идентификаторов, служебных данных и зашифрованных элементов.

### № 1. Текстовый контроль

```json
{"model":"gpt-6.3-astra","store":false,"stream":true,"include":["reasoning.encrypted_content"],"reasoning":{"effort":"low"},"input":[{"role":"user","content":[{"type":"input_text","text":"Reply with exactly ASTRA_OK_731 and nothing else."}]}]}
```

HTTP 200, `response.completed`, модель `gpt-6.3-astra`, типы `output` — `message`. Сервер указал 3493 входных и 9 выходных токенов. Из входных токенов 3475 отнесены сервером к `instructions`, хотя в исходящем JSON такого поля не было. Где именно добавлены инструкции, из ответа не видно.

> ASTRA_OK_731

### № 2. Нативное аудио

```json
{"model":"gpt-6.3-astra","store":false,"stream":true,"include":["reasoning.encrypted_content"],"reasoning":{"effort":"low"},"input":[{"role":"user","content":[{"type":"input_audio","audio_url":"data:audio/wav;base64,<WAV>"},{"type":"input_text","text":"Listen to the entire audio. Describe the sound, the direction and time of any pitch changes, and approximate frequencies if possible. Be concise."}]}]}
```

HTTP 200, `response.completed`, модель `gpt-6.3-astra`, типы `output` — `reasoning`, `message`. Сервер указал 3600 входных и 66 выходных токенов. Отдельного значения `audio_tokens` в проверенном поле не было.

> A clear, continuous sine-wave tone starts at roughly 440 Hz. At about 2 seconds, it abruptly jumps up an octave to around 880 Hz and remains steady until the end at 4 seconds.

Оригинальный [генератор и проверка](../probe.py#L24) создали 40 кадров за 4 с. На 2,0 с синий фон сменился жёлтым, тон 330 Гц сменился тоном 990 Гц. Формат отправленного WAV — mono PCM16, 24 кГц, 96000 отсчётов, 192044 байта. SHA-256 декодированного WAV `b32c8172d041d2ff2e73f35df060fe988ea127c50bf3341e7dc94e88ef10d8fd`. После удаления метаданных PCM совпал с исходным побайтно. Python использовался локально для подготовки и сверки, сетевой метод `_post` заменён сохранением тела теста. Транскрипцию, спектрограмму, измерения и ожидаемый ответ в запрос не включали.

Модель верно описала тип звука, длительность, направление и время скачка. Реальное отношение частот 3 к 1, модель указала 2 к 1. Одного примера достаточно, чтобы подтвердить приём WAV и содержательный ответ на этом маршруте. Он не устанавливает точность определения частоты и внутренний способ обработки звука шлюзом.

### № 3 и № 4. Клиентское видео

```json
{"model":"gpt-6.3-astra","store":false,"stream":true,"include":["reasoning.encrypted_content"],"reasoning":{"effort":"low"},"input":[{"role":"user","content":[{"type":"input_video_reference","execution":"client","video_id":"A"},{"type":"input_text","text":"Use video_read to inspect the entire clip, requesting both frames at 2 fps and audio together in one read. Report the colors in order and any sound changes with timestamps. Be concise."}]}],"tools":[{"type":"video_read","execution":"client"}],"parallel_tool_calls":false}
```

В № 4 удалено только поле `parallel_tool_calls`. Оба ответа HTTP 400, по 71 байту, с сообщением `Upstream request failed`. Для № 3 журнал сохранил сообщение без поля `type`. В № 4 и № 5 сохранено точное тело ошибки.

### № 5. Объявление инструмента без видеоссылки

```json
{"model":"gpt-6.3-astra","store":false,"stream":true,"include":["reasoning.encrypted_content"],"reasoning":{"effort":"low"},"input":[{"role":"user","content":[{"type":"input_text","text":"Reply with exactly ASTRA_OK_731 and nothing else."}]}],"tools":[{"type":"video_read","execution":"client"}]}
```

```json
{"error":{"message":"Upstream request failed","type":"upstream_error"}}
```

№ 5 проверяет, принимается ли объявление инструмента в текстовом запросе. Наличие самого `video_id`, отправка MP4 и декодирование не требуются для воспроизведения ошибки. Удаление `parallel_tool_calls` не помогло. Ни одного `video_metadata_call` или `video_read_call` не получено. Из общего `upstream_error` без `param` и подробностей нельзя установить, отклонил ли запрос шлюз или вышестоящий сервис, требуется ли специальный режим или действуют ограничения конкретного подключения. Поддержка серверного `video_read` и других комбинаций параметров остаётся открытым вопросом.

## Как использовать существующий MCP

В проектном `opencode.json` сервер `astra-media` работает через stdio с `ASTRA_ENABLE_REMOTE=0`. В [server.py](../server.py#L85) локальный `analyze_audio(preview=true)` сохраняет WAV и возвращает путь. Удалённые ветки `analyze_audio`, `analyze_video` и `compare_recordings` создают собственный клиент через `provider.get_client()`. Они не наследуют транспорт сессии OpenCode. Переключение `ASTRA_ENABLE_REMOTE` само по себе этого не меняет.

Для интеграции аудио можно оставить подготовку временного WAV на стороне MCP. Серверный плагин OpenCode сможет принять выбранный локальный файл и добавить `input_audio` в нужное пользовательское сообщение следующего запроса, сохранив историю и остальные поля. Проведённый опыт проверил отправку такого WAV через хук. Готового соединения между командой MCP и хуком в проекте нет. Тестовый плагин заменял тело целиком в отдельной сессии и в рабочую конфигурацию не устанавливался.

Для видео декодер уже умеет готовить метаданные, кадры и звук по запросу. Его применение через OpenCode потребует поддержки вызовов со стороны сервиса и передачи их результатов в последующие запросы. Полезный следующий шаг для диагностики — уточнить у XingchiAPI поддержку `video_read` с `execution=client` в потоковом Responses API и причину HTTP 400 для № 4 и № 5. Повторные обращения к модели в этот отчёт не закладывались.

## Проверки и источники

Локально прошли 75 тестов из `tests/test_probe.py`, `tests/test_native_api.py` и `tests/test_server.py`. Они проверяют подготовку данных и обработку имитированных ответов. Отдельно проверены контрольный ответ, число попыток, соответствие PCM и различия JSON между № 3 и № 4.

- OpenAI [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra), [Responses Create](https://developers.openai.com/api/reference/resources/responses/methods/create), [аудио](https://developers.openai.com/api/docs/guides/audio-understanding), [видео](https://developers.openai.com/api/docs/guides/tools-video-understanding).
- OpenCode [провайдеры](https://opencode.ai/docs/providers), [серверные плагины и HTTP-хуки](https://opencode.ai/docs/build/plugins/server#native-http).
- Исходники OpenCode v2.0.20 — [авторизация и пакет](https://github.com/anomalyco/opencode/blob/v2.0.20/packages/ai/src/providers/openai-compatible-responses.ts), [маршрут](https://github.com/anomalyco/opencode/blob/v2.0.20/packages/ai/src/protocols/openai-compatible-responses.ts), [медиа](https://github.com/anomalyco/opencode/blob/v2.0.20/packages/ai/src/protocols/open-responses.ts#L510-L553), [подготовка запроса и хуки](https://github.com/anomalyco/opencode/blob/v2.0.20/packages/core/src/session/model-request.ts#L275-L360), [HTTP](https://github.com/anomalyco/opencode/blob/v2.0.20/packages/ai/src/route/transport/http.ts).
- [KikiProjecto/xingchi-codex](https://github.com/KikiProjecto/xingchi-codex) на момент проверки вернул 404 на странице проекта, в публичном GitHub API и для `main/README.md`. Содержимое репозитория не удалось сверить. Выводы о транспорте основаны на установленном OpenCode, его конфигурации, исходниках соответствующей версии и наблюдениях в хуках.
