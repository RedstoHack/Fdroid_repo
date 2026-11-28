#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборка F-Droid репозитория из релизов GitHub.

1. Читает repo.yml (настройки репозитория) и apps.yml (список приложений).
2. Через GitHub API находит последние релизы с подходящими APK.
3. Сравнивает найденное с уже опубликованным состоянием (state.json на сайте).
   Если ничего не изменилось — выходит, ничего не публикуя.
4. Скачивает APK (с кэшем), генерирует метаданные, запускает `fdroid update`,
   который подписывает индекс ключом репозитория.
5. Готовит сайт для GitHub Pages в build/site.

Переменные окружения:
    GITHUB_TOKEN    токен для GitHub API (в Actions передаётся автоматически)
    KEYSTORE_PASS   пароль хранилища ключей
    KEY_PASS        пароль ключа (для PKCS12 совпадает с KEYSTORE_PASS)
    KEY_ALIAS       алиас ключа в хранилище
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
BUILD_DIR = ROOT / "build"
FDROID_DIR = BUILD_DIR / "fdroid"
SITE_DIR = BUILD_DIR / "site"
CACHE_DIR = ROOT / ".apk-cache"
IMAGES_DIR = ROOT / "images"
KEYSTORE = ROOT / "keystore.p12"
API = "https://api.github.com"

SETTINGS_DEFAULTS = {
    "name": "F-Droid Repository",
    "description": "",
    "icon": "saricon.png",
    "keep_versions": 2,
    "include_prereleases": False,
    "release_notes": True,
    "release_notes_locale": "en-US",
    "multi_apk": True,
}

DEFAULT_EXCLUDE = r"(?i)(debug|unsigned)"
DEFAULT_PREFER = ["universal", "arm64-v8a"]

# Поля apps.yml → поля метаданных F-Droid
FIELD_MAP = {
    "license": "License",
    "author": "AuthorName",
    "author_email": "AuthorEmail",
    "website": "WebSite",
    "source_code": "SourceCode",
    "issue_tracker": "IssueTracker",
    "changelog": "Changelog",
    "translation": "Translation",
    "donate": "Donate",
}

# Локализуемые поля: (поле в .yml, файл в metadata/<appid>/<locale>/)
LOCALIZED = {
    "name": ("Name", "title.txt"),
    "summary": ("Summary", "short_description.txt"),
    "description": ("Description", "full_description.txt"),
}

RELEASE_NOTES_LIMIT = 500


class FatalError(Exception):
    """Ошибка, при которой публиковать репозиторий нельзя
    (на сайте останется предыдущая рабочая версия)."""


# ───────────────────────── вспомогательное ─────────────────────────

def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    # Формат ::warning:: подсвечивается в интерфейсе GitHub Actions
    print(f"::warning::{msg}", flush=True)


def set_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def load_yaml(path: Path) -> dict:
    if not path.exists():
        raise FatalError(f"Не найден файл {path.name}")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_fingerprint(value: str) -> str:
    fp = re.sub(r"[^0-9a-fA-F]", "", str(value)).lower()
    if len(fp) != 64:
        raise FatalError(f"Неверный SHA-256 отпечаток подписи: {value}")
    return fp


def display_name(app: dict, fallback: str) -> str:
    name = app.get("name")
    if isinstance(name, dict):
        return str(name.get("ru") or name.get("en-US") or next(iter(name.values()), fallback))
    return str(name or fallback)


# ───────────────────────── настройки ─────────────────────────

def load_settings() -> dict:
    settings = dict(SETTINGS_DEFAULTS)
    settings.update(load_yaml(ROOT / "repo.yml"))
    settings["keep_versions"] = max(1, int(settings["keep_versions"]))
    return settings


def load_apps() -> list[dict]:
    data = load_yaml(ROOT / "apps.yml")
    apps = data.get("apps") or []
    seen = set()
    result = []
    for app in apps:
        if not isinstance(app, dict) or not app.get("github"):
            raise FatalError(f"В apps.yml у приложения нет поля github: {app}")
        app.setdefault("id", app["github"].split("/")[-1].lower())
        if app["id"] in seen:
            raise FatalError(f"В apps.yml повторяется id: {app['id']}")
        seen.add(app["id"])
        if app.get("enabled", True):
            result.append(app)
        else:
            log(f"[{app['id']}] выключено (enabled: false), пропускаю")
    return result


