# ⚡ @GidroenergetikBot — PostgreSQL + Cloudflare R2

Python 3.12 · Aiogram 3.6 · PostgreSQL · Railway. Реєстрація, точки обліку, показники, накопичення боргів, підтвердження платежів, сповіщення, Excel/PDF — без змін порівняно з останнім архівом. Додано резервне копіювання поточної PostgreSQL в приватний Cloudflare R2. **Старі SQLite-файли не входять до цього релізу, нічого не імпортується автоматично.** Поточні дані Railway залишаються на місці.

## 1. Оновлення вже розгорнутого бота

Розпакуйте архів, скопіюйте вміст папки `GidroenergetikBot` у наявну папку `C:\electro`, погодьте заміну файлів. Не видаляйте `.git`, не перезаписуйте власний `.env`, не створюйте нову БД та не запускайте `migrate.py`. Залиште стару SQLite окремо, поза репозиторієм.

У звичайному Windows CMD:

```cmd
cd /d C:\electro && git status && git remote -v
```

Перевірте, що `origin` — `https://github.com/mazko56/GidroenergetikBot.git` і немає сторонніх незбережених змін. Далі:

```cmd
git add . && git diff --cached --name-only
```

Перевірте відсутність `.env`, ключів, SQLite, `.dump` та інших приватних файлів. Потім:

```cmd
git commit -m "Add PostgreSQL backups to Cloudflare R2" && git push origin main
```

Railway автоматично збере новий Docker-образ, якщо автодеплой увімкнено. Залиште одну репліку, `python q.py` та той самий PostgreSQL service. Якщо автооновлення вимкнено — розгорніть новий коміт вручну. Перший build може бути довшим через встановлення клієнтів PostgreSQL.

## 2. Створення приватного R2 bucket

1. Відкрийте https://dash.cloudflare.com/ → R2 Object Storage (увімкніть R2, якщо ще не активовано).
2. Create bucket → наприклад `gidroenergetikbot-backups` (Standard). Public access та r2.dev залиште вимкненими. Не прив'язуйте публічний домен.
3. R2 → Manage API Tokens → Create Account API Token (або відповідний User API Token). Permissions: Object Read & Write, Apply to specific buckets only → виберіть цей bucket.
4. Збережіть **Access Key ID**, **Secret Access Key**, **Account ID**. Не плутайте Account ID із API token; не передавайте ключі в GitHub/Telegram/чаті. Використовується звичайний глобальний S3 endpoint `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`; окремі jurisdiction-specific buckets не підтримуються цією конфігурацією.

## 3. Railway Variables

У сервісі бота `GidroenergetikBot` (не в сервісі Postgres) залиште чинні `BOT_TOKEN`, `ADMIN_IDS`, `DATABASE_URL` та `REQUIRE_IMPORT=0`. Для `DATABASE_URL` використовуйте наявне внутрішнє посилання на PostgreSQL. Якщо сервіс називається Postgres — `${{Postgres.DATABASE_URL}}`.

Додайте:

```dotenv
BACKUP_ENABLED=1
BACKUP_TIME=03:00
R2_ACCOUNT_ID=YOUR_ACCOUNT_ID
R2_ACCESS_KEY_ID=YOUR_ACCESS_KEY_ID
R2_SECRET_ACCESS_KEY=YOUR_SECRET_ACCESS_KEY
R2_BUCKET=gidroenergetikbot-backups
R2_PREFIX=gidroenergetikbot/production
```

Підставте реальні значення, не включайте лапки. `R2_PREFIX` має бути окремим для кожної БД/середовища; для тестового бота використовуйте інший префікс (наприклад `gidroenergetikbot/staging`). Не змінюйте префікс робочої БД без потреби. `BACKUP_ENABLED=0` вимикає автоматичний цикл, ручна CLI-операція лишається доступною. За замовчуванням автоматичний цикл вимкнено, доки немає налаштувань.

