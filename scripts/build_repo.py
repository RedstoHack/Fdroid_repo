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
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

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
    "max_apk_mb": 1900,
    "max_site_mb": 900,
    "auto_metadata": True,
    "max_screenshots": 4,
    "storage": "hybrid",
    "data_branch": "fdroid-data",
    "release_tag": "repo",
    "main_max_mb": 0,
}

RELEASE_ASSET_LIMIT = 1000  # максимум файлов в одном релизе GitHub
GIT_FILE_LIMIT_MB = 99      # GitHub не принимает в git файлы больше 100 МБ
GIT_PUSH_BATCH = 300 * 1048576   # push больше 2 ГБ GitHub не принимает, большие часто падают с 500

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
SUMMARY_LIMIT = 80

# Локали, которые берём из fastlane-метаданных репозитория приложения
FASTLANE_LOCALES = {"en-US": "en-US", "en": "en-US", "en-GB": "en-US", "ru": "ru", "ru-RU": "ru"}
FASTLANE_TEXTS = {"title.txt": "name", "short_description.txt": "summary", "full_description.txt": "description"}
ICON_HINTS = [
    re.compile(r"(?i)(^|/)(ic_launcher-playstore|ic_launcher-web|playstore[-_]icon|web_hi_res_512)\.png$"),
    re.compile(r"(?i)/res/mipmap-xxxhdpi[^/]*/ic_launcher\.png$"),
    re.compile(r"(?i)/res/mipmap-xxxhdpi[^/]*/ic_launcher_round\.png$"),
    re.compile(r"(?i)/res/mipmap-xxhdpi[^/]*/ic_launcher\.png$"),
    re.compile(r"(?i)/res/mipmap-xhdpi[^/]*/ic_launcher\.png$"),
]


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
        if not isinstance(app, dict) or not (app.get("github") or app.get("gitlab")):
            raise FatalError(f"В apps.yml у приложения нет поля github (или gitlab): {app}")
        if app.get("gitlab"):
            # GitLab: ссылка вида group/project (можно и полный адрес gitlab.com/...)
            app["gitlab"] = re.sub(r"^https?://gitlab\.com/", "", str(app["gitlab"])).strip("/")
            app["github"] = app["gitlab"]  # единое поле «где источник» для остального кода
            app.setdefault("website", f"https://gitlab.com/{app['gitlab']}")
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

