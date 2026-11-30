# Field Research Skill

Переносимый скилл для Hermes Agent и OpenClaw: агент смыслово ведёт интернет-поиск, а локальный помощник хранит
страницы и факты в SQLite, проверяет точные цитаты, отделяет собственные контакты от общих и экспортирует XLSX,
CSV или Google Sheets.

Снимки страниц версионируются по SHA-256 и могут безопасно переиспользоваться между заданиями. Телефон и e-mail
засчитываются объекту только когда один сохранённый фрагмент связывает контакт с его карточкой; шапка, подвал и
контакты головной организации остаются отдельными. Команда `field-research review-pack` показывает эти проверки
без повторной загрузки страниц.

## Что устанавливается

- `SKILL.md` и справочные правила агента;
- `scripts/fr.py` — локальный помощник без отдельного сервиса и без доступа к SQL со стороны модели;
- команда `field-research` в `~/.local/bin`;
- отдельный каталог данных `~/.local/share/field-research`;
- необязательное Python-окружение для Google Sheets.

Обновление скилла не удаляет SQLite, экспорты или ключ Google. Обычное удаление тоже сохраняет данные.

## Быстрая локальная установка

```bash
git clone https://github.com/Ilia4/field-research-skill.git
cd field-research-skill
./install.sh --platform hermes --yes
# или
./install.sh --platform openclaw --yes

field-research doctor
```

По умолчанию устанавливается поддержка Google Sheets (`google-auth` и `requests`) в отдельное окружение. Чтобы
оставить только XLSX/CSV: `./install.sh --platform ... --no-google --yes`.

Установщик не настраивает модель, OAuth, Telegram/Discord, approval policy, системные службы или прокси. Эти части
остаются под контролем владельца агента.

Исполняемый файл агента определяется автоматически не только через `PATH`, но и в стандартных виртуальных окружениях
Hermes/OpenClaw (включая `/opt/hermes/.venv/bin/hermes`). Найденный абсолютный путь сохраняется в изолированной
конфигурации скилла, поэтому фоновые порции не требуют ручной настройки `PATH`. Для нестандартной установки можно
заранее задать `FR_HERMES` или `FR_OPENCLAW`.

## AI Agent Installation

Пользователь сможет отправить агенту один запрос:

> Установи скилл из `https://github.com/Ilia4/field-research-skill`. Сначала скачай репозиторий во временный каталог,
> проверь `README.md`, `SKILL.md`, `SECURITY.md` и установочные скрипты. Определи Hermes или OpenClaw, покажи план
> изменений, затем после моего разрешения запусти `./install.sh --platform <platform> --yes`. Не меняй токены,
> каналы, OAuth и approval policy. После установки выполни `field-research doctor` и офлайн-самотест.

Ожидаемый алгоритм агента:

1. Клонировать репозиторий во временную директорию, не выполнять код прямо через `curl | sh`.
2. Проверить текущий commit SHA и просмотреть изменяющие систему скрипты.
3. Определить платформу командой `command -v hermes` / `command -v openclaw`.
4. Показать пути установки, данных и резервной копии.
5. Получить разрешение на установку зависимостей.
6. Запустить установщик, затем `field-research doctor`.
7. Сообщить установленную версию, пути и необязательные функции, которые ещё не настроены.

README сам ничего не запускает. Это намеренно: ссылка на GitHub не должна давать стороннему репозиторию возможность
незаметно выполнять команды.

## Штатные менеджеры скиллов

OpenClaw умеет устанавливать Git-скиллы, а Hermes — GitHub/URL-скиллы. Но этот пакет содержит не только инструкции:
ему нужны постоянная SQLite, команда-обёртка, необязательные библиотеки Google и безопасное обновление. Поэтому
полная установка выполняется через проверенный `install.sh`, а не только через импорт `SKILL.md`.

Документация платформ:

- [OpenClaw skills](https://docs.openclaw.ai/tools/skills)
- [Hermes skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills)

## Настройка

После установки конфигурация находится в `~/.config/field-research/env`. Пример — [.env.example](.env.example).

### Google Sheets

1. Положите JSON сервисного аккаунта в
   `~/.local/share/field-research/secrets/google-service-account.json` с правами `0600`.
2. Выполните `field-research sheets-info`.
3. Добавьте выведенный e-mail редактором в нужную таблицу.
4. Проверьте: `field-research sheets-check <ссылка>`.

Ключ никогда не должен находиться в Git.

### Фоновые задания и доставка

Укажите адрес доставки одной строкой в `~/.local/share/field-research/notify.txt`. Для OpenClaw при нескольких
каналах задайте `FR_NOTIFY_CHANNEL`, например `telegram`, и при необходимости `FR_NOTIFY_ACCOUNT`.

Hermes использует `hermes send`; OpenClaw — `openclaw message send`. Нестандартную команду можно задать только как
JSON-массив аргументов через `FR_NOTIFY_COMMAND` или `FR_AGENT_COMMAND`; shell-строки не исполняются.

### JavaScript-страницы

Если в `PATH` есть `agent-browser`, помощник использует его после неудачного HTTP-чтения. Без браузера обычные
HTML-страницы продолжают читаться. Установщик намеренно не скачивает браузер и Chromium автоматически.

## Проверка

```bash
python3 -m unittest discover -s tests -v
python3 scripts/self_test.py --python python3 --helper scripts/fr.py
field-research doctor
```

Самотест не обращается в интернет и работает с временной SQLite.

## Обновление и удаление

```bash
git pull --ff-only
./update.sh --platform hermes --yes

# Удалить код, сохранив базу и экспорты
./uninstall.sh --platform hermes

# Необратимо удалить также базу, экспорты и резервные копии
./uninstall.sh --platform hermes --purge-data --confirm-purge
```
