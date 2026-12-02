"""Create a media-partner announcement page in Notion. Optional: needs token + parent."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from materials import notion_children, page_title

VERSION = "2022-06-28"
# create-page "position" (insert after a block) needs the newer API version
POSITION_VERSION = "2026-03-11"
ICON = "💌"
# Sections of the parent page (plain text lines). Media partners go to the first one;
# speaker-partners go to the speakers block. Override with section=... in the kit call.
SECTION_DEFAULT = "Tim"
SECTION_SPEAKER = "Masha/Tim"
MISSING = (
    "Нет Notion. Создай Internal integration на notion.so/my-integrations, "
    "открой родительскую страницу → ••• → Connections → добавь интеграцию, "
    "в Render → Environment: NOTION_TOKEN и NOTION_PARENT_PAGE_ID."
)


def configured() -> bool:
    return bool(
        os.environ.get("NOTION_TOKEN", "").strip()
        and os.environ.get("NOTION_PARENT_PAGE_ID", "").strip()
    )


def is_notion_url(url: str) -> bool:
    host = (url or "").lower()
    return "notion.so" in host or "notion.site" in host or "notion.com" in host


def _page_id(url: str) -> str:
    compact = re.sub(r"[^0-9a-fA-F]", "", (url or "").split("?", 1)[0])
    if len(compact) < 32:
        raise ValueError("в ссылке нет id страницы Notion")
    return _uuid(compact[-32:])


def _api(method: str, path: str, payload: dict | None = None) -> dict:
    if not configured():
        raise RuntimeError(MISSING)
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://api.notion.com/v1/" + path.lstrip("/"),
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + os.environ["NOTION_TOKEN"].strip(),
            "Notion-Version": VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:800]
        raise RuntimeError(f"Notion {e.code}: {detail}") from e


def _uuid(raw: str) -> str:
    h = re.sub(r"[^0-9a-fA-F]", "", raw)
    if len(h) != 32:
        raise ValueError("NOTION_PARENT_PAGE_ID должен быть id страницы Notion (32 hex)")
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _children(page_id: str) -> list[dict]:
    out: list[dict] = []
    cursor = ""
    while True:
        path = f"blocks/{page_id}/children?page_size=100"
        if cursor:
            path += "&start_cursor=" + urllib.parse.quote(cursor)
        body = _api("GET", path)
        out.extend(body.get("results") or [])
        if not body.get("has_more"):
            break
        cursor = body.get("next_cursor") or ""
        if not cursor:
            break
    return out


def _block_text(block: dict) -> str:
    t = block.get("type") or ""
    rich = (block.get(t) or {}).get("rich_text") or []
    return "".join(r.get("plain_text") or "" for r in rich).strip()


def section_anchor(parent: str, section: str) -> str:
    """Id of the block to insert after: the last page in the named section
    (or the section's own header line if it has no pages yet). "" if not found."""
    want = (section or "").strip().lower()
    if not want:
        return ""
    anchor = ""
    inside = False
    for b in _children(parent):
        t = b.get("type")
        if t == "child_page":
            if inside:
                anchor = b["id"]
            continue
        text = _block_text(b)
        if inside and text:
            break  # next section header
        if text.lower() == want:
            inside = True
            anchor = b["id"]
    return anchor


def create_mp_page(
    *,
    company: str,
    section: str = "",
    track_url: str,
    promo: str,
    poster_url: str,
    poster_square_url: str = "",
    poster_banner_url: str = "",
    first_name: str = "",
    posting_dates: str = "",
    first_post_date: str = "",
    confirmed: bool = True,
    is_speaker: bool = False,
    speaker_name: str = "",
    speaker_role: str = "",
    speaker_topic: str = "",
    **extra,
) -> str:
    if not configured():
        raise RuntimeError(MISSING)
    parent = _uuid(os.environ["NOTION_PARENT_PAGE_ID"])
    payload = {
        "parent": {"page_id": parent},
        "icon": {"type": "emoji", "emoji": ICON},
        "properties": {
            "title": {
                "title": [{"type": "text", "text": {"content": page_title(company)}}]
            }
        },
        "children": notion_children(
            company=company,
            track_url=track_url,
            promo=promo,
            poster_url=poster_url,
            poster_square_url=poster_square_url,
            poster_banner_url=poster_banner_url,
            first_name=first_name,
            posting_dates=posting_dates,
            first_post_date=first_post_date,
            confirmed=confirmed,
            is_speaker=is_speaker,
            speaker_name=speaker_name,
            speaker_role=speaker_role,
            speaker_topic=speaker_topic,
            **extra,
        ),
    }
    # No cover image on kit pages (Tim: never add one).
    if not section:
        section = SECTION_SPEAKER if is_speaker else SECTION_DEFAULT
    anchor = ""
    try:
        anchor = section_anchor(parent, section)
    except Exception:
        anchor = ""

    def _post(version: str, body: dict) -> dict:
        req = urllib.request.Request(
            "https://api.notion.com/v1/pages",
            data=json.dumps(body).encode(),
            method="POST",
            headers={
                "Authorization": "Bearer " + os.environ["NOTION_TOKEN"].strip(),
                "Notion-Version": version,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:800]
            raise RuntimeError(f"Notion {e.code}: {detail}") from e

    body = None
    if anchor:
        try:
            body = _post(POSITION_VERSION, dict(payload, position={"type": "after_block", "after_block": {"id": anchor}}))
        except Exception:
            body = None
    if body is None:
        body = _post(VERSION, payload)
    url = body.get("url") or ""
    if not url:
        raise RuntimeError("Notion не вернул url страницы")
    try:
        link_nav(body.get("id") or _page_id(url))
    except Exception:
        pass
    return url


def replace_mp_page(url: str, **kwargs) -> str:
    """Replace the body of an existing kit page. The link stays."""
    page_id = _page_id(url)
    cursor = ""
    ids: list[str] = []
    while True:
        path = f"blocks/{page_id}/children?page_size=100"
        if cursor:
            path += "&start_cursor=" + urllib.parse.quote(cursor)
        body = _api("GET", path)
        for block in body.get("results") or []:
            bid = block.get("id")
            if bid:
                ids.append(bid)
        if not body.get("has_more"):
            break
        cursor = body.get("next_cursor") or ""
        if not cursor:
            break
    for bid in ids:
        _api("DELETE", f"blocks/{bid}")
    kids = notion_children(**kwargs)
    for i in range(0, len(kids), 100):
        chunk = kids[i:i + 100]
        if chunk:
            _api("PATCH", f"blocks/{page_id}/children", {"children": chunk})
    try:
        link_nav(page_id)
    except Exception:
        pass
    return url


def link_nav(page_id: str) -> None:
    """Point the big jump links at the top of an investor+founder page to their H1 sections."""
    from materials import NAV_FOUNDERS, NAV_INVESTORS, SEC_FOUNDERS, SEC_INVESTORS

    blocks = _children(page_id)
    heads = {}
    navs = {}
    for b in blocks:
        t = b.get("type")
        txt = _block_text(b)
        if t == "heading_1" and txt in (SEC_FOUNDERS, SEC_INVESTORS):
            heads[txt] = b["id"]
        if t == "heading_2" and txt in (NAV_FOUNDERS, NAV_INVESTORS):
            navs[txt] = b["id"]
    pid = page_id.replace("-", "")
    for nav, sec in ((NAV_FOUNDERS, SEC_FOUNDERS), (NAV_INVESTORS, SEC_INVESTORS)):
        if nav in navs and sec in heads:
            site = os.environ.get("NOTION_SITE", "inniches.notion.site").strip()
            href = f"https://{site}/{pid}#{heads[sec].replace('-', '')}"
            _api("PATCH", f"blocks/{navs[nav]}", {"heading_2": {"rich_text": [
                {"type": "text", "text": {"content": nav, "link": {"url": href}}}
            ]}})


def swap_poster_images(url: str, new_urls: dict) -> dict:
    """Replace the three founder poster images at the top of a kit page (before the first H1/H2 post),
    keeping all text. new_urls: {"banner": url, "square": url, "portrait": url}. Kind is detected by aspect ratio."""
    import io as _io
    from PIL import Image as _Image

    page_id = _page_id(url)
    blocks = _children(page_id)
    done = {}
    for b in blocks:
        t = b.get("type")
        if t in ("heading_1", "heading_2") and done:
            break
        if t != "image":
            continue
        img = b["image"]
        src = (img.get("file") or {}).get("url") or (img.get("external") or {}).get("url") or ""
        kind = ""
        try:
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0 (vc-conf-partner-decks)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                w, h = _Image.open(_io.BytesIO(r.read())).size
            ratio = w / max(1, h)
            kind = "banner" if ratio > 1.5 else ("square" if ratio > 0.9 else "portrait")
        except Exception:
            continue
        if kind in done or not new_urls.get(kind):
            continue
        _api("PATCH", f"blocks/{page_id}/children", {
            "children": [{"object": "block", "type": "image", "image": {"type": "external", "external": {"url": new_urls[kind]}}}],
            "after": b["id"],
        })
        _api("DELETE", f"blocks/{b['id']}")
        done[kind] = True
    return done


def page_image_urls(url: str) -> list[str]:
    out = []
    for b in _children(_page_id(url)):
        if b.get("type") == "image":
            img = b["image"]
            src = (img.get("file") or {}).get("url") or (img.get("external") or {}).get("url") or ""
            if src:
                out.append(src)
    return out
