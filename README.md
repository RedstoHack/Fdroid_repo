# Security App Repository

Каталог приложений для обеспечения безопасности и шифрования данных.

Это F-Droid репозиторий, который сам собирается на GitHub Actions и публикуется на GitHub Pages.
Каждые 5 часов он проверяет релизы приложений на GitHub и, если вышла новая версия,
скачивает APK, подписывает индекс и обновляет сайт. Если обновлений нет, ничего не публикуется.

## Что где лежит

| Файл | Зачем |
|---|---|
| `repo.yml` | Название, описание, иконка репозитория, сколько версий хранить |
| `apps.yml` | Список приложений и их описания (ru / en-US) |
| `saricon.png` | Иконка репозитория (сейчас заглушка, замените своей, 512×512) |
| `images/<id>/...` | Необязательно: скриншоты, иконки, баннеры приложений |
| `scripts/build_repo.py` | Скрипт сборки (обычно трогать не нужно) |
| `scripts/generate_keystore.sh` | Создание ключа подписи репозитория (один раз) |
| `.github/workflows/update-repo.yml` | Расписание и публикация |

## Установка (один раз)

### 1. Создайте репозиторий на GitHub
Создайте **публичный** репозиторий, например `security-apps`, и загрузите туда все файлы из этой папки.

### 2. Ключ подписи
На своём компьютере (нужна Java):
```bash
bash scripts/generate_keystore.sh
```
Скрипт создаст `keystore.p12` и `keystore-base64.txt` и покажет, что дальше.
**Сохраните `keystore.p12` и пароль в надёжном месте.** Если ключ потерять,
пользователям придётся удалить и заново добавить репозиторий.

### 3. Секреты
GitHub → **Settings → Secrets and variables → Actions → New repository secret**:

| Секрет | Значение |
|---|---|
| `KEYSTORE_BASE64` | содержимое `keystore-base64.txt` |
| `KEYSTORE_PASS` | пароль ключа |
| `KEY_ALIAS` | `fdroidrepo` (или ваш алиас) |

После этого удалите `keystore-base64.txt`. Сам `keystore.p12` в git не добавляйте (он в `.gitignore`).

### 4. Включите GitHub Pages
**Settings → Pages → Build and deployment → Source: GitHub Actions**.

### 5. Первый запуск
**Actions → «Обновление F-Droid репозитория» → Run workflow**.
Через несколько минут сайт будет по адресу:
```
https://<ваш-логин>.github.io/<имя-репозитория>/
```
На нём есть кнопка «Добавить в F-Droid», QR-код и ссылка с отпечатком ключа.

## Как менять

Всё меняется правкой файлов и push в `main`. После push репозиторий пересобирается автоматически.

- **Название, описание, иконка репозитория** → `repo.yml`
- **Добавить приложение** → скопируйте блок в `apps.yml`, укажите `id` и `github`
- **Убрать приложение временно** → `enabled: false`
- **Описания приложений** → поля `name`, `summary`, `description` в `apps.yml`
- **Скриншоты** → `images/<id>/ru/phoneScreenshots/1.png` (и `en-US/...`)
- **Частота проверки** → строка `cron` в `.github/workflows/update-repo.yml`
  (`"0 */5 * * *"` — каждые 5 часов; время в UTC)
- **Свой домен** → Settings → Secrets and variables → Actions → **Variables** →
  `REPO_BASE_URL = https://repo.example.com`

Пример нового приложения:
```yaml
  - id: keepassdx
    github: Kunzisoft/KeePassDX
    asset_pattern: 'libre\.apk$'
    name: KeePassDX
    summary:
      ru: Менеджер паролей
      en-US: Password manager
    categories: [Security]
    license: GPL-3.0-only
```

## Защита от подмены APK

- `signing_key_sha256` — F-Droid примет APK, только если он подписан этим сертификатом
  разработчика. Для ByeByeDPI указан отпечаток из его README.
- `package` — ожидаемый packageName. APK с другим именем не попадёт в репозиторий.

Узнать отпечаток подписи APK: `apksigner verify --print-certs app.apk` (строка `SHA-256 digest`).

## Важные замечания

- **age** выключено в `apps.yml`. Это консольная утилита для компьютеров, Android-APK в
  её релизах нет, поэтому F-Droid установить её не сможет.
- **Neuron Encrypt**: если в релизах `RedstoHack/Neuron-Encrypt` нет APK, сборка
  выдаст предупреждение и пропустит приложение, остальные опубликуются. Оно также есть
  в официальном F-Droid (`com.neuronencrypt.app`).
- **v2rayNG**: берётся сборка `_universal.apk` (~2× больше, но работает на всех устройствах).
  Чтобы экономить место, замените `asset_pattern` на `'_arm64-v8a\.apk$'`.
- **Лимиты GitHub Pages**: сайт до 1 ГБ, файл до 100 МБ. Не храните много версий.
- GitHub **отключает расписание**, если в репозитории 60 дней не было коммитов.
  Тогда придёт письмо; включите workflow обратно на вкладке Actions или сделайте любой коммит.
- Ошибка сборки не ломает репозиторий: на сайте остаётся последняя рабочая версия.

## Локальная сборка (необязательно)

```bash
pip install -r requirements.txt
export KEYSTORE_PASS=... KEY_ALIAS=fdroidrepo
python scripts/build_repo.py --base-url https://<логин>.github.io/<репозиторий> --force
```
Результат появится в `build/site`. Нужен Android SDK с build-tools (`ANDROID_HOME`).
