# Этап 0: проверка интеграций

Состояние на 22.12.2026: код клиентов готов и покрыт тестами на поддельных серверах. Живая проверка
ждёт входа владельца (OAuth в браузере). Ниже то, что известно из документации, и то, что нужно
подтвердить командой `tools/probe.py`.

## Sign in with ChatGPT

Известно из документации OpenAI:
- OIDC + PKCE через `https://auth.openai.com/api/accounts/authorize`, `client_id=dynamic_agent_client`.
  Ответ приходит на `http://127.0.0.1:1455/auth/callback`; адрес именно 127.0.0.1, не localhost.
  Обязателен `ext_agent_host_id`. Для сервера это его собственный ID (`tools.probe host-id`).
- Device flow нет, поэтому вход проходит на ПК, а файл токенов копируется на сервер.
- Access-токен живёт 1 час. Refresh-токен живёт 30 дней и меняется при каждом обновлении.
  Обновлять одну сессию можно только последовательно: в коде файловая блокировка и атомарная запись.
- `POST /v1/responses` с параметрами `store:false`, `stream:true`, `instructions`. Нельзя передавать
  `background`, `previous_response_id`, `temperature`, `max_output_tokens` и роль system.
- Ошибки: 429 означает исчерпанный лимит (пауза модели, ответы по шаблонам), 503 — сервис временно
  недоступен, 403 `user_not_eligible` отключает модель, 401 требует войти заново.
- Пятичасовой лимит общий с другими инструментами аккаунта, отсюда суточный бюджет бота.

Проверить вживую (`python -m tools.probe openai`):
- [ ] callback на 127.0.0.1:1455 принимается, в ответе есть `client_id`;
- [ ] refresh срабатывает и ротирует токен;
- [ ] `/v1/models` отдаёт список, решить, какую модель закрепить в `MODEL_SLUG`;
- [ ] один запрос к Responses API доходит до `response.completed`;
- [ ] после `docker compose restart coach` повторный запрос проходит.

## Garmin через Geekist

Известно (метаданные сервера и пакет skills 0.5.0):
- Адрес `https://garmin.geekist.co/mcp`, транспорт streamable HTTP, без токена сервер отвечает 401.
- OAuth: `/.well-known/oauth-authorization-server`, динамическая регистрация клиента, PKCE S256,
  публичный клиент. Scopes: `garmin:read`, `garmin:write`, `offline_access`.
- Чтение: `garmin_get_daily_summaries`, `garmin_get_daily_health`, история метрик,
  `garmin_list_activities`, `garmin_get_activity`. Запись: `garmin_preview_workout`, затем
  `garmin_create_workout` с токеном подтверждения и `confirmed: true`.
- В каждом ответе приходит конверт уведомлений сервиса и `privacyNotice`. Бот дедуплицирует
  уведомления по ID и показывает их цитатой.

Проверить вживую (`python -m tools.probe garmin`, ответы сохраняются в `/secrets/probe`):
- [ ] вход на loopback проходит, HTTPS-callback не нужен (маршрут через общий Caddy не требуется);
- [ ] фактические имена инструментов и входные схемы;
- [ ] какие метрики нормализатор извлёк из реальных ответов, где лежат конверт и `privacyNotice`;
- [ ] refresh после рестарта контейнера;
- [ ] заменить придуманные образцы в `tests/fixtures/garmin/` обезличенными реальными.

## Если сервис недоступен

Бот работает без него. Без модели используются шаблоны ответов. Без Garmin утренний опрос
спрашивает сон, а прогулки и тренировки записываются по отчёту владельца.
