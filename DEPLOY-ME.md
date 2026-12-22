# Деплой за 5 минут (без терминала)

## 1. GitHub
1. https://github.com/new → имя репозитория, например `ai-visibility-audit` → **Public** → Create repository.
2. На странице пустого репозитория нажать **«uploading an existing file»**.
3. Перетащить **все 7 файлов из этой папки** (`main.py`, `auditor.py`, `requirements.txt`, `render.yaml`, `.env.example`, `README.md` и папку `static` с `index.html`) → **Commit changes**.
   - ⚠️ Не загружайте `.env` с ключами и `orders.json`.

## 2. Render
1. https://dashboard.render.com/ → **New** → **Blueprint** → подключить GitHub → выбрать `ai-visibility-audit`.
2. Render сам прочитает `render.yaml` и создаст бесплатный веб-сервис.
3. В **Environment** заполнить:
   - `CONTEXT_DEV_API_KEY` — ключ Context.dev (только здесь, не в GitHub!)
   - `ADMIN_TOKEN` — любая длинная случайная строка для `/admin?token=...`
   - `PUBLIC_BASE_URL` — после создания сервиса: `https://ai-visibility-audit.onrender.com`
   - `DODO_API_KEY`, `DODO_PRODUCT_SINGLE`, `DODO_PRODUCT_DEEP`, `DODO_WEBHOOK_SECRET` — после настройки Dodo (можно позже)
4. **Deploy** → подождать 2–3 минуты → открыть `https://<ваш-домен>/api/health`:
   должно быть `{"context_key": true, ...}`.
5. Открыть `https://<ваш-домен>/` и ввести любой сайт в форму «Run free quick check».

## 3. Что дальше
- Прислать мне ваш публичный URL (`https://...onrender.com`) — проверю работу и дам его для поля **Product URL** в Hackmas.
- Параллельно пройти KYC в Dodo Payments, создать продукты $29/$79 и подключить TrustMRR (подробно в `../FINAL-STEPS.md`).