Натисніть Deploy. Нові Variables і код не очищають БД. `REQUIRE_IMPORT=0` лише вимикає перевірку старого імпорту, а не видаляє вже наявні PostgreSQL-дані.

## 4. Як працює backup

- При старті після підготовки схеми БД та налаштування Telegram запускається незалежний фоновий цикл: перевіряє копію за сьогоднішню дату (Europe/Kyiv). Якщо її немає, створює одразу. Якщо копія вже є, не дублює її. У наступні дні запускається о `BACKUP_TIME` (перевірка кожні 60 секунд). Якщо сервіс був вимкнений, після старту створює актуальний знімок; відсутні історичні дні не можна відновити заднім числом.
- `pg_dump` створює консистентний стиснутий архів custom format (`.dump`) усієї PostgreSQL: таблиці, дані, індекси та послідовності. Клієнт підбирається за major-версією сервера. У Docker встановлено PostgreSQL clients 16, 17, 18; інша версія потребує відповідного клієнта. Не копіюються ролі всього кластера, Railway Variables, токен Telegram чи R2-ключі. Це логічний backup, не point-in-time recovery.
- Перевіряється читання TOC через `pg_restore --list`, обчислюється SHA-256, файл передається через HTTPS із метаданими контрольної суми, після завантаження перевіряється розмір і метадані через HEAD. Повна перевірка байтів виконується при завантаженні на відновлення; фактичне тестове відновлення в окрему БД необхідне.
- Ім'я: `gidroenergetikbot/production/daily/YYYY-MM-DD.dump`. Умовний PUT (If-None-Match) захищає від перезапису, зокрема при конкурентному запуску. На помилку — повтор через 10 хвилин, бот продовжує працювати. Локальні тимчасові файли видаляються після операції. Для нинішньої невеликої бази використовується один PUT; максимальний розмір 5 GiB. Більша БД потребує multipart backup.
- Резервні копії приватні; доступ через R2 S3 credentials. R2 забезпечує шифрування at rest, TLS під час передавання. Додаткове клієнтське шифрування в цьому релізі не реалізоване. Зберігайте ключі окремо від копій і не видавайте стороннім. Обмежте API token конкретним bucket.

### Перевірка

У Railway → GidroenergetikBot → Deploy Logs шукайте:

```text
R2 backup uploaded: gidroenergetikbot/production/daily/YYYY-MM-DD.dump (... bytes)
```

Або `R2 backup exists: ...` після повторного запуску. У Cloudflare R2 → bucket → Objects перевірте наявність файлу та його ненульовий розмір. При `R2 backup failed: ...` перевірте Variables, права токена, версію PostgreSQL, доступність bucket та DB. Помилки логуються без URL/паролів; автоматичного Telegram-сповіщення про збій немає. Періодично перевіряйте Logs і дату останнього об'єкта.

### Зберігання 30 днів (опційно, налаштовується в R2)

У bucket → Settings → Object lifecycle rules створіть правило для префікса `gidroenergetikbot/production/daily/` → Delete objects after 30 days. Для manual/ можна створити окреме правило, якщо потрібно. Код сам нічого не видаляє; без lifecycle копії зберігаються безстроково. Не застосовуйте правило до сторонніх проєктів. Railway native backups теж бажано залишити як незалежний рівень захисту.

### Ручна копія

У середовищі, де вже є налаштовані змінні та клієнт PostgreSQL відповідної версії (наприклад у shell контейнера Railway), виконайте `python backup.py --now`. Він створить окрему копію у `manual/` з унікальним іменем. `python backup.py` без параметрів — перевірити/створити тільки сьогоднішню щоденну копію. Не запускайте другий Telegram polling-процес.

## 5. Відновлення — тільки в окремий порожній PostgreSQL

Не відновлюйте поверх активної БД. Не використовуйте `--clean`, `DROP DATABASE` або автоматичний restore на старті бота.

