# Astra и `video_read` через шлюзы · 14 декабря 2026

**На проверенном подключении XingchiAPI запрос отклонён до первого вызова инструмента.** Потеря `call_id` из [sub2api #9377](https://github.com/Wei-Shaw/sub2api/issues/9377) возникает при передаче истории и не объясняет этот HTTP 400. Исследование опирается на публичный код, документацию и прежние журналы проекта. Новых запросов к API моделей не было.

## Что известно о XingchiAPI

В [опытах через OpenCode № 1–5](opencode-astra-2026-12-14.md) текст и WAV получили 200. Добавление к текстовому запросу только `tools` с `video_read` и `execution=client` дало 400 `upstream_error`. С `input_video_reference` результат тот же. В [первой серии](compatibility-2026-12-14.md) прямой клиент получил 403 на Responses и 404 на `POST /v1/files`. Без `file_id` серверное чтение не проверяли.

**Гипотеза.** Ограничение списка инструментов на шлюзе или у вышестоящего сервиса могло бы объяснить первый отказ. В sub2api v0.2.29 [валидатор Responses Lite](https://github.com/Wei-Shaw/sub2api/blob/b0d97176144fddc6e860a011bb43e10397650165/backend/internal/service/openai_responses_lite_tools.go#L67-L76) отклоняет `video_read`, а в [регистрации маршрутов](https://github.com/Wei-Shaw/sub2api/blob/b0d97176144fddc6e860a011bb43e10397650165/backend/internal/server/routes/gateway.go) нет явного `/v1/files`. Публичного подтверждения, что [XingchiAPI](https://www.xingchiapi.com/) использует этот код, версию или режим Lite, не найдено. Для установления причины нужны сведения оператора о доступных инструментах и исходной ошибке запросов № 4–5.

## Что исправляют в sub2api

| Изменение | Состояние и границы проверки |
|---|---|
| [#9375](https://github.com/Wei-Shaw/sub2api/pull/9375) и [#9376](https://github.com/Wei-Shaw/sub2api/pull/9376) | Первый закрыт без слияния, второй [влит](https://github.com/Wei-Shaw/sub2api/commit/1fbcfbedb2318a3aa16905e007e6820ac9cf5868). Поддержка модели Astra сама по себе не подтверждает чтение видео. |
| [#9377](https://github.com/Wei-Shaw/sub2api/issues/9377) и [#9378](https://github.com/Wei-Shaw/sub2api/pull/9378) | Оба открыты. Воспроизведение локальное, на пути Codex OAuth с преобразованием входа. [f4503be](https://github.com/yibaiba/sub2api/commit/f4503bef708f2cd369a34a7f52b78835dcad90c6) сохраняет исходный `call_id` у `video_read_call` и `video_read_call_output` без замены префикса на `fc_`. |
| [#9386](https://github.com/Wei-Shaw/sub2api/pull/9386) | Открыт. [a7cb0e8](https://github.com/Wei-Shaw/sub2api/pull/9386/commits/a7cb0e86fe9a807ac7a32b5a60892445e91c3871) охватывает также метаданные, порядок истории и мост WebSocket → HTTP. Тесты прошли с имитацией сервиса. В отдельной живой проверке провайдер отклонил первый запрос. |
| Форк [zakoapi 0f890eb](https://github.com/mizaawa/zakoapi/commit/0f890ebd6c5f26fc3c2abc17288bfce3cd8b37b6) | Добавил допуск `video_read` в Lite и сохранение истории. Есть код и тесты, успешный запуск через XingchiAPI не подтверждён. |

## Где получен результат

- Авторы [term-llm #1489](https://github.com/term-llm/term-llm/pull/1489) описали реальный запуск через прокси в режиме SSE без хранения состояния. За два обращения к модели и один локальный `video_read_call` Astra верно определила смену жёлтого на синий на 1-й секунде и звук во второй половине. Доступны [обработка Responses](https://github.com/term-llm/term-llm/blob/a3f09867e4a21e116af9c30a2fa7fdc216cdb90c/internal/llm/providers/responses/responses_video.go) и [декодер](https://github.com/term-llm/term-llm/blob/a3f09867e4a21e116af9c30a2fa7fdc216cdb90c/internal/tools/localmedia/video.go).
- [API易](https://docs.apiyi.com/en/api-capabilities/gpt-6-3-astra/video-understanding) сообщает об успешной цепочке с метаданными, 32 кадрами и звуком за 8 секунд. Модель восстановила последовательность 3 → 7 → 1 → 9. На этом шлюзе Files в описанном опыте возвращал 503. Оба результата приведены со слов авторов.
- Для сверки протокола доступны [пример OpenAI Python](https://github.com/openai/openai-python/blob/483af36fe85320b20a20b4d59710e2787c0ca488/examples/responses/client_side_video_understanding/__init__.py#L42-L112) и [влитый PR Vercel AI SDK](https://github.com/vercel/ai/pull/26151). Автор PR прямо указал, что живой проверки не проводил.

## Документированные способы передачи видео

1. **Клиентский режим** по [руководству OpenAI](https://developers.openai.com/api/docs/guides/tools-video-understanding) обходится без Files. Приложение назначает `video_id`, указывает `execution=client` у ссылки и инструмента, возвращает запрошенные метаданные, кадры или звук с исходным `call_id`. При `store=false` сохраняет порядок полного `output`, включая запрошенный `reasoning.encrypted_content`.
2. **Серверный режим** требует разрешённого доступа к Files и Responses в одном проекте. Через [Files](https://developers.openai.com/api/reference/resources/files/methods/create) загружают MP4 как `multipart/form-data` с `purpose=user_data` (до 512 МБ) либо используют уже доступный подходящий `file_id`. У `input_video_reference` и `video_read` задают `execution=server`. Для своей загрузки можно задать `expires_after` или [удалить файл](https://developers.openai.com/api/reference/resources/files/methods/delete) после обработки. Переносимость идентификатора между провайдерами не подтверждена.

В [параметрах создания Upload](https://developers.openai.com/api/reference/resources/uploads/methods/create) для загрузки по частям `user_data` отсутствует. Поэтому этот маршрут нельзя считать документированной заменой Files для видео Astra.