def plain_session() -> requests.Session:
    """Сессия БЕЗ токена GitHub — для сайтов, кроме GitHub (токен туда отправлять нельзя)."""
    s = requests.Session()
    s.headers["User-Agent"] = "fdroid-repo-builder"
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    s.mount("https://", HTTPAdapter(max_retries=Retry(total=4, backoff_factor=2,
            status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET", "HEAD"))))
    return s


_PLAIN: list = []


def other_session() -> requests.Session:
    if not _PLAIN:
        _PLAIN.append(plain_session())
    return _PLAIN[0]


def fetch_gitlab_releases(path: str) -> list[dict] | None:
    """Релизы GitLab в том же виде, что и у GitHub. None — проект не найден."""
    s = other_session()
    pid = quote(path, safe="")
    base = f"https://gitlab.com/api/v4/projects/{pid}"
    try:
        r = s.get(f"{base}/releases", params={"per_page": 30}, timeout=30)
        if r.status_code in (401, 403, 404):
            return None
        if r.status_code != 200:
            raise FatalError(f"{path}: GitLab API вернул {r.status_code}: {r.text[:200]}")
        raw = r.json()
        packages: list[dict] | None = None
    except requests.RequestException as e:
        raise FatalError(f"{path}: ошибка сети при запросе релизов GitLab: {e}")

    def size_of(url: str) -> int:
        try:
            h = s.head(url, allow_redirects=True, timeout=30)
            return int(h.headers.get("Content-Length") or 0)
        except (requests.RequestException, ValueError):
            return 0

    def apk_assets(items: list[tuple[int, str, str]]) -> list[dict]:
        out = []
        for aid, name, url in items:
            base_name = os.path.basename(url.split("?")[0])
            if not name.lower().endswith(".apk"):
                name = base_name if base_name.lower().endswith(".apk") else name
            if not name.lower().endswith(".apk"):
                continue
            out.append({"id": aid, "name": name, "size": size_of(url), "updated_at": "",
                        "browser_download_url": url})
        return out

    releases = []
    for rel in raw:
        links = (rel.get("assets") or {}).get("links") or []
        assets = apk_assets([(int(l["id"]), str(l.get("name") or ""),
                              str(l.get("direct_asset_url") or l.get("url") or "")) for l in links])
        if not assets:
            # запасной вариант: файлы из Package Registry с версией = тегу
            if packages is None:
                try:
                    pr = s.get(f"{base}/packages", params={"package_type": "generic", "per_page": 100}, timeout=30)
                    packages = pr.json() if pr.status_code == 200 else []
                except (requests.RequestException, ValueError):
                    packages = []
            tag = str(rel.get("tag_name", ""))
            found = []
            for pk in packages:
                if str(pk.get("version", "")).lstrip("v") != tag.lstrip("v"):
                    continue
                try:
                    fr = s.get(f"{base}/packages/{pk['id']}/package_files", params={"per_page": 100}, timeout=30)
                    for f in fr.json() if fr.status_code == 200 else []:
                        url = (f"{base}/packages/generic/{quote(pk['name'], safe='')}/"
                               f"{quote(str(pk['version']), safe='')}/{quote(f['file_name'], safe='')}")
                        found.append((int(f["id"]), f["file_name"], url))
                except (requests.RequestException, ValueError, KeyError):
                    pass
            assets = apk_assets(found)
        releases.append({"tag_name": rel.get("tag_name", ""), "body": rel.get("description") or "",
                         "prerelease": bool(rel.get("upcoming_release")), "draft": False, "assets": assets})
    return releases


def github_session() -> requests.Session:
    s = requests.Session()
    s.headers["Accept"] = "application/vnd.github+json"
    s.headers["X-GitHub-Api-Version"] = "2022-11-28"
    s.headers["User-Agent"] = "fdroid-repo-builder"
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        s.headers["Authorization"] = f"Bearer {token}"
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    retry = Retry(total=4, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",))
    s.mount("https://", HTTPAdapter(max_retries=retry))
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


def apk_candidates(release: dict, app: dict) -> list[dict]:
    """Все APK релиза, подходящие под asset_pattern / asset_exclude."""
    pattern = re.compile(app.get("asset_pattern") or r"\.apk$")
    exclude = app.get("asset_exclude", DEFAULT_EXCLUDE)
    exclude_re = re.compile(exclude) if exclude else None

    candidates = [
        a for a in release.get("assets", [])
        if a["name"].lower().endswith(".apk")
        and pattern.search(a["name"])
        and not (exclude_re and exclude_re.search(a["name"]))
    ]
    return sorted(candidates, key=lambda a: a["name"])


def preferred_asset(candidates: list[dict], app: dict) -> dict:
    prefer = app.get("prefer") or DEFAULT_PREFER
    for word in prefer:
        for a in candidates:
            if str(word).lower() in a["name"].lower():
                return a
    return candidates[0]


def plan_app(session: requests.Session, app: dict, settings: dict) -> list[dict]:
    """Выбирает релизы и APK, которые должны быть в репозитории."""
    keep = max(1, int(app.get("keep_versions", settings["keep_versions"])))
    allow_pre = bool(app.get("include_prereleases", settings["include_prereleases"]))
    multi = bool(app.get("multi_apk", settings["multi_apk"]))
    max_mb = float(app.get("max_apk_mb", settings["max_apk_mb"]))
    if str(settings.get("storage", "hybrid")).lower() in ("git", "pages"):
        max_mb = min(max_mb, GIT_FILE_LIMIT_MB)
    max_bytes = max_mb * 1048576

    if app.get("gitlab"):
        releases = fetch_gitlab_releases(app["gitlab"])
    else:
        releases = fetch_releases(session, app["github"])
    if releases is None:
        warn(f"[{app['id']}] репозиторий {app['github']} не найден, приложение пропущено")
        return []

    picked = []
    too_big: list[str] = []
    for rel in releases:
        if rel.get("draft"):
            continue
        if rel.get("prerelease") and not allow_pre:
            continue
        candidates = apk_candidates(rel, app)
        fitting = [a for a in candidates if a["size"] <= max_bytes]
        too_big += [a["name"] for a in candidates if a["size"] > max_bytes]
        if not fitting:
            continue
        preferred = preferred_asset(fitting, app)
        assets = fitting if multi else [preferred]
        picked.append({
            "tag": rel.get("tag_name", ""),
            "notes": rel.get("body") or "",
            "preferred": preferred["id"],
            "assets": [{k: a[k] for k in ("id", "name", "size", "updated_at", "browser_download_url")}
                       for a in assets],
        })
        if len(picked) >= keep:
            break

    if too_big:
        warn(f"[{app['id']}] пропущены APK больше лимита max_apk_mb: {', '.join(sorted(set(too_big))[:5])}")
    if not picked:
        # Подсказка для диагностики: что вообще лежит в последних релизах
        lines = []
        for rel in releases[:3]:
            names = [a["name"] for a in rel.get("assets", [])] or ["(нет файлов)"]
            flag = " [pre-release]" if rel.get("prerelease") else ""
            lines.append(f"{rel.get('tag_name')}{flag}: {', '.join(names[:8])}")
        if not releases:
            lines.append("в репозитории нет ни одного релиза (Releases пуст)")
        log(f"[{app['id']}] нет подходящих APK. Последние релизы:\n    " + "\n    ".join(lines))
    return picked


def plan_size(picked: list[dict]) -> int:
    return sum(a["size"] for p in picked for a in p["assets"])


def apply_budget(plan: dict[str, list[dict]], settings: dict) -> None:
    """Укладывает APK в лимит размера сайта (GitHub Pages ~1 ГБ).
    По очереди: убирает старые версии, затем лишние архитектуры, затем самые большие приложения."""
    budget = int(float(settings["max_site_mb"]) * 1048576)
    total = sum(plan_size(p) for p in plan.values())
    log(f"== Размер APK: {total / 1048576:.0f} МБ (лимит {budget / 1048576:.0f} МБ) ==")
    if total <= budget:
        return

    def by_size():
        return sorted(plan, key=lambda k: plan_size(plan[k]), reverse=True)

    # 1. Только последняя версия
    for app_id in by_size():
        if total <= budget:
            break
        picked = plan[app_id]
        if len(picked) > 1:
            removed = plan_size(picked[1:])
            plan[app_id] = picked[:1]
            total -= removed
            warn(f"[{app_id}] не хватает места: оставлена только последняя версия (-{removed / 1048576:.0f} МБ)")

    # 2. Одна архитектура вместо всех
    for app_id in by_size():
        if total <= budget:
            break
        p = plan[app_id][0]
        if len(p["assets"]) > 1:
            before = plan_size(plan[app_id])
            p["assets"] = [a for a in p["assets"] if a["id"] == p["preferred"]] or p["assets"][:1]
            removed = before - plan_size(plan[app_id])
            total -= removed
            warn(f"[{app_id}] не хватает места: оставлен один APK {p['assets'][0]['name']} "
                 f"(-{removed / 1048576:.0f} МБ)")

    # 3. Убрать самые большие приложения
    for app_id in by_size():
        if total <= budget:
            break
        removed = plan_size(plan[app_id])
        del plan[app_id]
        total -= removed
        warn(f"[{app_id}] не хватает места: приложение не опубликовано ({removed / 1048576:.0f} МБ)")


def download(session: requests.Session, asset: dict) -> Path:
    CACHE_DIR.mkdir(exist_ok=True)
    dest = CACHE_DIR / f"{asset['id']}-{asset['name']}"
    if not re.match(r"https://([^/]+\.)?(github\.com|githubusercontent\.com)/", asset["browser_download_url"]):
        session = other_session()  # токен GitHub нельзя отправлять на другие сайты
    if dest.exists() and dest.stat().st_size > 0 and (not asset["size"] or dest.stat().st_size == asset["size"]):
        log(f"    из кэша: {asset['name']}")
        return dest

    log(f"    скачиваю: {asset['name']} ({asset['size'] / 1048576:.1f} МБ)" if asset["size"]
        else f"    скачиваю: {asset['name']}")
    tmp = dest.with_name(dest.name + ".part")
    err = ""
    for attempt, delay in enumerate((0, 10, 30, 90)):
        if delay:
            log(f"    повтор через {delay} с: {err}")
            time.sleep(delay)
        try:
            with session.get(asset["browser_download_url"], stream=True, timeout=120,
                             headers={"Accept": "application/octet-stream"}) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
        except (requests.RequestException, OSError) as e:
            err = str(e)[:200]
            tmp.unlink(missing_ok=True)
            continue
        if asset["size"] and tmp.stat().st_size != asset["size"] or tmp.stat().st_size == 0:
            err = f"размер {tmp.stat().st_size} вместо {asset['size']}"
            tmp.unlink(missing_ok=True)
            continue
        tmp.replace(dest)
        return dest
    raise FatalError(f"Не удалось скачать {asset['name']}: {err}")


def fetch_previous_signature(base_url: str) -> str | None:
    try:
        r = requests.get(f"{base_url}/state.json", timeout=20,
                         headers={"Cache-Control": "no-cache"})
        if r.ok:
            return r.json().get("signature")
    except (requests.RequestException, ValueError):
        pass
    return None


# ───────────────────── автоматические метаданные ─────────────────────

def fetch_repo_meta(session: requests.Session, repo: str) -> dict:
    """Описание, лицензия, сайт и список файлов репозитория приложения."""
    try:
        r = session.get(f"{API}/repos/{repo}", timeout=30)
        if r.status_code != 200:
            return {}
        info = r.json()
        branch = info.get("default_branch") or "main"
        lic = (info.get("license") or {}).get("spdx_id") or ""
        result = {
            "repo": repo,
            "branch": branch,
            "description": (info.get("description") or "").strip(),
            "homepage": (info.get("homepage") or "").strip(),
            "license": "" if lic in ("NOASSERTION", "") else lic,
            "paths": {},
        }
        t = session.get(f"{API}/repos/{repo}/git/trees/{quote(branch, safe='')}",
                        params={"recursive": "1"}, timeout=60)
        if t.status_code == 200:
            result["paths"] = {e["path"]: e.get("size", 0)
                               for e in t.json().get("tree", []) if e.get("type") == "blob"}
        return result
    except (requests.RequestException, ValueError):
        return {}


def raw_url(meta: dict, path: str) -> str:
    return f"https://raw.githubusercontent.com/{meta['repo']}/{quote(meta['branch'], safe='')}/{quote(path)}"


def collect_auto(app: dict, meta: dict, settings: dict, session: requests.Session) -> dict:
    """Тексты и картинки из fastlane/metadata/android репозитория + иконка из исходников."""
    auto: dict = {"texts": {}, "files": [], "description": meta.get("description", ""),
                  "license": meta.get("license", ""), "homepage": meta.get("homepage", "")}
    paths: dict[str, int] = meta.get("paths") or {}
    if not paths:
        return auto

    user_dir = IMAGES_DIR / app["id"]
    user_has_icon = user_dir.is_dir() and (any(user_dir.glob("*/icon.*")) or any(
        f.name.lower().split(".")[0] in ("icon", "ic_launcher", "logo") for f in user_dir.glob("*.*")))
    max_shots = int(settings.get("max_screenshots", 6))
    marker = "fastlane/metadata/android/"

    # Ищем fastlane: сначала в корне, потом в подпапках (android/fastlane, app/fastlane …)
    entries: dict[str, list[tuple[str, str, str]]] = {}
    for path in paths:
        i = path.find(marker)
        if i < 0 or (i > 0 and path[i - 1] != "/"):
            continue
        rest = path[i + len(marker):]
        if "/" not in rest:
            continue
        locale, sub = rest.split("/", 1)
        entries.setdefault(path[:i], []).append((locale, sub, path))

    if entries:
        prefix = min(entries, key=len)
        items = entries[prefix]
        # точная локаль (en-US, ru) важнее похожей (en, ru-RU)
        items.sort(key=lambda x: (FASTLANE_LOCALES.get(x[0], "") != x[0], x[0], x[1]))
        done: set[tuple[str, str]] = set()
        shots: dict[str, list[tuple[str, str]]] = {}
        for locale, sub, path in items:
            loc = FASTLANE_LOCALES.get(locale)
            if not loc or paths.get(path, 0) > 3 * 1048576:
                continue
            if sub in FASTLANE_TEXTS:
                field = FASTLANE_TEXTS[sub]
                own = app.get(field)
                if (own and not isinstance(own, dict)) or (isinstance(own, dict) and loc in own) \
                        or (field, loc) in done:
                    continue
                try:
                    r = session.get(raw_url(meta, path), timeout=30)
                    if r.ok and r.text.strip():
                        auto["texts"].setdefault(field, {})[loc] = r.text.strip()
                        done.add((field, loc))
                except requests.RequestException:
                    pass
            elif sub == "images/icon.png" and not user_has_icon and not app.get("icon_url"):
                if ("icon", loc) not in done:
                    auto["files"].append((f"{loc}/icon.png", raw_url(meta, path)))
                    done.add(("icon", loc))
            elif re.fullmatch(r"images/featureGraphic\.(png|jpe?g)", sub):
                if ("feature", loc) not in done and not (user_dir / loc / "featureGraphic.png").exists():
                    auto["files"].append((f"{loc}/{sub.split('/')[-1]}", raw_url(meta, path)))
                    done.add(("feature", loc))
            elif re.fullmatch(r"images/phoneScreenshots/[^/]+\.(png|jpe?g)", sub, re.I):
                if not (user_dir / loc / "phoneScreenshots").is_dir():
                    shots.setdefault(loc, []).append((sub.split("/")[-1], path))
        for loc, files in shots.items():
            seen_names = set()
            for name, path in sorted(files, key=lambda x: [int(t) if t.isdigit() else t
                                                            for t in re.split(r"(\d+)", x[0])]):
                if len(seen_names) >= max_shots or name in seen_names:
                    continue
                seen_names.add(name)
                auto["files"].append((f"{loc}/phoneScreenshots/{name}", raw_url(meta, path)))

    has_icon = user_has_icon or app.get("icon_url") or any(d.endswith("/icon.png") for d, _ in auto["files"])
    if not has_icon:
        # Нет иконки в fastlane — берём из исходников (ic_launcher-playstore.png, mipmap-xxxhdpi …)
        candidates = [p for p in paths if "/test" not in p.lower() and "/debug/" not in p.lower()]
        for hint in ICON_HINTS:
            found = sorted((p for p in candidates if hint.search(p)), key=len)
            if found:
                auto["files"].append(("en-US/icon.png", raw_url(meta, found[0])))
                break
    return auto


IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF", b"GIF8")


def download_small(session: requests.Session, url: str, dest: Path) -> bool:
    try:
        r = session.get(url, timeout=60)
        content = r.content if r.ok else b""
        # Картинка лежит в Git LFS: raw отдаёт «указатель», настоящий файл — на media.githubusercontent.com
        if content.startswith(b"version https://git-lfs") and "raw.githubusercontent.com/" in url:
            r = session.get(url.replace("raw.githubusercontent.com/", "media.githubusercontent.com/media/", 1),
                            timeout=60)
            content = r.content if r.ok else b""
        if not content or len(content) > 5 * 1048576:
            return False
        if dest.suffix.lower() != ".txt" and not content.startswith(IMAGE_MAGIC):
            return False  # не картинка (HTML-страница, указатель LFS и т.п.) — не сохраняем
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return True
    except requests.RequestException:
        return False


# ───────────────────────── APK и метаданные ─────────────────────────

def apk_is_signed(path: Path) -> bool:
    """Есть ли у APK подпись: v1 (META-INF/*.RSA|DSA|EC) или блок подписи v2/v3."""
    try:
        with zipfile.ZipFile(path) as z:
            if any(re.fullmatch(r"META-INF/[^/]+\.(RSA|DSA|EC)", n, re.I) for n in z.namelist()):
                return True
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65558))
            tail = f.read()
            i = tail.rfind(b"PK\x05\x06")
            if i < 0:
                return True  # не разобрались — пусть решает fdroid
            cd_offset = int.from_bytes(tail[i + 16:i + 20], "little")
            if cd_offset < 16:
                return False
            f.seek(cd_offset - 16)
            return f.read(16) == b"APK Sig Block 42"
    except (OSError, zipfile.BadZipFile):
        return True


def find_build_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env)
        if root:
            cands = sorted(Path(root).glob(f"build-tools/*/{name}"),
                           key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", p.parent.name)])
            if cands:
                return str(cands[-1])
    raise FatalError(f"Не найден {name} (Android build-tools)")


def sign_unsigned_apk(src: Path) -> Path:
    """Подписывает неподписанный APK ключом репозитория (тем же ключом при каждой сборке,
    чтобы обновления ставились поверх). Результат кладётся рядом в кэш."""
    out = src.with_name(src.stem + ".signed.apk")
    if out.exists():
        return out
    aligned = src.with_name(src.stem + ".aligned.apk")
    alias = os.environ.get("KEY_ALIAS", "").strip()
    env = {**os.environ, "SAR_KS_PASS": os.environ.get("KEYSTORE_PASS", ""),
           "SAR_KEY_PASS": os.environ.get("KEY_PASS") or os.environ.get("KEYSTORE_PASS", "")}
    try:
        r = subprocess.run([find_build_tool("zipalign"), "-p", "-f", "4", str(src), str(aligned)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise FatalError(f"{src.name}: zipalign не удался: {r.stderr.strip()[-300:]}")
        r = subprocess.run([find_build_tool("apksigner"), "sign", "--ks", str(KEYSTORE), "--ks-type", "PKCS12",
                            "--ks-key-alias", alias, "--ks-pass", "env:SAR_KS_PASS",
                            "--key-pass", "env:SAR_KEY_PASS", "--out", str(out), str(aligned)],
                           capture_output=True, text=True, env=env)
        if r.returncode != 0:
            out.unlink(missing_ok=True)
            raise FatalError(f"{src.name}: подписать не удалось: {r.stderr.strip()[-300:]}")
    finally:
        aligned.unlink(missing_ok=True)
        src.with_name(src.stem + ".signed.apk.idsig").unlink(missing_ok=True)
    out.with_name(out.name + ".idsig").unlink(missing_ok=True)
    return out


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


def apk_abis(path: Path) -> frozenset:
    """Архитектуры нативного кода в APK (lib/<abi>/…). Пусто — APK без нативного кода."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            return frozenset(n.split("/")[1] for n in z.namelist()
                             if n.startswith("lib/") and n.count("/") >= 2)
    except zipfile.BadZipFile:
        return frozenset()


def write_metadata(appid: str, app: dict, releases_by_vc: dict[int, dict], settings: dict,
                   auto: dict | None = None, session: requests.Session | None = None) -> None:
    meta_dir = FDROID_DIR / "metadata"
    loc_root = meta_dir / appid
    meta_dir.mkdir(parents=True, exist_ok=True)

    repo_url = f"https://github.com/{app['github']}"
    meta: dict = {
        "SourceCode": repo_url,
        "IssueTracker": f"{repo_url}/issues",
        "Changelog": f"{repo_url}/releases",
    }
    auto = auto or {"texts": {}, "files": []}
    if auto.get("license"):
        meta["License"] = auto["license"]
    if auto.get("homepage"):
        meta["WebSite"] = auto["homepage"]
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
        value = app.get(key) or auto["texts"].get(key)
        if isinstance(app.get(key), dict) and auto["texts"].get(key):
            value = {**auto["texts"][key], **app[key]}  # недостающие языки — из репозитория
        if not value and key == "summary" and auto.get("description"):
            desc = auto["description"]
            value = desc if len(desc) <= SUMMARY_LIMIT else desc[:SUMMARY_LIMIT - 1].rstrip() + "…"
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

    # Картинки из репозитория приложения (fastlane) и иконка по ссылке icon_url
    if session is not None:
        files = list(auto["files"])
        if app.get("icon_url"):
            files.append(("en-US/icon.png", str(app["icon_url"])))
        for dest, url in files:
            if not download_small(session, url, loc_root / dest):
                warn(f"[{app['id']}] не удалось скачать {url}")

    # Скриншоты/иконки из images/<id>/ (важнее всего остального)
    apply_custom_images(app, appid, loc_root)

    with open(meta_dir / f"{appid}.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump(meta, f, allow_unicode=True, sort_keys=False, width=1000)


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico")
GRAPHIC_ALIASES = {
    "icon": "icon", "ic_launcher": "icon", "logo": "icon", "app_icon": "icon",
    "featuregraphic": "featureGraphic", "feature_graphic": "featureGraphic", "banner": "featureGraphic",
    "promographic": "promoGraphic", "tvbanner": "tvBanner",
}


def save_image_as(src: Path, dest_no_ext: Path, max_side: int = 0, label: str = "") -> bool:
    """Сохраняет картинку настоящим PNG (F-Droid не принимает WebP/JPG под именем .png)."""
    try:
        from PIL import Image
        with Image.open(src) as im:
            im.load()
            if getattr(im, "n_frames", 1) > 1:
                im.seek(0)
            im = im.convert("RGBA")
            if max_side and max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.LANCZOS)
            dest = dest_no_ext.with_suffix(".png")
            dest.parent.mkdir(parents=True, exist_ok=True)
            for old in dest.parent.glob(dest_no_ext.name + ".*"):
                old.unlink()  # своя картинка заменяет найденную автоматически
            im.save(dest, "PNG", optimize=True)
            return True
    except Exception as e:
        warn(f"{label}: не удалось прочитать картинку {src.name} ({e}). "
             "Сохраните её заново как PNG.")
        return False


def find_custom_dir(app: dict, appid: str) -> Path | None:
    if not IMAGES_DIR.is_dir():
        return None
    wanted = {str(app["id"]).lower(), appid.lower()}
    for d in IMAGES_DIR.iterdir():
        if d.is_dir() and d.name.strip().lower() in wanted:
            return d
    return None


def apply_custom_images(app: dict, appid: str, loc_root: Path) -> None:
    label = f"[{app['id']}]"
    # images/<id>.png прямо в папке images — тоже иконка
    for f in IMAGES_DIR.glob("*") if IMAGES_DIR.is_dir() else []:
        if f.is_file() and f.name.lower().split(".")[0] in {str(app["id"]).lower(), appid.lower()} \
                and f.suffix.lower() in IMAGE_EXTS:
            for other in loc_root.glob("*/icon.*"):
                other.unlink()
            if save_image_as(f, loc_root / "en-US" / "icon", 512, label):
                log(f"    {label} своя иконка: images/{f.name}")
    custom = find_custom_dir(app, appid)
    if custom is None:
        return
    loose = [f for f in sorted(custom.iterdir()) if f.is_file() and f.suffix.lower() in IMAGE_EXTS]
    # своя иконка/шапка в любом языке убирает найденные автоматически в других языках
    for d in custom.iterdir():
        if d.is_dir():
            for f in d.iterdir():
                kind = GRAPHIC_ALIASES.get(f.name.lower().split(".")[0])
                if f.is_file() and kind:
                    for other in loc_root.glob(f"*/{kind}.*"):
                        if other.parent.name != d.name:
                            other.unlink()
    for item in sorted(custom.iterdir()):
        rel = f"images/{custom.name}/{item.name}"
        if item.is_dir():
            # images/<id>/<язык>/... — как есть, но каждая картинка пересохраняется настоящим PNG
            for f in item.rglob("*"):
                if not f.is_file():
                    continue
                out = loc_root / item.name / f.relative_to(item)
                base = f.name.lower().split(".")[0]
                if f.suffix.lower() in IMAGE_EXTS and f.parent == item and base in GRAPHIC_ALIASES:
                    save_image_as(f, out.parent / GRAPHIC_ALIASES[base], 512 if base in ("icon", "ic_launcher", "logo") else 0, label)
                elif f.suffix.lower() in IMAGE_EXTS:
                    save_image_as(f, out.parent / out.name.split(".")[0], 0, label)
                else:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, out)
        elif item.suffix.lower() in IMAGE_EXTS:
            base = item.name.lower().split(".")[0]  # icon.png.png → icon
            kind = GRAPHIC_ALIASES.get(base)
            if kind is None and base in {str(app["id"]).lower(), appid.lower()}:
                kind = "icon"
            if kind is None and len(loose) == 1:
                kind = "icon"  # единственная картинка в папке — считаем иконкой
            if kind is None:
                warn(f"{label} {rel}: непонятное имя, ожидается icon.png или featureGraphic.png")
                continue
            # своя картинка важнее найденных автоматически во всех языках
            for other in loc_root.glob(f"*/{kind}.*"):
                other.unlink()
            if save_image_as(item, loc_root / "en-US" / kind, 512 if kind == "icon" else 0, label):
                log(f"    {label} своя картинка ({kind}): {rel}")
        elif item.suffix.lower() == ".svg":
            warn(f"{label} {rel}: SVG F-Droid не поддерживает, нужен PNG")


def write_fdroid_config(settings: dict, repo_url: str, icon_name: str, nosign: bool = False,
                        fdir: Path = FDROID_DIR) -> None:
    alias = os.environ.get("KEY_ALIAS", "").strip()
    storepass = os.environ.get("KEYSTORE_PASS", "")
    keypass = os.environ.get("KEY_PASS") or storepass
    if not alias or not storepass:
        raise FatalError("Не заданы KEY_ALIAS и/или KEYSTORE_PASS (секреты репозитория)")

    cfg = {
        "repo_url": repo_url,
        "repo_name": str(settings["name"]),
        "repo_description": str(settings["description"]),
        "repo_icon": icon_name,
        "archive_older": 0,
        "keystore": str(KEYSTORE),
        "repo_keyalias": alias,
        "keystorepass": storepass,
        "keypass": keypass,
    }
    if nosign:
        # fdroid update --nosign требует открытый ключ репозитория в конфиге
        cfg["repo_pubkey"] = repo_cert().hex()
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if sdk:
        cfg["sdk_path"] = sdk

    path = fdir / "config.yml"
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    os.chmod(path, 0o600)  # fdroid требует, чтобы файл с паролями был закрыт


def write_categories(apps: list[dict], fdir: Path = FDROID_DIR) -> None:
    """Новые версии fdroidserver берут список категорий из config/categories.yml."""
    cats: list[str] = []
    for app in apps:
        value = app.get("categories") or []
        for c in ([value] if isinstance(value, str) else value):
            if str(c) not in cats:
                cats.append(str(c))
    if not cats:
        return
    d = fdir / "config"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "categories.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump({c: {"name": c} for c in cats}, f, allow_unicode=True, sort_keys=False)


def repo_fingerprint() -> str:
    """SHA-256 сертификата ключа репозитория (нужен клиентам F-Droid)."""
    return hashlib.sha256(repo_cert()).hexdigest()


def repo_cert() -> bytes:
    """Сертификат ключа репозитория в DER."""
    alias = os.environ["KEY_ALIAS"].strip()
    storepass = os.environ["KEYSTORE_PASS"]
    res = subprocess.run(
        ["keytool", "-exportcert", "-keystore", str(KEYSTORE),
         "-alias", alias, "-storepass", storepass],
        capture_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        raise FatalError(f"keytool не смог прочитать ключ: {res.stderr.decode(errors='replace')}")
    return res.stdout


# ─────────────────── хранение репозитория в ветке git ───────────────────
#
#  Репозиторий лежит в отдельной ветке (fdroid-data) этого же GitHub-репозитория
#  и раздаётся через raw.githubusercontent.com: файлы отдаются напрямую,
#  без перенаправлений (клиент F-Droid их не поддерживает), папки работают.
#  Чтобы ветка не разрасталась, после загрузки вся её история схлопывается
#  в один коммит.

def git_repo_url(settings: dict) -> str:
    return (f"https://raw.githubusercontent.com/{github_repository()}/"
            f"{quote(str(settings['data_branch']), safe='')}/repo")


def git(*args: str, cwd: Path, check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    cmd = ["git", "-c", "user.name=fdroid-bot", "-c", "user.email=fdroid-bot@users.noreply.github.com",
           "-c", "http.postBuffer=524288000", "-c", "core.quotepath=off", *args]
    # GIT_NO_LAZY_FETCH: никогда не докачивать старые файлы ветки (их у нас намеренно нет)
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env)
    if check and res.returncode != 0:
        token = os.environ.get("GITHUB_TOKEN", "")
        err = (res.stderr or res.stdout).replace(token, "***") if token else (res.stderr or res.stdout)
        raise FatalError(f"git {args[0]} завершился с ошибкой: {err.strip()[-800:]}")
    return res


def git_push(work: Path, refspec: str, what: str) -> None:
    """push с повторами: GitHub иногда отвечает 500 на большие загрузки."""
    delays = [0, 30, 90, 180]
    last = ""
    fetched: set[str] = set()
    fetched_bytes = 0
    i = 0
    skip_sleep = False
    while i < len(delays):
        delay = 0 if skip_sleep else delays[i]
        skip_sleep = False
        if delay:
            log(f"    повтор через {delay} с ({what}): {last[-300:]}")
            time.sleep(delay)
        res = git("push", "-q", "--no-thin", "--force", "origin", refspec, cwd=work, check=False)
        if res.returncode == 0:
            return
        token = os.environ.get("GITHUB_TOKEN", "")
        last = (res.stderr or res.stdout).strip()
        if token:
            last = last.replace(token, "***")
        if "GH001" in last or "exceeds GitHub's file size limit" in last:
            break  # файл больше 100 МБ — повтор не поможет
        # Некоторые версии git при отправке читают старый файл ветки, которого
        # у нас нет (мы их намеренно не скачиваем). Докачиваем ровно его и повторяем.
        m = re.search(r"fetch ([0-9a-f]{40}) from promisor remote", last)
        if m:
            oid = m.group(1)
            if oid in fetched or len(fetched) >= 5000 or fetched_bytes > 20 * 1073741824:
                raise FatalError(f"git push ({what}): не удаётся получить объект {oid}: {last[-500:]}")
            fetched.add(oid)
            path = next((ln.split("\t", 1)[1] for ln in
                         git("ls-tree", "-r", "HEAD", cwd=work, check=False).stdout.splitlines()
                         if f" {oid}\t" in ln), "?")
            ok = False
            for d in (0, 10, 30):
                time.sleep(d)
                # штатная «ленивая» докачка git — только для этой одной команды
                env = {**os.environ, "GIT_NO_LAZY_FETCH": "0", "GIT_TERMINAL_PROMPT": "0"}
                if subprocess.run(["git", "cat-file", "-e", oid], cwd=work, env=env,
                                  capture_output=True).returncode == 0:
                    ok = True
                    break
            if not ok:
                raise FatalError(f"git push ({what}): не удалось докачать {path} ({oid[:12]})")
            sz = git("cat-file", "-s", oid, cwd=work, check=False).stdout.strip()
            fetched_bytes += int(sz) if sz.isdigit() else 0
            log(f"    git попросил старый файл {path} ({oid[:12]}, {int(sz or 0) / 1048576:.1f} МБ) — докачан")
            skip_sleep = True
            continue  # повтор сразу, без паузы и без траты попытки
        i += 1
    raise FatalError(f"git push ({what}) не удался после {len(delays)} попыток: {last[-800:]}")


def git_commit_index(work: Path, message: str) -> None:
    """Коммит через «низкоуровневые» команды git: обычный git commit пытается
    прочитать содержимое старых файлов, которых у нас намеренно нет."""
    tree = git("write-tree", "--missing-ok", cwd=work).stdout.strip()
    parent = git("rev-parse", "-q", "--verify", "HEAD", cwd=work, check=False).stdout.strip()
    args = ["commit-tree", tree, "-m", message] + (["-p", parent] if parent else [])
    commit = git(*args, cwd=work).stdout.strip()
    git("update-ref", "HEAD", commit, cwd=work)


def publish_git(settings: dict, fdir: Path = FDROID_DIR) -> None:
    """Публикует fdir/repo в ветку data_branch.

    Старые файлы ветки НЕ скачиваются (fetch --filter=blob:none): берутся только
    коммит и список файлов. Этого достаточно, чтобы git загрузил на GitHub
    лишь новые файлы, и не нужно места на диске под всю ветку.
    """
    branch = str(settings["data_branch"])
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise FatalError("Не задан GITHUB_TOKEN — нечем загрузить файлы в ветку")
    remote = f"https://x-access-token:{token}@github.com/{github_repository()}.git"
    work = BUILD_DIR / "data"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    log(f"== Публикую основной репозиторий в ветку {branch} ==")
    git("init", "-q", cwd=work)
    git("remote", "add", "origin", remote, cwd=work)
    git("config", "remote.origin.promisor", "true", cwd=work)
    git("config", "remote.origin.partialclonefilter", "blob:none", cwd=work)

    # Есть ли ветка на GitHub? Ошибку сети нельзя принять за «ветки нет»:
    # иначе всё содержимое было бы загружено заново.
    exists = None
    for delay in (0, 15, 60):
        time.sleep(delay)
        res = git("ls-remote", "--heads", "origin", f"refs/heads/{branch}", cwd=work, check=False)
        if res.returncode == 0:
            exists = bool(res.stdout.strip())
            break
    if exists is None:
        raise FatalError(f"Не удалось связаться с GitHub (git ls-remote): {res.stderr.strip()[-300:]}")
    fetched = False
    if exists:
        for delay in (0, 15, 60):
            time.sleep(delay)
            fetched = git("fetch", "-q", "--depth", "1", "--filter=blob:none", "origin",
                          f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
                          cwd=work, check=False).returncode == 0
            if fetched:
                break
        if not fetched:
            raise FatalError(f"Ветка {branch} есть, но получить её список файлов не удалось (git fetch)")
    if fetched:
        git("symbolic-ref", "HEAD", f"refs/heads/{branch}", cwd=work)
        git("update-ref", f"refs/heads/{branch}", f"refs/remotes/origin/{branch}", cwd=work)
        # только индекс, без выгрузки файлов (их содержимого у нас и нет)
        git("read-tree", "HEAD", cwd=work)
    else:
        log(f"    ветки {branch} ещё нет — создаю")
        git("symbolic-ref", "HEAD", f"refs/heads/{branch}", cwd=work)

    # Новое содержимое: repo/ жёсткими ссылками (место на диске не тратится)
    shutil.copytree(fdir / "repo", work / "repo", copy_function=os.link)
    (work / "README.md").write_text(
        "Файлы F-Droid репозитория. Ветка обновляется автоматически, не редактируйте её вручную.\n",
        encoding="utf-8")

    # Какие файлы новые: сравниваем хэши git (без чтения старого содержимого)
    tracked = {}
    for line in git("ls-files", "-s", cwd=work).stdout.splitlines():
        meta, path = line.split("\t", 1)
        tracked[path] = meta.split()[1]
    index_names = {"index-v1.jar", "index-v1.json", "index-v2.json", "entry.jar", "entry.json",
                   "index.xml", "index.jar", "index_unsigned.jar", "index.html", "index.css", "index.png"}
    new_files: list[str] = []
    blob_ids: dict[str, str] = {}
    for f in sorted((work / "repo").rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(work).as_posix()
        if f.name in index_names:
            continue
        if f.stat().st_size > GIT_FILE_LIMIT_MB * 1048576:
            raise FatalError(f"{rel} больше {GIT_FILE_LIMIT_MB} МБ — в git его не загрузить")
        h = hashlib.sha1(f"blob {f.stat().st_size}\0".encode())
        with open(f, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if tracked.get(rel) != h.hexdigest():
            new_files.append(rel)
            blob_ids[rel] = h.hexdigest()
    new_mb = sum((work / r).stat().st_size for r in new_files) / 1048576
    log(f"    файлов в ветке: {len(tracked)}, новых: {len(new_files)} ({new_mb:.0f} МБ)")

    # 1. Новые файлы партиями (у GitHub лимит 2 ГБ на push; большие push чаще падают)
    batch: list[str] = []
    size = 0
    n = 0

    def flush() -> None:
        nonlocal batch, size, n
        if not batch:
            return
        n += 1
        for i in range(0, len(batch), 200):
            git("add", "--", *batch[i:i + 200], cwd=work)
        git_commit_index(work, f"Новые файлы, часть {n}")
        log(f"    ↑ часть {n}: {len(batch)} файлов, {size / 1048576:.0f} МБ")
        git_push(work, f"HEAD:refs/heads/{branch}", f"часть {n}")
        # Загруженные файлы уже на GitHub — их копия внутри .git больше не нужна
        for rel in batch:
            sha = blob_ids[rel]
            (work / ".git" / "objects" / sha[:2] / sha[2:]).unlink(missing_ok=True)
        batch, size = [], 0

    for rel in new_files:
        fsize = (work / rel).stat().st_size
        if batch and size + fsize > GIT_PUSH_BATCH:
            flush()
        batch.append(rel)
        size += fsize
    flush()

    # 2. Индекс и удаление устаревших файлов — в самом конце.
    #    Неизменившиеся файлы не трогаем: их хэши уже в индексе.
    gone = [p for p in tracked if not (work / p).is_file()]
    for i in range(0, len(gone), 200):
        git("rm", "-q", "--cached", "--", *gone[i:i + 200], cwd=work)
    last = [f.relative_to(work).as_posix() for f in (work / "repo").rglob("*")
            if f.is_file() and f.name in index_names]
    last.append("README.md")
    git("add", "--", *last, cwd=work)
    git_commit_index(work, "Обновление индекса")

    # 3. Схлопываем историю в один коммит, чтобы старые APK не копились в ветке.
    #    Коммит без родителя git не может сравнить с тем, что уже на GitHub,
    #    и отправил бы ВСЕ файлы заново. Поэтому сначала отправляется
    #    временный коммит-связка (родители: новый коммит и текущая ветка) —
    #    так уходит только индекс, — а затем ветка переставляется на новый коммит.
    tree = git("rev-parse", "HEAD^{tree}", cwd=work).stdout.strip()
    squash = git("commit-tree", tree, "-m", "F-Droid репозиторий", cwd=work).stdout.strip()
    parents = ["-p", squash]
    remote_tip = git("rev-parse", "-q", "--verify", f"refs/remotes/origin/{branch}",
                     cwd=work, check=False).stdout.strip()
    if remote_tip:
        parents += ["-p", remote_tip]
    link = git("commit-tree", tree, *parents, "-m", "связка (временно)", cwd=work).stdout.strip()
    git_push(work, f"{link}:refs/heads/{branch}", "индекс")
    git_push(work, f"{squash}:refs/heads/{branch}", "итоговый коммит")
    log(f"    ветка {branch} обновлена")


# ─────────────────── хранение репозитория в Releases ───────────────────
#  ВНИМАНИЕ: официальный клиент F-Droid не переходит по перенаправлениям,
#  а GitHub отдаёт файлы релизов только через перенаправление. Поэтому этот
#  режим с официальным клиентом НЕ работает. Оставлен на всякий случай.
#
#  В релизе GitHub нет папок, а F-Droid ищет иконки и скриншоты в подпапках
#  (com.app/en-US/icon.png). Поэтому все такие пути в index-v2.json заменяются
#  на плоские имена (com.app--en-US--icon-1a2b3c4d.png), после чего индекс
#  подписывается заново (fdroid signindex).

def github_repository() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        raise FatalError("Не задан GITHUB_REPOSITORY (владелец/репозиторий этого F-Droid репозитория)")
    return repo


def releases_repo_url(settings: dict) -> str:
    # fdroidserver требует, чтобы адрес репозитория заканчивался на /repo
    if str(settings["release_tag"]) != "repo":
        raise FatalError("release_tag в repo.yml должен быть «repo» (так требует F-Droid)")
    return f"https://github.com/{github_repository()}/releases/download/repo"


def safe_asset_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def flatten_index(repo_dir: Path, out_dir: Path) -> list[Path]:
    """Готовит плоский набор файлов для релиза. Возвращает список файлов."""
    index_path = repo_dir / "index-v2.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    mapping: dict[str, str] = {}

    def walk(node):
        if isinstance(node, dict):
            name = node.get("name")
            if isinstance(name, str) and "sha256" in node and name.startswith("/") and "/" in name[1:]:
                src = name[1:]
                stem, dot, ext = src.rpartition(".")
                flat = safe_asset_name(stem.replace("/", "--")) + f"-{node['sha256'][:8]}" + (dot + ext if dot else "")
                mapping[src] = flat
                node["name"] = "/" + flat
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    apk_count = sum(1 for f in repo_dir.iterdir() if f.suffix == ".apk")
    walk(index)
    if apk_count + len(mapping) + 6 > RELEASE_ASSET_LIMIT:
        # Не помещаемся в лимит файлов релиза — убираем скриншоты
        warn("Слишком много файлов для одного релиза — скриншоты не публикуются")
        for pkg in index.get("packages", {}).values():
            pkg.get("metadata", {}).pop("screenshots", None)
        mapping.clear()
        walk(index)

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    files: list[Path] = []
    for src, flat in mapping.items():
        if (repo_dir / src).is_file():
            shutil.copy2(repo_dir / src, out_dir / flat)
            files.append(out_dir / flat)
    for f in repo_dir.iterdir():
        if f.suffix == ".apk":
            dst = out_dir / f.name
            if not dst.exists():
                os.link(f, dst)  # жёсткая ссылка: не тратим место на диске
            files.append(dst)

    data = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    index_path.write_bytes(data)

    entry_path = repo_dir / "entry.json"
    entry = json.loads(entry_path.read_text(encoding="utf-8"))
    entry["index"]["sha256"] = hashlib.sha256(data).hexdigest()
    entry["index"]["size"] = len(data)
    entry["diffs"] = {}  # диффы лежали бы в подпапке diff/, они не нужны
    entry_path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
    return files


def sign_index(fdir: Path = FDROID_DIR) -> None:
    log("== fdroid signindex ==")
    for name in ("entry.jar", "index-v1.jar"):
        (fdir / "repo" / name).unlink(missing_ok=True)
    res = subprocess.run(["fdroid", "signindex"], cwd=fdir)
    if res.returncode != 0:
        raise FatalError("fdroid signindex завершился с ошибкой")
    for required in ("entry.jar", "index-v1.jar"):
        if not (fdir / "repo" / required).exists():
            raise FatalError(f"fdroid signindex не создал {required}")


def sync_release(session: requests.Session, settings: dict, files: list[Path],
                 fdir: Path = FDROID_DIR) -> None:
    """Загружает файлы репозитория в релиз и удаляет из него устаревшие."""
    repo = github_repository()
    tag = str(settings["release_tag"])
    r = session.get(f"{API}/repos/{repo}/releases/tags/{tag}", timeout=30)
    if r.status_code == 404:
        log(f"== Создаю релиз {tag} ==")
        r = session.post(f"{API}/repos/{repo}/releases", timeout=30, json={
            "tag_name": tag,
            "name": "F-Droid repository",
            "body": "Файлы F-Droid репозитория. Обновляются автоматически, не редактируйте вручную.",
            "make_latest": "false",
        })
        if r.status_code not in (200, 201):
            raise FatalError(f"Не удалось создать релиз {tag}: {r.status_code} {r.text[:300]}")
    elif r.status_code != 200:
        raise FatalError(f"Не удалось получить релиз {tag}: {r.status_code} {r.text[:300]}")
    release = r.json()

    # Полный список файлов релиза (постранично)
    existing: dict[str, dict] = {}
    page = 1
    while True:
        a = session.get(f"{API}/repos/{repo}/releases/{release['id']}/assets",
                        params={"per_page": 100, "page": page}, timeout=30)
        if a.status_code != 200:
            raise FatalError(f"Не удалось получить файлы релиза: {a.status_code}")
        batch = a.json()
        existing.update({x["name"]: x for x in batch})
        if len(batch) < 100:
            break
        page += 1

    index_files = [fdir / "repo" / n for n in
                   ("index-v1.json", "index-v1.jar", "index-v2.json", "entry.json", "entry.jar")]
    upload_url = release["upload_url"].split("{")[0]

    def remove_asset(name: str) -> None:
        """Удаляет файл релиза с таким именем (в т.ч. недогруженный после обрыва)."""
        aid = existing.pop(name, {}).get("id")
        if aid is None:
            # после обрыва загрузки GitHub может оставить «недогруженный» файл
            page = 1
            while aid is None:
                r = session.get(f"{API}/repos/{repo}/releases/{release['id']}/assets",
                                params={"per_page": 100, "page": page}, timeout=30)
                if r.status_code != 200:
                    return
                items = r.json()
                aid = next((x["id"] for x in items if x["name"] == name), None)
                if len(items) < 100:
                    break
                page += 1
        if aid is not None:
            session.delete(f"{API}/repos/{repo}/releases/assets/{aid}", timeout=60)

    def upload(path: Path) -> None:
        name = path.name
        if name in existing:
            remove_asset(name)
        err = ""
        for attempt, delay in enumerate((0, 20, 60, 180)):
            if delay:
                log(f"    повтор загрузки {name} через {delay} с: {err}")
                time.sleep(delay)
            try:
                with open(path, "rb") as f:
                    resp = session.post(upload_url, params={"name": name}, data=f, timeout=(30, 1800),
                                        headers={"Content-Type": "application/octet-stream",
                                                 "Content-Length": str(path.stat().st_size)})
                if resp.status_code in (200, 201):
                    return
                err = f"{resp.status_code} {resp.text[:200]}"
                if resp.status_code in (403, 429):
                    # вторичный лимит GitHub: ждём сколько попросят
                    wait = int(resp.headers.get("Retry-After") or 60)
                    log(f"    лимит GitHub, жду {wait} с")
                    time.sleep(min(wait, 600))
            except requests.RequestException as e:
                err = str(e)[:200]
            remove_asset(name)  # убрать недогруженный остаток, иначе будет 422 already_exists
        raise FatalError(f"Не удалось загрузить {name} в релиз: {err}")

    # 1. Новые APK и картинки (имена уникальны: в них versionCode или хэш)
    new_files = [f for f in files if f.name not in existing
                 or existing[f.name]["size"] != f.stat().st_size
                 or existing[f.name].get("state", "uploaded") != "uploaded"]
    log(f"== Загружаю в релиз: {len(new_files)} новых файлов из {len(files)} ==")
    for f in new_files:
        log(f"    ↑ {f.name} ({f.stat().st_size / 1048576:.1f} МБ)")
        upload(f)
    # 2. Индекс — в самом конце, чтобы клиенты не увидели ссылки на ещё не загруженные файлы
    for f in index_files:
        upload(f)
    # 3. Удаляем то, на что индекс больше не ссылается
    keep = {f.name for f in files} | {f.name for f in index_files}
    for name, asset in existing.items():
        if name not in keep:
            log(f"    ✕ {name}")
            session.delete(f"{API}/repos/{repo}/releases/assets/{asset['id']}", timeout=60)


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


def site_app_icon(appid: str) -> Path | None:
    """Иконка приложения для списка на странице: из основного или полного репозитория."""
    release_dir = BUILD_DIR / "release"
    for repo_dir in (FDROID_DIR / "repo", BUILD_DIR / "fdroid-full" / "repo"):
        try:
            index = json.loads((repo_dir / "index-v2.json").read_text(encoding="utf-8"))
            icon = index["packages"][appid]["metadata"].get("icon") or {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        for loc in ("ru", "en-US", *icon.keys()):
            name = ((icon.get(loc) or {}).get("name") or "").lstrip("/")
            for base in (repo_dir, release_dir):  # в полном репозитории имена «плоские»
                if name and (base / name).is_file():
                    return base / name
    # запасной вариант — исходная картинка из метаданных
    for meta in (FDROID_DIR / "metadata" / appid, BUILD_DIR / "fdroid-full" / "metadata" / appid):
        for loc in ("ru", "en-US"):
            for f in sorted(meta.glob(f"{loc}/icon.*")):
                return f
        for f in sorted(meta.glob("*/icon.*")):
            return f
    return None


def build_site(settings: dict, repo_url: str, icon_src: Path, fingerprint: str,
               apps_info: list[dict], signature: str, include_repo: bool, full_url: str = "") -> None:
    if SITE_DIR.exists():
        shutil.rmtree(SITE_DIR)
    SITE_DIR.mkdir(parents=True)
    if include_repo:
        shutil.copytree(FDROID_DIR / "repo", SITE_DIR / "repo")
    shutil.copy2(icon_src, SITE_DIR / icon_src.name)

    site = settings.get("site") or {}
    if not isinstance(site, dict):
        site = {}
    e = html.escape
    title = str(site.get("title") or settings["name"])
    subtitle = str(site.get("subtitle") or settings["description"] or "")
    accent = str(site.get("accent") or "#1f6feb")
    accent_dark = str(site.get("accent_dark") or accent)
    if not re.fullmatch(r"#[0-9A-Fa-f]{3,8}", accent):
        warn(f"site.accent: «{accent}» — не цвет вида #1f6feb, использую стандартный")
        accent = "#1f6feb"
    if not re.fullmatch(r"#[0-9A-Fa-f]{3,8}", accent_dark):
        accent_dark = accent

    banner_html = ""
    if site.get("banner"):
        bsrc = ROOT / str(site["banner"])
        if bsrc.is_file():
            shutil.copy2(bsrc, SITE_DIR / ("banner" + bsrc.suffix.lower()))
            banner_html = f'<img class="banner" src="banner{e(bsrc.suffix.lower())}" alt="">'
        else:
            warn(f"site.banner: файл {site['banner']} не найден")

    links = site.get("links") or []
    links_html = ""
    if isinstance(links, list) and links:
        items = [f'<a class="chip" href="{e(str(l.get("url", "")))}">{e(str(l.get("title") or l.get("url", "")))}</a>'
                 for l in links if isinstance(l, dict) and l.get("url")]
        links_html = f'<nav class="links">{"".join(items)}</nav>' if items else ""

    intro = str(site.get("intro") or "").strip()
    intro_html = f'<div class="card intro">{intro}</div>' if intro else ""
    footer = str(site.get("footer") or "").strip()
    custom_css = str(site.get("custom_css") or "")
    show_apps = site.get("show_apps", True) is not False
    show_icons = site.get("show_app_icons", True) is not False
    show_full = site.get("show_full_repo", True) is not False

    add_url = f"{repo_url}?fingerprint={fingerprint}"
    fdroid_link = re.sub(r"^https?://", "fdroidrepos://", repo_url) + f"?fingerprint={fingerprint}"

    rows = []
    if show_icons:
        (SITE_DIR / "icons").mkdir()
    for a in sorted(apps_info, key=lambda x: x["name"].lower()):
        img = '<span class="ai ph"></span>' if show_icons else ""
        if show_icons:
            src = site_app_icon(a["appid"])
            if not src:
                warn(f"[{a.get('id', a['appid'])}] нет иконки — положите images/{a.get('id', a['appid'])}/icon.png")
            if src:
                dst = f"icons/{a['appid']}{src.suffix.lower()}"
                shutil.copy2(src, SITE_DIR / dst)
                img = f'<img class="ai" src="{e(dst)}" alt="" loading="lazy">'
        summary = f'<div class="s">{e(a.get("summary", ""))}</div>' if a.get("summary") else ""
        rows.append(
            f'<li>{img}<div><b>{e(a["name"])}</b> <span class="v">{e(a["version"])}</span>{summary}'
            f'<a class="gh" href="{e(a["url"])}">{e(re.sub("^https?://", "", a["url"]))}</a></div></li>')
    rows_html = "\n".join(rows)

    full_card = ""
    if full_url and show_full:
        full_add = f"{full_url}?fingerprint={fingerprint}"
        full_link = re.sub(r"^https?://", "fdroidrepos://", full_url) + f"?fingerprint={fingerprint}"
        full_card = f"""
<div class="card">
  <h2>Полный репозиторий — для Droid-ify, Neo Store и других клиентов</h2>
  <p>Те же приложения, плюс APK больше 100 МБ. Работает только в клиентах, которые умеют
  переходить по перенаправлениям (официальный F-Droid не умеет — для него репозиторий выше).
  Добавляйте в один клиент только один из двух репозиториев.</p>
  <p><a class="btn" href="{e(full_link)}">Добавить полный репозиторий</a></p>
  <div class="qr">{qr_svg(full_add)}</div>
  <p>Адрес:<br><code>{e(full_add)}</code></p>
</div>
"""
    apps_card = ""
    if show_apps:
        apps_card = f"""
<div class="card">
  <h2>Приложения ({len(apps_info)})</h2>
  <ul class="apps">
{rows_html}
  </ul>
</div>
"""
    fp_pretty = " ".join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)).upper()
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    footer_html = f'<footer class="muted">{footer}<br>Обновлено: {e(updated)}</footer>' if footer \
        else f'<footer class="muted">Обновлено: {e(updated)}</footer>'

    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(subtitle)}">
<link rel="icon" href="{e(icon_src.name)}">
<style>
:root {{ --bg:#f6f7f9; --card:#fff; --fg:#1b1f24; --muted:#5b6470; --accent:{accent}; --border:#d8dde3; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#0f1216; --card:#171b21; --fg:#e6e9ed; --muted:#9aa4b0; --accent:{accent_dark}; --border:#2a3038; }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--fg);
  font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }}
main {{ max-width:760px; margin:0 auto; padding:32px 16px; }}
.banner {{ width:100%; max-height:260px; object-fit:cover; border-radius:16px; display:block; margin-bottom:20px; }}
header {{ display:flex; gap:16px; align-items:center; margin-bottom:16px; }}
header img {{ width:72px; height:72px; border-radius:16px; flex:none; }}
h1 {{ margin:0; font-size:1.6rem; }}
.links {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:20px; }}
.chip {{ border:1px solid var(--border); background:var(--card); padding:4px 12px; border-radius:999px; text-decoration:none; }}
.card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px; margin-bottom:16px; }}
.btn {{ display:inline-block; background:var(--accent); color:#fff; padding:10px 18px;
  border-radius:8px; text-decoration:none; font-weight:600; }}
code {{ word-break:break-all; font-size:.85rem; }}
.muted {{ color:var(--muted); }}
.qr {{ max-width:220px; background:#fff; padding:8px; border-radius:8px; }}
.qr svg {{ width:100%; height:auto; display:block; }}
.apps {{ list-style:none; padding:0; margin:0; }}
.apps li {{ display:flex; gap:12px; align-items:flex-start; padding:10px 0; border-top:1px solid var(--border); }}
.apps li:first-child {{ border-top:0; }}
.ai {{ width:44px; height:44px; border-radius:10px; flex:none; object-fit:cover; }}
.ph {{ display:inline-block; background:var(--border); }}
.s {{ color:var(--muted); font-size:.92rem; }}
.gh {{ font-size:.85rem; word-break:break-all; }}
.v {{ color:var(--muted); font-size:.9rem; }}
a {{ color:var(--accent); }}
.intro > :first-child {{ margin-top:0; }} .intro > :last-child {{ margin-bottom:0; }}
footer {{ text-align:center; font-size:.9rem; margin-top:24px; }}
{custom_css}
</style>
</head>
<body>
<main>
{banner_html}
<header>
  <img src="{e(icon_src.name)}" alt="">
  <div><h1>{e(title)}</h1><div class="muted">{e(subtitle)}</div></div>
</header>
{links_html}
{intro_html}
<div class="card">
  <h2>Как подключить{" (официальный F-Droid)" if full_card else ""}</h2>
  <p>Откройте эту страницу на телефоне с установленным F-Droid и нажмите кнопку:</p>
  <p><a class="btn" href="{e(fdroid_link)}">Добавить в F-Droid</a></p>
  <p>Или отсканируйте QR-код в клиенте F-Droid:</p>
  <div class="qr">{qr_svg(add_url)}</div>
  <p>Или добавьте вручную:<br><code>{e(add_url)}</code></p>
  <p class="muted">Отпечаток ключа репозитория (SHA-256):<br><code>{e(fp_pretty)}</code></p>
</div>
{full_card}
{apps_card}
{footer_html}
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
    for name in ("repo", "archive", "metadata", "config", "config.yml", "tmp"):
        p = FDROID_DIR / name
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
    (FDROID_DIR / "repo" / "icons").mkdir(parents=True)


def run_fdroid_update(fdir: Path, nosign: bool) -> None:
    log("== fdroid update ==")
    cmd = ["fdroid", "update", "--use-date-from-apk", "--pretty"]
    if nosign:
        cmd.append("--nosign")
    if subprocess.run(cmd, cwd=fdir).returncode != 0:
        raise FatalError("fdroid update завершился с ошибкой")


def trim_for_release(repo_dir: Path, all_apks: list[tuple[str, int, str]]) -> None:
    """В одном релизе GitHub не больше 1000 файлов. Если APK слишком много,
    убираем самые старые версии у приложений, где версий больше всего."""
    budget = RELEASE_ASSET_LIMIT - 150  # запас под иконки и индекс
    present = [a for a in all_apks if (repo_dir / a[2]).exists()]
    while len(present) > budget:
        versions: dict[str, set[int]] = {}
        for pkg, vc, _ in present:
            versions.setdefault(pkg, set()).add(vc)
        pkg = max(versions, key=lambda k: len(versions[k]))
        if len(versions[pkg]) < 2:
            warn("Слишком много APK для одного релиза даже с одной версией — часть файлов не опубликована")
            for _, _, name in present[budget:]:
                (repo_dir / name).unlink(missing_ok=True)
            break
        oldest = min(versions[pkg])
        for p, vc, name in present:
            if p == pkg and vc == oldest:
                (repo_dir / name).unlink(missing_ok=True)
        warn(f"[{pkg}] лимит 1000 файлов в релизе: версия {oldest} не попала в полный репозиторий")
        present = [a for a in present if (repo_dir / a[2]).exists()]


def log_disk(stage: str) -> None:
    try:
        st = shutil.disk_usage(ROOT)
        log(f"    диск ({stage}): свободно {st.free / 1073741824:.1f} ГБ из {st.total / 1073741824:.0f} ГБ")
    except OSError:
        pass


def preflight(settings: dict, session: requests.Session) -> None:
    """Проверка ключа, секретов и доступа к GitHub ДО долгого скачивания."""
    log("== Проверяю ключ и доступы ==")
    problems = []
    if not KEYSTORE.exists():
        problems.append(f"нет {KEYSTORE.name} (секрет KEYSTORE_BASE64)")
    if not os.environ.get("KEY_ALIAS", "").strip() or not os.environ.get("KEYSTORE_PASS"):
        problems.append("не заданы секреты KEY_ALIAS и/или KEYSTORE_PASS")
    if not os.environ.get("GITHUB_TOKEN"):
        problems.append("нет GITHUB_TOKEN")
    for tool in ("fdroid", "keytool", "git"):
        if not shutil.which(tool):
            problems.append(f"не найдена программа {tool}")
    if problems:
        raise FatalError("Сборка невозможна: " + "; ".join(problems))
    fp = repo_fingerprint()  # заодно проверяет пароль и алиас ключа
    log(f"    ключ репозитория в порядке, отпечаток {fp[:16]}…")
    storage = str(settings.get("storage", "hybrid")).lower()
    if storage in ("hybrid", "git", "releases"):
        repo = github_repository()
        r = session.get(f"{API}/repos/{repo}", timeout=30)
        if r.status_code != 200:
            raise FatalError(f"Нет доступа к репозиторию {repo} через GitHub API: {r.status_code}")
        if r.json().get("private"):
            warn("Репозиторий приватный: raw.githubusercontent.com и файлы релизов будут недоступны "
                 "приложениям F-Droid. Сделайте репозиторий публичным.")
        if storage in ("hybrid", "releases"):
            releases_repo_url(settings)  # проверка release_tag
    log_disk("начало")


def apply_main_budget(repo_dir: Path, all_apks: list[tuple[str, int, str]], settings: dict) -> None:
    """Ограничение размера основного репозитория (ветка git), main_max_mb в repo.yml.
    0 — без ограничения. Полный репозиторий в Releases это не затрагивает."""
    budget = int(float(settings.get("main_max_mb") or 0) * 1048576)
    present = [a for a in all_apks if (repo_dir / a[2]).exists()]
    total = sum((repo_dir / a[2]).stat().st_size for a in present)
    log(f"    APK в основном репозитории: {len(present)} шт., {total / 1048576:.0f} МБ"
        + (f" (лимит {budget / 1048576:.0f} МБ)" if budget else ""))
    if not budget or total <= budget:
        return

    def size_of(items):
        return sum((repo_dir / a[2]).stat().st_size for a in items if (repo_dir / a[2]).exists())

    def drop(items, why):
        nonlocal total
        removed = size_of(items)
        for a in items:
            (repo_dir / a[2]).unlink(missing_ok=True)
        total -= removed
        warn(f"[{items[0][0]}] {why} (-{removed / 1048576:.0f} МБ, есть в полном репозитории)")

    def groups():
        g: dict[str, list] = {}
        for a in all_apks:
            if (repo_dir / a[2]).exists():
                g.setdefault(a[0], []).append(a)
        return sorted(g.items(), key=lambda kv: size_of(kv[1]), reverse=True)

    # 1. Старые версии у самых больших приложений
    changed = True
    while total > budget and changed:
        changed = False
        for pkg, items in groups():
            vcs = sorted({a[1] for a in items})
            if len(vcs) > 1:
                drop([a for a in items if a[1] == vcs[0]], f"основной репозиторий: убрана версия {vcs[0]}")
                changed = True
                break
    # 2. Одна архитектура вместо всех (оставляем universal / arm64-v8a)
    for pkg, items in groups():
        if total <= budget:
            break
        if len(items) > 1:
            def rank(a):
                n = a[2].lower()
                return next((i for i, w in enumerate(DEFAULT_PREFER) if w in n), len(DEFAULT_PREFER))
            keep = min(items, key=rank)
            drop([a for a in items if a is not keep], f"основной репозиторий: оставлен только {keep[2]}")
    # 3. Самые большие приложения целиком
    for pkg, items in groups():
        if total <= budget:
            break
        drop(items, "основной репозиторий: приложение не поместилось")


def run(args: argparse.Namespace) -> int:
    base_url = (args.base_url or "").rstrip("/")
    if not base_url.startswith("http"):
        raise FatalError("Не задан --base-url (адрес сайта GitHub Pages)")

    settings = load_settings()
    apps = load_apps()
    if not apps:
        raise FatalError("В apps.yml нет ни одного включённого приложения")

    session = github_session()
    preflight(settings, session)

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
    storage = str(settings.get("storage", "hybrid")).lower()
    if storage not in ("hybrid", "git", "pages", "releases"):
        raise FatalError(f"storage в repo.yml должен быть hybrid, git, pages или releases, а не {storage}")
    use_releases = storage == "releases"
    if storage == "pages":
        apply_budget(plan, settings)  # у GitHub Pages лимит размера сайта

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
    all_apks: list[tuple[str, int, str]] = []  # (packageName, versionCode, имя файла в repo/)
    apps_info: list[dict] = []
    seen_appids: set[str] = set()
    incomplete = False  # True — что-то не скачалось; следующий запуск попробует снова

    for app in apps:
        picked = plan.get(app["id"])
        if not picked:
            continue
        log(f"[{app['id']}]")
        appid_seen: str | None = None
        releases_by_vc: dict[int, dict] = {}
        latest_version = ""
        staged: dict[str, Path] = {}

        try:
            pairs = []
            for p in picked:
                for asset in p["assets"]:
                    apk = download(session, asset)
                    used_cache.add(apk)
                    pairs.append((p, asset, apk, apk_info(apk)))
        except FatalError as e:
            warn(f"[{app['id']}] {e} — приложение пропущено в этой сборке")
            incomplete = True
            continue

        # F-Droid не принимает два APK с одинаковыми версией и архитектурами:
        # из таких дублей оставляем предпочтительный (поле prefer), иначе с самым коротким именем
        prefer = [str(w).lower() for w in (app.get("prefer") or DEFAULT_PREFER)]

        def rank(item):
            name = item[1]["name"].lower()
            hit = next((i for i, w in enumerate(prefer) if w in name), len(prefer))
            return (hit, len(name), name)

        dedup: dict[tuple, str] = {}
        kept = []
        for item in sorted(pairs, key=rank):
            p, asset, apk, (appid, vc, vn) = item
            key = (appid, vc, apk_abis(apk))
            if key in dedup:
                log(f"    {asset['name']}: та же версия и архитектуры, что у {dedup[key]} — дубль пропущен")
                continue
            dedup[key] = asset["name"]
            kept.append(item)
        order = {id(x): i for i, x in enumerate(pairs)}
        kept.sort(key=lambda x: order[id(x)])

        for p, asset, apk, (appid, vc, vn) in kept:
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

        sign_ok = app.get("sign_unsigned", settings.get("sign_unsigned", True)) is not False
        for dst_name in list(staged):
            if apk_is_signed(staged[dst_name]):
                continue
            if not sign_ok:
                warn(f"[{app['id']}] {dst_name}: APK не подписан, F-Droid его не примет (sign_unsigned: false)")
                continue
            try:
                staged[dst_name] = sign_unsigned_apk(staged[dst_name])
                used_cache.add(staged[dst_name])
                log(f"    {dst_name}: APK был не подписан — подписан ключом репозитория")
            except FatalError as e:
                warn(f"[{app['id']}] {e}")
        for dst_name, src in staged.items():
            os.link(src, FDROID_DIR / "repo" / dst_name)  # жёсткая ссылка: без копии на диске
            all_apks.append((appid_seen, int(dst_name[len(appid_seen) + 1:].split("_", 1)[0]), dst_name))
        auto = None
        if settings.get("auto_metadata") and app.get("auto_metadata", True):
            try:
                auto = None if app.get("gitlab") else collect_auto(app, fetch_repo_meta(session, app["github"]), settings, session)
            except Exception as e:  # метаданные не должны ломать сборку
                warn(f"[{app['id']}] не удалось получить метаданные из репозитория: {e}")
        try:
            write_metadata(appid_seen, app, releases_by_vc, settings, auto, session)
        except Exception as e:  # ошибка в описаниях/картинках не должна валить всю сборку
            warn(f"[{app['id']}] ошибка метаданных ({e}) — публикую с описанием только из apps.yml")
            write_metadata(appid_seen, app, releases_by_vc, settings, None, None)
        title = ((auto or {}).get("texts", {}).get("name") or {})
        summ = app.get("summary") or (auto or {}).get("texts", {}).get("summary") or ""
        if isinstance(summ, dict):
            summ = summ.get("ru") or summ.get("en-US") or next(iter(summ.values()), "")
        apps_info.append({
            "appid": appid_seen,
            "id": app["id"],
            "summary": str(summ),
            "name": display_name(app, title.get("ru") or title.get("en-US") or appid_seen),
            "version": latest_version,
            "github": app["github"],
            "url": (f"https://gitlab.com/{app['gitlab']}" if app.get("gitlab")
                    else f"https://github.com/{app['github']}"),
        })

    if not apps_info:
        raise FatalError("После проверки не осталось ни одного приложения")
    log_disk("после скачивания")

    # 3. Иконка, конфиг, fdroid update
    icon_src = ROOT / str(settings["icon"])
    if not icon_src.is_file():
        raise FatalError(f"Не найдена иконка репозитория: {settings['icon']}")
    icon_name = icon_src.name
    shutil.copy2(icon_src, FDROID_DIR / icon_name)
    shutil.copy2(icon_src, FDROID_DIR / "repo" / "icons" / icon_name)

    full_url = ""
    if storage == "hybrid":
        # 3a. Полный репозиторий (все APK, в т.ч. больше 100 МБ) — в Releases,
        #     для клиентов, которые умеют переходить по перенаправлениям
        full_dir = BUILD_DIR / "fdroid-full"
        if full_dir.exists():
            shutil.rmtree(full_dir)
        shutil.copytree(FDROID_DIR, full_dir, copy_function=os.link)
        trim_for_release(full_dir / "repo", all_apks)
        full_url = releases_repo_url(settings)
        write_fdroid_config(settings, full_url, icon_name, nosign=True, fdir=full_dir)
        write_categories(apps, full_dir)
        log("== Полный репозиторий (Releases) ==")
        run_fdroid_update(full_dir, nosign=True)
        files = flatten_index(full_dir / "repo", BUILD_DIR / "release")
        sign_index(full_dir)
        sync_release(session, settings, files, full_dir)
        # Кэш fdroid (tmp/) намеренно НЕ копируем: с ним второй запуск
        # не создаёт иконки и падает с FileNotFoundError.

        # 3b. Основной репозиторий — ветка git, только APK до 100 МБ
        limit = GIT_FILE_LIMIT_MB * 1048576
        for f in sorted((FDROID_DIR / "repo").glob("*.apk")):
            if f.stat().st_size > limit:
                log(f"    {f.name} ({f.stat().st_size / 1048576:.0f} МБ) — только в полном репозитории")
                f.unlink()
        log("== Основной репозиторий (ветка git) ==")
        apply_main_budget(FDROID_DIR / "repo", all_apks, settings)
        repo_url = git_repo_url(settings)
        log_disk("после полного репозитория")
    elif storage == "git":
        apply_main_budget(FDROID_DIR / "repo", all_apks, settings)
        repo_url = git_repo_url(settings)
    elif use_releases:
        repo_url = releases_repo_url(settings)
    else:
        repo_url = f"{base_url}/repo"

    write_fdroid_config(settings, repo_url, icon_name, nosign=use_releases)
    write_categories(apps)
    run_fdroid_update(FDROID_DIR, nosign=use_releases)

    if use_releases:
        files = flatten_index(FDROID_DIR / "repo", BUILD_DIR / "release")
        sign_index()
        sync_release(session, settings, files)
    else:
        for required in ("index-v1.jar", "entry.jar"):
            if not (FDROID_DIR / "repo" / required).exists():
                raise FatalError(f"fdroid update не создал подписанный {required}")
        if storage in ("git", "hybrid"):
            publish_git(settings)
            log_disk("после публикации")

    # 4. Сайт
    fingerprint = repo_fingerprint()
    if incomplete:
        signature += "-incomplete"  # не совпадёт со следующей проверкой → будет повтор
    build_site(settings, repo_url, icon_src, fingerprint, apps_info, signature,
               include_repo=storage == "pages", full_url=full_url)

    # 5. Чистка кэша от старых APK
    if CACHE_DIR.exists():
        for f in CACHE_DIR.iterdir():
            if f.is_file() and f not in used_cache:
                f.unlink()

    got = {a.get("id") for a in apps_info}
    missing = [a["id"] for a in apps if a["id"] not in got]
    if missing:
        warn(f"НЕ попали в репозиторий ({len(missing)} из {len(apps)}): {', '.join(missing)} — "
             "причина в строках выше с их [id]")
    else:
        log(f"    все {len(apps)} приложений в репозитории")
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
