#!/usr/bin/env python3
from __future__ import annotations

import argparse
import calendar
import html
import json
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SITEMAP_HOST = "https://sitemap.trevorion.io"
WEB_ROOT = "https://www.trevorion.io"
WEB_HOME = f"{WEB_ROOT}/home"
WEB_CONTACT = f"{WEB_ROOT}/contact"
ZINE_ROOT = "https://zine.trevorion.io"
WP_API = f"{ZINE_ROOT}/wp-json/wp/v2"
START_DATE = date(2025, 1, 1)
TIMEOUT = 60
STATE_PATH = ROOT / "data/inventory.json"
STATE_VERSION = 2

META_NS = f"{SITEMAP_HOST}/ns/meta"
ET.register_namespace("meta", META_NS)
IMAGE_NS = "http://www.google.com/schemas/sitemap-image/1.1"
ET.register_namespace("image", IMAGE_NS)

TOP_LEVEL_OUTPUTS = (
    "www/webpage.xml",
    "zine/home.xml",
    "zine/profile.xml",
    "zine/explore.xml",
    "zine/news.xml",
    "zine/articles.xml",
    "zine/archive.xml",
    "zine/comics.xml",
    "zine/shop.xml",
    "zine/about.xml",
)

MONTHLY_SECTIONS = ("news", "articles", "archive", "comics", "shop")

HOME_URLS = (
    ("home", f"{ZINE_ROOT}/"),
    ("profile", f"{ZINE_ROOT}/profile/"),
    ("explore", f"{ZINE_ROOT}/explore/"),
    ("news", f"{ZINE_ROOT}/news/"),
    ("articles", f"{ZINE_ROOT}/articles/"),
    ("archive", f"{ZINE_ROOT}/archive/"),
    ("comics", f"{ZINE_ROOT}/comics/"),
    ("shop", f"{ZINE_ROOT}/shop/"),
    ("about", f"{ZINE_ROOT}/about/"),
    ("contact", f"{ZINE_ROOT}/contact/"),
    ("account", f"{ZINE_ROOT}/account/"),
    ("gamesroom", f"{ZINE_ROOT}/gamesroom/"),
    ("toybox", f"{ZINE_ROOT}/toybox/"),
    ("lyseth", f"{ZINE_ROOT}/lyseth/"),
    ("the-riftwalkers", f"{ZINE_ROOT}/the-riftwalkers/"),
    ("community", f"{ZINE_ROOT}/community/"),
)

PROFILE_SECTIONS = {
    "daily": ("daily", "archive"),
    "articles": ("articles", "article"),
    "news": ("news",),
    "comics": ("comics", "comic"),
}
PROFILE_LABEL_ONLY_SECTIONS = ("tag cloud",)

ABOUT_SECTIONS: dict[str, tuple[str, ...]] = {}
ABOUT_FIXED_SECTIONS = (
    ("welcome", f"{ZINE_ROOT}/about/"),
)
ABOUT_LABEL_ONLY_SECTIONS = ("tag cloud",)

CATEGORY_OUTPUTS = {
    "news": {"news"},
    "articles": {"article", "articles"},
    "archive": {"daily", "dailies", "daily-image", "daily-images", "archive"},
    "comics": {"comic", "comics"},
    "shop": {"advert"},
}
CATEGORY_LABELS = {
    "news": "News",
    "articles": "Articles",
    "archive": "Daily",
    "comics": "Comics",
    "shop": "Shop",
}

OWNED_HOSTS = {"trevorion.io", "www.trevorion.io", "zine.trevorion.io"}

# Public sister sites that are not necessarily linked from Google Sites.
# Redirect aliases and private service endpoints are intentionally excluded.
PUBLIC_SITE_LINKS = (
    ("Aurelia", "https://aurelia.trevorion.io/"),
    ("Aurelia – About", "https://aurelia.trevorion.io/about/"),
    ("Aurelia – Work", "https://aurelia.trevorion.io/work/"),
    ("Aurelia – Contact", "https://aurelia.trevorion.io/contact/"),
    ("Aurelia – Privacy Policy", "https://aurelia.trevorion.io/privacy-policy/"),
    ("AnimeAI Stream", "https://animeai.trevorion.io/"),
    ("Trevorion Zine RSS", "https://rss.trevorion.io/"),
)

HTTP = requests.Session()
HTTP.headers.update({
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
})


@dataclass(frozen=True)
class Item:
    loc: str
    lastmod: str | None = None
    published: datetime | None = None
    title: str | None = None
    category: str | None = None
    period: str | None = None
    tags: tuple[str, ...] | None = None
    tag_urls: tuple[str, ...] | None = None
    image: str | None = None
    thumbnail: str | None = None
    mosaic: str | None = None


class SitemapError(RuntimeError):
    pass


def normalize_url(value: str, base: str | None = None) -> str:
    value = html.unescape((value or "").strip())
    if value.startswith("https://www.google.com/url?"):
        value = unquote((parse_qs(urlparse(value).query).get("q") or [""])[0])
    if base:
        value = urljoin(base, value)
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    query = (
        parsed.query
        if parsed.netloc.lower() == "zine.trevorion.io"
        and path.rstrip("/") == "/explore"
        else ""
    )
    return urlunparse(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, "", query, "")
    )