# ───────────────────────── GitHub ─────────────────────────

def github_session() -> requests.Session:
    s = requests.Session()
    s.headers["Accept"] = "application/vnd.github+json"
    s.headers["X-GitHub-Api-Version"] = "2022-11-28"
    s.headers["User-Agent"] = "fdroid-repo-builder"
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        s.headers["Authorization"] = f"Bearer {token}"
    return s


def fetch_releases(session: requests.Session, repo: str) -> list[dict] | None:
    """Список релизов. None — репозиторий не найден."""
    try:
        r = session.get(f"{API}/repos/{repo}/releases", params={"per_page": 30}, timeout=30)
    except requests.RequestException as e:
        raise FatalError(f"{repo}: ошибка сети при запросе релизов: {e}")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise FatalError(f"{repo}: GitHub API вернул {r.status_code}: {r.text[:200]}")
    return r.json()


def select_assets(release: dict, app: dict, multi: bool) -> list[dict]:
    """APK из релиза: все подходящие (multi) или один предпочтительный."""
    pattern = re.compile(app.get("asset_pattern") or r"\.apk$")
    exclude = app.get("asset_exclude", DEFAULT_EXCLUDE)
    exclude_re = re.compile(exclude) if exclude else None
    prefer = app.get("prefer") or DEFAULT_PREFER

    candidates = [
        a for a in release.get("assets", [])
        if a["name"].lower().endswith(".apk")
        and pattern.search(a["name"])
        and not (exclude_re and exclude_re.search(a["name"]))
    ]
    if not candidates:
        return []
    if multi:
        return sorted(candidates, key=lambda a: a["name"])
    for word in prefer:
        for a in candidates:
            if str(word).lower() in a["name"].lower():
                return [a]
    return [candidates[0]]


def plan_app(session: requests.Session, app: dict, settings: dict) -> list[dict]:
    """Выбирает релизы и APK, которые должны быть в репозитории."""
    keep = max(1, int(app.get("keep_versions", settings["keep_versions"])))
    allow_pre = bool(app.get("include_prereleases", settings["include_prereleases"]))
    multi = bool(app.get("multi_apk", settings["multi_apk"]))

    releases = fetch_releases(session, app["github"])
    if releases is None:
        warn(f"[{app['id']}] репозиторий {app['github']} не найден, приложение пропущено")
        return []

    picked = []
    for rel in releases:
        if rel.get("draft"):
            continue
        if rel.get("prerelease") and not allow_pre:
            continue
        assets = select_assets(rel, app, multi)
        if not assets:
            continue
        picked.append({
            "tag": rel.get("tag_name", ""),
            "notes": rel.get("body") or "",
            "assets": [{k: a[k] for k in ("id", "name", "size", "updated_at", "browser_download_url")}
                       for a in assets],
        })
        if len(picked) >= keep:
            break
    return picked


def download(session: requests.Session, asset: dict) -> Path:
    CACHE_DIR.mkdir(exist_ok=True)
    dest = CACHE_DIR / f"{asset['id']}-{asset['name']}"
    if dest.exists() and dest.stat().st_size == asset["size"]:
        log(f"    из кэша: {asset['name']}")
        return dest

    log(f"    скачиваю: {asset['name']} ({asset['size'] / 1048576:.1f} МБ)")
    tmp = dest.with_name(dest.name + ".part")
    try:
        with session.get(asset["browser_download_url"], stream=True, timeout=120,
                         headers={"Accept": "application/octet-stream"}) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
    except requests.RequestException as e:
        tmp.unlink(missing_ok=True)
        raise FatalError(f"Не удалось скачать {asset['name']}: {e}")

    if tmp.stat().st_size != asset["size"]:
        tmp.unlink(missing_ok=True)
        raise FatalError(f"Размер {asset['name']} не совпадает с заявленным, файл повреждён")
    tmp.replace(dest)
    return dest


