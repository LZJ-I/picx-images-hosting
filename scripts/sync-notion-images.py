"""Archive images from the blog's public Notion image feed."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


FEED = "https://www.mcoi.top/api/notion-image-sync"
IMAGE_ORIGIN = "cdn.mcoi.top"
GALLERY_DIR = Path("images/notion-sync")
MANIFEST = Path("notion-image-map.json")
MAX_IMAGE_SIZE = 20_000_000
EXTENSIONS = {
    "image/avif": "avif",
    "image/bmp": "bmp",
    "image/gif": "gif",
    "image/heic": "heic",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/svg+xml": "svg",
    "image/tiff": "tiff",
    "image/vnd.microsoft.icon": "ico",
    "image/webp": "webp",
    "image/x-icon": "ico",
}


def git(*args, check=True):
    return subprocess.run(["git", *args], check=check)


def publish(message, *paths):
    git("add", "--", *(str(path) for path in paths))
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        return
    git("commit", "-m", message)
    for attempt in range(3):
        if git("push", "origin", "HEAD:main", check=False).returncode == 0:
            return
        if attempt < 2:
            git("pull", "--rebase", "origin", "main")
    raise RuntimeError("Unable to publish to the gallery's main branch")


def request(url, *, timeout=20):
    return urlopen(Request(url, headers={"User-Agent": "mcoi-top-notion-image-sync"}), timeout=timeout)


def read_feed(slug=None):
    url = FEED if slug is None else FEED + "?" + urlencode({"slug": slug})
    with request(url, timeout=55) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected image feed redirect")
        return json.load(response)


def read_image(url):
    with request(url) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected image redirect")
        extension = EXTENSIONS.get(response.headers.get_content_type())
        if extension is None:
            return None
        contents = response.read(MAX_IMAGE_SIZE + 1)
        if len(contents) > MAX_IMAGE_SIZE:
            return None
        if not contents:
            raise ValueError("Empty image")
        return contents, extension


def archive_image(key, url):
    source = urlsplit(url)
    if (source.scheme, source.netloc, source.path) != ("https", IMAGE_ORIGIN, key):
        raise ValueError("Unexpected Notion image source")
    image = read_image(url)
    if image is None:
        return None

    contents, extension = image
    digest = hashlib.sha256(contents).hexdigest()
    path = GALLERY_DIR / f"{digest}.{extension}"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    return path


def verify_images(paths, repository, revision):
    pending = {
        path: f"https://cdn.jsdmirror.com/gh/{repository}@{revision}/{path.as_posix()}"
        for path in paths
    }
    verified = {}
    for delay in (0, 5, 15):
        if not pending:
            break
        time.sleep(delay)
        for path, url in list(pending.items()):
            try:
                image = read_image(url)
                if image and hashlib.sha256(image[0]).hexdigest() == path.stem:
                    verified[path] = url
                    del pending[path]
            except (OSError, ValueError, URLError):
                continue
    return verified


def sync():
    repository = os.environ["GITHUB_REPOSITORY"]
    pilot = os.environ.get("NOTION_SYNC_ARTICLE", "").strip().lstrip("/")
    since = int(os.environ.get("NOTION_SYNC_SINCE", "0"))
    if not pilot and not since:
        raise ValueError("Select a pilot article before enabling scheduled sync")

    if MANIFEST.exists():
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        if manifest.get("version") != 1:
            raise ValueError("Unknown manifest version")
    else:
        manifest = {"version": 1, "images": {}, "posts": {}}

    images = manifest["images"]
    completed = manifest["posts"]
    posts = read_feed()["posts"]
    if pilot:
        posts = [post for post in posts if post["slug"] == pilot]
        if not posts:
            raise ValueError("Pilot article is absent from the public image feed")
    else:
        posts = [
            post for post in posts
            if post["updated"] >= since and completed.get(post["slug"]) != post["updated"]
        ]

    archives = {}
    post_keys = {}
    failed = False
    for post in posts:
        slug = post["slug"]
        try:
            sources = read_feed(slug)["images"]
        except HTTPError as error:
            if error.code == 404 and not pilot:
                continue
            print(f"Image feed unavailable for {slug} (HTTP {error.code})", file=sys.stderr)
            failed = True
            continue
        skipped = set()
        post_keys[slug] = (set(sources), skipped)
        for key, url in sources.items():
            if key in images or key in archives:
                continue
            try:
                path = archive_image(key, url)
                if path is None:
                    skipped.add(key)
                else:
                    archives[key] = path
            except (OSError, ValueError, URLError) as error:
                print(f"Image download failed for {slug} ({type(error).__name__})", file=sys.stderr)
                failed = True
        if skipped:
            print(f"{slug}: {len(skipped)} images exceed the mirror size or format requirements")

    if archives:
        publish("Archive public Notion images", GALLERY_DIR)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    verified = verify_images(set(archives.values()), repository, revision)
    for key, path in archives.items():
        if path in verified:
            images[key] = verified[path]
    for post in posts:
        slug = post["slug"]
        if slug in post_keys:
            sources, skipped = post_keys[slug]
            if sources <= images.keys() | skipped:
                completed[slug] = post["updated"]

    if posts:
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        publish("Publish verified Notion image mappings", MANIFEST)
    waiting = len(set(archives.values()) - verified.keys())
    print(f"Articles checked: {len(posts)}, verified images: {len(verified)}, pending mirror checks: {waiting}, total mappings: {len(images)}")
    return int(failed or waiting > 0)


if __name__ == "__main__":
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    sys.exit(sync())
