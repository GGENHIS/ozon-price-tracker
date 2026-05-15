# 🛒 Ozon Price Tracker Bot

Telegram-бот для отслеживания цен на товары [Ozon](https://www.ozon.ru).  
Добавляете ссылку — бот следит за ценой и сообщает о снижении.

---

## Возможности

| | |
|---|---|
| 📦 | Неограниченное число товаров на пользователя |
| 🔗 | Поддержка полных и коротких ссылок (`ozon.ru/t/...`) |
| 📲 | Парсинг шеринга из приложения Ozon (мгновенно, без сети) |
| 🤖 | Автопарсинг цены при добавлении товара |
| 📉 | Уведомления при снижении цены с процентами |
| ⏰ | Напоминание обновить цены каждые 6 часов |
| 🔄 | Пул рабочих прокси с автообновлением раз в час |
| 🗄 | История цен в SQLite |

---

## Быстрый старт

### 1. Создайте бота

1. Откройте [@BotFather](https://t.me/BotFather) в Telegram
2. Отправьте `/newbot` и следуйте инструкциям
3. Скопируйте токен вида `1234567890:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`

### 2. Установка

```bash
git clone https://github.com/GGENHIS/ozon-price-tracker
cd ozon-price-tracker

python -m venv venv
source venv/bin/activate       # Linux / macOS
# venv\Scripts\activate        # Windows

pip install -r requirements.txt
```

### 3. Настройка

```bash
cp .env.example .env
```

Отредактируйте `.env`:

```env
# Обязательно
BOT_TOKEN=1234567890:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# Опционально — прокси только для Telegram Bot API
# Ozon запрашивается напрямую (резидентный IP)
# TELEGRAM_PROXY=socks5://127.0.0.1:1080
```

### 4. Запуск

```bash
python bot.py
```

---

## Команды бота

| Команда | Описание |
|---------|----------|
| `/start` | Приветствие и список команд |
| `/add` | Добавить товар (ссылка или шеринг из приложения) |
| `/list` | Список товаров с inline-кнопками |
| `/price` | Обновить цену товара |
| `/check` | Запросить напоминание обновить цены прямо сейчас |
| `/delete` | Удалить товар из списка |
| `/cancel` | Отменить текущее действие |

---

## Как добавить товар

Есть два способа:

**Способ 1 — Ссылка**
```
/add
https://www.ozon.ru/product/naushniki-sony-wh-1000xm5-123456/
```
Бот сам попробует получить название и цену через API Ozon.

**Способ 2 — Шеринг из приложения Ozon**

Нажмите «Поделиться» на товаре в приложении Ozon и перешлите сообщение боту.  
Бот мгновенно распознает название и цену — без запросов к сети.

---

## Структура проекта

```
ozon-price-tracker/
├── bot.py            # Telegram-хендлеры, точка входа
├── parser.py         # Парсер цен Ozon (API + шеринг)
├── database.py       # SQLite: товары и история цен
├── scheduler.py      # APScheduler: напоминания каждые 6 ч
├── proxy_manager.py  # Пул прокси с автообновлением
├── .env.example      # Пример конфигурации
└── requirements.txt
```

---

## Как работает парсер

### Метод 1 — Ozon Android API (основной)

Бот использует неофициальный мобильный API, которым пользуется приложение Ozon для Android:

```
POST https://api.ozon.ru/entrypoint-api.bx/page/json/v2?url=/product/{slug}/
```

Запрос двухшаговый — сначала получается cookie-сессия (`__Secure-ETC`), затем основной запрос.  
Ответ содержит `widgetStates` с ценой в виде JSON-строк.

### Метод 2 — Поиск по названию (резерв)

Если прямой запрос по slug не дал результата:

```
GET https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/search/?text={название}
```

Парсятся `widgetStates.searchResultsV2-*` → первый результат.

### Метод 3 — Шеринг из приложения (без сети)

Текст, который генерирует приложение Ozon при нажатии «Поделиться», содержит название, цену и ссылку.  
Парсится регулярными выражениями — мгновенно и надёжно.

> **Важно:** Ozon блокирует запросы с серверных и VPS IP-адресов (`ozon-antibot: 1`).  
> Методы 1 и 2 работают на домашнем (residential) IP. Для VPS нужны российские резидентные прокси.

---

## Прокси

Бот включает менеджер прокси (`proxy_manager.py`):

- Каждый час загружает свежий список российских HTTP/SOCKS5 прокси с [proxyscrape.com](https://proxyscrape.com)
- Проверяет доступность через подключение к `ozon.ru` (Stage 1, concurrent)
- Поддерживает рабочий пул с автоудалением сломанных прокси

Прокси используются **только для запросов к Ozon** при необходимости.  
Подключение к Telegram API управляется отдельно через `TELEGRAM_PROXY` в `.env`.

---

## Автозапуск через systemd

```ini
# /etc/systemd/system/ozon-tracker.service
[Unit]
Description=Ozon Price Tracker Bot
After=network.target

[Service]
Type=simple
User=your_user
WorkingDirectory=/path/to/ozon-price-tracker
ExecStart=/path/to/ozon-price-tracker/venv/bin/python bot.py
Restart=always
RestartSec=10
EnvironmentFile=/path/to/ozon-price-tracker/.env

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable ozon-tracker
sudo systemctl start ozon-tracker
sudo systemctl status ozon-tracker
```

---

## Зависимости

| Пакет | Версия | Назначение |
|-------|--------|-----------|
| `python-telegram-bot[socks]` | ≥ 22.7 | Telegram Bot API (async) |
| `requests` | 2.31.0 | HTTP-запросы к Ozon |
| `python-dotenv` | 1.0.1 | Загрузка `.env` |
| `APScheduler` | 3.10.4 | Планировщик задач |
| `playwright` | ≥ 1.43.0 | Валидация прокси через Chromium |
| `beautifulsoup4` | 4.12.3 | (резерв) |
| `lxml` | ≥ 5.3.0 | (резерв) |

**Требования:** Python 3.11+, доступ к интернету.