def dt(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def lastmod(value: datetime | None) -> str | None:
    return (
        value.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        if value
        else None
    )


def clean_title(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("rendered") or ""
    text = BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def item_to_state(item: Item) -> dict[str, object]:
    return {
        "loc": item.loc,
        "lastmod": item.lastmod,
        "published": lastmod(item.published),
        "title": item.title,
        "category": item.category,
        "period": item.period,
        "tags": list(item.tags) if item.tags is not None else None,
        "image": item.image,
        "thumbnail": item.thumbnail,
        "mosaic": item.mosaic,
    }


def item_from_state(value: dict[str, object]) -> Item:
    raw_tags = value.get("tags")
    return Item(
        loc=str(value.get("loc") or ""),
        lastmod=str(value.get("lastmod") or "") or None,
        published=dt(value.get("published")),
        title=str(value.get("title") or "") or None,
        category=str(value.get("category") or "") or None,
        period=str(value.get("period") or "") or None,
        tags=tuple(str(x) for x in raw_tags) if isinstance(raw_tags, list) else None,
        image=str(value.get("image") or "") or None,
        thumbnail=str(value.get("thumbnail") or "") or None,
        mosaic=str(value.get("mosaic") or "") or None,
    )


def load_state() -> dict[str, object] | None:
    if not STATE_PATH.exists():
        return None
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SitemapError(f"Could not read incremental state: {exc}") from exc
    if not isinstance(value, dict) or value.get("version") != STATE_VERSION:
        return None
    return value


def write_text_if_changed(path: Path, content: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.write_text(content, encoding="utf-8")
    return True


def write_xml_if_changed(path: Path, root: ET.Element) -> bool:
    ET.indent(root, space="  ")
    content = ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=True,
    )
    return write_text_if_changed(path, content)


def save_state(
    sync_started: datetime,
    posts: list[dict],
    pages: list[dict],
    categories: dict[int, dict],
    tags: dict[int, dict],
    web: list[Item],
    profile_raw: list[Item],
    about_raw: list[Item],
) -> None:
    payload = {
        "version": STATE_VERSION,
        "last_sync": lastmod(sync_started),
        "posts": {
            str(int(row["id"])): row
            for row in sorted(posts, key=lambda x: int(x["id"]))
            if "id" in row
        },
        "pages": {
            str(int(row["id"])): row
            for row in sorted(pages, key=lambda x: int(x["id"]))
            if "id" in row
        },
        "categories": {
            str(key): value
            for key, value in sorted(categories.items())
        },
        "tags": {
            str(key): value
            for key, value in sorted(tags.items())
        },
        "web": [item_to_state(item) for item in web],
        "profile_raw": [item_to_state(item) for item in profile_raw],
        "about_raw": [item_to_state(item) for item in about_raw],
    }
    content = json.dumps(
        payload,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ) + "\n"
    write_text_if_changed(STATE_PATH, content)


def merge_rows(cached: object, changed: list[dict]) -> list[dict]:
    result: dict[int, dict] = {}
    if isinstance(cached, dict):
        for key, value in cached.items():
            if isinstance(value, dict):
                try:
                    result[int(key)] = value
                except ValueError:
                    continue
    for row in changed:
        if "id" in row:
            result[int(row["id"])] = row
    return list(result.values())


def cached_terms(value: object) -> dict[int, dict]:
    result: dict[int, dict] = {}
    if isinstance(value, dict):
        for key, row in value.items():
            if isinstance(row, dict):
                try:
                    result[int(key)] = row
                except ValueError:
                    continue
    return result


def fetch_terms_by_ids(
    endpoint: str,
    ids: set[int],
    fields: str,
) -> dict[int, dict]:
    if not ids:
        return {}
    result: dict[int, dict] = {}
    ordered = sorted(ids)
    for start in range(0, len(ordered), 100):
        batch = ordered[start:start + 100]
        rows = fetch_all(
            endpoint,
            {
                "include": ",".join(str(x) for x in batch),
                "_fields": fields,
            },
        )
        for row in rows:
            if "id" in row:
                result[int(row["id"])] = row
    return result


def is_sg_challenge(response: requests.Response) -> bool:
    return (
        response.status_code == 202
        or response.headers.get("SG-Captcha", "").lower() == "challenge"
        or "/.well-known/sgcaptcha/" in response.text[:1000]
    )


def establish_siteground_clearance() -> None:
    probe = f"{WP_API}/categories?per_page=1"
    print("ℹ️ Establishing SiteGround browser clearance…")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="en-US")
        page = context.new_page()
        try:
            page.goto(probe, wait_until="domcontentloaded", timeout=120000)
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                body = page.locator("body").inner_text(timeout=5000).strip()
                if page.url.startswith(WP_API) and body[:1] in {"[", "{"}:
                    break
                page.wait_for_timeout(1000)
            else:
                raise SitemapError(
                    "SiteGround CAPTCHA did not clear automatically in Chromium within 90 seconds."
                )

            HTTP.headers["User-Agent"] = page.evaluate("navigator.userAgent")
            for cookie in context.cookies():
                HTTP.cookies.set(
                    cookie["name"],
                    cookie["value"],
                    domain=cookie.get("domain") or "zine.trevorion.io",
                    path=cookie.get("path") or "/",
                )
        finally:
            browser.close()

    response = HTTP.get(
        probe, timeout=TIMEOUT, headers={"Accept": "application/json"}
    )
    if is_sg_challenge(response):
        raise SitemapError(
            "SiteGround challenged the cleared browser session again when reused by the HTTP client."
        )
    if response.status_code >= 400:
        raise SitemapError(
            f"WordPress REST probe returned HTTP {response.status_code}"
        )
    try:
        response.json()
    except json.JSONDecodeError as exc:
        preview = response.text[:180].replace("\n", " ")
        raise SitemapError(
            f"WordPress REST probe still returned non-JSON: {preview}"
        ) from exc

    print("✅ SiteGround clearance established; WordPress REST API is reachable.")


def request_json(
    url: str, params: dict[str, object]
) -> tuple[object, requests.Response]:
    response = HTTP.get(
        url,
        params=params,
        timeout=TIMEOUT,
        headers={"Accept": "application/json"},
    )
    if is_sg_challenge(response):
        raise SitemapError(
            f"SiteGround CAPTCHA reappeared while requesting {response.url}. "
            "The previous live sitemap is being kept."
        )
    try:
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SitemapError(
            f"WordPress request failed for {response.url}: {exc}"
        ) from exc
    try:
        return response.json(), response
    except json.JSONDecodeError as exc:
        preview = response.text[:180].replace("\n", " ")
        raise SitemapError(
            f"WordPress returned {response.headers.get('content-type', '?')} "
            f"instead of JSON for {response.url}: {preview}"
        ) from exc


def fetch_all(endpoint: str, params: dict[str, object]) -> list[dict]:
    page, rows, total_pages = 1, [], None
    while True:
        payload, response = request_json(
            f"{WP_API}/{endpoint}",
            {**params, "per_page": 100, "page": page},
        )
        if not isinstance(payload, list):
            raise SitemapError(
                f"WordPress returned invalid data for {endpoint}"
            )
        rows.extend(x for x in payload if isinstance(x, dict))
        if total_pages is None:
            raw = response.headers.get("X-WP-TotalPages", "")
            total_pages = int(raw) if raw.isdigit() else None
        if (
            total_pages is not None
            and page >= total_pages
        ) or (
            total_pages is None and len(payload) < 100
        ):
            return rows
        page += 1
        if page > 1000:
            raise SitemapError(f"Pagination limit reached for {endpoint}")


def wp_inventory_full() -> tuple[
    list[dict],
    list[dict],
    dict[int, dict],
    dict[int, dict],
]:
    categories = fetch_all("categories", {"hide_empty": "false"})
    category_by_id = {
        int(x["id"]): x for x in categories if "id" in x
    }
    tags = fetch_all(
        "tags",
        {
            "hide_empty": "false",
            "_fields": "id,name,slug,link",
        },
    )
    tag_by_id = {
        int(x["id"]): x for x in tags if "id" in x
    }

    posts = fetch_all(
        "posts",
        {
            "status": "publish",
            "after": "2025-01-01T00:00:00Z",
            "orderby": "date",
            "order": "desc",
            "_fields": (
                "id,link,slug,title,date_gmt,modified_gmt,"
                "categories,tags,featured_media,status"
            ),
        },
    )
    pages = fetch_all(
        "pages",
        {
            "status": "publish",
            "orderby": "modified",
            "order": "desc",
            "_fields": "id,link,slug,title,date_gmt,modified_gmt,status,content.protected",
        },
    )

    if not posts:
        raise SitemapError(
            "WordPress returned zero published posts after 2025-01-01; "
            "refusing to overwrite the live sitemap"
        )

    print(
        f"✅ Full WordPress inventory: {len(posts)} posts, "
        f"{len(pages)} pages, {len(categories)} categories, "
        f"{len(tags)} tags"
    )
    return posts, pages, category_by_id, tag_by_id


def wp_inventory_incremental(
    state: dict[str, object],
) -> tuple[
    list[dict],
    list[dict],
    dict[int, dict],
    dict[int, dict],
]:
    previous_sync = dt(state.get("last_sync"))
    if not previous_sync:
        raise SitemapError("Incremental state has no valid last_sync timestamp")

    since = previous_sync - timedelta(minutes=5)
    since_text = lastmod(since)
    print(f"ℹ️ Incremental WordPress check since {since_text}")

    changed_posts = fetch_all(
        "posts",
        {
            "status": "publish",
            "after": "2025-01-01T00:00:00Z",
            "modified_after": since_text,
            "orderby": "modified",
            "order": "asc",
            "_fields": (
                "id,link,slug,title,date_gmt,modified_gmt,"
                "categories,tags,featured_media,status"
            ),
        },
    )
    # Pages are a small inventory. Refresh all published pages every run
    # so unpublishing, deletion and slug changes cannot leave cached SEO URLs.
    pages = fetch_all(
        "pages",
        {
            "status": "publish",
            "orderby": "modified",
            "order": "desc",
            "_fields": "id,link,slug,title,date_gmt,modified_gmt,status,content.protected",
        },
    )

    categories = cached_terms(state.get("categories"))
    tags = cached_terms(state.get("tags"))

    category_ids = {
        int(category_id)
        for post in changed_posts
        for category_id in (post.get("categories") or [])
    }
    tag_ids = {
        int(tag_id)
        for post in changed_posts
        for tag_id in (post.get("tags") or [])
    }

    missing_categories = category_ids - set(categories)
    # Hydrate canonical term URLs for old cached tags as well as new/changed posts.
    posts = merge_rows(state.get("posts"), changed_posts)
    used_tag_ids = {int(tag_id) for post in posts for tag_id in (post.get("tags") or [])}
    missing_tags = tag_ids | {tag_id for tag_id in used_tag_ids if not tags.get(tag_id, {}).get("link")}
    categories.update(
        fetch_terms_by_ids(
            "categories",
            missing_categories,
            "id,name,slug",
        )
    )
    tags.update(
        fetch_terms_by_ids(
            "tags",
            missing_tags,
            "id,name,slug,link",
        )
    )

    if not posts:
        raise SitemapError(
            "Incremental cache contains zero posts; a full rebuild is required"
        )

    print(
        f"✅ Incremental inventory: {len(changed_posts)} changed posts, "
        f"{len(pages)} current published pages; "
        f"{len(posts)} posts retained in cache"
    )
    return posts, pages, categories, tags


def enrich_post_images(posts: list[dict], categories: dict[int, dict]) -> None:
    """Resolve WordPress featured images once; persist URLs with the cached post rows.

    The public RSS gallery reads Sitemap XML only. It never contacts WordPress.
    """
    missing = {}
    for post in posts:
        if post.get("image_url") and post.get("thumbnail_url") and post.get("mosaic_url"):
            continue
        media_id = int(post.get("featured_media") or 0)
        if media_id:
            missing.setdefault(media_id, []).append(post)

    ids = sorted(missing)
    resolved = 0
    for start in range(0, len(ids), 100):
        media_rows = fetch_all(
            "media",
            {
                "include": ",".join(str(i) for i in ids[start:start + 100]),
                "_fields": "id,source_url,media_type,media_details",
            },
        )
        for media in media_rows:
            media_id = int(media.get("id") or 0)
            url = str(media.get("source_url") or "").strip()
            details = media.get("media_details") or {}
            sizes = details.get("sizes") if isinstance(details, dict) else {}
            sizes = sizes if isinstance(sizes, dict) else {}
            medium = sizes.get("medium") or sizes.get("medium_large") or {}
            thumb = str(medium.get("source_url") or "").strip() if isinstance(medium, dict) else ""
            mini_size = sizes.get("thumbnail") or sizes.get("medium") or {}
            mini = str(mini_size.get("source_url") or "").strip() if isinstance(mini_size, dict) else ""
            if not thumb.startswith("https://"):
                thumb = url
            if not mini.startswith("https://"):
                mini = thumb
            if (
                media_id in missing
                and url.startswith("https://")
                and str(media.get("media_type") or "image") == "image"
            ):
                for post in missing[media_id]:
                    post["image_url"] = url
                    post["thumbnail_url"] = thumb
                    post["mosaic_url"] = mini
                    resolved += 1

    # A Daily may have an in-content image but no featured_media ID.
    # Read the public page only for those exceptional Dailies, never in RSS.
    aliases = CATEGORY_OUTPUTS["archive"]
    fallback_count = 0
    unresolved = []
    for post in posts:
        if post.get("image_url"):
            continue
        category_ids = post.get("categories") or []
        if len(category_ids) != 1:
            continue  # The existing group_posts validation handles this.
        category = categories.get(int(category_ids[0]))
        if not category or category_key(category) not in aliases:
            continue
        url = str(post.get("link") or "")
        try:
            response = html_response(url)
            soup = BeautifulSoup(response.text, "html.parser")
            tag = soup.find("meta", attrs={"property": "og:image"})
            image_url = str(tag.get("content") or "").strip() if tag else ""
            if image_url.startswith("https://"):
                post["image_url"] = image_url
                post["thumbnail_url"] = image_url
                post["mosaic_url"] = image_url
                fallback_count += 1
            else:
                unresolved.append(str(post.get("id")))
        except SitemapError:
            unresolved.append(str(post.get("id")))

    if unresolved:
        print(
            "⚠️ No verified Daily image for WordPress post IDs: "
            + ", ".join(unresolved[:30])
            + (" ..." if len(unresolved) > 30 else "")
        )
    print(
        f"🖼️ Image metadata: {resolved} featured-image references resolved, "
        f"{fallback_count} Daily OG-image fallbacks, "
        f"{len(unresolved)} Dailies unresolved."
    )


def page_inventory(pages: list[dict]) -> dict[str, Item]:
    result: dict[str, Item] = {}
    for page in pages:
        loc = normalize_url(str(page.get("link") or ""))
        if not loc:
            continue
        title = clean_title(page.get("title")) or str(page.get("slug") or "")
        result[loc.rstrip("/")] = Item(
            loc=loc,
            lastmod=lastmod(dt(page.get("modified_gmt"))),
            published=dt(page.get("date_gmt")),
            title=title,
            category="Page",
        )
    return result


def html_response(url: str) -> requests.Response:
    response = HTTP.get(
        url, timeout=TIMEOUT, headers={"Accept": "text/html,*/*"}
    )
    if is_sg_challenge(response):
        raise SitemapError(
            f"SiteGround CAPTCHA reappeared while requesting {url}"
        )
    try:
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SitemapError(f"Failed to fetch {url}: {exc}") from exc
    return response


def html_lastmod(url: str) -> str | None:
    try:
        response = html_response(url)
    except SitemapError:
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    for attrs in (
        {"property": "article:modified_time"},
        {"name": "article:modified_time"},
        {"itemprop": "dateModified"},
    ):
        node = soup.find(attrs=attrs)
        if node and node.get("content"):
            value = lastmod(dt(node.get("content")))
            if value:
                return value
    return None


def page_item(
    label: str,
    url: str,
    pages: dict[str, Item],
    category: str = "Page",
) -> Item:
    loc = normalize_url(url)
    known = pages.get(loc.rstrip("/"))
    if known:
        return Item(
            loc=loc,
            lastmod=known.lastmod,
            published=known.published,
            title=known.title or label,
            category=category,
        )
    return Item(
        loc=loc,
        lastmod=html_lastmod(loc),
        title=label,
        category=category,
    )


def category_key(category: dict) -> str:
    value = str(
        category.get("slug") or category.get("name") or ""
    ).strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", value).strip("-")


def group_posts(
    posts: list[dict],
    categories: dict[int, dict],
    tags: dict[int, dict],
) -> dict[str, list[Item]]:
    aliases = {
        alias: output
        for output, names in CATEGORY_OUTPUTS.items()
        for alias in names
    }
    groups = {name: [] for name in CATEGORY_OUTPUTS}
    skipped: defaultdict[str, int] = defaultdict(int)

    for post in posts:
        ids = post.get("categories") or []
        if len(ids) != 1:
            raise SitemapError(
                f"Post {post.get('id')} has {len(ids)} categories; "
                "exactly one is required"
            )
        category = categories.get(int(ids[0]))
        if not category:
            raise SitemapError(
                f"Post {post.get('id')} references unknown category {ids[0]}"
            )

        key = category_key(category)
        output = aliases.get(key)
        if not output:
            skipped[key or "(unnamed)"] += 1
            continue

        published = dt(post.get("date_gmt"))
        loc = normalize_url(str(post.get("link") or ""))
        title = clean_title(post.get("title"))

        tag_names, tag_urls = [], []
        for tag_id in post.get("tags") or []:
            tag = tags.get(int(tag_id))
            if not tag:
                raise SitemapError(
                    f"Post {post.get('id')} references unknown tag {tag_id}"
                )
            tag_name = clean_title(tag.get("name"))
            if tag_name:
                tag_url = str(tag.get("link") or "").strip()
                parsed_tag = urlparse(tag_url)
                if (parsed_tag.scheme != "https" or parsed_tag.netloc != "zine.trevorion.io"
                        or not parsed_tag.path.startswith("/tag/") or parsed_tag.query
                        or parsed_tag.fragment or any(c.isspace() for c in tag_url)):
                    raise SitemapError(f"Missing or invalid canonical WordPress tag URL for tag {tag_id}: {tag_url}")
                tag_names.append(tag_name)
                tag_urls.append(tag_url)

        if not published or not loc or not title:
            raise SitemapError(
                f"Post {post.get('id')} is missing its canonical URL, "
                "publication date, or title"
            )

        if published.date() >= START_DATE:
            groups[output].append(
                Item(
                    loc=loc,
                    lastmod=lastmod(dt(post.get("modified_gmt"))),
                    published=published,
                    title=title,
                    category=CATEGORY_LABELS[output],
                    tags=tuple(tag_names),
                    tag_urls=tuple(tag_urls),
                    image=str(post.get("image_url") or "") or None,
                    thumbnail=str(post.get("thumbnail_url") or "") or None,
                    mosaic=str(post.get("mosaic_url") or "") or None,
                )
            )

    if skipped:
        print(
            "ℹ️ Categories outside the supplied sitemap structure were omitted: "
            + ", ".join(
                f"{k}={v}" for k, v in sorted(skipped.items())
            )
        )

    for values in groups.values():
        values.sort(
            key=lambda x: x.published
            or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
    return groups


def scrape_owned_links(url: str) -> list[tuple[str, str]]:
    response = html_response(url)
    soup = BeautifulSoup(response.text, "html.parser")
    result = []
    for anchor in soup.find_all("a", href=True):
        loc = normalize_url(anchor.get("href", ""), url)
        if (
            not loc
            or urlparse(loc).netloc.lower() not in OWNED_HOSTS
            or urlparse(loc).path.startswith("/tag/")
        ):
            continue
        text = re.sub(
            r"\s+", " ", anchor.get_text(" ", strip=True)
        ).strip()
        result.append((text, loc))
    return result


def named_sections(
    url: str,
    sections: dict[str, tuple[str, ...]],
    label_only: tuple[str, ...] = (),
) -> list[Item]:
    links = scrape_owned_links(url)
    result, used = [], set()

    for label, terms in sections.items():
        candidates = []
        for text, loc in links:
            t, u = text.casefold(), unquote(loc).casefold()
            score = sum(
                (
                    100
                    if term.casefold() == t
                    else 40
                    if term.casefold() in t
                    else 0
                )
                + (
                    25
                    if f"/{term.casefold().replace(' ', '-')}/" in u
                    else 0
                )
                for term in terms
            )
            if score:
                candidates.append((score, len(loc), loc))

        if not candidates:
            raise SitemapError(
                f"Could not resolve '{label}' from {url}; refusing to guess"
            )

        loc = sorted(
            candidates, key=lambda x: (-x[0], x[1], x[2])
        )[0][2]
        if loc not in used:
            used.add(loc)
            result.append(
                Item(loc=loc, title=label, category="Page")
            )

    for label in label_only:
        result.append(Item(loc="", title=label, category="Section"))

    return result


def webpage_items() -> list[Item]:
    found, seen = [], set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto(
                WEB_HOME, wait_until="networkidle", timeout=90000
            )
            page.wait_for_timeout(1000)

            for anchor in page.locator("a").all():
                href = anchor.get_attribute("href")
                if not href:
                    continue
                loc = normalize_url(href, WEB_HOME)
                if (
                    not loc
                    or urlparse(loc).netloc.lower() not in OWNED_HOSTS
                ):
                    continue
                if (
                    urlparse(loc).path.startswith("/tag/")
                    or re.search(
                        r"\.(?:png|jpe?g|gif|webp|svg|avif)$",
                        loc,
                        re.I,
                    )
                ):
                    continue

                if loc.rstrip("/") in {
                    WEB_ROOT.rstrip("/"),
                    WEB_HOME.rstrip("/"),
                }:
                    loc = WEB_HOME

                if loc not in seen:
                    seen.add(loc)
                    title = re.sub(
                        r"\s+", " ", anchor.inner_text().strip()
                    ) or loc
                    found.append(
                        Item(
                            loc=loc,
                            title=title,
                            category="Webpage",
                        )
                    )

            for required, title in (
                (WEB_HOME, "Home"),
                (WEB_CONTACT, "Contact"),
            ):
                if required not in seen:
                    seen.add(required)
                    found.append(
                        Item(
                            loc=required,
                            title=title,
                            category="Webpage",
                        )
                    )

            output = []
            for item in found:
                lm = None
                if item.loc.startswith(WEB_ROOT):
                    try:
                        page.goto(
                            item.loc,
                            wait_until="networkidle",
                            timeout=90000,
                        )
                        page.wait_for_timeout(400)
                        node = page.locator(
                            "[data-last-updated-at-time]"
                        ).first
                        raw = (
                            node.get_attribute(
                                "data-last-updated-at-time"
                            )
                            if node.count()
                            else None
                        )
                        if raw and raw.isdigit():
                            lm = lastmod(
                                datetime.fromtimestamp(
                                    int(raw) / 1000, tz=UTC
                                )
                            )
                    except Exception as exc:
                        print(
                            f"⚠️ No Google Sites lastmod for "
                            f"{item.loc}: {exc}"
                        )

                output.append(
                    Item(
                        loc=item.loc,
                        lastmod=lm,
                        title=item.title,
                        category=item.category,
                    )
                )

            return output
        finally:
            browser.close()


def explore_items(posts: list[dict]) -> list[Item]:
    weeks: dict[tuple[int, int], datetime] = {}

    for post in posts:
        published = dt(post.get("date_gmt"))
        modified = dt(post.get("modified_gmt")) or published
        if not published or published.date() < START_DATE:
            continue
        iso = published.isocalendar()
        key = (iso.year, iso.week)
        if modified and (
            key not in weeks or modified > weeks[key]
        ):
            weeks[key] = modified

    result = []
    for (year, week), modified in sorted(
        weeks.items(), reverse=True
    ):
        result.append(
            Item(
                loc=(
                    f"{ZINE_ROOT}/explore/"
                    f"?digest={year}-W{week:02d}&dpage=1"
                ),
                lastmod=lastmod(modified),
                title=f"Week {week:02d}",
                category="Explore",
                period=f"{year}-W{week:02d}",
            )
        )
    return result


def meta(root: ET.Element, name: str, value: str | None) -> None:
    if value:
        ET.SubElement(root, f"{{{META_NS}}}{name}").text = value


def add_url(root: ET.Element, item: Item) -> None:
    node = ET.SubElement(root, "url")
    ET.SubElement(node, "loc").text = item.loc

    if item.lastmod:
        ET.SubElement(node, "lastmod").text = item.lastmod

    meta(node, "title", item.title)
    if item.published:
        meta(node, "published", lastmod(item.published))
    meta(node, "category", item.category)
    meta(node, "period", item.period)
    if item.tags is not None:
        meta(
            node,
            "tags",
            json.dumps(list(item.tags), ensure_ascii=False),
        )
    if item.image:
        meta(node, "og_image", item.image)
        meta(node, "thumbnail_image", item.thumbnail or item.image)
        meta(node, "mosaic_image", item.mosaic or item.thumbnail or item.image)
        image_node = ET.SubElement(node, f"{{{IMAGE_NS}}}image")
        ET.SubElement(image_node, f"{{{IMAGE_NS}}}loc").text = item.image


def write_urlset(
    path: str,
    items: list[Item],
    comments: bool = False,
) -> None:
    root = ET.Element(
        "urlset",
        xmlns="http://www.sitemaps.org/schemas/sitemap/0.9",
    )

    for item in items:
        if comments and item.title:
            root.append(ET.Comment(item.title))
        if item.loc:
            add_url(root, item)

    target = ROOT / path
    changed = write_xml_if_changed(target, root)

    count = sum(1 for item in items if item.loc)
    status = "updated" if changed else "unchanged"
    print(f"✅ {path}: {count} URLs ({status})")


def public_page_inventory(pages: list[dict]) -> dict[str, Item]:
    """Current published canonical pages shared by human and SEO outputs."""
    # Exclude private administrator-testing and non-content utility routes.
    excluded = {"soulmate", "search", "wp-admin", "wp-login.php"}
    eligible = []
    for page in pages:
        if page.get("status") != "publish":
            continue
        if (page.get("content") or {}).get("protected"):
            continue
        loc = normalize_url(str(page.get("link") or ""))
        parsed = urlparse(loc)
        if parsed.scheme != "https" or parsed.netloc != "zine.trevorion.io":
            continue
        if parsed.query or parsed.fragment:
            continue
        segments = parsed.path.strip("/").lower().split("/")
        if any(segment in excluded for segment in segments):
            continue
        eligible.append(page)
    return page_inventory(eligible)


def write_google_sitemap(groups: dict[str, list[Item]], pages: list[dict]) -> None:
    """Flat, Zine-only search sitemap; preserve the rich hierarchical outputs."""
    entries: dict[str, Item] = {}
    for items in groups.values():
        for item in items:
            entries[item.loc] = item
    for page in public_page_inventory(pages).values():
        entries.setdefault(page.loc, page)
    ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
    root = ET.Element("urlset", xmlns=ns)
    if not entries or not any(groups.values()) or len(entries) > 50000:
        raise SitemapError("Invalid SEO sitemap inventory size")
    for loc, item in sorted(entries.items()):
        parsed = urlparse(loc)
        if (parsed.scheme != "https" or parsed.netloc != "zine.trevorion.io"
                or parsed.query or parsed.fragment):
            raise SitemapError(f"Noncanonical SEO sitemap URL: {loc}")
        node = ET.SubElement(root, "url")
        ET.SubElement(node, "loc").text = loc
        if item.lastmod and dt(item.lastmod):
            ET.SubElement(node, "lastmod").text = item.lastmod
        if item.image and item.image.startswith("https://"):
            image_node = ET.SubElement(node, f"{{{IMAGE_NS}}}image")
            ET.SubElement(image_node, f"{{{IMAGE_NS}}}loc").text = item.image
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    parsed_root = ET.fromstring(data)
    if (len(data) > 52428800 or parsed_root.tag != f"{{{ns}}}urlset"
            or len(parsed_root.findall(f"{{{ns}}}url")) != len(entries)):
        raise SitemapError("SEO sitemap validation failed")
    write_xml_if_changed(ROOT / "google.xml", root)
    print(f"SEO google.xml: {len(entries)} unique Zine URLs")


def write_explore(path: str, items: list[Item]) -> None:
    root = ET.Element(
        "urlset",
        xmlns="http://www.sitemaps.org/schemas/sitemap/0.9",
    )
    current_year = None

    for item in items:
        year = item.period.split("-W", 1)[0] if item.period else ""
        if year and year != current_year:
            current_year = year
            root.append(ET.Comment(year))
        add_url(root, item)

    target = ROOT / path
    changed = write_xml_if_changed(target, root)
    status = "updated" if changed else "unchanged"
    print(
        f"✅ {path}: {len(items)} weekly report URLs ({status})"
    )


def max_lastmod(items: list[Item]) -> str | None:
    values = [item.lastmod for item in items if item.lastmod]
    return max(values) if values else None


def add_sitemap_ref(
    root: ET.Element,
    path: str,
    lm: str | None = None,
    title: str | None = None,
    section: str | None = None,
) -> None:
    node = ET.SubElement(root, "sitemap")
    ET.SubElement(node, "loc").text = f"{SITEMAP_HOST}/{path}"
    if lm:
        ET.SubElement(node, "lastmod").text = lm
    meta(node, "title", title)
    meta(node, "section", section)


def write_monthly_section(
    section: str,
    items: list[Item],
) -> list[str]:
    by_month: dict[tuple[int, int], list[Item]] = defaultdict(list)
    for item in items:
        if not item.published:
            raise SitemapError(
                f"{section} item {item.loc} has no publication date"
            )
        by_month[
            (item.published.year, item.published.month)
        ].append(item)

    generated: list[str] = []
    index_root = ET.Element(
        "sitemapindex",
        xmlns="http://www.sitemaps.org/schemas/sitemap/0.9",
    )
    current_year = None

    for (year, month), month_items in sorted(
        by_month.items(), reverse=True
    ):
        if year != current_year:
            current_year = year
            index_root.append(ET.Comment(str(year)))

        child = f"zine/{section}/{year}-{month:02d}.xml"
        write_urlset(child, month_items)
        generated.append(child)

        add_sitemap_ref(
            index_root,
            child,
            max_lastmod(month_items),
            f"{calendar.month_name[month]} {year}",
            CATEGORY_LABELS[section],
        )

    target = ROOT / f"zine/{section}.xml"
    changed = write_xml_if_changed(target, index_root)
    status = "updated" if changed else "unchanged"
    print(
        f"✅ zine/{section}.xml: "
        f"{len(by_month)} monthly child sitemaps ({status})"
    )
    return generated


def child_lastmod(path: Path) -> str | None:
    tree = ET.parse(path)
    values = [
        str(node.text)
        for node in tree.getroot().iter()
        if node.tag == "{http://www.sitemaps.org/schemas/sitemap/0.9}lastmod"
        and node.text
    ]
    return max(values) if values else None


def write_index() -> None:
    root = ET.Element(
        "sitemapindex",
        xmlns="http://www.sitemaps.org/schemas/sitemap/0.9",
    )
    section = None

    for output in TOP_LEVEL_OUTPUTS:
        next_section = output.split("/", 1)[0]
        if next_section != section:
            section = next_section
            root.append(ET.Comment(section))

        title = Path(output).stem.replace("-", " ").title()
        add_sitemap_ref(
            root,
            output,
            child_lastmod(ROOT / output),
            title,
            next_section,
        )

    ET.indent(root, space="  ")
    content = ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=True,
    )
    write_text_if_changed(ROOT / "index.xml", content)
    write_text_if_changed(ROOT / "sitemap.xml", content)


def ui_title(item: Item) -> str:
    value = (item.title or item.loc).strip()

    if re.match(r"^https?://", value, re.I):
        parsed = urlparse(value)
        path = unquote(parsed.path).strip("/")
        if path:
            label = path.rsplit("/", 1)[-1]
            return label.replace("-", " ").replace("_", " ").title()
        if parsed.netloc.lower() in OWNED_HOSTS:
            return "Home"
        return parsed.netloc

    if value.casefold() == "trevorion.io":
        return "Trevorion.io"

    if item.category in {"Page", "Webpage", "Section"} and value.islower():
        return value.title()

    return value


def item_link_html(item: Item, show_meta: bool = True) -> str:
    title = html.escape(ui_title(item))
    loc = html.escape(item.loc, quote=True) if item.loc else ""
    link = f'<a href="{loc}">{title}</a>' if item.loc else f'<span class="label">{title}</span>'

    if not show_meta:
        return link

    details = []
    if item.published:
        stamp = lastmod(item.published) or ""
        details.append(
            f'<time datetime="{html.escape(stamp, quote=True)}">'
            f'Published {html.escape(item.published.strftime("%d %b %Y %H:%M UTC"))}'
            f"</time>"
        )
    if item.lastmod:
        details.append(
            f'<time datetime="{html.escape(item.lastmod, quote=True)}">'
            f'Updated {html.escape(item.lastmod.replace("T", " ").replace("Z", " UTC"))}'
            f"</time>"
        )
    if item.category:
        details.append(html.escape(item.category))

    if details:
        link += f'<span class="meta">{" · ".join(details)}</span>'

    if item.tags:
        tag_links = []
        if not item.tag_urls or len(item.tags) != len(item.tag_urls):
            raise SitemapError(f"Missing canonical tag URLs for {item.loc}")
        for tag, canonical_tag_url in zip(item.tags, item.tag_urls):
            clean_tag = tag.lstrip("#")
            tag_url = html.escape(canonical_tag_url, quote=True)
            tag_links.append(
                f'<a href="{tag_url}">#{html.escape(clean_tag)}</a>'
            )
        link += f'<span class="tags">{" ".join(tag_links)}</span>'

    return link


def item_html(item: Item, show_meta: bool = True) -> str:
    return f"<li>{item_link_html(item, show_meta)}</li>"


def details_branch(
    item: Item,
    children_html: str,
    css_class: str = "branch",
) -> str:
    return (
        f'<li class="{css_class}"><details>'
        f"<summary>{item_link_html(item)}</summary>"
        f"{children_html}"
        "</details></li>"
    )


def explore_tree_html(items: list[Item]) -> str:
    years: dict[str, list[Item]] = defaultdict(list)
    for item in items:
        if item.period:
            years[item.period.split("-W", 1)[0]].append(item)

    parts = ['<ul class="tree nested">']
    for year in sorted(years, reverse=True):
        parts.append(
            f'<li class="branch"><details><summary>{html.escape(year)}</summary><ul>'
        )
        for item in years[year]:
            parts.append(item_html(item))
        parts.append("</ul></details></li>")
    parts.append("</ul>")
    return "".join(parts)


def monthly_tree_html(items: list[Item]) -> str:
    years: dict[int, dict[int, list[Item]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for item in items:
        if item.published:
            years[item.published.year][item.published.month].append(item)

    if not years:
        return '<p class="label nested-empty">No entries.</p>'

    parts = ['<ul class="tree nested">']
    for year in sorted(years, reverse=True):
        parts.append(
            f'<li class="branch"><details><summary>{year}</summary><ul>'
        )
        for month in sorted(years[year], reverse=True):
            month_items = years[year][month]
            parts.append(
                '<li class="branch"><details>'
                f'<summary>{calendar.month_name[month]} '
                f'<span class="count">({len(month_items)})</span></summary><ul>'
            )
            for item in month_items:
                parts.append(item_html(item))
            parts.append("</ul></details></li>")
        parts.append("</ul></details></li>")
    parts.append("</ul>")
    return "".join(parts)


def page_tree_html(items: list[Item]) -> str:
    return '<ul class="tree nested">' + "".join(
        item_html(item) for item in items
    ) + "</ul>"


def zine_home_map(items: list[Item]) -> dict[str, Item]:
    result = {}
    for item in items:
        path = urlparse(item.loc).path.rstrip("/") or "/"
        result[path] = item
    return result


def write_html_ui(
    web: list[Item],
    home: list[Item],
    profile: list[Item],
    explore: list[Item],
    groups: dict[str, list[Item]],
    about: list[Item],
) -> None:
    # Sister-site links are displayed beside their related Zine navigation
    # entries, while their XML inventory remains in www/webpage.xml.
    placements = {
        "/contact": "https://rss.trevorion.io/",
        "/community": "https://animeai.trevorion.io/",
    }
    home_paths = {urlparse(item.loc).path.rstrip("/") for item in home}
    linked_sites = {item.loc: item for item in web}
    relocated = {
        url for path, url in placements.items()
        if path in home_paths and url in linked_sites
    }
    web_items = [
        item
        for item in web
        if urlparse(item.loc).netloc.lower() != "zine.trevorion.io"
        and item.loc not in relocated
    ]

    # These are actual client-side tabs in Zine Members account-tabs.js,
    # not independent indexable URLs. Never put fragment links in google.xml.
    account_tabs = [
        Item(loc=f"{ZINE_ROOT}/account/#zs-tab-{key}", title=title)
        for key, title in (
            ("tarot", "Tarot"),
            ("horoscope", "Horoscope"),
            ("profile", "Profile"),
            ("credentials", "Credentials"),
            ("avatars", "Avatars"),
        )
    ]
    branches = {
        "/account": lambda: page_tree_html(account_tabs),
        "/profile": lambda: page_tree_html(profile),
        "/explore": lambda: explore_tree_html(explore),
        "/news": lambda: monthly_tree_html(groups["news"]),
        "/articles": lambda: monthly_tree_html(groups["articles"]),
        "/archive": lambda: monthly_tree_html(groups["archive"]),
        "/comics": lambda: monthly_tree_html(groups["comics"]),
        "/shop": lambda: monthly_tree_html(groups["shop"]),
        "/about": lambda: page_tree_html(about),
    }
    zine_rows = []
    for item in home:
        path = urlparse(item.loc).path.rstrip("/") or "/"
        branch = branches.get(path)
        if path == "/account" and branch:
            zine_rows.append(details_branch(item, branch(), css_class="branch account-branch"))
        else:
            zine_rows.append(details_branch(item, branch()) if branch else item_html(item))
        related_url = placements.get(path)
        if related_url in relocated:
            zine_rows.append(item_html(linked_sites[related_url]))

    body = (
        '<details class="group" open>'
        '<summary class="group-title">Trevorion</summary>'
        '<ul class="tree">'
        + "".join(item_html(item) for item in web_items)
        + "</ul></details>"
        '<details class="group">'
        '<summary class="group-title">Zine</summary>'
        '<ul class="tree">'
        + "".join(zine_rows)
        + "</ul></details>"
    )

    document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Trevorion Sitemap</title>
  <link rel="icon" type="image/png" sizes="32x32" href="/favicon.png?v=1">
  <meta name="description" content="Trevorion human-readable sitemap.">
  <style>
    :root{{color-scheme:dark;--bg:#0d0f12;--panel:#151920;--line:#2b313b;--text:#eef2f7;--muted:#9ba6b2;--link:#8ec5ff}}
    *{{box-sizing:border-box}}
    body{{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
    main{{width:min(1180px,calc(100% - 32px));margin:42px auto 64px}}
    h1{{margin:0 0 6px;font-size:clamp(2rem,5vw,3rem)}}
    .intro{{margin:0 0 10px;color:var(--muted)}}
    .master{{display:inline-block;margin:0 0 28px}}
    .group{{margin:0 0 18px;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px}}
    .group-title{{font-size:1.25rem;font-weight:700}}
    details{{padding:6px 0}}
    details details{{margin-left:16px}}
    summary{{cursor:pointer;font-weight:650}}
    summary a{{position:relative;z-index:1}}
    .tree{{margin:8px 0 4px;padding-left:22px}}
    .tree.nested{{margin-top:6px}}
    .tree li{{margin:8px 0;overflow-wrap:anywhere}}
    .branch{{list-style:none;margin-left:-18px}}
    .tree > li.account-branch{{margin-left:-18px}}
    .tree > li.account-branch > details{{margin-left:0}}
    a{{color:var(--link);text-decoration:none}}
    a:hover{{text-decoration:underline}}
    .meta{{display:block;color:var(--muted);font-size:.84rem;margin-top:1px;font-weight:400}}
    .tags{{display:block;font-size:.84rem;margin-top:2px;font-weight:400}}
    .tags a{{margin-right:8px}}
    .label,.count{{color:var(--muted)}}
    .nested-empty{{margin-left:22px}}
    footer{{margin-top:28px;color:var(--muted);font-size:.9rem}}
  </style>
</head>
<body>
<main>
  <h1>Trevorion Sitemap</h1>
  <p class="intro">Human-readable sitemap for Trevorion and the Zine.</p>
  <a class="master" href="/index.xml">Master XML sitemap index</a>
  {body}
  <footer>Trevorion sitemap hub</footer>
</main>
</body>
</html>
"""
    changed = write_text_if_changed(ROOT / "index.html", document)
    status = "updated" if changed else "unchanged"
    print(
        f"✅ index.html: nested human-facing sitemap UI generated "
        f"({status})"
    )


def cleanup_monthly_children(paths: list[str]) -> None:
    expected = {str(ROOT / path) for path in paths}
    for section in MONTHLY_SECTIONS:
        directory = ROOT / "zine" / section
        if not directory.exists():
            continue
        for path in directory.glob("*.xml"):
            if str(path) not in expected:
                path.unlink()
                print(f"🗑️ Removed stale sitemap {path.relative_to(ROOT)}")


def validate(paths: list[str]) -> None:
    sitemap_ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
    meta_title = f"{{{META_NS}}}title"
    meta_published = f"{{{META_NS}}}published"
    meta_category = f"{{{META_NS}}}category"
    meta_tags = f"{{{META_NS}}}tags"

    all_paths = ["index.xml", "sitemap.xml", "google.xml", *TOP_LEVEL_OUTPUTS, *paths]
    if len(all_paths) != len(set(all_paths)):
        raise SitemapError("Generated sitemap path list contains duplicates")

    for rel in all_paths:
        path = ROOT / rel
        if not path.exists() or not path.stat().st_size:
            raise SitemapError(f"Missing {rel}")

        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise SitemapError(f"Invalid XML in {rel}: {exc}") from exc

        local = root.tag.rsplit("}", 1)[-1]
        if local == "sitemapindex":
            nodes = root.findall(f"{{{sitemap_ns}}}sitemap")
            locs = [
                (node.findtext(f"{{{sitemap_ns}}}loc") or "").strip()
                for node in nodes
            ]
        elif local == "urlset":
            nodes = root.findall(f"{{{sitemap_ns}}}url")
            locs = [
                (node.findtext(f"{{{sitemap_ns}}}loc") or "").strip()
                for node in nodes
            ]
        else:
            raise SitemapError(f"Unexpected root element in {rel}: {local}")

        if len(locs) != len(set(locs)):
            raise SitemapError(f"Duplicate URL inside {rel}")
        if any(not loc.startswith("https://") for loc in locs):
            raise SitemapError(f"Non-HTTPS URL inside {rel}")

        if rel.startswith("zine/") and re.search(
            r"/(?:news|articles|archive|comics|shop)/\d{4}-\d{2}\.xml$",
            rel,
        ):
            for node in nodes:
                if (
                    node.find(meta_title) is None
                    or node.find(meta_published) is None
                    or node.find(meta_category) is None
                    or node.find(meta_tags) is None
                ):
                    raise SitemapError(
                        f"Missing publication metadata inside {rel}"
                    )

    if (ROOT / "sitemap.xml").read_text(encoding="utf-8") != (ROOT / "index.xml").read_text(encoding="utf-8"):
        raise SitemapError("Legacy sitemap.xml is not identical to index.xml")

    master = ET.parse(ROOT / "index.xml").getroot()
    master_count = len(
        master.findall(f"{{{sitemap_ns}}}sitemap")
    )
    if master_count != len(TOP_LEVEL_OUTPUTS):
        raise SitemapError(
            f"Master index has {master_count} child sitemaps; "
            f"expected {len(TOP_LEVEL_OUTPUTS)}"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--full",
        action="store_true",
        help="Ignore the incremental cache and rebuild the complete inventory.",
    )
    args = parser.parse_args()

    started = time.monotonic()
    sync_started = datetime.now(UTC)

    try:
        establish_siteground_clearance()

        state = load_state()
        full = args.full or state is None

        if full:
            if state is None and not args.full:
                print("ℹ️ No incremental state found; performing initial full rebuild.")
            else:
                print("ℹ️ Performing full reconciliation rebuild.")
            posts, pages, categories, tags = wp_inventory_full()
            web = webpage_items()
            profile_raw = named_sections(
                f"{ZINE_ROOT}/profile/",
                PROFILE_SECTIONS,
                PROFILE_LABEL_ONLY_SECTIONS,
            )
            about_raw = named_sections(
                f"{ZINE_ROOT}/about/",
                ABOUT_SECTIONS,
                ABOUT_LABEL_ONLY_SECTIONS,
            )
        else:
            posts, pages, categories, tags = wp_inventory_incremental(state)
            web = [
                item_from_state(item)
                for item in state.get("web", [])
                if isinstance(item, dict)
            ]
            profile_raw = [
                item_from_state(item)
                for item in state.get("profile_raw", [])
                if isinstance(item, dict)
            ]
            about_raw = [
                item_from_state(item)
                for item in state.get("about_raw", [])
                if isinstance(item, dict)
            ]
            if not web or not profile_raw:
                raise SitemapError(
                    "Incremental state is missing cached navigation; "
                    "run once with --full"
                )

        # Reconcile the public site registry on both full and incremental runs.
        # Remove previous registry entries first so their titles and order stay canonical.
        registered_urls = {url.rstrip("/") for _, url in PUBLIC_SITE_LINKS}
        web = [item for item in web if item.loc.rstrip("/") not in registered_urls]
        web.extend(
            Item(loc=url, title=title, category="Webpage")
            for title, url in PUBLIC_SITE_LINKS
        )

        enrich_post_images(posts, categories)
        page_map = page_inventory(pages)
        groups = group_posts(posts, categories, tags)

        public_pages = public_page_inventory(pages)
        # Keep the familiar navigation order; append newly published pages.
        # The preferred order is not an inclusion allowlist.
        ordered_paths = [url.rstrip("/") for _, url in HOME_URLS]
        home = [public_pages[key] for key in ordered_paths if key in public_pages]
        footer_paths = [f"{ZINE_ROOT}/sitemap", f"{ZINE_ROOT}/copyright-usage-policy"]
        home.extend(sorted(
            (item for key, item in public_pages.items()
             if key not in ordered_paths and key not in footer_paths),
            key=lambda item: ((item.title or "").casefold(), item.loc),
        ))
        home.extend(public_pages[key] for key in footer_paths if key in public_pages)

        profile = [
            (
                page_item(
                    item.title or "",
                    item.loc,
                    page_map,
                )
                if item.loc
                else item
            )
            for item in profile_raw
        ]

        explore = explore_items(posts)

        about = [
            page_item(label, url, page_map)
            for label, url in ABOUT_FIXED_SECTIONS
        ]
        about.extend(
            item
            if not item.loc
            else page_item(
                item.title or "",
                item.loc,
                page_map,
            )
            for item in about_raw
        )

        write_urlset("www/webpage.xml", web, comments=True)
        write_urlset("zine/home.xml", home, comments=True)
        write_urlset("zine/profile.xml", profile, comments=True)
        write_explore("zine/explore.xml", explore)

        generated_children: list[str] = []
        for section in MONTHLY_SECTIONS:
            generated_children.extend(
                write_monthly_section(section, groups[section])
            )

        cleanup_monthly_children(generated_children)
        write_urlset("zine/about.xml", about, comments=True)
        write_index()
        write_html_ui(
            web,
            home,
            profile,
            explore,
            groups,
            about,
        )
        write_google_sitemap(groups, pages)
        validate(generated_children)

        save_state(
            sync_started,
            posts,
            pages,
            categories,
            tags,
            web,
            profile_raw,
            about_raw,
        )

        mode = "full" if full else "incremental"
        print(
            f"✅ {mode.capitalize()} sitemap update complete in "
            f"{time.monotonic() - started:.1f}s"
        )
        return 0

    except SitemapError as exc:
        print(
            f"❌ Sitemap generation aborted: {exc}",
            file=sys.stderr,
        )
        print(
            "No generated changes will be committed; "
            "the previous live sitemap remains intact.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
