#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
store-bump.py — обслуживание Umbrel Community App Store одной командой.

Что делает:
  1. Обходит все приложения стора (каталоги с umbrel-app.yml).
  2. Находит апстрим по полю `repo:` в манифесте (GitHub releases -> tags).
  3. Сверяет версию в манифесте с последней у апстрима (prerelease/rc отбрасываются).
  4. Проверяет каждый образ из docker-compose.yml: существует ли тег, есть ли
     linux/amd64 и linux/arm64 (Raspberry Pi), и какой у тега digest.
  5. С `--apply` поднимает версию, перепиннивает образы по digest и обновляет
     releaseNotes. С `--commit/--push` — коммитит и пушит.

Зависимости: только стандартная библиотека Python 3.8+. Ни yaml, ни docker CLI
не нужны: манифесты читаются построчно, digest берётся из Docker Registry HTTP API.

Примеры:
  ./scripts/store-bump.py                  # отчёт, ничего не меняет (код 1 = есть обновления)
  ./scripts/store-bump.py --only comfyui   # одно приложение
  ./scripts/store-bump.py --apply --commit --push
  ./scripts/store-bump.py --json           # машинный вывод для CI

Политика (необязательный .store-bump.json в корне стора):
  {
    "ignore_images": ["node:22-alpine", "alpine/git"],   // не трогать эти образы
    "skip_apps": ["krutikov-lab-vless-proxy"],           // приложение живёт в этом же репо
    "require_arch": ["linux/amd64", "linux/arm64"]
  }
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date

UA = {"User-Agent": "store-bump/1.0 (Krutikov Lab app store)"}
TIMEOUT = 25
DEFAULT_REQUIRE_ARCH = ["linux/amd64", "linux/arm64"]


# ---------------------------------------------------------------- инфраструктура

def http(url, headers=None, method="GET"):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})}, method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.status, r.headers, r.read()   # HTTPMessage: заголовки ищутся без учёта регистра


def http_json(url, headers=None):
    status, _, body = http(url, headers)
    return json.loads(body.decode("utf-8")) if body else {}


# ---------------------------------------------------------------- semver

SEMVER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:[-+]([0-9A-Za-z.\-]+))?$")


def parse_semver(text):
    """'v1.2.3-rc.1' -> (1, 2, 3, 'rc1', is_prerelease). Возвращает None, если не semver."""
    if not text:
        return None
    s = text.strip()
    if s.startswith("v") and s[1:2].isdigit():
        s = s[1:]
    m = SEMVER_RE.search(s)
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    pre = (m.group(4) or "").replace(".", "")
    return (major, minor, patch, pre, bool(pre))


def semver_key(v):
    """Ключ для сравнения: стабильные версии выше своих prerelease."""
    major, minor, patch, pre, is_pre = v
    return (major, minor, patch, 0 if is_pre else 1, pre)


def comparable(current, candidate):
    """candidate новее current?"""
    c, n = parse_semver(current), parse_semver(candidate)
    if not c or not n:
        return None
    return semver_key(n) > semver_key(c)


# ---------------------------------------------------------------- приложения

