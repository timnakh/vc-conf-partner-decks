from __future__ import annotations

import base64
import io
import os
import re
import secrets
import tempfile
import threading
import uuid
import zipfile
from datetime import date
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from fetch_logo import decode_logo, fetch_logo, load_from_url
from names import display_name
import store
from fill import (
    ascii_filename,
    fill_deck,
    fill_from_csv,
    get_template,
    item_payload,
    links_csv,
    load_catalog,
    pack_selected,
    render_filename,
    unpack_logo_zip,
)
from poster import fill_poster, fill_posters_from_csv, poster_filename
import materials
import notion as notionmod
import db
import partners
import digest

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

app = FastAPI(title="Презентации для партнёров")


class _Static(StaticFiles):
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp


app.mount("/static", _Static(directory=STATIC), name="static")


ADMIN_PATHS = (
    "/calendar",
    "/import",
    "/partners",
    "/api/calendar",
    "/api/digest",
    "/api/partners",
    "/api/publications",
    "/api/import",
    "/api/db",
    "/api/agent",
)


def _admin_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in ADMIN_PATHS)


@app.middleware("http")
async def admin_basic_auth(request: Request, call_next):
    if not _admin_path(request.url.path):
        return await call_next(request)
    password = os.environ.get("ADMIN_PASSWORD", "").strip()
    if not password:
        return await call_next(request)
    header = request.headers.get("authorization") or ""
    agent_token = os.environ.get("AGENT_TOKEN", "").strip()
    if agent_token and header.lower().startswith("bearer "):
        if secrets.compare_digest(header.split(" ", 1)[1].strip(), agent_token):
            return await call_next(request)
    user, pw = "", ""
    if header.lower().startswith("basic "):
        try:
            raw = base64.b64decode(header.split(" ", 1)[1].strip()).decode()
            user, _, pw = raw.partition(":")
        except Exception:
            pw = ""
    if secrets.compare_digest(pw, password):
        return await call_next(request)
    return Response(
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="VC Conf"'},
        content="auth required",
    )

JOBS: dict[str, dict] = {}
FILLS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
BUSY_LOCK = threading.Lock()
BUSY: dict = {
    "on": False,
    "kind": "",
    "done": 0,
    "total": 0,
    "token": "",
}

SEC = {"fill": 7, "share": 5}


def _ru_wait(sec: int) -> str:
    sec = max(0, int(sec))
    if sec <= 20:
        return "около 20 секунд"
    if sec < 50:
        return "меньше минуты"
    n = max(1, round(sec / 60))
    mod10, mod100 = n % 10, n % 100
    if mod10 == 1 and mod100 != 11:
        unit = "минуту"
    elif mod10 in (2, 3, 4) and mod100 not in (12, 13, 14):
        unit = "минуты"
    else:
        unit = "минут"
    return f"около {n} {unit}"


def _busy_snapshot() -> dict:
    with BUSY_LOCK:
        if not BUSY["on"]:
            return {"busy": False, "wait_sec": 0, "message": "", "token": ""}
        kind = BUSY["kind"]
        done = int(BUSY["done"] or 0)
        total = int(BUSY["total"] or 0)
        left = max(0, total - done)
        wait = left * SEC.get(kind, 7)
        if kind == "share":
            action = "заливает ссылки"
        else:
            action = "собирает презентации"
        if total:
            msg = (
                f"Коллега сейчас {action} ({done} из {total}). "
                f"Подожди {_ru_wait(wait)}."
            )
        else:
            msg = f"Коллега сейчас {action}. Подожди {_ru_wait(max(wait, 20))}."
        return {
            "busy": True,
            "wait_sec": wait,
            "message": msg,
            "token": BUSY["token"],
            "done": done,
            "total": total,
            "kind": kind,
        }


def _busy_acquire(kind: str, total: int) -> str | None:
    with BUSY_LOCK:
        if BUSY["on"]:
            return None
        token = uuid.uuid4().hex
        BUSY.update(on=True, kind=kind, done=0, total=max(0, int(total)), token=token)
        return token


def _busy_progress(done: int, total: int | None = None) -> None:
    with BUSY_LOCK:
        if not BUSY["on"]:
            return
        BUSY["done"] = done
        if total is not None:
            BUSY["total"] = total


def _busy_release(token: str | None = None) -> None:
    with BUSY_LOCK:
        if token and BUSY.get("token") and token != BUSY["token"]:
            return
        BUSY.update(on=False, kind="", done=0, total=0, token="")


class PackBody(BaseModel):
    skip: list[int] = []


class PartnerIn(BaseModel):
    company: str
    code: str = ""
    reg_url: str = ""
    notion_page_url: str = ""
    posting_dates_raw: str = ""
    first_post_date: str = ""
    notes: str = ""
    update: bool = False
    confirmed: bool = False


class PartnerPatch(BaseModel):
    company: Optional[str] = None
    code: Optional[str] = None
    reg_url: Optional[str] = None
    notion_page_url: Optional[str] = None
    posting_dates_raw: Optional[str] = None
    first_post_date: Optional[str] = None
    notes: Optional[str] = None
    confirmed: Optional[bool] = None
    first_name: Optional[str] = None
    website: Optional[str] = None
    logo_url: Optional[str] = None
    logo_scale: Optional[str] = None
    poster_url: Optional[str] = None
    poster_square_url: Optional[str] = None
    poster_banner_url: Optional[str] = None
    is_speaker: Optional[bool] = None
    speaker_name: Optional[str] = None
    speaker_role: Optional[str] = None
    speaker_topic: Optional[str] = None
    investor_post: Optional[bool] = None
    inv_poster_url: Optional[str] = None
    inv_poster_square_url: Optional[str] = None
    inv_poster_banner_url: Optional[str] = None


class RefreshCopyIn(BaseModel):
    company: Optional[str] = None
    code: Optional[str] = None
    reg_url: Optional[str] = None
    posting_dates_raw: Optional[str] = None
    first_post_date: Optional[str] = None
    first_name: Optional[str] = None
    confirmed: Optional[bool] = None
    is_speaker: Optional[bool] = None
    speaker_name: Optional[str] = None
    speaker_role: Optional[str] = None
    speaker_topic: Optional[str] = None


class PubCreate(BaseModel):
    date: str
    channel: str = "newsletter"
    post_number: int = 1
    notes: str = ""
    url: str = ""


class RebuildIn(BaseModel):
    posting_dates_raw: str = ""
    first_post_date: str = ""


class ImportR2In(BaseModel):
    skip: list[str] = []


class PubPatch(BaseModel):
    date: Optional[str] = None
    channel: Optional[str] = None
    post_number: Optional[int] = None
    needs_check: Optional[bool] = None
    url: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None
    file_url: Optional[str] = None
    file_name: Optional[str] = None


PROOF_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".eml": "message/rfc822",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
}
PROOF_MAX = 20 * 1024 * 1024


