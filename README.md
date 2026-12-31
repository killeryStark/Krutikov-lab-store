# Krutikov Lab — Umbrel Community App Store

Стор: `krutikov-lab`. URL для umbrelOS → App Store → «Add community app store»:
`https://github.com/killeryStark/Krutikov-lab-store`

## Приложения

| ID | Что это | Образ |
|---|---|---|
| `krutikov-lab-comfyui` | ComfyUI как редактор воркфлоу под облачную генерацию | `1panel/comfyui` |
| `krutikov-lab-freellmapi` | Один OpenAI-совместимый эндпоинт к бесплатным LLM-провайдерам | `ghcr.io/tashfeenahmed/freellmapi` |
| `krutikov-lab-omniroute` | Шлюз к LLM-провайдерам с дашбордом | `diegosouzapw/omniroute` |
| `krutikov-lab-opengym` | Дневник тренировок с passkey-входом | `ghcr.io/duartesantos8/opengym-*` |
| `krutikov-lab-pixel-office` | Пиксельный офис агентов Hermes в стиле «Форс-мажоров» | `python:3.12-alpine` |
| `krutikov-lab-syncthing` | Синхронизация папок без облака, сразу смотрит в хранилище LifeOS | `syncthing/syncthing` |
| `krutikov-lab-vless-proxy` | VLESS → SOCKS5/HTTP-прокси для всей локальной сети | `node:22-alpine` |

## Обслуживание стора одной командой

`scripts/store-bump.py` — обход всех приложений, сверка версий с апстримом,
проверка образов и выпуск обновлений. Без зависимостей: только python3 (stdlib),
ни `docker`, ни `yq`, ни `pip install`.

```bash
./scripts/store-bump.py                            # отчёт: что устарело, что в порядке
./scripts/store-bump.py --only opengym             # одно приложение
./scripts/store-bump.py --apply                    # записать версии, теги и digest в файлы
./scripts/store-bump.py --apply --commit --push    # выпустить обновления в стор
./scripts/store-bump.py --json                     # машинный вывод для CI
```

Что проверяется для каждого приложения:

1. **Версия апстрима** — по полю `repo:` из `umbrel-app.yml`: GitHub `releases/latest`,
   если релизов нет — semver-теги. `rc`/`beta` отбрасываются.
2. **Образ существует** — запрос к Docker Registry API с тегом новой версии
   (`ghcr.io` и `docker.io` поддерживаются, анонимный токен).
3. **Архитектуры** — по манифесту образа: обязательны `linux/amd64` и `linux/arm64`
   (Raspberry Pi). Нет arm64 — обновление блокируется, чтобы приложение не упало
   на устройстве.
4. **Digest** — при `--apply` тег и sha256 перепинниваются в `docker-compose.yml`,
   версия и `releaseNotes` — в `umbrel-app.yml`.

Статусы в отчёте:

| Статус | Значение |
|---|---|
| `current` | версия актуальна |
| `update` | есть новая версия и образ под неё |
| `wait` | апстрим выпустил релиз, но образ с таким тегом ещё не собран (пример: `1panel/comfyui`) |
| `blocked` | тег есть, но нет нужной архитектуры или реестр ответил ошибкой |
| `skip` | приложение в `skip_apps` (версию ведёт этот же репозиторий) |

### Политика `.store-bump.json`

```json
{
  "skip_apps": ["krutikov-lab-vless-proxy"],
  "ignore_images": ["node:22-alpine", "alpine/git:v2.54.0"],
  "require_arch": ["linux/amd64", "linux/arm64"]
}
```

`ignore_images` — образы, которые не трогаем автоматически (базовые `node`/`alpine`:
их обновление требует прогонки приложения, а не только смены digest).

## Про `krutikov-lab-syncthing`

Единственное приложение стора, которое монтирует не только свой `APP_DATA_DIR`:
`/home/umbrel/umbrel/app-data/hermes-agent/data/hermes/repos/lifeos3.0` → `/vault`.
Это тот же каталог, который видит агент Hermes внутри своего контейнера как
`/opt/data/repos/lifeos3.0`, поэтому правки с телефона попадают в рабочую копию
без git и без промежуточного сервера.

Путь можно переопределить переменной `SYNC_VAULT_PATH`. Порты `22000/tcp`,
`22000/udp`, `21027/udp` публикуются на хост — телефон цепляется напрямую
по Tailscale или в локальной сети.

## Про `krutikov-lab-pixel-office`

Пиксельный офис агентов Hermes: один HTML + canvas, без внешних спрайтов и сетевых
запросов. Читает только SQLite-состояние Hermes — `${HERMES_DATA_PATH:-/home/umbrel/umbrel/app-data/hermes-agent/data/hermes}`
монтируется в контейнер как `/hermes:ro`:

- `/hermes/state.db` — профиль `default` (Донна);
- `/hermes/profiles/<name>/state.db` — `harvey-spektr`, `louis-litt`, `rachel-zain`,
  `benjamin`, `katrina-bennet`.

Статус берётся из последней root-сессии профиля: `last_activity_at` свежее 3 минут —
«работает», до 30 минут — «ждёт», дальше — «офлайн»; сессии с `parent_session_id`
(субагенты из `delegate_task`) рисуются стажёрами за столами в центре офиса.
План офиса: верхний ряд — Харви, Майк, Катрина, Рэйчел, Донна, Луис (Харви и Луис —
угловые кабинеты); слева серверная с Бенджамином; в центре стажёры; справа переговорка
(активна, когда в `sessions` есть живой групповой чат — `chat_type` из
`GROUP_TYPES`, см. `server.py`); снизу приёмная с вывеской Krutikov Lab и вакантный
стол офис-менеджера. Кабинет Майка загорится, когда появится профиль `mike`
(или `mike-*`). `PO_DEMO=1` включает демо-данные (общий чат + 4 стажёра) для
визуальной проверки — в продакшене не выставляется.
Порты: 20132 → app_proxy → 3000 (внутри контейнера). Обновление кода — через тег
`pixel-office-<версия>` в этом же репозитории (`CODE_TAG` в docker-compose).

## Добавить приложение

```bash
mkdir krutikov-lab-<name>
# umbrel-app.yml: id = krutikov-lab-<name>, port, icon по raw-ссылке на этот репозиторий
# docker-compose.yml: app_proxy с APP_HOST/APP_PORT + сервис с digest-пиннингом
./scripts/store-bump.py --only <name>   # проверить, что апстрим и образы нашлись
```
