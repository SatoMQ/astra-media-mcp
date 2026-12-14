# Чтение видео через OpenAI Responses API

На 14.12.2026 [руководство OpenAI](https://developers.openai.com/api/docs/guides/tools-video-understanding) указывает только `gpt-6.3-astra`. В режиме `client` исходник остаётся у приложения. Модель может запросить фрагменты, покрывающие всю запись.

## Первый запрос `POST /v1/responses`

```json
{
  "model": "gpt-6.3-astra",
  "store": false,
  "include": ["reasoning.encrypted_content"],
  "tools": [{"type": "video_read", "execution": "client"}],
  "input": [{"role": "user", "content": [
    {"type": "input_video_reference", "execution": "client", "video_id": "clip"},
    {"type": "input_text", "text": "Что видно на экране в момент начала музыки?"}
  ]}]
}
```

Объявляйте `video_read` один раз. `execution` у инструмента и всех новых ссылок должен совпадать. `video_id` — известный приложению идентификатор длиной 1–64 байта UTF-8. В режиме `server` загрузите файл через Files API с `purpose: "user_data"`, укажите `file_id` вместо `video_id` и `execution: "server"` в обоих местах. Сервис сам выполняет чтения и возвращает вызовы, результаты и ответ.

## Цикл клиента

Как в [примере Python SDK](https://github.com/openai/openai-python/blob/main/examples/responses/client_side_video_understanding/__init__.py), дождитесь `response.status == "completed"`. Проверьте `video_id`, отсутствие `file_id` и режим. Для каждого вызова из `response.output` верните один результат в порядке вызовов с исходным `call_id` и `execution: "client"`. Поле `id` идентифицирует сам элемент. Повторяйте запрос с теми же `model` и `tools` до ответа без новых вызовов.

| Вызов | Результат |
| --- | --- |
| `video_metadata_call` | `type: "video_metadata_call_output"`, `output: {duration_seconds, width, height, source_fps, has_audio}`. Для клиента `source_fps` обязателен. Поле `status` не передаётся. |
| `video_read_call` со `status: "completed"` | `type: "video_read_call_output"`, `status: "completed"`, `output` содержит запрошенные `frames` и/или `audio`. При невозможности чтения передайте краткую строку в `output` с тем же статусом. |

- `modalities` содержит `"frames"`, `"audio"` или оба значения. Интервал в секундах от начала записи — `[start_seconds, min(end_seconds, duration_seconds))`. При 2 fps на `[1, 3)` нужны кадры 1, 1.5, 2, 2.5.
- Для `frames.fps` примените `frames.crop` (`x, y, width, height` в пикселях от левого верхнего угла исходника) до `frames.size` (`width, height`), если они заданы. Верните `output.frames[]` с возрастающими `timestamp_seconds` и `image_url` (inline base64 JPEG/PNG). Сохраните `compression` при повторной отправке вызова. Оно управляет сжатием контекста, а не качеством JPEG.
- `output.audio` содержит `start_seconds` из вызова и `audio_url` (inline base64 WAV/M4A, минимум 12,5 мс). Для немого видео с кадрами опустите `audio`. Все медиаданные в data URL вместе с префиксами и историей должны занимать менее 512 МиБ, декодированный звук — до 64 МиБ.

## Совместимость

| Параметр | Правило |
| --- | --- |
| HTTP `store: false`, включая ZDR | С первого запроса включайте `reasoning.encrypted_content` в `include`. Следующий `input` = прежний `input` + весь `response.output` по порядку + новые результаты. Опустите `previous_response_id`. Если у клиентского `video_read_call` отсутствует `execution`, SDK восстанавливает `"client"` перед повторной отправкой. |
| HTTP `store: true` | `previous_response_id` = `response.id` ответа с вызовами. В `input` только новые результаты. Для WebSocket продолжение несохранённого ответа по ID возможно на том же соединении. |
| `stream` | Пример SDK использует обычный ответ. [Модель](https://developers.openai.com/api/docs/models/gpt-6.3-astra) поддерживает streaming. При `stream: true` берите полный `response` из SSE `response.completed`. Отдельных событий `video_read.*` в OpenAPI нет. |
| `reasoning` | В примере опущен. Для Astra фиксированный `reasoning.effort` допускает `low`, `medium`, `high`, `xhigh`, `max`. [Persistent reasoning](https://developers.openai.com/api/docs/guides/persistent-reasoning) требует `clock` и отсутствия `effort`. Совместимость persistent с видео отдельно не подтверждена. |
| `tool_choice` | Опустите или задайте `"auto"`. В общей схеме `"none"` запрещает вызовы, `"required"` требует хотя бы один вызов и мешает финальному ответу, если оставлять его на каждом шаге. `{"type":"video_read"}` отсутствует в [ToolChoiceTypes SDK](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/tool_choice_types_param.py). |
| Оба режима | Поддерживаются создание ответа и compaction после возврата всех результатов. `background: true` требует `store: false`, истории в `input` и отсутствия `previous_response_id`. Недоступны Conversations, подписанная история ассистента и подсчёт входных токенов через API. |
| Только `server` | Требует обработки без региональных ограничений. Несовместим с инструментами, передающими выполнение клиенту, и с `multi_agent.enabled: true` в beta Responses. |

Схемы [OpenAPI](https://raw.githubusercontent.com/openai/openai-openapi/master/openapi.json) — `ResponseVideoReadTool`, `VideoMetadataCallItemParam`, `VideoReadCallItemParam`, `VideoMetadataCallOutputItemParam`, `VideoReadCallOutputItemParam`, `ToolChoiceParam`. См. также [справочник Responses](https://developers.openai.com/api/reference/resources/responses/methods/create) и [извлечение медиа в SDK](https://github.com/openai/openai-python/blob/main/examples/responses/client_side_video_understanding/media.py). Совместимость оценена по публичным источникам без вызовов модели.