def _html(name: str) -> HTMLResponse:
    return HTMLResponse(
        (STATIC / name).read_text(),
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return _html("home.html")


@app.get("/decks", response_class=HTMLResponse)
def decks_page() -> HTMLResponse:
    return _html("index.html")


@app.get("/materials", response_class=HTMLResponse)
def materials_page() -> HTMLResponse:
    return _html("index.html")


@app.get("/kits")
def kits_page():
    return RedirectResponse("/materials", status_code=302)


@app.get("/calendar", response_class=HTMLResponse)
def calendar_page() -> HTMLResponse:
    return _html("calendar.html")


@app.get("/busy")
def busy_status():
    return _busy_snapshot()


@app.get("/templates")
def templates():
    return JSONResponse(load_catalog())


def _person(name: str, company: str) -> str:
    return (name or company or "").strip()


def _disposition(filename: str) -> str:
    return (
        f'attachment; filename="{ascii_filename(filename)}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )


@app.post("/fill")
async def fill_one(
    name: str = Form(""),
    company: str = Form(""),
    template: str = Form("media-partner"),
    photo: Optional[UploadFile] = File(None),
    logo: Optional[UploadFile] = File(None),
    url: str = Form(""),
    filename_pattern: str = Form(""),
):
    person = _person(name, company)
    if not person:
        raise HTTPException(400, "укажи имя или название компании")
    try:
        item = get_template(template)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(400, str(e)) from e
    image = None
    chosen = photo if (photo is not None and photo.filename) else logo
    if chosen is not None and chosen.filename:
        image = io.BytesIO(await chosen.read())
    elif url.strip():
        try:
            image = fetch_logo(url)
        except Exception as e:
            raise HTTPException(400, str(e)) from e
    token = _busy_acquire("fill", 1)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    try:
        _busy_progress(0, 1)
        data, preview = fill_deck(person, logo=image, template=item["path"])
        _busy_progress(1, 1)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    finally:
        _busy_release(token)
    shown = display_name(person) or person
    filename = render_filename(
        filename_pattern,
        name=shown,
        template=item["label"],
    )
    fill_id = uuid.uuid4().hex
    FILLS[fill_id] = {
        "pdf": data,
        "filename": filename,
        "preview": preview,
        "template_id": template,
        "content_type": "application/pdf",
    }
    return JSONResponse(
        {
            "id": fill_id,
            "name": shown,
            "filename": filename,
            "preview": "data:image/jpeg;base64," + base64.b64encode(preview).decode(),
        }
    )


@app.get("/fill/{fill_id}/download")
def fill_download(fill_id: str, kind: str = ""):
    item = FILLS.get(fill_id)
    if not item:
        raise HTTPException(404, "превью уже не доступно — собери ещё раз")
    files = item.get("files") or []
    if kind:
        one = next((b for b in files if b.get("kind") == kind), None)
        if not one:
            raise HTTPException(404, "такого постера нет в сборке")
        return Response(
            item_payload(one),
            media_type=one.get("content_type") or "image/png",
            headers={"Content-Disposition": _disposition(one["filename"])},
        )
    if files:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for blob in files:
                zf.writestr(
                    blob["filename"],
                    item_payload(blob),
                    compress_type=zipfile.ZIP_STORED,
                )
        name = item["filename"]
        if not name.lower().endswith(".zip"):
            name = Path(name).stem + ".zip"
        return Response(
            buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": _disposition(name)},
        )
    return Response(
        item["pdf"],
        media_type=item.get("content_type") or "application/pdf",
        headers={"Content-Disposition": _disposition(item["filename"])},
    )


def _set_job(job_id: str, **fields) -> None:
    with JOBS_LOCK:
        JOBS[job_id].update(fields)


@app.post("/batch/start")
async def batch_start(
    csv_file: UploadFile = File(...),
    template: str = Form("media-partner"),
    photos_zip: Optional[UploadFile] = File(None),
    logos_zip: Optional[UploadFile] = File(None),
    filename_pattern: str = Form(""),
):
    try:
        item = get_template(template)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(400, str(e)) from e
    csv_text = (await csv_file.read()).decode("utf-8-sig")
    z = photos_zip if (photos_zip is not None and photos_zip.filename) else logos_zip
    logos_map = {}
    if z is not None and z.filename:
        logos_map = unpack_logo_zip(await z.read())

    approx = max(csv_text.count("\n") - 1, 0)
    token = _busy_acquire("fill", approx)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    job_id = uuid.uuid4().hex
    zip_name = render_filename(
        filename_pattern, name=item["label"], template=item["label"]
    ).replace(".pdf", ".zip")
    with JOBS_LOCK:
        JOBS[job_id] = {
            "status": "running",
            "done": 0,
            "total": max(csv_text.count("\n") - 1, 0),
            "current": "начинаем",
            "failed": [],
            "zip_name": zip_name,
            "previews": [],
            "fieldnames": [],
            "rows": [],
            "error": "",
            "share_status": "idle",
            "share_done": 0,
            "share_total": 0,
            "share_current": "",
            "share_error": "",
            "share_csv": b"",
            "share_csv_name": "links.csv",
            "template_id": item["id"],
            "content_type": "application/pdf",
        }

    def run() -> None:
        try:

            def progress(done, total, name):
                _set_job(job_id, done=done, total=total, current=name)
                _busy_progress(done, total)

            failed, previews, fieldnames, rows = fill_from_csv(
                io.StringIO(csv_text),
                logos_map=logos_map,
                template=item["path"],
                template_label=item["label"],
                name_pattern=filename_pattern,
                on_progress=progress,
            )
            _set_job(
                job_id,
                status="done",
                failed=failed,
                previews=previews,
                fieldnames=fieldnames,
                rows=rows,
                current="готово",
            )
        except Exception as e:
            _set_job(job_id, status="error", error=str(e), current="")
        finally:
            _busy_release(token)

    threading.Thread(target=run, daemon=True).start()
    return JSONResponse({"job_id": job_id, "token": token})


@app.get("/batch/{job_id}")
def batch_status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "задача не найдена")
        return {
            "status": job["status"],
            "done": job["done"],
            "total": job["total"],
            "current": job["current"],
            "failed": [
                {"name": f.get("name"), "url": f.get("url"), "reason": f.get("reason")}
                for f in (job["failed"] or [])
            ],
            "error": job["error"],
            "ok": job["total"] - len(job["failed"]) if job["status"] == "done" else job["done"],
            "previews": [
                {"name": p["name"], "index": i}
                for i, p in enumerate(job.get("previews") or [])
            ]
            if job["status"] == "done"
            else [],
            "share_status": job.get("share_status") or "idle",
            "share_done": job.get("share_done") or 0,
            "share_total": job.get("share_total") or 0,
            "share_current": job.get("share_current") or "",
            "share_error": job.get("share_error") or "",
        }


@app.get("/batch/{job_id}/preview/{index}")
def batch_preview(job_id: str, index: int):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job["status"] != "done":
            raise HTTPException(404, "превью ещё не готово")
        previews = job.get("previews") or []
        if index < 0 or index >= len(previews):
            raise HTTPException(404, "нет такого превью")
        data = previews[index]["jpeg"]
    return Response(data, media_type="image/jpeg")


@app.get("/storage")
def storage_status():
    return {"ok": store.configured(), "base": store.public_base() if store.configured() else ""}


@app.get("/notion")
def notion_status():
    return {"ok": notionmod.configured(), "storage": store.configured()}


@app.post("/poster/{fill_id}/materials")
def poster_materials(fill_id: str, update_partner: bool = False):
    item = FILLS.get(fill_id)
    if not item:
        raise HTTPException(404, "превью уже не доступно — собери ещё раз")
    meta = item.get("meta") or {}
    company = meta.get("company") or "partner"
    track = meta.get("url") or ""
    promo = meta.get("promo") or ""
    first_name = meta.get("first_name") or ""
    posting_dates = meta.get("posting_dates") or ""
    first_post_date = meta.get("first_post_date") or ""
    kit_ok = bool(meta.get("confirmed")) if "confirmed" in meta else True
    speaker_kw = {
        "is_speaker": bool(meta.get("is_speaker")),
        "speaker_name": meta.get("speaker_name") or "",
        "speaker_role": meta.get("speaker_role") or "",
        "speaker_topic": meta.get("speaker_topic") or "",
    }
    if not store.configured():
        md = materials.markdown(
            company=company,
            track_url=track,
            promo=promo,
            poster_url="",
            poster_square_url="",
            poster_banner_url="",
            first_name=first_name,
            posting_dates=posting_dates,
            first_post_date=first_post_date,
            confirmed=kit_ok,
            **speaker_kw,
        )
        return JSONResponse(
            {
                "title": materials.page_title(company),
                "markdown": md,
                "poster_url": "",
                "html_url": "",
                "notion_url": "",
                "hint": store.MISSING,
            }
        )
    token = _busy_acquire("share", 1)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    try:
        folder = item.get("template_id") or "poster-mp"
        poster_url = ""
        poster_square_url = ""
        poster_banner_url = ""
        files = item.get("files") or []
        if files:
            for blob in files:
                url = store.put_file(
                    store.object_key(blob["filename"], folder),
                    item_payload(blob),
                    blob["filename"],
                    blob.get("content_type") or "image/png",
                )
                kind = blob.get("kind")
                if kind == "square":
                    poster_square_url = url
                elif kind == "banner":
                    poster_banner_url = url
                else:
                    poster_url = url
        else:
            poster_url = store.put_file(
                store.object_key(item["filename"], folder),
                item["pdf"],
                item["filename"],
                item.get("content_type") or "image/png",
            )
        html = materials.html_page(
            company=company,
            track_url=track,
            promo=promo,
            poster_url=poster_url,
            poster_square_url=poster_square_url,
            poster_banner_url=poster_banner_url,
            first_name=first_name,
            posting_dates=posting_dates,
            first_post_date=first_post_date,
            confirmed=kit_ok,
            **speaker_kw,
        )
        html_name = f"{company} — materials.html"
        html_bytes = html.encode("utf-8")
        known_id = int(item.get("partner_id") or 0)
        existing_kit = ""
        if db.configured():
            try:
                row = partners.get_partner(known_id) if known_id else partners.find_partner(company, promo)
            except Exception:
                row = None
            if row:
                known_id = int(row["id"])
                existing_kit = row.get("notion_page_url") or ""
        html_url = store.replace_html(existing_kit, html_bytes, html_name) or store.put_file(
            store.object_key(html_name, "poster-mp"),
            html_bytes,
            html_name,
            "text/html",
        )
        md = materials.markdown(
            company=company,
            track_url=track,
            promo=promo,
            poster_url=poster_url,
            poster_square_url=poster_square_url,
            poster_banner_url=poster_banner_url,
            first_name=first_name,
            posting_dates=posting_dates,
            first_post_date=first_post_date,
            confirmed=kit_ok,
            **speaker_kw,
        )
        stored_logo = (item.get("meta") or {}).get("logo_url") or ""
        if item.get("logo_png") and store.configured():
            try:
                stored_logo = store.put_file(
                    store.object_key(f"{company} logo.png", "logos"),
                    item["logo_png"],
                    f"{company} logo.png",
                    "image/png",
                )
            except Exception:
                pass
        notion_url = ""
        notion_error = ""
        kit_link = html_url
        page_kw = dict(
            company=company,
            track_url=track,
            promo=promo,
            poster_url=poster_url,
            poster_square_url=poster_square_url,
            poster_banner_url=poster_banner_url,
            first_name=first_name,
            posting_dates=posting_dates,
            first_post_date=first_post_date,
            confirmed=kit_ok,
            **speaker_kw,
        )
        if notionmod.is_notion_url(existing_kit):
            try:
                notion_url = notionmod.replace_mp_page(existing_kit, **page_kw)
                kit_link = existing_kit
            except Exception as e:
                notion_error = str(e)
        elif notionmod.configured():
            # No Notion page yet (none, or only the old html link): create one and keep it as the kit link.
            try:
                notion_url = notionmod.create_mp_page(**page_kw)
                kit_link = notion_url or html_url
            except Exception as e:
                notion_error = str(e)
        partner_conflict = False
        partner_id = known_id
        if db.configured():
            try:
                partner_id = known_id
                if not partner_id:
                    saved = partners.create_or_conflict(
                        company=company,
                        code=promo,
                        reg_url=track,
                        notion_page_url=kit_link,
                        posting_dates_raw=posting_dates,
                        first_post_date=first_post_date,
                        confirmed=True,
                        update_existing=True,
                        rebuild_pubs=False,
                    )
                    partner_conflict = bool(saved.get("conflict"))
                    partner_id = (saved.get("partner") or saved.get("existing") or {}).get("id") or 0
                if partner_id:
                    scale = (item.get("meta") or {}).get("logo_scale") or ""
                    try:
                        n = float(scale)
                        if 0 < n <= 1:
                            scale = str(int(round(n * 100)))
                    except (TypeError, ValueError):
                        scale = str(scale or "")
                    partners.save_partner(
                        partner_id,
                        company=company,
                        code=promo,
                        reg_url=track,
                        notion_page_url=kit_link,
                        posting_dates_raw=posting_dates,
                        first_post_date=first_post_date,
                        confirmed=kit_ok,
                        first_name=first_name,
                        website=(item.get("meta") or {}).get("website") or "",
                        logo_url=stored_logo,
                        logo_scale=str(scale),
                        poster_url=poster_url,
                        poster_square_url=poster_square_url,
                        poster_banner_url=poster_banner_url,
                        **speaker_kw,
                    )
            except Exception as e:
                notion_error = (notion_error + " | " if notion_error else "") + f"БД: {e}"
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    finally:
        _busy_release(token)
    return JSONResponse(
        {
            "title": materials.page_title(company),
            "markdown": md,
            "poster_url": poster_url,
            "poster_square_url": poster_square_url,
            "poster_banner_url": poster_banner_url,
            "html_url": html_url,
            "notion_url": notion_url,
            "notion_error": notion_error,
            "hint": "" if (notion_url or notionmod.configured()) else notionmod.MISSING,
            "partner_conflict": partner_conflict,
            "partner_id": partner_id,
        }
    )


@app.get("/posters")
def posters():
    return JSONResponse(
        [
            {
                "id": "media-partner",
                "label": "Медиапартнёр",
                "note": "MVP по примеру 1:1 Pitch Conf. Остальные роли — когда будут шаблоны.",
            }
        ]
    )


def _decode_logo_input(
    *,
    file_bytes: bytes | None,
    filename: str = "",
    ctype: str = "",
    logo_url: str = "",
    website: str = "",
    stored_url: str = "",
) -> dict:
    if file_bytes:
        return decode_logo(file_bytes, filename, ctype)
    if (logo_url or "").strip():
        try:
            return load_from_url(logo_url.strip())
        except Exception:
            raw = fetch_logo(logo_url.strip()).getvalue()
            return decode_logo(raw, logo_url, "")
    if (stored_url or "").strip():
        return load_from_url(stored_url.strip())
    if (website or "").strip():
        raw = fetch_logo(website.strip()).getvalue()
        return decode_logo(raw, website, "")
    return {}


@app.post("/poster/logo-check")
async def poster_logo_check(
    logo: Optional[UploadFile] = File(None),
    logo_url: str = Form(""),
):
    try:
        raw = b""
        name = ""
        ctype = ""
        if logo is not None and logo.filename:
            raw = await logo.read()
            name = logo.filename
            ctype = logo.content_type or ""
        info = _decode_logo_input(file_bytes=raw or None, filename=name, ctype=ctype, logo_url=logo_url)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    if not info:
        raise HTTPException(400, "нет файла и нет URL")
    return {
        "width": info["width"],
        "height": info["height"],
        "svg": info["svg"],
        "warn": info["warn"],
    }


@app.post("/poster/fill")
async def poster_fill(
    company: str = Form(""),
    name: str = Form(""),
    first_name: str = Form(""),
    posting_dates: str = Form(""),
    first_post_date: str = Form(""),
    confirmed: str = Form(""),
    is_speaker: str = Form(""),
    speaker_name: str = Form(""),
    speaker_role: str = Form(""),
    speaker_topic: str = Form(""),
    logo_scale: str = Form("70"),
    url: str = Form(""),
    promo: str = Form(""),
    website: str = Form(""),
    logo_url: str = Form(""),
    partner_id: str = Form(""),
    logo: Optional[UploadFile] = File(None),
    photo: Optional[UploadFile] = File(None),
    filename_pattern: str = Form(""),
):
    person = display_name((company or name or "").strip()) or (company or name or "").strip()
    if not person:
        raise HTTPException(400, "укажи название компании")
    stored_logo = ""
    if (partner_id or "").strip().isdigit() and db.configured():
        try:
            prow = partners.get_partner(int(partner_id))
            stored_logo = prow.get("logo_url") or ""
            if not website.strip():
                website = prow.get("website") or ""
        except Exception:
            stored_logo = ""
    image = None
    logo_info: dict = {}
    speaker_mode = materials.as_confirmed(is_speaker) and bool((speaker_name or "").strip())
    if speaker_mode and photo is not None and photo.filename:
        chosen = photo
    else:
        chosen = logo if (logo is not None and logo.filename) else photo
    file_bytes = None
    filename = ""
    ctype = ""
    if chosen is not None and chosen.filename:
        file_bytes = await chosen.read()
        filename = chosen.filename
        ctype = chosen.content_type or ""
    try:
        logo_info = _decode_logo_input(
            file_bytes=file_bytes,
            filename=filename,
            ctype=ctype,
            logo_url=logo_url,
            website=website,
            stored_url=stored_logo,
        )
        if logo_info:
            image = logo_info["png"]
            image.seek(0)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    token = _busy_acquire("fill", 1)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    try:
        _busy_progress(0, 1)
        filled = fill_poster(
            person,
            logo=image,
            url=url,
            promo=promo,
            first_name=first_name,
            posting_dates=posting_dates,
            first_post_date=first_post_date,
            confirmed=materials.as_confirmed(confirmed),
            logo_scale=logo_scale,
            badge=(f"Speaker · {person}" if speaker_mode else ("Speaker" if materials.as_confirmed(is_speaker) else "")),
            title=(speaker_name or "").strip() if speaker_mode else "",
            # Speaker-partners keep the speaker design (earlier template, like PSL / Funded Now What?!).
            variant=("investor" if speaker_mode else ""),
        )
        _busy_progress(1, 1)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    finally:
        _busy_release(token)
    filename = poster_filename(filename_pattern, person)
    square_name = f"VC Conf poster — {person} (LinkedIn).png"
    zip_name = filename.rsplit(".", 1)[0] + ".zip"
    fill_id = uuid.uuid4().hex
    logo_png = b""
    if logo_info:
        logo_info["png"].seek(0)
        logo_png = logo_info["png"].getvalue()
    filled["meta"]["website"] = (website or "").strip()
    filled["meta"]["logo_url"] = (logo_url or stored_logo or "").strip()
    filled["meta"]["is_speaker"] = materials.as_confirmed(is_speaker)
    filled["meta"]["speaker_name"] = (speaker_name or "").strip()
    filled["meta"]["speaker_role"] = (speaker_role or "").strip()
    filled["meta"]["speaker_topic"] = (speaker_topic or "").strip()
    FILLS[fill_id] = {
        "pdf": filled["portrait"],
        "filename": zip_name,
        "preview": filled["preview"],
        "preview_square": filled["preview_square"],
        "preview_banner": filled["preview_banner"],
        "template_id": "poster-mp",
        "content_type": "application/zip",
        "meta": filled["meta"],
        "logo_png": logo_png,
        "partner_id": int(partner_id) if str(partner_id).strip().isdigit() else 0,
        "files": [
            {
                "filename": filename,
                "pdf": filled["portrait"],
                "content_type": "image/png",
                "kind": "portrait",
            },
            {
                "filename": square_name,
                "pdf": filled["square"],
                "content_type": "image/png",
                "kind": "square",
            },
            {
                "filename": f"VC Conf banner — {person}.png",
                "pdf": filled["banner"],
                "content_type": "image/png",
                "kind": "banner",
            },
        ],
    }
    return JSONResponse(
        {
            "id": fill_id,
            "name": person,
            "filename": zip_name,
            "track_url": filled["meta"]["url"],
            "promo": filled["meta"]["promo"],
            "preview": "data:image/jpeg;base64," + base64.b64encode(filled["preview"]).decode(),
            "preview_square": "data:image/jpeg;base64,"
            + base64.b64encode(filled["preview_square"]).decode(),
            "preview_banner": "data:image/jpeg;base64,"
            + base64.b64encode(filled["preview_banner"]).decode(),
            "logo_warn": (logo_info or {}).get("warn") or "",
            "logo_width": (logo_info or {}).get("width") or 0,
            "logo_height": (logo_info or {}).get("height") or 0,
            "logo_svg": bool((logo_info or {}).get("svg")),
        }
    )


@app.post("/poster/batch/start")
async def poster_batch_start(
    csv_file: UploadFile = File(...),
    photos_zip: Optional[UploadFile] = File(None),
    logos_zip: Optional[UploadFile] = File(None),
    filename_pattern: str = Form(""),
):
    csv_text = (await csv_file.read()).decode("utf-8-sig")
    z = photos_zip if (photos_zip is not None and photos_zip.filename) else logos_zip
    logos_map = {}
    if z is not None and z.filename:
        logos_map = unpack_logo_zip(await z.read())
    approx = max(csv_text.count("\n") - 1, 0)
    token = _busy_acquire("fill", approx)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    job_id = uuid.uuid4().hex
    zip_name = poster_filename(
        filename_pattern or "VC Conf posters — {name}.png", "медиапартнёр"
    ).replace(".png", ".zip")
    with JOBS_LOCK:
        JOBS[job_id] = {
            "status": "running",
            "done": 0,
            "total": approx,
            "current": "начинаем",
            "failed": [],
            "zip_name": zip_name,
            "previews": [],
            "fieldnames": [],
            "rows": [],
            "error": "",
            "share_status": "idle",
            "share_done": 0,
            "share_total": 0,
            "share_current": "",
            "share_error": "",
            "share_csv": b"",
            "share_csv_name": "poster-links.csv",
            "template_id": "poster-mp",
            "content_type": "image/png",
        }

    def run() -> None:
        try:

            def progress(done, total, name):
                _set_job(job_id, done=done, total=total, current=name)
                _busy_progress(done, total)

            failed, previews, fieldnames, rows = fill_posters_from_csv(
                io.StringIO(csv_text),
                logos_map=logos_map,
                on_progress=progress,
            )
            _set_job(
                job_id,
                status="done",
                failed=failed,
                previews=previews,
                fieldnames=fieldnames,
                rows=rows,
                current="готово",
            )
        except Exception as e:
            _set_job(job_id, status="error", error=str(e), current="")
        finally:
            _busy_release(token)

    threading.Thread(target=run, daemon=True).start()
    return JSONResponse({"job_id": job_id, "token": token})


@app.post("/fill/{fill_id}/share")
def fill_share(fill_id: str):
    item = FILLS.get(fill_id)
    if not item:
        raise HTTPException(404, "превью уже не доступно — собери ещё раз")
    if not store.configured():
        raise HTTPException(400, store.MISSING)
    key = store.object_key(item["filename"], item.get("template_id") or "decks")
    token = _busy_acquire("share", 1)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    try:
        files = item.get("files") or []
        if files:
            urls = {}
            for blob in files:
                urls[blob.get("kind") or "file"] = store.put_file(
                    store.object_key(blob["filename"], item.get("template_id") or "decks"),
                    item_payload(blob),
                    blob["filename"],
                    blob.get("content_type") or "image/png",
                )
            url = urls.get("portrait") or next(iter(urls.values()))
            return {
                "url": url,
                "square_url": urls.get("square") or "",
                "banner_url": urls.get("banner") or "",
                "filename": item["filename"],
            }
        url = store.put_file(
            key,
            item["pdf"],
            item["filename"],
            item.get("content_type") or "application/pdf",
        )
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    finally:
        _busy_release(token)
    return {"url": url, "filename": item["filename"]}


@app.post("/batch/{job_id}/share")
def batch_share(job_id: str, body: PackBody):
    if not store.configured():
        raise HTTPException(400, store.MISSING)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job["status"] != "done":
            raise HTTPException(404, "ещё не готово")
        if job.get("share_status") == "running":
            raise HTTPException(409, "уже заливаем")
        previews = list(job.get("previews") or [])
        rows = list(job.get("rows") or [])
        fieldnames = list(job.get("fieldnames") or [])
        zip_name = job["zip_name"]
        folder = job.get("template_id") or "decks"
        content_type = job.get("content_type") or "application/pdf"
        skip_set = set(body.skip)
        todo = [p for i, p in enumerate(previews) if i not in skip_set]
        job["share_status"] = "running"
        job["share_done"] = 0
        job["share_total"] = len(todo)
        job["share_current"] = "начинаем"
        job["share_error"] = ""
        job["share_csv"] = b""
    token = _busy_acquire("share", len(todo))
    if not token:
        with JOBS_LOCK:
            job["share_status"] = "idle"
        raise HTTPException(409, _busy_snapshot()["message"])

    def run() -> None:
        urls: dict[int, str] = {}
        try:
            for n, item in enumerate(todo, start=1):
                _set_job(job_id, share_current=item.get("name") or item["filename"], share_done=n - 1)
                _busy_progress(n - 1, len(todo))
                row_i = int(item["row_index"])
                blobs = item.get("files") or [item]
                portrait_url = ""
                square_url = ""
                banner_url = ""
                for blob in blobs:
                    put = store.put_file(
                        store.object_key(blob["filename"], folder),
                        item_payload(blob),
                        blob["filename"],
                        blob.get("content_type") or content_type,
                    )
                    kind = blob.get("kind")
                    if kind == "square":
                        square_url = put
                    elif kind == "banner":
                        banner_url = put
                    else:
                        portrait_url = put
                urls[row_i] = portrait_url or square_url or banner_url
                item["_square_url"] = square_url
                item["_banner_url"] = banner_url
                _set_job(job_id, share_done=n)
                _busy_progress(n, len(todo))
            csv_name = zip_name.replace(".zip", "-links.csv")
            if not csv_name.endswith(".csv"):
                csv_name = "links.csv"
            extras: dict[int, dict] = {}
            poster_job = (folder or "").startswith("poster")
            for item in todo:
                meta = item.get("meta") or {}
                extra: dict = {}
                if meta.get("url"):
                    extra["track_url"] = meta["url"]
                if poster_job:
                    company = meta.get("company") or item.get("name") or "partner"
                    poster_url = urls.get(int(item["row_index"])) or ""
                    poster_square_url = item.get("_square_url") or ""
                    poster_banner_url = item.get("_banner_url") or ""
                    html = materials.html_page(
                        company=company,
                        track_url=meta.get("url") or "",
                        promo=meta.get("promo") or "",
                        poster_url=poster_url,
                        poster_square_url=poster_square_url,
                        poster_banner_url=poster_banner_url,
                        first_name=meta.get("first_name") or "",
                        posting_dates=meta.get("posting_dates") or "",
                        first_post_date=meta.get("first_post_date") or "",
                        confirmed=bool(meta.get("confirmed")) if "confirmed" in meta else True,
                    )
                    html_name = f"{company} — materials.html"
                    extra["materials_url"] = store.put_file(
                        store.object_key(html_name, folder),
                        html.encode("utf-8"),
                        html_name,
                        "text/html",
                    )
                    extra["poster_square_url"] = poster_square_url
                    extra["poster_banner_url"] = poster_banner_url
                    extra["markdown"] = materials.markdown(
                        company=company,
                        track_url=meta.get("url") or "",
                        promo=meta.get("promo") or "",
                        poster_url=poster_url,
                        poster_square_url=poster_square_url,
                        poster_banner_url=poster_banner_url,
                        first_name=meta.get("first_name") or "",
                        posting_dates=meta.get("posting_dates") or "",
                        first_post_date=meta.get("first_post_date") or "",
                        confirmed=bool(meta.get("confirmed")) if "confirmed" in meta else True,
                    )
                if extra:
                    extras[int(item["row_index"])] = extra
            _set_job(
                job_id,
                share_status="done",
                share_current="готово",
                share_csv=links_csv(rows, fieldnames, urls, extras),
                share_csv_name=csv_name,
            )
        except Exception as e:
            _set_job(job_id, share_status="error", share_error=str(e), share_current="")
        finally:
            _busy_release(token)

    threading.Thread(target=run, daemon=True).start()
    return JSONResponse({"ok": True, "total": len(todo), "token": token})


@app.get("/batch/{job_id}/share.csv")
def batch_share_csv(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.get("share_status") != "done" or not job.get("share_csv"):
            raise HTTPException(404, "CSV ещё не готово")
        data = job["share_csv"]
        name = job.get("share_csv_name") or "links.csv"
    return Response(
        data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": _disposition(name)},
    )


@app.post("/batch/{job_id}/pack")
def batch_pack(job_id: str, body: PackBody):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job["status"] != "done":
            raise HTTPException(404, "ещё не готово")
        previews = list(job.get("previews") or [])
        fieldnames = list(job.get("fieldnames") or [])
        failed = list(job.get("failed") or [])
        name = job["zip_name"]
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp.close()
    dest = Path(tmp.name)
    try:
        pack_selected(previews, body.skip, fieldnames, failed, dest=dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return FileResponse(
        dest,
        media_type="application/zip",
        headers={"Content-Disposition": _disposition(name)},
        background=BackgroundTask(dest.unlink, missing_ok=True),
    )


# ---- MP results (regs / investors / sales), pushed daily by the agent ----
@app.post("/api/agent/stats")
async def agent_stats_save(request: Request):
    import json as _json
    body = await request.json()
    if not isinstance(body, dict) or "rows" not in body:
        raise HTTPException(400, "need {rows: [...], totals: {...}}")
    with db.connect() as conn:
        conn.execute("INSERT INTO mp_stats (payload) VALUES (%s)", (_json.dumps(body, ensure_ascii=False),))
        conn.execute("DELETE FROM mp_stats WHERE id NOT IN (SELECT id FROM mp_stats ORDER BY id DESC LIMIT 60)")
        conn.commit()
    return {"ok": True}


_SITE_MP = {"t": 0.0, "n": None}


def _site_mp_count():
    """Number of cards in the Media Partners block (#sponsors-partners) on vcconf.com; cached 5 min."""
    import time
    import urllib.request
    if time.time() - _SITE_MP["t"] < 300 and _SITE_MP["n"] is not None:
        return _SITE_MP["n"]
    req = urllib.request.Request("https://vcconf.com/", headers={"User-Agent": "Mozilla/5.0 (vc-conf-partner-decks)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        html = r.read().decode("utf-8", "ignore")
    i = html.find('id="sponsors-partners"')
    if i < 0:
        return _SITE_MP["n"]
    sec = html[i:]
    end = sec.find("</section>")
    if end > 0:
        sec = sec[:end]
    n = len(re.findall(r"<img\b", sec))
    _SITE_MP.update(t=time.time(), n=n)
    return n


_FX = {"t": 0.0, "usd_per": None, "date": "", "source": ""}
_FX_FALLBACK = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27}
_CUR_SYMBOL = {"$": "USD", "€": "EUR", "£": "GBP"}


def _fx_usd_per():
    """USD value of 1 unit of each currency, live from open.er-api.com, cached 6h; static fallback."""
    import time
    import json as _json
    import urllib.request
    if _FX["usd_per"] and time.time() - _FX["t"] < 6 * 3600:
        return _FX
    try:
        req = urllib.request.Request("https://open.er-api.com/v6/latest/USD", headers={"User-Agent": "vc-conf-partner-decks"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = _json.loads(r.read().decode())
        rates = data.get("rates") or {}
        usd_per = {c: (1.0 / rates[c]) for c in ("EUR", "GBP") if rates.get(c)}
        usd_per["USD"] = 1.0
        date = (data.get("time_last_update_utc") or "")[5:16]
        _FX.update(t=time.time(), usd_per=usd_per, date=date, source="live")
    except Exception:
        if not _FX["usd_per"]:
            _FX.update(t=time.time() - 5 * 3600, usd_per=dict(_FX_FALLBACK), date="", source="fallback")
    return _FX


def _money_parts(text):
    """'499 EUR + 461 USD' / '€499 + $461' -> [(499.0, 'EUR'), (461.0, 'USD')]."""
    out = []
    pat = r"([$€£])\s*(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s*([A-Z]{3})\b"
    for sym, num1, num2, code in re.findall(pat, str(text or "")):
        cur = code or _CUR_SYMBOL.get(sym, "USD")
        try:
            out.append((float((num1 or num2).replace(",", "")), cur))
        except ValueError:
            pass
    return out


def _to_usd(text, fx):
    """Returns (usd_total, has_foreign, unknown_currencies) for a revenue string."""
    total, foreign, unknown = 0.0, False, []
    for amount, cur in _money_parts(text):
        rate = (fx.get("usd_per") or {}).get(cur)
        if rate is None:
            unknown.append(cur)
            continue
        if cur != "USD":
            foreign = True
        total += amount * rate
    return total, foreign, unknown


@app.get("/api/calendar/stats")
def calendar_stats():
    import json as _json
    with db.connect() as conn:
        rows = conn.execute("SELECT payload, created_at FROM mp_stats ORDER BY id DESC LIMIT 2").fetchall()
    if not rows:
        return {"empty": True}
    cur = _json.loads(rows[0][0])
    cur["saved_at"] = rows[0][1].isoformat()
    import ga
    if ga.configured():
        v = ga.visits_by_ref()
        tot = 0
        for r in cur.get("rows", []):
            s = (v.get(str(r.get("ref"))) or {}).get("sessions", 0)
            r["visits"] = s
            tot += s
        cur.setdefault("totals", {})["visits"] = tot
        cur["ga"] = {"ok": not ga.last_error(), "error": ga.last_error()}
    # live: publications done, from our own calendar
    try:
        with db.connect() as conn:
            pubs = conn.execute(
                "SELECT p.reg_url, count(*) FROM publication pub JOIN partner p ON p.id = pub.partner_id "
                "WHERE pub.status = 'published' GROUP BY p.reg_url").fetchall()
        by_ref = {}
        for url, n in pubs:
            m = re.search(r"\?(\d+)", url or "")
            if m:
                by_ref[m.group(1)] = by_ref.get(m.group(1), 0) + n
        for r in cur.get("rows", []):
            r["published"] = by_ref.get(str(r.get("ref")), 0)
        cur.setdefault("totals", {})["published"] = sum(by_ref.values())
    except Exception:
        pass
    # live: how many media partner cards are on vcconf.com right now
    try:
        n_site = _site_mp_count()
        if n_site is not None:
            cur.setdefault("totals", {})["mp_on_site"] = n_site
    except Exception:
        pass
    # revenue in USD: EUR/GBP converted at the current rate, original amounts kept for the (i) hint
    try:
        fx = _fx_usd_per()
        for r in cur.get("rows", []):
            if r.get("revenue"):
                usd, foreign, unknown = _to_usd(r["revenue"], fx)
                r["revenue_usd"] = round(usd)
                r["revenue_orig"] = str(r["revenue"])
                r["revenue_fx"] = foreign or bool(unknown)
        t = cur.setdefault("totals", {})
        if t.get("revenue"):
            usd, foreign, unknown = _to_usd(t["revenue"], fx)
            t["revenue_usd"] = round(usd)
            t["revenue_orig"] = str(t["revenue"])
            t["revenue_fx"] = foreign or bool(unknown)
        cur["fx"] = {"eur_usd": round((fx["usd_per"] or {}).get("EUR", 0), 4),
                     "gbp_usd": round((fx["usd_per"] or {}).get("GBP", 0), 4),
                     "date": fx.get("date", ""), "source": fx.get("source", "")}
    except Exception:
        pass
    # partners with publications first, then by results
    def _n(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0
    cur["rows"] = sorted(cur.get("rows", []), key=lambda r: (
        _n(r.get("published")) > 0, _n(r.get("sales")), _n(r.get("regs")), _n(r.get("visits")), _n(r.get("published"))),
        reverse=True)
    # live: MP counts from the CRM
    import crm_live
    counts = crm_live.mp_counts()
    if counts:
        cur.setdefault("totals", {}).update(counts)
        cur["crm_live"] = True
    elif crm_live.configured():
        cur["crm_error"] = crm_live.last_error()
    if len(rows) > 1:
        prev = _json.loads(rows[1][0])
        cur["prev_totals"] = prev.get("totals", {})
        cur["prev_saved_at"] = rows[1][1].isoformat()
    return cur


@app.get("/api/agent/ga")
def agent_ga(dimensions: str = "landingPagePlusQueryString", metrics: str = "sessions,totalUsers",
             start: str = "", end: str = "today", contains: str = "", filter_dim: str = "",
             order_by: str = "-sessions", limit: int = 200):
    """GA4 report for the AI assistant. Comma-separated GA4 dimension/metric API names."""
    import ga
    if not ga.configured():
        raise HTTPException(400, "GA4 не настроен: нужны GA4_PROPERTY_ID и GA4_SA_JSON на Render")
    dims = [x.strip() for x in dimensions.split(",") if x.strip()]
    mets = [x.strip() for x in metrics.split(",") if x.strip()]
    try:
        return ga.run_report(dims, mets, start, end, contains, filter_dim or (dims[0] if dims else ""), limit, order_by)
    except Exception as e:
        raise HTTPException(400, str(e)[:500]) from e


@app.get("/api/calendar")
def api_calendar():
    try:
        data = partners.calendar_bundle()
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    data["telegram"] = digest.configured()
    def _tick():
        try:
            digest.maybe_send(bundle=data)
        except Exception:
            pass
    threading.Thread(target=_tick, daemon=True).start()
    return data


@app.post("/api/digest")
def api_digest():
    try:
        return digest.maybe_send(force=True)
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "bad json") from None
    try:
        return digest.handle_update(body if isinstance(body, dict) else {})
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/publications/{pub_id}/reminder")
def api_reminder(pub_id: int):
    try:
        return partners.get_publication(pub_id)
    except Exception as e:
        raise HTTPException(404, str(e)) from e


@app.get("/import", response_class=HTMLResponse)
def import_page() -> HTMLResponse:
    return _html("import.html")


@app.get("/partners", response_class=HTMLResponse)
def partners_page() -> HTMLResponse:
    return _html("partners.html")


@app.get("/partners/{pid}", response_class=HTMLResponse)
def partner_page(pid: int) -> HTMLResponse:
    return _html("partner.html")


@app.get("/api/partners")
def api_partners(q: str = ""):
    try:
        return {"partners": partners.list_partners(q)}
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/partners")
def api_add_partner(body: PartnerIn):
    if not partners.ready_for_db(body.company, body.code):
        raise HTTPException(400, "нужны company и code")
    try:
        saved = partners.create_or_conflict(
            company=body.company,
            code=body.code,
            reg_url=body.reg_url,
            notion_page_url=body.notion_page_url,
            posting_dates_raw=body.posting_dates_raw,
            first_post_date=body.first_post_date,
            notes=body.notes,
            confirmed=body.confirmed,
            update_existing=body.update,
        )
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    if saved.get("conflict"):
        return JSONResponse(saved, status_code=409)
    return saved


POSTER_FIELDS = {"portrait": "poster_url", "square": "poster_square_url", "banner": "poster_banner_url"}


class PostersIn(BaseModel):
    badge_from: str = ""


def _fetch_bytes(url: str) -> bytes:
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (vc-conf-partner-decks)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def _old_badge(p: dict, badge_from: str = ""):
    from poster import badge_from_poster

    sources = [badge_from, p.get("poster_url") or "", p.get("poster_square_url") or ""]
    page = p.get("notion_page_url") or ""
    if notionmod.is_notion_url(page):
        try:
            sources += notionmod.page_image_urls(page)
        except Exception:
            pass
    for src in sources:
        if not src:
            continue
        try:
            b = badge_from_poster(_fetch_bytes(src))
        except Exception:
            b = None
        if b is not None:
            return b
    return None


@app.post("/api/partners/{pid}/posters")
def api_partner_posters(pid: int, body: PostersIn | None = None):
    """Re-render a media partner's main posters (current design) from stored data and save their links."""
    try:
        p = partners.get_partner(pid)
    except Exception as e:
        raise HTTPException(404, str(e)) from e
    if p.get("is_speaker"):
        raise HTTPException(400, "спикер-партнер: постеры спикерские, их не трогаю")
    if not store.configured():
        raise HTTPException(400, store.MISSING)
    logo = None
    try:
        info = _decode_logo_input(
            file_bytes=None, logo_url=p.get("logo_url") or "", website=p.get("website") or "",
            stored_url=p.get("logo_url") or "",
        )
        if info:
            logo = info["png"]
    except Exception:
        logo = None
    # Prefer the logo circle from the poster the partner already has (exactly what was approved).
    badge_img = _old_badge(p, (body.badge_from if body else "") or "")
    if badge_img is not None:
        logo = None
    elif logo is None:
        raise HTTPException(400, "нет лого: ни на старом постере, ни в карточке — постеры не трогаю")
    try:
        filled = fill_poster(p["company"], logo=logo, url=p.get("reg_url") or "", promo=p.get("code") or "",
                             logo_scale=p.get("logo_scale") or 0.7, badge_img=badge_img)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    names = {
        "portrait": ("poster_url", f"VC Conf poster — {p['company']}.png"),
        "square": ("poster_square_url", f"VC Conf poster — {p['company']} (LinkedIn).png"),
        "banner": ("poster_banner_url", f"VC Conf banner — {p['company']}.png"),
    }
    saved = {}
    for kind, (field, fname) in names.items():
        saved[field] = store.put_file(store.object_key(fname, "poster-mp"), filled[kind], fname, "image/png")
    out = partners.save_partner(pid, **saved)
    out["logo_found"] = "old poster" if badge_img is not None else "card"
    return out


@app.post("/api/partners/{pid}/swap-posters")
def api_swap_posters(pid: int):
    """Put the partner's current founder posters into its Notion page in place of the old ones; text untouched."""
    p = partners.get_partner(pid)
    if p.get("is_speaker"):
        raise HTTPException(400, "спикер-партнер: не трогаю")
    url = p.get("notion_page_url") or ""
    if not notionmod.is_notion_url(url):
        raise HTTPException(400, "у партнера нет страницы в Notion")
    try:
        done = notionmod.swap_poster_images(url, {
            "banner": p.get("poster_banner_url") or "",
            "square": p.get("poster_square_url") or "",
            "portrait": p.get("poster_url") or "",
        })
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    return {"swapped": sorted(done), "url": url}


@app.post("/api/partners/{pid}/investor-posters")
def api_investor_posters(pid: int):
    """Build the investor-audience posters (earlier design) for a partner and save their links."""
    from poster import fill_investor_posters

    try:
        p = partners.get_partner(pid)
    except Exception as e:
        raise HTTPException(404, str(e)) from e
    if not store.configured():
        raise HTTPException(400, store.MISSING)
    logo = None
    try:
        info = _decode_logo_input(
            file_bytes=None, logo_url=p.get("logo_url") or "", website=p.get("website") or "",
            stored_url=p.get("logo_url") or "",
        )
        if info:
            logo = info["png"]
    except Exception:
        logo = None
    try:
        files = fill_investor_posters(p["company"], logo, p.get("reg_url") or "", p.get("logo_scale") or 0.7,
                                      None if logo is not None else _old_badge(p))
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    names = {
        "portrait": ("inv_poster_url", f"VC Conf investor poster — {p['company']}.png"),
        "square": ("inv_poster_square_url", f"VC Conf investor poster — {p['company']} (LinkedIn).png"),
        "banner": ("inv_poster_banner_url", f"VC Conf investor banner — {p['company']}.png"),
    }
    saved = {}
    for kind, (field, fname) in names.items():
        saved[field] = store.put_file(store.object_key(fname, "poster-mp"), files[kind], fname, "image/png")
    return partners.save_partner(pid, **saved)


@app.get("/api/partners/{pid}/poster/{kind}")
def api_partner_poster(pid: int, kind: str):
    """Download one saved poster of a partner as a file (proxied, so the browser saves it)."""
    import urllib.request

    field = "logo_url" if kind == "logo" else POSTER_FIELDS.get(kind)
    if not field:
        raise HTTPException(404, "kind: portrait, square или banner")
    try:
        p = partners.get_partner(pid)
    except Exception as e:
        raise HTTPException(404, str(e)) from e
    url = (p or {}).get(field) or ""
    if not url:
        raise HTTPException(404, "у партнёра нет этого постера — пересобери материалы")
    last = None
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (vc-conf-partner-decks)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            break
        except Exception as e:
            last = e
    else:
        raise HTTPException(502, f"хранилище не ответило: {last}")
    name = Path(url.split("?")[0]).name or f"{kind}.png"
    ext = name.rsplit(".", 1)[-1].lower()
    mt = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "svg": "image/svg+xml"}.get(ext, "image/png")
    return Response(data, media_type=mt, headers={"Content-Disposition": _disposition(name)})


@app.get("/api/partners/{pid}")
def api_get_partner(pid: int):
    try:
        return partners.get_partner(pid)
    except Exception as e:
        raise HTTPException(404, str(e)) from e


@app.patch("/api/partners/{pid}")
def api_patch_partner(pid: int, body: PartnerPatch):
    try:
        return partners.save_partner(pid, **body.model_dump(exclude_none=True))
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/partners/{pid}/publications")
def api_add_pub(pid: int, body: PubCreate):
    try:
        return partners.add_publication(
            pid,
            date_value=date.fromisoformat(body.date),
            channel=body.channel,
            post_number=body.post_number,
            notes=body.notes,
            url=body.url,
        )
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/partners/{pid}/rebuild-preview")
def api_rebuild_preview(pid: int, body: RebuildIn):
    try:
        return partners.preview_rebuild(pid, body.posting_dates_raw, body.first_post_date)
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/partners/{pid}/rebuild")
def api_rebuild(pid: int, body: RebuildIn):
    try:
        return partners.apply_rebuild(pid, body.posting_dates_raw, body.first_post_date)
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/partners/{pid}/refresh-copy")
def api_refresh_copy(pid: int, body: RefreshCopyIn | None = None):
    """Rewrite one partner's materials page. Posters and publications stay."""
    fields = body.model_dump(exclude_none=True) if body else {}
    try:
        if fields:
            partners.save_partner(pid, **fields)
        partner = partners.get_partner(pid)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    page_fields = materials.kit_fields(partner)
    md = materials.markdown(**page_fields)
    if not store.configured():
        return {
            "title": materials.page_title(partner["company"]),
            "markdown": md,
            "html_url": "",
            "partner": partner,
            "hint": store.MISSING,
        }
    token = _busy_acquire("share", 1)
    if not token:
        raise HTTPException(409, _busy_snapshot()["message"])
    try:
        html = materials.html_page(**page_fields)
        html_name = f"{partner['company']} — materials.html"
        html_bytes = html.encode("utf-8")
        existing = partner.get("notion_page_url") or ""
        if notionmod.is_notion_url(existing):
            notionmod.replace_mp_page(existing, **page_fields)
            html_url = existing
            saved = partner
        else:
            html_url = store.replace_html(existing, html_bytes, html_name) or store.put_file(
                store.object_key(html_name, "poster-mp"),
                html_bytes,
                html_name,
                "text/html",
            )
            saved = partners.save_partner(pid, notion_page_url=html_url)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    finally:
        _busy_release(token)
    return {
        "title": materials.page_title(saved["company"]),
        "markdown": md,
        "html_url": html_url,
        "partner": saved,
    }


@app.post("/api/publications/{pub_id}/file")
async def api_pub_file(pub_id: int, file: UploadFile = File(...)):
    name = Path(file.filename or "").name.strip()
    ext = Path(name).suffix.lower()
    ctype = PROOF_TYPES.get(ext)
    if not name or not ctype:
        raise HTTPException(400, "нужен PDF, картинка или сохранённое письмо (.eml, .html)")
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "пустой файл")
    if len(raw) > PROOF_MAX:
        raise HTTPException(400, "файл больше 20 МБ")
    try:
        info = partners.get_publication(pub_id)
    except Exception as e:
        raise HTTPException(404, str(e)) from e
    pub = info["publication"]
    partner = info["partner"]
    key = store.object_key(
        f"{partner['id']}-{pub['date']}-{pub['channel']}-p{pub['post_number']}-{name}",
        folder="exits",
    )
    try:
        url = store.put_file(key, raw, name, ctype)
        saved = partners.update_publication(pub_id, file_url=url, file_name=name)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    return {**saved, "file_url": url, "file_name": name}


@app.patch("/api/publications/{pub_id}")
def api_patch_pub(pub_id: int, body: PubPatch):
    return import_patch_pub(pub_id, body)


@app.delete("/api/publications/{pub_id}")
def api_del_pub(pub_id: int):
    return import_del_pub(pub_id)


@app.get("/api/db")
def db_status():
    if not db.configured():
        return {"ok": False, "hint": db.MISSING}
    try:
        with db.connect() as conn:
            n = conn.execute("SELECT count(*) FROM partner").fetchone()[0]
        return {"ok": True, "partners": n}
    except Exception as e:
        msg = str(e)
        hint = ""
        if "channel_binding" in msg.lower():
            hint = "Убери channel_binding из DATABASE_URL в Neon/Render."
        return JSONResponse({"ok": False, "error": msg, "hint": hint}, status_code=503)


@app.get("/api/import/scan")
def import_scan():
    try:
        return {"scanned": partners.scan_r2_kits()}
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/import/from-r2")
def import_from_r2(body: ImportR2In = ImportR2In()):
    try:
        return partners.import_from_r2(skip_keys=body.skip)
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/import/partners")
def import_partners():
    try:
        return {"partners": partners.unconfirmed()}
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/import/partners")
def import_add_partner(body: PartnerIn):
    return api_add_partner(body)


@app.patch("/api/import/publications/{pub_id}")
def import_patch_pub(pub_id: int, body: PubPatch):
    fields = body.model_dump(exclude_none=True)
    if "date" in fields:
        fields["date"] = date.fromisoformat(fields["date"])
    try:
        return partners.update_publication(pub_id, **fields)
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.delete("/api/import/publications/{pub_id}")
def import_del_pub(pub_id: int):
    try:
        partners.delete_publication(pub_id)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@app.delete("/api/import/partners/{pid}")
def import_del_partner(pid: int):
    try:
        partners.delete_partner(pid)
    except Exception as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@app.post("/api/import/partners/{pid}/confirm")
def import_confirm(pid: int):
    try:
        return partners.confirm_partner(pid)
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.get("/cron/digest")
def cron_digest(key: str = ""):
    secret = os.environ.get("CRON_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "нет CRON_SECRET")
    if not key or len(key) != len(secret) or not secrets.compare_digest(key, secret):
        raise HTTPException(401, "bad key")
    try:
        return digest.cron_send()
    except Exception as e:
        raise HTTPException(400, str(e)) from e


# ---------------------------------------------------------------------------
# Agent API: one-call partner kits for an AI assistant (Bearer AGENT_TOKEN).
# ---------------------------------------------------------------------------


class AgentKitIn(BaseModel):
    company: str
    code: str = ""
    reg_url: str = ""
    website: str = ""
    logo_url: str = ""
    logo_scale: str = "70"
    first_name: str = ""
    posting_dates: str = ""
    first_post_date: str = ""
    confirmed: bool = True
    is_speaker: bool = False
    speaker_name: str = ""
    speaker_role: str = ""
    speaker_topic: str = ""
    photo_url: str = ""
    partner_id: int = 0


@app.get("/api/agent/guide")
def api_agent_guide():
    path = Path(__file__).with_name("AGENT_API.md")
    return Response(path.read_text(encoding="utf-8") if path.exists() else "", media_type="text/markdown")


@app.post("/api/agent/kit")
async def api_agent_kit(body: AgentKitIn):
    """Build posters + materials page for a partner in one call (create or update)."""
    import json as _json

    filled = await poster_fill(
        company=body.company,
        name="",
        first_name=body.first_name,
        posting_dates=body.posting_dates,
        first_post_date=body.first_post_date,
        confirmed="1" if body.confirmed else "",
        is_speaker="1" if body.is_speaker else "",
        speaker_name=body.speaker_name,
        speaker_role=body.speaker_role,
        speaker_topic=body.speaker_topic,
        logo_scale=body.logo_scale,
        url=body.reg_url,
        promo=body.code,
        website=body.website,
        logo_url=(body.photo_url if body.is_speaker and body.photo_url else body.logo_url),
        partner_id=str(body.partner_id or ""),
        logo=None,
        photo=None,
        filename_pattern="",
    )
    fill = _json.loads(filled.body)
    result = poster_materials(fill["id"])
    out = _json.loads(result.body)
    out["logo_warn"] = fill.get("logo_warn") or ""
    out["fill_id"] = fill["id"]
    return out


@app.get("/health")
def health():
    return {"ok": True}


@app.on_event("startup")
def _telegram_webhook_on_boot():
    threading.Thread(target=digest.ensure_webhook, daemon=True).start()


if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8765")),
    )
