# ⚡ LOE Outage Monitor

Фоновий застосунок для Windows: стежить за графіками відключень електроенергії
«Львівобленерго» і надсилає зміни в Telegram. Живе в системному треї.

> Неофіційний проєкт, не пов'язаний із «Львівобленерго». Дані беруться з публічного API
> [poweron.loe.lviv.ua](https://poweron.loe.lviv.ua/); формат відповіді може змінитися.

## Можливості

- 🔍 перевіряє графік кожні 60 с і порівнює з попереднім **по групах і годинах** (окремо сьогодні та завтра);
- 🖼 сповіщення — офіційна картинка графіка з **візуальним diff прямо на ній**: зелена рамка «-2 год» (стало менше відключень), червона «+1,5 год» (більше), бурштинова «Змінено» (години змістились), і рядок «Було: …»;
- 📊 `/grafik` — поточний графік з кнопками «Сьогодні / Завтра / Баланс годин / Оновити»;
- 📈 `/stats` — статистика відключень за 7 або 30 днів (історія зберігається 45 діб);
- ⏰ `/reminders` — персональні нагадування за N хвилин до вимкнення та появи світла, з «тихими годинами»;
- 📢 `/broadcast` — розсилка оголошення всім одержувачам (лише адмін);
- 👥 адмін-панель: запити на доступ, користувачі, групи й канали, інтервал перевірки;
- 🪟 трей-меню: перевірити зараз, відкрити сайт, сповіщення на робочому столі, автозапуск із Windows;
- 🛡 токен не потрапляє в журнал, повторні запуски блокуються, стан зберігається між перезапусками.

<img width="632" height="841" alt="Приклад надісланого графіку" src="https://github.com/user-attachments/assets/c2bdf644-237e-42f7-bb3f-14006334d394" />


## Швидкий старт

```bash
git clone https://github.com/BlackPencil-69/loe-outage-monitor
cd loe-outage-monitor
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python loe_outage_monitor.py
```

1. Створіть бота через [@BotFather](https://t.me/BotFather) і скопіюйте токен.
2. Дізнайтеся свій числовий Telegram-ID (наприклад, у [@userinfobot](https://t.me/userinfobot)).
3. Під час першого запуску поруч зі скриптом з'явиться `config.json` — впишіть `BOT_TOKEN` та `ADMIN_ID`
   (або скопіюйте `config.example.json`) і запустіть знову.
4. Напишіть боту `/start` — відкриється адмін-панель.

Без консолі: `pythonw loe_outage_monitor.py`.

## Налаштування

Параметри — у `config.json`; будь-який можна перевизначити змінною `LOE_<КЛЮЧ>` (наприклад, `LOE_BOT_TOKEN`).

| Ключ | Обов'язковий | За замовчуванням | Опис |
|---|---|---|---|
| `BOT_TOKEN` | так | — | токен бота від @BotFather |
| `ADMIN_ID` | так | — | Telegram-ID адміністратора |
| `CHAT_ID` | ні | порожньо | основний чат/канал (id або `@username`) |
| `CHECK_INTERVAL_SECONDS` | ні | `60` | інтервал перевірки (мінімум 30) |
| `API_URL`, `SITE_URL`, `USER_AGENT` | ні | як у браузера | адреси API/сайту та заголовок запитів |
| `STATE_RETENTION_DAYS` | ні | `7` | скільки днів зберігати історію графіків |

`LOE_MONITOR_DIR` задає каталог для `config.json`, `state.json`, `access.json`, `history.json` і `bot.log`
(за замовчуванням — поруч зі скриптом або `.exe`).

## Доступ

- Нові користувачі пишуть `/start` — адмін отримує запит із кнопками «Надати» / «Відхилити».
- Бота в групу чи канал можна додати будь-кому, але чат **не підключається сам**: адмін отримує запит
  («✅ Прийняти» / «❌ Відхилити»), і лише після підтвердження чат отримує розсилку та `/grafik`.
- Адмін-команди: `/admin`, `/adduser <id>`, `/removeuser <id>`, `/broadcast`, `/cancel`.

## Структура

```
loe_outage_monitor.py   точка входу
loe_monitor/            уся логіка: api_client, parser, diff_engine, renderer (diff на картинці),
                        monitor, bot_controller, reminders, history, reports, storage,
                        telegram_client, broadcaster, tray, autostart, config, tls, utils
```

## Збірка в .exe

```bash
pip install pyinstaller
python loe_outage_monitor.py --make-icon      # необов'язково: створює icon.ico
pyinstaller --onefile --noconsole --name LoeOutageMonitor --icon icon.ico --add-data "icon.ico;." --hidden-import pystray._win32 --collect-all tzdata loe_outage_monitor.py
```

Готовий файл — `dist/LoeOutageMonitor.exe`. Без `icon.ico` приберіть `--icon` та `--add-data`.
Для підписів на картинках використовується системний шрифт (Segoe UI/Arial); за потреби покладіть
`fonts/bold.ttf` і `fonts/regular.ttf` поруч із програмою.

## Безпека

`config.json`, `state.json`, `access.json`, `history.json` і `bot.log` містять токен, ID та імена
користувачів — вони в `.gitignore`, **не додавайте їх у репозиторій**. Якщо токен колись потрапив
у публічний доступ, перевипустіть його в @BotFather командою `/revoke`.
