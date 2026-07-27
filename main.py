import os
import re
import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

# override=True so local .env wins over a stale shell GEMINI_MODEL=gemini-2.5-flash
load_dotenv(override=True)

from services.mal_service import MALService
from services.ai_service import AIService
from services.news_service import NewsService

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("hyper_anime_finder")

mal_service = MALService()
ai_service = AIService()
news_service = NewsService()


def _client_ip(request: Request) -> str:
    """Rate-limit key that works behind Render/other reverse proxies."""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


limiter = Limiter(key_func=_client_ip)

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await mal_service.close()
    await news_service.close()
    await ai_service.close()

app = FastAPI(
    title="Hyper-Specific Mood & Trope Finder for Anime & Manga",
    description="Pencari anime/manga berbasis situasi dan trope spesifik dengan AI & MyAnimeList API",
    version="1.0.0",
    lifespan=lifespan
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Enable CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

class SearchRequest(BaseModel):
    # max_length protects the (quota-limited) AI API from abusive giant prompts.
    prompt: str = Field(min_length=1, max_length=500)
    media_type: Optional[str] = "anime" # 'anime' or 'manga'

# Preset Trope Pills for quick selection
PRESET_TROPES = [
    {
        "label": "Romance MC Tidak Peka",
        "label_en": "Dense Romance MC",
        "prompt": "Cari anime romantis yang karakter utamanya tidak peka, tapi ending-nya tidak menggantung.",
        "prompt_en": "Search for romance anime with a dense main character and a conclusive ending.",
        "category": "Romance",
        "type": "anime"
    },
    {
        "label": "Manga Isekai Bisnis/Jualan",
        "label_en": "Isekai Merchant Manga",
        "prompt": "Cari manga isekai yang MC-nya fokus jualan/bisnis, bukan bertarung.",
        "prompt_en": "Search for isekai manga where the main character focuses on business and merchant trading rather than fighting.",
        "category": "Isekai",
        "type": "manga"
    },
    {
        "label": "MC Overpowered Pura-pura Lemah",
        "label_en": "Overpowered MC Hiding Power",
        "prompt": "Cari anime fantasi dengan MC super kuat tapi sengaja menyembunyikan kekuatannya dari teman-temannya.",
        "prompt_en": "Search for fantasy anime with an overpowered MC who intentionally hides their true strength from everyone.",
        "category": "Action",
        "type": "anime"
    },
    {
        "label": "Wholesome Slice of Life Cuteness",
        "label_en": "Wholesome Slice of Life",
        "prompt": "Cari anime slice of life yang sangat tenang, wholesome, tanpa drama berat untuk penyembuhan stres.",
        "prompt_en": "Search for calm, wholesome slice of life anime with zero heavy drama for stress relief.",
        "category": "Healing",
        "type": "anime"
    },
    {
        "label": "Manga Thriller Psychological Mind Games",
        "label_en": "Psychological Mind Games Manga",
        "prompt": "Cari manga misteri psikologis dengan pertarungan adu otak intens ala Death Note atau Liar Game.",
        "prompt_en": "Search for psychological mystery manga featuring intense mind games like Death Note or Liar Game.",
        "category": "Thriller",
        "type": "manga"
    }
]

@app.get("/api/health")
async def health_check():
    has_mal_client = bool(mal_service.mal_client_id)
    ai_active = ai_service.is_ai_active()

    return {
        "status": "online",
        "ai_engine": ai_service.active_engine_name(),
        "ai_active": ai_active,
        "gemini_active": ai_active,  # backward-compatible for frontend badge
        "ai_provider": getattr(ai_service, "active_provider", None),
        "anilist_active": True,
        "mal_client_id_active": has_mal_client,
        "data_source": "Dual Database: AniList GraphQL + Official MyAnimeList API v2"
    }

@app.get("/api/tropes")
async def get_preset_tropes():
    return PRESET_TROPES

@app.get("/api/featured")
async def get_featured(media_type: str = "anime"):
    normalized_type = "manga" if media_type.lower() == "manga" else "anime"
    items = await mal_service.get_top_items(type_str=normalized_type, limit=6)
    return {"media_type": normalized_type, "items": items}

@app.get("/api/news")
async def get_latest_news():
    news = await news_service.fetch_latest_news()
    return {"count": len(news), "items": news}

@app.post("/api/search")
@limiter.limit("10/minute")
async def search_tropes(request: Request, req: SearchRequest):
    prompt = req.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt search tidak boleh kosong.")

    media_type = "manga" if req.media_type and req.media_type.lower() == "manga" else "anime"
    logger.info(f"Processing query: '{prompt}' [Media: {media_type}]")

    try:
        # ─────────────────────────────────────────────────────────────────────
        # PRIMARY WORKFLOW: cloud AI recommends titles directly (ONE API CALL)
        # ─────────────────────────────────────────────────────────────────────
        ai_recs = await ai_service.recommend(prompt, media_type=media_type)

    except Exception as e:
        logger.error(f"AI recommend failed: {e}", exc_info=True)
        ai_recs = None

    if ai_recs:
        engine_label = getattr(ai_service, "active_provider", None) or "ai"
        logger.info(f"{engine_label} recommended {len(ai_recs)} titles. Fetching metadata...")

        # Step 2: Fetch MAL/AniList metadata for each recommended title
        final_results = []
        fetch_tasks = []
        for rec in ai_recs:
            title = rec.get("title") or ""
            if title:
                fetch_tasks.append((rec, mal_service.search_by_title(title, type_str=media_type)))

        # Run all metadata fetches concurrently
        results_raw = await asyncio.gather(*[task for _, task in fetch_tasks], return_exceptions=True)

        seen_ids = set()
        seen_titles = set()
        for (rec, _), meta in zip(fetch_tasks, results_raw):
            if isinstance(meta, Exception) or not meta:
                title_key = re.sub(r"[^a-z0-9]", "", (rec.get("title") or "").lower())
                if title_key and title_key in seen_titles:
                    continue
                if title_key:
                    seen_titles.add(title_key)
                # Build minimal fallback card from AI data only
                final_results.append({
                    "title": rec.get("title", ""),
                    "title_english": rec.get("title", ""),
                    "image_url": None,
                    "score": None,
                    "episodes": None,
                    "status": None,
                    "genres": rec.get("trope_tags", []),
                    "tags": rec.get("trope_tags", []),
                    "synopsis": "",
                    "url": None,
                    "anilist_url": None,
                    "type": media_type.upper(),
                    "match_score": int(rec.get("match_score") or 85),
                    "why_it_matches": rec.get("why_it_matches", ""),
                    "trope_tags": rec.get("trope_tags", [])[:4],
                    "media_category": media_type,
                    "score_rank": float(rec.get("match_score") or 85)
                })
            else:
                item = meta
                id_key = item.get("mal_id") or item.get("anilist_id") or item.get("id")
                title_key = re.sub(
                    r"[^a-z0-9]",
                    "",
                    (item.get("title") or item.get("title_english") or rec.get("title") or "").lower(),
                )
                if id_key is not None and id_key in seen_ids:
                    continue
                if title_key and title_key in seen_titles:
                    continue
                if id_key is not None:
                    seen_ids.add(id_key)
                if title_key:
                    seen_titles.add(title_key)
                item["match_score"] = int(rec.get("match_score") or 85)
                item["why_it_matches"] = rec.get("why_it_matches", "")
                item["trope_tags"] = (rec.get("trope_tags") or item.get("tags") or item.get("genres") or [])[:4]
                item["score_rank"] = float(rec.get("match_score") or 85)
                final_results.append(item)

        # Sort by AI match_score descending
        final_results.sort(key=lambda x: x.get("match_score", 0), reverse=True)

        return {
            "prompt": prompt,
            "search_meta": {
                "keywords": [prompt],
                "target_tropes": list({t for r in ai_recs for t in r.get("trope_tags", [])}),
                "exclude_tropes": [],
                "media_type": media_type,
                "engine": getattr(ai_service, "active_model", None) or ai_service.gemini_model
            },
            "results": final_results
        }

    # FALLBACK: cloud AI unavailable → use local keyword engine
    logger.info("Cloud AI unavailable, falling back to local keyword engine...")

    parse_result = await ai_service.parse_query(prompt, default_media_type=media_type)
    logger.info(f"Parsed strategy -> Keywords: {parse_result.keywords}, Target Tropes: {parse_result.target_tropes}")

    candidates = await mal_service.fetch_candidates(
        keywords=parse_result.keywords,
        target_tropes=parse_result.target_tropes,
        anilist_tags=parse_result.anilist_tags,
        genres=parse_result.genres,
        clean_keyword=parse_result.clean_keyword,
        type_str=parse_result.media_type,
        limit=25
    )

    if not candidates:
        return {
            "prompt": prompt,
            "search_meta": {
                "keywords": parse_result.keywords,
                "target_tropes": parse_result.target_tropes,
                "media_type": parse_result.media_type
            },
            "results": []
        }

    evaluations = await ai_service.rerank_and_explain(
        user_prompt=prompt,
        target_tropes=parse_result.target_tropes,
        exclude_tropes=parse_result.exclude_tropes,
        candidates=candidates
    )

    final_results = []
    for cand in candidates:
        mal_id = cand.get("mal_id")
        anilist_id = cand.get("anilist_id")
        title_key = cand.get("title", "").lower().strip()
        clean_t = re.sub(r'[^a-zA-Z0-9\s]', '', title_key).strip()

        ev = evaluations.get(title_key) or evaluations.get(clean_t) or (evaluations.get(mal_id) if mal_id else None) or (evaluations.get(anilist_id) if anilist_id else None)

        if not ev:
            # Loose fallback matching: only accept substantial overlaps (>= 8 chars)
            # so an explanation for one title can't get glued onto an unrelated one.
            for k, val in evaluations.items():
                if isinstance(k, str) and min(len(k), len(title_key)) >= 8 and (k in title_key or title_key in k):
                    ev = val
                    break

        match_score = ev.match_score if ev else cand.get("match_score", 0)
        why_matches = ev.why_it_matches if ev else cand.get("why_it_matches", "")
        trope_tags = (ev.trope_tags if ev else (cand.get("tags") or cand.get("genres") or []))[:4]

        if match_score > 0 and why_matches and "Tidak cocok" not in why_matches:
            cand_copy = dict(cand)
            cand_copy["match_score"] = match_score
            cand_copy["why_it_matches"] = why_matches
            cand_copy["trope_tags"] = trope_tags
            final_results.append(cand_copy)

    final_results.sort(
        key=lambda x: (x.get("match_score", 0), x.get("score_rank", 0), x.get("score") or x.get("anilist_score") or 0.0),
        reverse=True
    )

    return {
        "prompt": prompt,
        "search_meta": {
            "keywords": parse_result.keywords,
            "target_tropes": parse_result.target_tropes,
            "exclude_tropes": parse_result.exclude_tropes,
            "media_type": parse_result.media_type
        },
        "results": final_results
    }

# Serve Static Frontend Files
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.api_route("/", methods=["GET", "HEAD"])
async def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    return FileResponse(index_file)

@app.get("/favicon.ico", include_in_schema=False)
@app.get("/static/favicon.ico", include_in_schema=False)
async def serve_favicon():
    favicon_file = os.path.join(STATIC_DIR, "favicon.ico")
    if os.path.exists(favicon_file):
        return FileResponse(favicon_file, media_type="image/x-icon")
    root_favicon = os.path.join(BASE_DIR, "favicon.ico")
    if os.path.exists(root_favicon):
        return FileResponse(root_favicon, media_type="image/x-icon")
    raise HTTPException(status_code=404, detail="Favicon file not found")


@app.api_route("/robots.txt", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def get_robots_txt():
    # HEAD must succeed — Googlebot/Search Console often probe with HEAD first.
    # If HEAD 405s, Google may keep a stale cached robots.txt (previously Disallow: /).
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "\n"
        "User-agent: Googlebot\n"
        "Allow: /\n"
        "\n"
        "User-agent: Googlebot-Image\n"
        "Allow: /\n"
        "\n"
        "Sitemap: https://anitrope.web.id/sitemap.xml\n"
    )
    return PlainTextResponse(
        content=body,
        media_type="text/plain; charset=utf-8",
        headers={
            "Cache-Control": "no-cache, max-age=0, must-revalidate",
        },
    )

@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
async def get_sitemap_xml():
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://anitrope.web.id/</loc>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>"""
    return Response(
        content=xml_content,
        media_type="application/xml",
        headers={
            "Cache-Control": "no-cache, max-age=0, must-revalidate",
        },
    )

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host="127.0.0.1", port=port, reload=True)