class App:
    def __init__(self, path):
        self.path = path
        self.id = os.path.basename(path)
        self.manifest_path = os.path.join(path, "umbrel-app.yml")
        self.compose_path = os.path.join(path, "docker-compose.yml")
        self.version = ""
        self.name = self.id
        self.repo = ""
        self.release_notes_kind = None   # None | "inline" | "block"
        self.images = []                 # [ImageRef]
        self._read()

    def _read(self):
        with open(self.manifest_path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^(version|name|repo):\s*(.*)$", line)
            if m:
                val = m.group(2).strip().strip('"').strip("'")
                if m.group(1) == "version":
                    self.version = val
                elif m.group(1) == "name":
                    self.name = val
                else:
                    self.repo = val
            if line.startswith("releaseNotes:"):
                self.release_notes_kind = "inline" if line.strip() != "releaseNotes:" else "block"
                if ">-" in line or "|" in line:
                    self.release_notes_kind = "block"
        if os.path.exists(self.compose_path):
            with open(self.compose_path, encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"^\s*image:\s*(\S+)", line)
                    if m:
                        self.images.append(ImageRef.parse(m.group(1)))

    @property
    def store_dir(self):
        return os.path.dirname(self.path)


class ImageRef:
    """ghcr.io/owner/name:1.2.3@sha256:... """

    def __init__(self, raw, repo, tag, digest):
        self.raw, self.repo, self.tag, self.digest = raw, repo, tag, digest

    @classmethod
    def parse(cls, raw):
        digest = None
        body = raw
        if "@sha256:" in raw:
            body, digest = raw.split("@", 1)
        tag = None
        if ":" in body.split("/")[-1]:
            body, tag = body.rsplit(":", 1)
        return cls(raw, body, tag, digest)

    @property
    def registry(self):
        first = self.repo.split("/")[0]
        if "." in first or ":" in first or first == "localhost":
            return first
        return "docker.io"

    @property
    def api_repo(self):
        """Путь репозитория в API реестра (docker.io -> library/...)."""
        if self.registry == "docker.io":
            return "library/" + self.repo if "/" not in self.repo else self.repo
        return self.repo

    def __str__(self):
        return f"{self.repo}:{self.tag}"


# ---------------------------------------------------------------- апстрим версии

def github_latest_version(repo_url):
    """Последняя стабильная версия с GitHub: releases/latest, иначе теги."""
    m = re.search(r"github\.com[/:]([^/]+)/([^/\s#?]+)", repo_url or "")
    if not m:
        return None, "нет GitHub-репозитория в манифесте"
    owner, repo = m.group(1), m.group(2).replace(".git", "")
    base = f"https://api.github.com/repos/{owner}/{repo}"

    try:
        rel = http_json(f"{base}/releases/latest")
        tag = rel.get("tag_name", "")
        v = parse_semver(tag)
        if v and not v[4]:
            return tag.lstrip("v"), None
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return None, f"GitHub API {e.code}"
    except urllib.error.URLError as e:
        return None, f"сеть: {e.reason}"

    try:
        tags = http_json(f"{base}/tags?per_page=50")
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        return None, f"GitHub tags: {e}"
    best = None
    for t in tags if isinstance(tags, list) else []:
        v = parse_semver(t.get("name", ""))
        if v and not v[4] and (best is None or semver_key(v) > semver_key(best[0])):
            best = (v, t["name"])
    if best:
        return best[1].lstrip("v"), None
    return None, "у апстрима нет semver-тегов"


# ---------------------------------------------------------------- реестр образов

TOKEN_CACHE = {}


def registry_token(img):
    key = (img.registry, img.api_repo)
    if key in TOKEN_CACHE:
        return TOKEN_CACHE[key]
    if img.registry == "ghcr.io":
        url = f"https://ghcr.io/token?scope=repository:{img.api_repo}:pull&service=ghcr.io"
        tok = http_json(url).get("token")
    elif img.registry == "docker.io":
        url = (f"https://auth.docker.io/token?service=registry.docker.io"
               f"&scope=repository:{img.api_repo}:pull")
        tok = http_json(url).get("token")
    else:
        tok = None
    TOKEN_CACHE[key] = tok
    return tok


ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])


def registry_probe(img, tag):
    """(digest, [platforms]) для тега. Platforms пуст для single-arch образа."""
    host = "registry-1.docker.io" if img.registry == "docker.io" else img.registry
    host = host.replace("docker.io", "registry-1.docker.io") if host == "docker.io" else host
    url = f"https://{host}/v2/{img.api_repo}/manifests/{tag}"
    tok = registry_token(img)
    headers = {"Accept": ACCEPT}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    try:
        _, hdrs, body = http(url, headers)
    except urllib.error.HTTPError as e:
        return None, [], f"тег {tag} не найден (HTTP {e.code})"
    except urllib.error.URLError as e:
        return None, [], f"сеть: {e.reason}"
    digest = hdrs.get("Docker-Content-Digest")
    data = json.loads(body.decode("utf-8"))
    platforms = []
    for mf in data.get("manifests", []) or []:
        p = mf.get("platform", {})
        if p.get("os") and p.get("architecture"):
            platforms.append(f"{p['os']}/{p['architecture']}")
    return digest, sorted(set(platforms)), None


def plan_tag(img, old_version, new_version):
    """Какой тег ставить после апгрейда. None = тег не трогаем, только digest."""
    if not img.tag:
        return None
    if img.tag in ("latest", "main", "edge", "master", "stable"):
        return img.tag
    if img.tag == old_version:
        return new_version
    if img.tag.startswith("v") and img.tag[1:] == old_version:
        return "v" + new_version
    if old_version and old_version in img.tag:
        return img.tag.replace(old_version, new_version, 1)
    return None


# ---------------------------------------------------------------- правка файлов

def set_manifest_version(app, new_version):
    with open(app.manifest_path, encoding="utf-8") as f:
        src = f.read()
    src, n = re.subn(r'^version:\s*.*$', f'version: "{new_version}"', src,
                     count=1, flags=re.M)
    with open(app.manifest_path, "w", encoding="utf-8") as f:
        f.write(src)
    return n == 1