def fetch_previous_signature(base_url: str) -> str | None:
    try:
        r = requests.get(f"{base_url}/state.json", timeout=20,
                         headers={"Cache-Control": "no-cache"})
        if r.ok:
            return r.json().get("signature")
    except (requests.RequestException, ValueError):
        pass
    return None


# ───────────────────────── APK и метаданные ─────────────────────────

def apk_info(path: Path) -> tuple[str, int, str]:
    """(packageName, versionCode, versionName) из APK."""
    try:
        from loguru import logger  # androguard 4 очень многословен
        logger.remove()
    except Exception:
        pass
    try:
        from androguard.core.apk import APK  # androguard >= 4
    except ImportError:
        from androguard.core.bytecodes.apk import APK  # androguard 3.x
    try:
        apk = APK(str(path))
        return apk.get_package(), int(apk.get_androidversion_code()), str(apk.get_androidversion_name())
    except Exception as e:
        raise FatalError(f"Не удалось прочитать APK {path.name}: {e}")


def write_metadata(appid: str, app: dict, releases_by_vc: dict[int, dict], settings: dict) -> None:
    meta_dir = FDROID_DIR / "metadata"
    loc_root = meta_dir / appid
    meta_dir.mkdir(parents=True, exist_ok=True)

    repo_url = f"https://github.com/{app['github']}"
    meta: dict = {
        "SourceCode": repo_url,
        "IssueTracker": f"{repo_url}/issues",
        "Changelog": f"{repo_url}/releases",
    }
    for key, field in FIELD_MAP.items():
        if app.get(key):
            meta[field] = str(app[key])

    cats = app.get("categories")
    if cats:
        meta["Categories"] = [cats] if isinstance(cats, str) else [str(c) for c in cats]

    anti = app.get("anti_features")
    if anti:
        meta["AntiFeatures"] = [anti] if isinstance(anti, str) else [str(a) for a in anti]

    if app.get("signing_key_sha256"):
        keys = app["signing_key_sha256"]
        keys = keys if isinstance(keys, list) else [keys]
        meta["AllowedAPKSigningKeys"] = [normalize_fingerprint(k) for k in keys]

    # Тексты: строка → в .yml, словарь → файлы по локалям
    for key, (field, filename) in LOCALIZED.items():
        value = app.get(key)
        if not value:
            continue
        if isinstance(value, dict):
            for locale, text in value.items():
                d = loc_root / str(locale)
                d.mkdir(parents=True, exist_ok=True)
                (d / filename).write_text(str(text).strip() + "\n", encoding="utf-8")
        else:
            meta[field] = str(value).strip()

    # «Что нового» из текста релиза GitHub
    if settings.get("release_notes"):
        cl_dir = loc_root / str(settings["release_notes_locale"]) / "changelogs"
        for vc, rel in releases_by_vc.items():
            notes = rel["notes"].replace("\r\n", "\n").strip()
            if not notes:
                continue
            if len(notes) > RELEASE_NOTES_LIMIT:
                notes = notes[: RELEASE_NOTES_LIMIT - 1].rstrip() + "…"
            cl_dir.mkdir(parents=True, exist_ok=True)
            (cl_dir / f"{vc}.txt").write_text(notes + "\n", encoding="utf-8")

    # Скриншоты/иконки из images/<id>/
    custom = IMAGES_DIR / app["id"]
    if custom.is_dir():
        shutil.copytree(custom, loc_root, dirs_exist_ok=True)

    with open(meta_dir / f"{appid}.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump(meta, f, allow_unicode=True, sort_keys=False, width=1000)


def write_fdroid_config(settings: dict, base_url: str, icon_name: str) -> None:
    alias = os.environ.get("KEY_ALIAS", "").strip()
    storepass = os.environ.get("KEYSTORE_PASS", "")
    keypass = os.environ.get("KEY_PASS") or storepass
    if not alias or not storepass:
        raise FatalError("Не заданы KEY_ALIAS и/или KEYSTORE_PASS (секреты репозитория)")

    cfg = {
        "repo_url": f"{base_url}/repo",
        "repo_name": str(settings["name"]),
        "repo_description": str(settings["description"]),
        "repo_icon": icon_name,
        "archive_older": 0,
        "keystore": str(KEYSTORE),
        "repo_keyalias": alias,
        "keystorepass": storepass,
        "keypass": keypass,
    }
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if sdk:
        cfg["sdk_path"] = sdk

    path = FDROID_DIR / "config.yml"
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    os.chmod(path, 0o600)  # fdroid требует, чтобы файл с паролями был закрыт


def write_categories(apps: list[dict]) -> None:
    """Новые версии fdroidserver берут список категорий из config/categories.yml."""
    cats: list[str] = []
    for app in apps:
        value = app.get("categories") or []
        for c in ([value] if isinstance(value, str) else value):
            if str(c) not in cats:
                cats.append(str(c))
    if not cats:
        return
    d = FDROID_DIR / "config"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "categories.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump({c: {"name": c} for c in cats}, f, allow_unicode=True, sort_keys=False)


def repo_fingerprint() -> str:
    """SHA-256 сертификата ключа репозитория (нужен клиентам F-Droid)."""
    alias = os.environ["KEY_ALIAS"].strip()
    storepass = os.environ["KEYSTORE_PASS"]
    res = subprocess.run(
        ["keytool", "-exportcert", "-keystore", str(KEYSTORE),
         "-alias", alias, "-storepass", storepass],
        capture_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        raise FatalError(f"keytool не смог прочитать ключ: {res.stderr.decode(errors='replace')}")
    return hashlib.sha256(res.stdout).hexdigest()


# ───────────────────────── сайт ─────────────────────────

def qr_svg(text: str) -> str:
    try:
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
        svg = img.to_string(encoding="unicode")
        return re.sub(r"^<\?xml[^>]*\?>", "", svg).strip()
    except Exception:
        return ""


def build_site(settings: dict, base_url: str, icon_src: Path, fingerprint: str,
               apps_info: list[dict], signature: str) -> None:
    if SITE_DIR.exists():
        shutil.rmtree(SITE_DIR)
    shutil.copytree(FDROID_DIR / "repo", SITE_DIR / "repo")
    shutil.copy2(icon_src, SITE_DIR / icon_src.name)

    repo_url = f"{base_url}/repo"
    add_url = f"{repo_url}?fingerprint={fingerprint}"
    fdroid_link = re.sub(r"^https?://", "fdroidrepos://", repo_url) + f"?fingerprint={fingerprint}"
    e = html.escape

    rows = "\n".join(
        f'<li><b>{e(a["name"])}</b> <span class="v">{e(a["version"])}</span>'
        f'<br><a href="https://github.com/{e(a["github"])}">github.com/{e(a["github"])}</a></li>'
        for a in sorted(apps_info, key=lambda x: x["name"].lower())
    )
    fp_pretty = " ".join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)).upper()
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(settings["name"])}</title>
<link rel="icon" href="{e(icon_src.name)}">
<style>
:root {{ --bg:#f6f7f9; --card:#fff; --fg:#1b1f24; --muted:#5b6470; --accent:#1f6feb; --border:#d8dde3; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#0f1216; --card:#171b21; --fg:#e6e9ed; --muted:#9aa4b0; --accent:#4c8dff; --border:#2a3038; }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--fg);
  font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }}
