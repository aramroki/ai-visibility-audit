# AI Visibility & Conversion Audit — MVP

Цифровой продукт для Hackmas (дедлайн 20.01.2027 10:00 PT). Не клиентская услуга: self-serve веб-отчёт по 12 пунктам + competitor snapshot + AI-промпты для исправлений.

## Запуск локально
```bash
pip install -r requirements.txt
python main.py
# http://127.0.0.1:8000
```
Без ключей работает в демо-режиме (keyless Context.dev `/web/scrape` + `/search`; оплата не создаётся, кнопка ведёт на предпросмотр полного отчёта).

## Переменные окружения
Скопируйте `.env.example` → `.env` и заполните:
- `CONTEXT_DEV_API_KEY` (или `CONTEXT_API_KEY`) — ключ Context.dev (нужен для `/web/urls`, `/brand`, полного объёма; $40 кредитов от Hackmas + 1 000 бесплатных/мес). **Никогда не вставляйте ключ в чат или в репозиторий** — задавайте только в env хостинга.
- `DODO_API_KEY` — `dodo_test_...` для теста или `dodo_live_...` для приёма реальных денег (host выбирается автоматически по префиксу).
- `DODO_PRODUCT_SINGLE` / `DODO_PRODUCT_DEEP` — ID двух продуктов в Dodo ($29 и $79), создаются в дашборде Dodo.
- `DODO_WEBHOOK_SECRET` — секрет для проверки подписи webhook (обязательно до приёма реальных платежей).
- `PUBLIC_BASE_URL` — публичный адрес развёрнутого приложения.

## Деплой ($0)
1. **Render.com** (free web service): `Build Command: pip install -r requirements.txt`, `Start Command: uvicorn main:app --host 0.0.0.0 --port $PORT`, добавить env-переменные.
2. Альтернатива — **Fly.io / Koyeb / Railway free tier**; обязательно SSL (HTTPS).
3. После деплоя: в Dodo создать два one-time продукта ($29 и $79) с `return_url=https://<ваш-домен>/report/{token}`, подключить webhook на `https://<ваш-домен>/api/webhook/dodo`.
4. В TrustMRR → Add startup → DodoPayment (бесплатно) → вставить ссылку в `https://hackmas.dev/leaderboard/` («Edit your product»).

## Важно для конкурса
- Не запускать в продакшен и не привязывать к Hackmas **до принятия правил** в дашборде (см. `../dodo-setup.md`).
- `orders.json` — локальный файл учёта токенов; для реального потока заказов заменить на SQLite/PostgreSQL или проверять платёж по Dodo API при открытии отчёта.
- Не делать тестовые/само-покупки — это дисквалификация.