1. Створіть окрему PostgreSQL тієї ж major-версії, не підключайте до неї робочого бота. Збережіть незалежну копію поточної БД перед перемиканням.
2. На довіреному ПК із Python 3.12, залежностями `requirements.txt` та `pg_restore` відповідної major-версії задайте R2 змінні (можна у локальному `.env`, який не комітиться; не використовуйте production DB URL для відновлення). Створіть приватну папку `backups` і завантажте потрібний архів через CLI:

```cmd
mkdir backups
.venv\Scripts\python.exe backup.py --download gidroenergetikbot/production/daily/YYYY-MM-DD.dump --output backups\restore.dump
```

Замініть дату на наявну в R2. CLI звіряє розмір і SHA-256, повідомляє major-версію; існуючий файл не перезаписує. При невідповідності відновлення не починайте. Не використовуйте недовірені dump-файли.

3. Для `pg_restore` задайте **реквізити саме нової порожньої БД**, не production. У Windows CMD, якщо pg_restore є в PATH:

```cmd
set /p PGHOST=New database public host:
set /p PGPORT=New database public port:
set /p PGUSER=New database user:
set /p PGDATABASE=New empty database name:
set /p PGPASSWORD=New database password:
set PGSSLMODE=require
pg_restore --version
pg_restore --list backups\restore.dump
pg_restore --exit-on-error --single-transaction --no-owner --no-privileges --dbname="%PGDATABASE%" backups\restore.dump
set PGPASSWORD=
```

Виконуйте по одному рядку. Якщо pg_restore не в PATH, використовуйте повний шлях до бінарного файлу тієї самої major-версії. Для публічного Railway-підключення беріть host/port з DATABASE_PUBLIC_URL нового сервісу. Перевірте через SQL/DB viewer кількість користувачів, боксів, показників, оплат і баланс. Якщо restore неуспішний, не перемикайте production.

4. Тільки після звірки даних зупиніть робочого бота, перевірте останні зміни після дати знімка, узгодьте відновлення з адміністратором і за потреби змініть `DATABASE_URL` на новий сервіс. Задайте новий `R2_PREFIX` для відновленої гілки БД, щоб її копії не змішувалися з попередньою історією. Початкову БД не видаляйте.

## 6. Перший запуск з нуля (якщо знадобиться)

Створіть приватний GitHub repo `mazko56/GidroenergetikBot`, Railway bot service і Postgres. У Variables задайте `BOT_TOKEN`, `ADMIN_IDS` (через кому), `DATABASE_URL` як Reference Variable на PostgreSQL, `REQUIRE_IMPORT=0`. Бот сам створить схему. Немає потреби у SQLite, синхронізації, HTTP-порті або публічному домені. Не запускайте старого бота з тим самим токеном.

Локально: Docker Compose, скопіювати `.env.example` в `.env`, заповнити токен, ID, `LOCAL_POSTGRES_PASSWORD`, залишити `REQUIRE_IMPORT=0`; `docker compose up -d --build` і `docker compose logs -f bot`. Для тестового локального бота потрібні окремий токен та префікс R2. `docker compose down` без `-v` зберігає БД.

## 7. Перевірки і довідка

`python -m unittest discover -s tests -v` — модульні тести. Інтеграційний тест потребує окремої порожньої PostgreSQL (`TEST_DATABASE_URL`). У цьому середовищі Docker/живі Railway та R2 недоступні; див. `TEST_RESULTS.txt`. Старі скрипти `migrate.py`, `reconcile.py` збережені лише для ручної операції, вони не запускаються автоматично. Архівна довідка — `LEGACY_NOTES.md`, без старих баз. Не використовуйте старі дані для поточного чистого запуску.

Офіційні джерела: https://developers.cloudflare.com/r2/get-started/s3/ ; https://developers.cloudflare.com/r2/buckets/object-lifecycles/ ; https://www.postgresql.org/download/linux/debian/ ; https://www.postgresql.org/docs/18/app-pgdump.html .
