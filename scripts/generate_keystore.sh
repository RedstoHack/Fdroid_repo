#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  Создание ключа подписи F-Droid репозитория.
#  Запускается ОДИН раз на своём компьютере (нужна Java: keytool).
#
#  ВАЖНО: сохраните keystore.p12 и пароль в надёжном месте.
#  Если ключ потерять, придётся создать новый, и всем пользователям
#  нужно будет заново добавить репозиторий в F-Droid.
# ─────────────────────────────────────────────────────────────
set -euo pipefail

ALIAS="${1:-fdroidrepo}"
OUT="keystore.p12"

if ! command -v keytool >/dev/null 2>&1; then
  echo "Не найден keytool. Установите Java (JDK), например: sudo apt install default-jdk" >&2
  exit 1
fi

if [ -e "$OUT" ]; then
  echo "Файл $OUT уже существует — не перезаписываю." >&2
  exit 1
fi

read -r -s -p "Придумайте пароль для ключа (не меньше 6 символов): " PASS; echo
read -r -s -p "Повторите пароль: " PASS2; echo
if [ "$PASS" != "$PASS2" ]; then echo "Пароли не совпадают" >&2; exit 1; fi
if [ "${#PASS}" -lt 6 ]; then echo "Пароль слишком короткий" >&2; exit 1; fi

keytool -genkeypair \
  -keystore "$OUT" -storetype PKCS12 \
  -alias "$ALIAS" \
  -keyalg RSA -keysize 4096 -validity 10000 \
  -dname "CN=Security App Repository" \
  -storepass "$PASS" -keypass "$PASS" >/dev/null

if base64 --help 2>&1 | grep -q -- '-w'; then
  base64 -w0 "$OUT" > keystore-base64.txt
else
  base64 -i "$OUT" | tr -d '\n' > keystore-base64.txt   # macOS
fi

FP=$(keytool -exportcert -keystore "$OUT" -alias "$ALIAS" -storepass "$PASS" \
     | sha256sum 2>/dev/null || keytool -exportcert -keystore "$OUT" -alias "$ALIAS" -storepass "$PASS" | shasum -a 256)

echo
echo "Готово."
echo "  $OUT               — ключ (храните в надёжном месте, в git НЕ добавляйте)"
echo "  keystore-base64.txt — содержимое для секрета KEYSTORE_BASE64"
echo
echo "Добавьте в GitHub → Settings → Secrets and variables → Actions → New repository secret:"
echo "  KEYSTORE_BASE64 = содержимое keystore-base64.txt"
echo "  KEYSTORE_PASS   = ваш пароль"
echo "  KEY_ALIAS       = $ALIAS"
echo
echo "Отпечаток репозитория (SHA-256): ${FP%% *}"
echo "После добавления секретов удалите keystore-base64.txt."