main {{ max-width:760px; margin:0 auto; padding:32px 16px; }}
header {{ display:flex; gap:16px; align-items:center; margin-bottom:24px; }}
header img {{ width:72px; height:72px; border-radius:16px; }}
h1 {{ margin:0; font-size:1.6rem; }}
.card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px; margin-bottom:16px; }}
.btn {{ display:inline-block; background:var(--accent); color:#fff; padding:10px 18px;
  border-radius:8px; text-decoration:none; font-weight:600; }}
code {{ word-break:break-all; font-size:.85rem; }}
.muted {{ color:var(--muted); }}
.qr {{ max-width:220px; background:#fff; padding:8px; border-radius:8px; }}
.qr svg {{ width:100%; height:auto; display:block; }}
ul {{ padding-left:20px; }} li {{ margin-bottom:8px; }}
.v {{ color:var(--muted); font-size:.9rem; }}
a {{ color:var(--accent); }}
</style>
</head>
<body>
<main>
<header>
  <img src="{e(icon_src.name)}" alt="">
  <div><h1>{e(settings["name"])}</h1><div class="muted">{e(settings["description"])}</div></div>
</header>

<div class="card">
  <h2>Как подключить</h2>
  <p>Откройте эту страницу на телефоне с установленным F-Droid (или Droid-ify, Neo Store) и нажмите кнопку:</p>
  <p><a class="btn" href="{e(fdroid_link)}">Добавить в F-Droid</a></p>
  <p>Или отсканируйте QR-код в клиенте F-Droid:</p>
  <div class="qr">{qr_svg(add_url)}</div>
  <p>Или добавьте вручную:<br><code>{e(add_url)}</code></p>
  <p class="muted">Отпечаток ключа репозитория (SHA-256):<br><code>{e(fp_pretty)}</code></p>
</div>

<div class="card">
  <h2>Приложения</h2>
  <ul>
{rows}
  </ul>
  <p class="muted">Обновлено: {e(updated)}</p>
</div>
</main>
</body>
</html>
"""
    (SITE_DIR / "index.html").write_text(page, encoding="utf-8")

    state = {
        "signature": signature,
        "built_at": updated,
        "fingerprint": fingerprint,
        "apps": {a["appid"]: a["version"] for a in apps_info},
    }
    (SITE_DIR / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ───────────────────────── основной сценарий ─────────────────────────

def compute_signature(plan: dict[str, list[dict]]) -> str:
    """Отпечаток всего, от чего зависит результат: релизы + файлы конфигурации."""
    h = hashlib.sha256()
    compact = {
        app_id: [(p["tag"], [(a["id"], a["updated_at"]) for a in p["assets"]]) for p in picked]
        for app_id, picked in sorted(plan.items())
    }
    h.update(json.dumps(compact, sort_keys=True).encode())

    files = [ROOT / "repo.yml", ROOT / "apps.yml", Path(__file__).resolve()]
    settings = load_settings()
    files.append(ROOT / str(settings["icon"]))
    if IMAGES_DIR.is_dir():
        files += sorted(p for p in IMAGES_DIR.rglob("*") if p.is_file())
    for p in files:
        if p.exists():
            h.update(str(p.relative_to(ROOT)).encode())
            h.update(sha256_file(p).encode())
    return h.hexdigest()


def prepare_build_dir() -> None:
    FDROID_DIR.mkdir(parents=True, exist_ok=True)
    # tmp/ (кэш fdroid) оставляем, остальное собираем заново
    for name in ("repo", "archive", "metadata", "config", "config.yml"):
        p = FDROID_DIR / name
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
    (FDROID_DIR / "repo" / "icons").mkdir(parents=True)


def run(args: argparse.Namespace) -> int:
    base_url = (args.base_url or "").rstrip("/")
    if not base_url.startswith("http"):
        raise FatalError("Не задан --base-url (адрес сайта GitHub Pages)")

    settings = load_settings()
    apps = load_apps()
    if not apps:
        raise FatalError("В apps.yml нет ни одного включённого приложения")

    session = github_session()

    # 1. Проверка обновлений
    log("== Проверяю релизы ==")
    plan: dict[str, list[dict]] = {}
    for app in apps:
        picked = plan_app(session, app, settings)
        if not picked:
            warn(f"[{app['id']}] в релизах {app['github']} нет подходящих APK, приложение пропущено")
            continue
        log(f"[{app['id']}] " + "; ".join(f"{p['tag']}: " + ", ".join(a["name"] for a in p["assets"]) for p in picked))
        plan[app["id"]] = picked

    if not plan:
        raise FatalError("Не найдено ни одного APK — публиковать нечего")

    signature = compute_signature(plan)
    previous = fetch_previous_signature(base_url)
    if previous == signature and not args.force:
        log("== Изменений нет, репозиторий актуален ==")
        set_output("changed", "false")
        return 0
    log("== Найдены изменения, собираю репозиторий ==")

    # 2. Скачивание и метаданные
    if not KEYSTORE.exists():
        raise FatalError(f"Не найден {KEYSTORE.name} (секрет KEYSTORE_BASE64)")
    prepare_build_dir()

    used_cache: set[Path] = set()
    apps_info: list[dict] = []
    seen_appids: set[str] = set()

    for app in apps:
        picked = plan.get(app["id"])
        if not picked:
            continue
        log(f"[{app['id']}]")
        appid_seen: str | None = None
        releases_by_vc: dict[int, dict] = {}
        latest_version = ""
        staged: dict[str, Path] = {}

        for p in picked:
            for asset in p["assets"]:
                apk = download(session, asset)
                used_cache.add(apk)
                appid, vc, vn = apk_info(apk)
                if app.get("package") and appid != app["package"]:
                    warn(f"[{app['id']}] {asset['name']}: packageName {appid}, "
                         f"а ожидался {app['package']} — APK пропущен")
                    continue
                if appid_seen and appid != appid_seen:
                    warn(f"[{app['id']}] {asset['name']}: другой packageName ({appid}), пропущен")
                    continue
                appid_seen = appid
                releases_by_vc.setdefault(vc, p)
                safe = re.sub(r"[^A-Za-z0-9._-]", "_", asset["name"])
                dst_name = f"{appid}_{vc}_{safe}"
                if dst_name in staged:
                    continue
                staged[dst_name] = apk
                if not latest_version:
                    latest_version = vn
                log(f"    {asset['name']} → {appid} {vn} (versionCode {vc})")

        if not appid_seen or not staged:
            continue
        if appid_seen in seen_appids:
            warn(f"[{app['id']}] packageName {appid_seen} уже есть у другого приложения, пропущено")
            continue
        seen_appids.add(appid_seen)

        for dst_name, src in staged.items():
            shutil.copy2(src, FDROID_DIR / "repo" / dst_name)
        write_metadata(appid_seen, app, releases_by_vc, settings)
        apps_info.append({
            "appid": appid_seen,
            "name": display_name(app, appid_seen),
            "version": latest_version,
            "github": app["github"],
        })

    if not apps_info:
        raise FatalError("После проверки не осталось ни одного приложения")

    # 3. Иконка, конфиг, fdroid update
    icon_src = ROOT / str(settings["icon"])
    if not icon_src.is_file():
        raise FatalError(f"Не найдена иконка репозитория: {settings['icon']}")
    icon_name = icon_src.name
    shutil.copy2(icon_src, FDROID_DIR / icon_name)
    shutil.copy2(icon_src, FDROID_DIR / "repo" / "icons" / icon_name)

    write_fdroid_config(settings, base_url, icon_name)
    write_categories(apps)

    log("== fdroid update ==")
    res = subprocess.run(["fdroid", "update", "--use-date-from-apk", "--pretty"], cwd=FDROID_DIR)
    if res.returncode != 0:
        raise FatalError("fdroid update завершился с ошибкой")
    for required in ("index-v1.jar", "entry.jar"):
        if not (FDROID_DIR / "repo" / required).exists():
            raise FatalError(f"fdroid update не создал подписанный {required}")

    # 4. Сайт
    fingerprint = repo_fingerprint()
    build_site(settings, base_url, icon_src, fingerprint, apps_info, signature)

    # 5. Чистка кэша от старых APK
    if CACHE_DIR.exists():
        for f in CACHE_DIR.iterdir():
            if f.is_file() and f not in used_cache:
                f.unlink()

    log(f"== Готово: {len(apps_info)} прил., отпечаток {fingerprint} ==")
    set_output("changed", "true")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Сборка F-Droid репозитория из релизов GitHub")
    ap.add_argument("--base-url", default=os.environ.get("REPO_BASE_URL", ""),
                    help="адрес сайта, например https://user.github.io/repo")
    ap.add_argument("--force", action="store_true", help="пересобрать даже без изменений")
    try:
        return run(ap.parse_args())
    except FatalError as e:
        print(f"::error::{e}", flush=True)
        set_output("changed", "false")
        return 1


if __name__ == "__main__":
    sys.exit(main())