def set_release_notes(app, text):
    with open(app.manifest_path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out, i = [], 0
    replaced = False
    while i < len(lines):
        line = lines[i]
        if line.startswith("releaseNotes:") and not replaced:
            replaced = True
            if app.release_notes_kind == "block":
                out.append(line)
                i += 1
                while i < len(lines) and (lines[i].startswith(("  ", "\t")) or not lines[i].strip()):
                    i += 1
                for chunk in text_wrap(text):
                    out.append("  " + chunk)
                continue
            out.append("releaseNotes: " + json.dumps(text, ensure_ascii=False))
            i += 1
            continue
        out.append(line)
        i += 1
    with open(app.manifest_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    return replaced


def text_wrap(text, width=100):
    words, line, out = text.split(), "", []
    for w in words:
        if len(line) + len(w) + 1 > width and line:
            out.append(line)
            line = w
        else:
            line = f"{line} {w}".strip()
    if line:
        out.append(line)
    return out


def set_image(app, img, new_tag, new_digest):
    with open(app.compose_path, encoding="utf-8") as f:
        src = f.read()
    new_ref = f"{img.repo}:{new_tag}@{new_digest}" if new_digest else f"{img.repo}:{new_tag}"
    src, n = re.subn(re.escape(img.raw), new_ref, src)
    with open(app.compose_path, "w", encoding="utf-8") as f:
        f.write(src)
    return n == 1, new_ref


# ---------------------------------------------------------------- сборка отчёта

def load_policy(store_root):
    path = os.path.join(store_root, ".store-bump.json")
    policy = {"ignore_images": [], "skip_apps": [], "require_arch": DEFAULT_REQUIRE_ARCH}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                policy.update(json.load(f))
        except json.JSONDecodeError as e:
            print(f"! .store-bump.json не разобран ({e}) — беру значения по умолчанию", file=sys.stderr)
    return policy


def discover(store_root):
    apps = []
    for entry in sorted(os.listdir(store_root)):
        path = os.path.join(store_root, entry)
        if os.path.isdir(path) and os.path.exists(os.path.join(path, "umbrel-app.yml")):
            apps.append(App(path))
    return apps


def evaluate(app, policy):
    res = {"app": app, "latest": None, "error": None, "images": [], "action": "skip",
           "reason": ""}

    if app.id in policy["skip_apps"]:
        res["action"] = "skip"
        res["reason"] = "в skip_apps (версию ведёт этот же репозиторий)"
        return res

    latest, err = github_latest_version(app.repo)
    res["latest"] = latest
    res["error"] = err

    newer = comparable(app.version, latest) if latest else None
    if newer is None and latest:
        res["reason"] = "версии не semver — сверяю только образы"
    elif newer:
        res["action"] = "update"
    else:
        res["action"] = "current"

    for img in app.images:
        if any(sig in str(img) for sig in policy["ignore_images"]):
            res["images"].append({"image": str(img), "status": "ignored", "platforms": [],
                                  "digest": None, "tag": img.tag})
            continue

        planned = (plan_tag(img, app.version, latest) or img.tag) if latest else img.tag
        digest, platforms, ierr = registry_probe(img, planned)

        # Апстрим мог выпустить релиз, а образ с этим тегом — ещё нет.
        if ierr and planned != img.tag:
            d2, p2, e2 = registry_probe(img, img.tag)
            if not e2:
                res["images"].append({"image": str(img), "status": "tag-missing",
                                      "platforms": p2, "digest": d2, "tag": planned})
                if res["action"] == "update":
                    res["action"] = "wait"
                    res["reason"] = f"образа {img.repo}:{planned} ещё нет в реестре (есть {img.tag})"
                continue

        missing = [a for a in policy["require_arch"] if platforms and a not in platforms]
        status = "ok"
        if ierr:
            status = "error"
        elif missing:
            status = "arch-missing"
        elif (planned == img.tag and digest and img.digest
              and digest.split(":", 1)[-1] != img.digest.split(":", 1)[-1]):
            status = "digest-moved"
        elif not img.digest:
            status = "unpinned"

        res["images"].append({"image": str(img), "status": status, "platforms": platforms,
                              "digest": digest, "tag": planned, "error": ierr,
                              "missing": missing})
        if status in ("error", "arch-missing") and res["action"] in ("update", "current"):
            res["action"] = "blocked"
            res["reason"] = f"{img.repo}:{planned} → {status}" + (f" ({ierr})" if ierr else "")
    return res


def print_report(results):
    print(f"\n{'приложение':<28} {'сейчас':<10} {'апстрим':<12} {'образ':<46} {'статус'}")
    print("-" * 118)
    for r in results:
        app = r["app"]
        imgs = r["images"]
        first = imgs[0] if imgs else None
        img_s = (first["image"][:44] + "..") if first and len(first["image"]) > 46 else (first["image"] if first else "—")
        arch = ""
        if first:
            if first["status"] == "arch-missing":
                arch = " [нет " + ",".join(first["missing"]) + "]"
            elif first["status"] == "error":
                arch = " [" + (first.get("error") or "ошибка") + "]"
            elif first["platforms"]:
                arch = " [multi-arch]"
        print(f"{app.id:<28} {app.version:<10} {(r['latest'] or '—'):<12} {img_s:<46} "
              f"{r['action']}{arch}")
        for extra in imgs[1:]:
            flag = "" if extra["status"] in ("ok", "ignored") else f" ← {extra['status']}"
            print(f"{'':<28} {'':<10} {'':<12} {'· ' + extra['image'][:44]:<46}{flag}")
        if r["reason"]:
            print(f"{'':<28} причина: {r['reason']}")
    print()


def apply_updates(results, policy, store_root):
    changed = []
    for r in results:
        if r["action"] != "update" or not r["latest"]:
            continue
        app, new_version = r["app"], r["latest"]
        old_version = app.version
        digest_short = []
        for img in app.images:
            info = next((i for i in r["images"] if i["image"] == str(img)), None)
            if not info or info["status"] in ("ignored", "error", "arch-missing"):
                continue
            new_tag = info["tag"]
            new_digest = info["digest"]
            if not new_tag or not new_digest:
                continue
            if new_tag == img.tag and new_digest.split(":", 1)[-1] == (img.digest or "").split(":", 1)[-1]:
                continue
            ok, ref = set_image(app, img, new_tag, new_digest)
            if ok:
                digest_short.append(f"{new_tag}@{new_digest[:19]}")
        note = (f"Обновление до {app.name} {new_version} (было {old_version}). "
                f"Образы перепиннены по digest: {', '.join(digest_short) or 'без изменений'}.")
        set_manifest_version(app, new_version)
        set_release_notes(app, note)
        changed.append((app.id, old_version, new_version, note))
        print(f"✓ {app.id}: {old_version} → {new_version}")
    return changed


def git(store_root, *args):
    return subprocess.run(["git", "-C", store_root, *args], capture_output=True, text=True)


def main():
    ap = argparse.ArgumentParser(description="Обслуживание Umbrel Community App Store")
    ap.add_argument("--store", default=".", help="корень стора (по умолчанию текущая папка)")
    ap.add_argument("--only", help="только одно приложение (id или часть id)")
    ap.add_argument("--apply", action="store_true", help="записать обновления в файлы")
    ap.add_argument("--commit", action="store_true", help="закоммитить изменения")
    ap.add_argument("--push", action="store_true", help="запушить после коммита")
    ap.add_argument("--json", action="store_true", dest="as_json", help="машинный вывод")
    ap.add_argument("--force", action="store_true", help="применять даже при отсутствии arch")
    args = ap.parse_args()

    store_root = os.path.abspath(args.store)
    policy = load_policy(store_root)
    apps = discover(store_root)
    if args.only:
        apps = [a for a in apps if args.only in a.id]
    if not apps:
        print("Приложения не найдены. Укажи --store <путь>.", file=sys.stderr)
        return 2

    results = [evaluate(a, policy) for a in apps]
    if policy["require_arch"]:
        print(f"Требуемые архитектуры: {', '.join(policy['require_arch'])}")

    if args.as_json:
        print(json.dumps([{
            "id": r["app"].id, "version": r["app"].version, "latest": r["latest"],
            "action": r["action"], "reason": r["reason"],
            "images": [{k: v for k, v in i.items() if k != "missing"} for i in r["images"]],
        } for r in results], ensure_ascii=False, indent=2))
    else:
        print_report(results)

    if not args.apply:
        pending = [r["app"].id for r in results if r["action"] == "update"]
        if pending:
            print(f"К обновлению: {', '.join(pending)}. Запусти с --apply.")
            return 1
        print("Всё актуально.")
        return 0

    changed = apply_updates([r for r in results if args.force or r["action"] == "update"], policy, store_root)
    if not changed:
        print("Нечего применять.")
        return 0

    if args.commit or args.push:
        msg = "chore: обновить " + ", ".join(f"{cid} → {new}" for cid, _, new, _ in changed)
        r = git(store_root, "add", "-A")
        r = git(store_root, "commit", "-m", msg)
        print(r.stdout.strip() or r.stderr.strip())
        if args.push:
            r = git(store_root, "push", "origin", "HEAD")
            print(r.stdout.strip() or r.stderr.strip())
    else:
        print("Файлы изменены. Коммит: --commit --push")
    return 0


if __name__ == "__main__":
    sys.exit(main())