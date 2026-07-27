import os
import re
import json
import time
import hashlib
import logging
import httpx
from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from deep_translator import GoogleTranslator

load_dotenv(override=True)

logger = logging.getLogger(__name__)

# Models that return 404 for many new AI Studio keys ("no longer available to new users").
_RETIRED_GEMINI_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
}
_GEMINI_MODEL_FALLBACKS = ("gemini-flash-latest", "gemini-3.6-flash", "gemini-3.5-flash")

# App-level recommend cache: identical queries skip the LLM entirely (best quota saver).
_RECOMMEND_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
try:
    _RECOMMEND_CACHE_TTL_SEC = float(os.getenv("AI_CACHE_TTL_SEC", "3600"))
except ValueError:
    _RECOMMEND_CACHE_TTL_SEC = 3600.0
try:
    _RECOMMEND_CACHE_MAX = int(os.getenv("AI_CACHE_MAX_ENTRIES", "200"))
except ValueError:
    _RECOMMEND_CACHE_MAX = 200

# Static system prompt (no per-request fields) so Groq prompt-prefix caching can hit.
# Keep this text identical across requests — quality comes from the enriched user message.
_RECOMMEND_SYSTEM_PROMPT = (
    "You are an expert anime/manga trope matcher. Recommend titles that match the user's "
    "SPECIFIC situation or trope — not merely the same broad genre or popularity.\n"
    "Rules:\n"
    "1. Prioritize concrete plot/situation overlap over famous-but-wrong titles.\n"
    "2. Never invent plot details. If unsure a title fits, skip it.\n"
    "3. If HINT titles are listed and they fit, prioritize them, then add other strong matches.\n"
    "4. Deduplicate the same series (romaji vs English = one entry). Prefer one official title form.\n"
    "5. Recommend up to 4 titles of the requested medium only.\n"
    "6. Output ONLY a JSON array (no markdown). Each object must have:\n"
    "   - title: official English OR romaji (string, single form, no slash aliases)\n"
    "   - match_score: integer 70-99\n"
    "   - why_it_matches: ONE short sentence (max 25 words) in the SAME language as User request, "
    "citing the concrete matching element.\n"
    "7. The user message starts with [media=anime|manga]."
)

# Cache schema version — bump when recommend prompt/enrichment changes so stale bad hits expire.
_RECOMMEND_CACHE_VERSION = "v2"

# Expand legacy multi-title hint blobs into discrete searchable titles.
_HINT_TITLE_EXPAND = {
    "Kusuriya no Hitorigoto Apothecary Diaries": [
        "Kusuriya no Hitorigoto",
        "The Apothecary Diaries",
    ],
    "Sousou no Frieren Fumetsu no Anata e": [
        "Sousou no Frieren",
        "Fumetsu no Anata e",
    ],
    "Mieruko Natsume Yuujinchou Mob Psycho": [
        "Mieruko-chan",
        "Natsume Yuujinchou",
        "Mob Psycho 100",
    ],
    "Tokyo Revengers Erased Steins Gate": [
        "Tokyo Revengers",
        "Erased",
        "Steins;Gate",
    ],
    "Overlord Log Horizon Sword Art Online": [
        "Overlord",
        "Log Horizon",
        "Sword Art Online",
    ],
    "Kenka Bancho Otome Ouran High School Host Club": [
        "Kenka Banchou Otome",
        "Ouran High School Host Club",
    ],
    "Hamefura Otome Game Villainess": [
        "My Next Life as a Villainess",
    ],
    "Hataraku Maou-sama Devil Part Timer": [
        "Hataraku Maou-sama!",
    ],
    "Banished from the Heros Party Shin no Nakama": [
        "Banished From The Hero's Party",
    ],
    "Kishuku Gakkou no Juliet Boarding School Juliet": [
        "Boarding School Juliet",
    ],
    "Code Geass Lelouch": ["Code Geass"],
    "Mushoku Tensei Jobless Reincarnation": ["Mushoku Tensei"],
}
# Intelligent English & Contextual Stop Words
ENGLISH_STOP_WORDS = {
    'anime', 'manga', 'about', 'whose', 'main', 'character', 'characters', 'wants', 'become', 'lead', 'hero', 'heroine',
    'the', 'to', 'be', 'a', 'an', 'and', 'or', 'in', 'on', 'with', 'without', 'where', 'who', 'whom',
    'which', 'that', 'when', 'want', 'wanted', 'looking', 'look', 'looks', 'find', 'finds', 'finding', 'show', 'shows', 'showing', 'series', 'from',
    'is', 'are', 'was', 'were', 'been', 'being', 'for', 'very', 'like', 'likes', 'some', 'has', 'have', 'having', 'had',
    'his', 'her', 'their', 'my', 'your', 'its', 'our', 'this', 'these', 'those', 'there', 'here',
    'but', 'however', 'yet', 'still', 'although', 'though', 'even', 'then', 'than',
    'so', 'such', 'too', 'also', 'just', 'more', 'most', 'less', 'least', 'good', 'bad', 'best', 'top', 'great', 'awesome',
    'consecutive', 'continuous', 'row', 'consecutively', 'ending', 'end', 'ends', 'leave', 'leaves', 'finish', 'finished',
    'protagonist', 'protagonists', 'story', 'plot', 'theme', 'tropes', 'trope', 'tapi', 'yang', 'dan', 'atau', 'dengan', 'tanpa',
    'dnegan', 'dengan', 'nya', 'banget', 'bgt', 'really', 'medicine', 'does', 'doesn', 'doesnt', 'dont', 'don', 'did', 'didn',
    'isn', 'isnt', 'not', 'no', 'give', 'gives', 'giving', 'recommend', 'recommends', 'recommending', 'recommendation', 'recommendations',
    'suggestion', 'suggestions', 'suggest', 'suggests', 'suggesting', 'tell', 'tells', 'telling', 'ask', 'asks', 'asking',
    'please', 'can', 'could', 'would', 'should', 'will', 'any', 'some', 'one', 'two', 'three', 'thing', 'things', 'type', 'types',
    'category', 'categories', 'genre', 'genres', 'setting', 'settings', 'background', 'backgrounds', 'atmosphere', 'vibe', 'vibes',
    'used', 'uses', 'use', 'plays', 'play', 'playing', 'turns', 'turn', 'turned', 'turning', 'became', 'become', 'becomes', 'former', 'formerly',
    'represent', 'represents', 'representing', 'major', 'human', 'humans', 'another', 'world', 'figure', 'figures', 'person', 'people', 'someone', 'somebody', 'summoned', 'summons', 'summon',
    'wastes', 'wasting', 'waste', 'spending', 'spends', 'spend', 'lives', 'living', 'shows', 'brings', 'gets', 'getting', 'trying', 'tries', 'try',
    'see', 'sees', 'seeing', 'forms', 'forming', 'fake', 'fakes', 'back', 'middle', 'school', 'first', 'second', 'dies', 'enters',
    'girl', 'boy', 'man', 'woman', 'after', 'defeating', 'enemy', 'village', 'farmer', 'trader', 'work', 'working', 'thrown',
    'look', 'for', 'into', 'onto', 'upon', 'young', 'poor', 'rich', 'rises', 'rising', 'takes', 'gives', 'makes', 'made', 'fuses', 'fusing',
    'becomes', 'became', 'tries', 'tried', 'uncover', 'uncovers', 'rebuilt', 'rebuilds', 'rebuild', 'scratch', 'power', 'uses', 'using', 'attempts', 'attempting',
    'super', 'strong', 'strength', 'friends', 'deliberately', 'hides'
}

SLANG_TYPO_MAP = {
    r'\bdnegan\b': 'dengan',
    r'\bpante\b': 'panti',
    r'\bkaka\b': 'kakak',
    r'\badiik\b': 'adik',
    r'\bnggak\b|\bgak\b|\bga\b|\bndak\b': 'tidak',
    r'\bbgt\b|\banget\b': 'banget',
    r'\bdisguis\b|\bdissguis\b': 'disguise',
    r'\bop\b': 'overpowered',
    r'\bmc\s*nya\b|\bmcnya\b|\bchara\s*nya\b|\bchar\s*nya\b': 'main character',
    r'\bending\s*nya\b|\bendingnya\b': 'ending',
    r'\braja\s+bajak\s+laut\b': 'pirate king one piece',
    r'\bdewa\s+kematian\b': 'death god shinigami death note',
    r'\bbuku\s+catatan\b|\bbuku\s+kematian\b': 'death note notebook',
    r'\bpanti\s+asuhan\b|\banak\s+asuh\b': 'orphanage orphan',
    r'\bkekuatan\s+alkimia\b|\balkimia\b': 'fullmetal alchemy',
    r'\braja\s+iblis\b': 'demon king',
    r'\bdunia\s+lain\b': 'another world isekai',
    r'\bga\s+ada\s+obat\b|\bgak\s+ada\s+obat\b': 'overpowered unstoppable',
    r'\bkaya\s+raya\b|\bhambur\s+hamburkan\b|\bsultan\b': 'rich wealthy money millionaire'
}

GLOBAL_TROPE_INTENT_MAP = {
    r'\b(viking|vikings|vinland)\b': ['viking', 'vinland'],
    r'\b(sadness|sad|grief|tragedy|tragic|depressing|suffering|tears|crying|pain|kesedihan|sedih|derita)\b': ['tragedy', 'drama'],
    r'\b(happy ending|good ending|wholesome|comforting|ending good|ending nya good|happy)\b': ['happy ending'],
    r'\b(alchemy|alkimia|alchemist)\b': ['alchemy', 'fullmetal'],
    r'\b(pirate|pirates|bajak laut)\b': ['pirates', 'sea'],
    r'\b(rich|wealth|wealthy|millionaire|billionaire|money|uang|kaya|hambur|hamburkan|sultan)\b': ['wealth', 'economics'],
    r'\b(ghost|ghosts|spirit|spirits|hantu|roh|gaib|yokai|youkai)\b': ['supernatural', 'ghost'],
    r'\b(time loop|time travel|perjalanan waktu|pengulang waktu|memutar waktu|looping)\b': ['time manipulation', 'time travel'],
    r'\b(kerajaan|bikin kerajaan|membangun|build kingdom|kingdom building|crafting)\b': ['kingdom building', 'isekai'],
    r'\b(pura-pura pacaran|pacar sewaan|kontrak|fake relationship|fake dating|contract marriage)\b': ['fake relationship', 'romance'],
    r'\b(gambling|judi|adu otak|mind games|psychological games|kakegurui)\b': ['mind games', 'gambling'],
    r'\b(dokter|doctor|obat|farmasi|pharmacist|medical|apoteker)\b': ['medicine', 'workplace'],
    r'\b(mafia|crime|kejahatan|kriminal|geng|gang|gangster|yakuza|bos mafia)\b': ['crime', 'mafia'],
    r'\b(sepak bola|bola|soccer|football|bluelock|haikyuu)\b': ['sports', 'soccer'],
    r'\b(detektif|detective|kasus|pembunuhan|misteri|murder|mystery)\b': ['mystery', 'detective'],
    r'\b(virtual reality|vr game|game virtual|terjebak di game|trapped in game)\b': ['virtual world', 'video games'],
    r'\b(band|musik|music|gitar|guitarist|pemalu|shy|bocchi)\b': ['music', 'band'],
    r'\b(ninja|shinobi|hokage)\b': ['ninja', 'shinobi'],
    r'\b(samurai|ronin|katana)\b': ['samurai', 'sword'],
    r'\b(romance|romantic|love|cinta|romantis)\b': ['romance', 'love'],
    r'\b(yuri|girls love|lesbian)\b': ['yuri', 'girls love'],
    r'\b(revenge|vengeance|dendam)\b': ['revenge', 'anti-hero'],
    r'\b(overpowered|op mc|overpowered mc|kuat|terkuat|unstoppable)\b': ['overpowered', 'action'],
    r'\b(hides|hide|hidden|secret|disguise|menyembunyikan|sembunyi)\b': ['secret identity', 'person in hiding', 'hiding power']
}

TAG_TRANSLATIONS_ID = {
    "Revenge": "Balas Dendam",
    "Dense Protagonist": "Karakter Utama Tidak Peka",
    "Secret Identity": "Identitas Rahasia",
    "Person in Hiding": "Menyembunyikan Kekuatan",
    "Overpowered": "Kekuatan Super Overpowered",
    "Anti-Hero": "Karakter Anti-Hero",
    "Romance": "Kisah Romantis",
    "Food": "Kompetisi Memasak / Kuliner",
    "Cooking": "Memasak",
    "Viking": "Latar Belakang Viking",
    "Orphan": "Panti Asuhan / Yatim Piatu",
    "Tragedy": "Tragedi / Kesedihan",
    "Drama": "Drama Emosional",
    "Happy Ending": "Ending Bahagia (Good Ending)",
    "Action": "Aksi Pertarungan",
    "Fantasy": "Fantasi",
    "Comedy": "Komedi Lucu",
    "Isekai": "Dunia Lain (Isekai)",
    "Time Travel": "Perjalanan Waktu",
    "Yuri": "Girls Love (Yuri)",
    "Historical": "Sejarah Masa Lalu",
    "School": "Kehidupan Sekolah",
    "Magic": "Sihir & Keajaiban",
    "Psychological": "Psikologis Adu Otak",
    "Thriller": "Ketegangan Thriller",
    "Gourmet": "Dunia Kuliner"
}

from pydantic import BaseModel, Field, field_validator

class QueryParseResult(BaseModel):
    media_type: str = Field(default="anime", description="'anime' or 'manga'")
    keywords: List[str] = Field(default_factory=list, description="1 to 4 concise English search keywords")
    target_tropes: List[str] = Field(default_factory=list, description="List of hyper-specific tropes or situations requested by user")
    exclude_tropes: List[str] = Field(default_factory=list, description="List of tropes or elements explicitly disliked/excluded by user")
    genres: List[str] = Field(default_factory=list, description="List of valid genres")
    anilist_tags: List[str] = Field(default_factory=list, description="List of precise AniList tag names")
    clean_keyword: Any = Field(default="", description="Short 1-2 word search string if necessary")
    english_paraphrase: str = Field(default="", description="English translation/paraphrase of the user prompt")
    hint_titles: List[str] = Field(
        default_factory=list,
        description="Soft title hints from local trope maps (not forced results)",
    )

    @field_validator("clean_keyword", mode="before")
    def _clean_kw_validator(cls, v):
        if isinstance(v, list):
            return ", ".join([str(x) for x in v if str(x).strip()])
        return str(v or "")

class ItemEvaluation(BaseModel):
    mal_id: Optional[int] = None
    title: str = ""
    match_score: int = Field(default=85, description="Relevance score from 0 to 100 based on requested tropes")
    why_it_matches: str = Field(
        default="",
        description=(
            "Concise 1-2 sentence (max 30 words) explanation in the user prompt language explaining WHY AI CHOSE THIS ANIME. "
            "MUST explain specific character actions or story mechanisms that match the user request. "
        )
    )
    trope_tags: List[str] = Field(default_factory=list, description="2-4 matching trope tags for this item")

class RerankResult(BaseModel):
    evaluations: List[ItemEvaluation]


GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GROK_BASE_URL = "https://api.x.ai/v1"
DEFAULT_GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class AIService:
    """AI recommendation engine.

    Priority: Groq (free) -> optional paid xAI Grok -> Gemini -> local keyword engine.
    """

    def __init__(self):
        groq_key = (os.getenv("GROQ_API_KEY") or "").strip()
        grok_key = (os.getenv("GROK_API_KEY") or os.getenv("XAI_API_KEY") or "").strip()

        # Prefer Groq free tier when configured; xAI Grok is paid-credit and optional.
        if groq_key and not groq_key.startswith("your_"):
            self.openai_provider = "groq"
            self.openai_api_key = groq_key
            self.openai_base_url = (os.getenv("GROQ_BASE_URL") or DEFAULT_GROQ_BASE_URL).rstrip("/")
            self.openai_model = (os.getenv("GROQ_MODEL") or "llama-3.1-8b-instant").strip()
        elif grok_key and not grok_key.startswith("your_"):
            self.openai_provider = "grok"
            self.openai_api_key = grok_key
            self.openai_base_url = (os.getenv("GROK_BASE_URL") or DEFAULT_GROK_BASE_URL).rstrip("/")
            self.openai_model = (os.getenv("GROK_MODEL") or "grok-4.3").strip()
        else:
            self.openai_provider = "none"
            self.openai_api_key = None
            self.openai_base_url = DEFAULT_GROQ_BASE_URL
            self.openai_model = "llama-3.1-8b-instant"

        # Secondary: Gemini
        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        self.gemini_api_key = gemini_key if gemini_key and not gemini_key.startswith("your_") else None
        # Keep legacy attribute name used by a few call sites during transition
        self.api_key = self.gemini_api_key

        configured = (os.getenv("GEMINI_MODEL") or "gemini-flash-latest").strip()
        if configured in _RETIRED_GEMINI_MODELS:
            logger.warning(
                f"GEMINI_MODEL={configured} is blocked for many new keys; "
                f"using {_GEMINI_MODEL_FALLBACKS[0]} instead."
            )
            configured = _GEMINI_MODEL_FALLBACKS[0]
        self.gemini_model = configured

        try:
            self.timeout_sec = float(os.getenv("AI_TIMEOUT_SEC") or os.getenv("GEMINI_TIMEOUT_SEC") or "45")
        except ValueError:
            self.timeout_sec = 45.0

        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout_sec, connect=10.0),
            headers={"Content-Type": "application/json"}
        )

        if self.openai_api_key:
            self.active_model = self.openai_model
            self.active_provider = self.openai_provider
        elif self.gemini_api_key:
            self.active_model = self.gemini_model
            self.active_provider = "gemini"
        else:
            self.active_model = None
            self.active_provider = "local"

        logger.info(
            "AIService ready | primary=%s model=%s | gemini=%s",
            f"openai/{self.openai_provider}" if self.openai_api_key else "none",
            self.openai_model if self.openai_api_key else "-",
            "on" if self.gemini_api_key else "off",
        )

    async def close(self):
        await self.client.aclose()

    def is_ai_active(self) -> bool:
        return bool(self.openai_api_key or self.gemini_api_key)

    def is_gemini_active(self) -> bool:
        """Backward-compatible: True when any cloud AI is configured."""
        return self.is_ai_active()

    def active_engine_name(self) -> str:
        if self.openai_api_key and self.active_provider in ("grok", "groq"):
            label = "Grok" if self.active_provider == "grok" else "Groq"
            return f"{label} ({self.active_model or self.openai_model})"
        if self.gemini_api_key:
            return f"Google Gemini ({self.gemini_model})"
        return "Local Fast Concept Engine"

    async def _call_openai_compatible_api(
        self, prompt: str, system_prompt: str = "", max_tokens: int = 2048
    ) -> Optional[str]:
        """OpenAI-compatible chat completions (Grok proxy / Groq)."""
        if not self.openai_api_key:
            return None

        url = f"{self.openai_base_url}/chat/completions"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        body: Dict[str, Any] = {
            "model": self.openai_model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": max_tokens,
        }

        try:
            r = await self.client.post(
                url,
                json=body,
                headers={"Authorization": f"Bearer {self.openai_api_key}"},
            )
            if r.status_code == 200:
                data = r.json()
                usage = data.get("usage") or {}
                details = usage.get("prompt_tokens_details") or {}
                cached = details.get("cached_tokens") or usage.get("cached_tokens") or 0
                prompt_tok = usage.get("prompt_tokens")
                completion_tok = usage.get("completion_tokens")
                if prompt_tok is not None:
                    logger.info(
                        f"{self.openai_provider} usage | prompt={prompt_tok} "
                        f"cached={cached} completion={completion_tok}"
                    )
                choices = data.get("choices") or []
                if choices:
                    msg = choices[0].get("message") or {}
                    text = (msg.get("content") or "").strip()
                    if text:
                        self.active_provider = self.openai_provider
                        self.active_model = self.openai_model
                        return text
                logger.warning(f"{self.openai_provider} returned empty choices: {str(data)[:200]}")
                return None
            if r.status_code == 429:
                logger.warning(f"{self.openai_provider} rate limit (429) — trying next engine.")
                return None
            logger.warning(f"{self.openai_provider} HTTP {r.status_code}: {r.text[:250]}")
            return None
        except httpx.TimeoutException as e:
            logger.warning(f"{self.openai_provider} timeout ({type(e).__name__}): {e}")
            return None
        except Exception as e:
            logger.warning(f"{self.openai_provider} exception ({type(e).__name__}): {e}")
            return None

    @staticmethod
    def _recommend_cache_key(user_prompt: str, media_type: str) -> str:
        normalized = re.sub(r"\s+", " ", (user_prompt or "").strip().lower())
        raw = f"{_RECOMMEND_CACHE_VERSION}|{media_type.strip().lower()}|{normalized}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _recommend_cache_get(cache_key: str) -> Optional[List[Dict[str, Any]]]:
        entry = _RECOMMEND_CACHE.get(cache_key)
        if not entry:
            return None
        expires_at, payload = entry
        if time.monotonic() > expires_at:
            _RECOMMEND_CACHE.pop(cache_key, None)
            return None
        return [dict(item) for item in payload]

    @staticmethod
    def _recommend_cache_put(cache_key: str, recs: List[Dict[str, Any]]) -> None:
        if _RECOMMEND_CACHE_TTL_SEC <= 0:
            return
        # Evict oldest entries if over capacity
        while len(_RECOMMEND_CACHE) >= _RECOMMEND_CACHE_MAX:
            oldest_key = next(iter(_RECOMMEND_CACHE))
            _RECOMMEND_CACHE.pop(oldest_key, None)
        _RECOMMEND_CACHE[cache_key] = (
            time.monotonic() + _RECOMMEND_CACHE_TTL_SEC,
            [dict(item) for item in recs],
        )
    def _build_generation_config(self, model: str, max_tokens: int) -> Dict[str, Any]:
        # Do NOT send thinkingConfig — gemini-flash-latest / gemini-3.6-flash return
        # HTTP 400 INVALID_ARGUMENT when thinkingBudget is present (verified live).
        return {
            "temperature": 0.2,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json"
        }

    async def _call_gemini_api(self, prompt: str, system_prompt: str = "", max_tokens: int = 2048) -> Optional[str]:
        if not self.gemini_api_key:
            return None

        # Try configured model first, then known-good fallbacks on 404 (retired models).
        candidates = [self.gemini_model]
        for fb in _GEMINI_MODEL_FALLBACKS:
            if fb not in candidates:
                candidates.append(fb)

        last_error = None
        for model in candidates:
            body: Dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": self._build_generation_config(model, max_tokens)
            }
            if system_prompt:
                body["system_instruction"] = {"parts": [{"text": system_prompt}]}

            url = f"{GEMINI_API_BASE}/models/{model}:generateContent"
            try:
                r = await self.client.post(
                    url, json=body, headers={"x-goog-api-key": self.gemini_api_key}
                )
                if r.status_code == 200:
                    data = r.json()
                    parts_list = data.get("candidates") or []
                    if parts_list:
                        parts = (parts_list[0].get("content") or {}).get("parts") or []
                        # Skip thought/thinking parts; only keep visible text
                        text = "".join(
                            p.get("text", "") for p in parts
                            if isinstance(p, dict) and p.get("text") and not p.get("thought")
                        ).strip()
                        if not text:
                            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                        if text:
                            if model != self.gemini_model:
                                logger.info(f"Gemini model fallback succeeded with {model}")
                                self.gemini_model = model
                            self.active_provider = "gemini"
                            self.active_model = model
                            return text
                    finish = (parts_list[0].get("finishReason") if parts_list else None) or data.get("promptFeedback")
                    logger.warning(f"Gemini returned empty candidates ({model}): finish={finish} | {str(data)[:300]}")
                    return None
                if r.status_code == 429:
                    logger.warning("Gemini rate limit (429) hit — falling back to local engine.")
                    return None
                if r.status_code == 404:
                    last_error = r.text[:200]
                    logger.warning(f"Gemini model {model} returned 404; trying next fallback…")
                    continue
                logger.warning(f"Gemini API HTTP {r.status_code} ({model}): {r.text[:200]}")
                return None
            except httpx.TimeoutException as e:
                logger.warning(f"Gemini API timeout ({type(e).__name__}): {e}")
                return None
            except Exception as e:
                logger.warning(f"Gemini API exception ({type(e).__name__}): {e}")
                return None

        if last_error:
            logger.warning(f"All Gemini model candidates failed with 404. Last: {last_error}")
        return None

    async def _call_llm(self, prompt: str, system_prompt: str = "", max_tokens: int = 2048) -> Optional[str]:
        """Primary Groq/Grok. Gemini only if explicitly enabled as fallback."""
        if self.openai_api_key:
            text = await self._call_openai_compatible_api(prompt, system_prompt, max_tokens)
            if text:
                return text
            # Default: do NOT burn Gemini quota when Groq fails (429/empty).
            # Set AI_GEMINI_FALLBACK=1 to re-enable Gemini as backup.
            allow_gemini = (os.getenv("AI_GEMINI_FALLBACK") or "").strip().lower() in ("1", "true", "yes")
            if not allow_gemini:
                logger.info(
                    "OpenAI-compatible primary failed; Gemini fallback disabled "
                    "(set AI_GEMINI_FALLBACK=1 to enable)."
                )
                return None
            logger.info("OpenAI-compatible primary failed; trying Gemini fallback…")
            return await self._call_gemini_api(prompt, system_prompt, max_tokens)
        return await self._call_gemini_api(prompt, system_prompt, max_tokens)
    @staticmethod
    def _salvage_json_array(text: str) -> Optional[List[Any]]:
        """Recover complete objects from a truncated JSON array (common when maxOutputTokens cuts mid-reply)."""
        start = text.find("[")
        if start < 0:
            return None
        decoder = json.JSONDecoder()
        objs: List[Any] = []
        i = start + 1
        n = len(text)
        while i < n:
            while i < n and text[i] in " \n\r\t,":
                i += 1
            if i >= n or text[i] == "]":
                break
            try:
                obj, end = decoder.raw_decode(text, i)
            except json.JSONDecodeError:
                break
            objs.append(obj)
            i = end
        return objs or None

    @staticmethod
    def _extract_json(text: str) -> Optional[Any]:
        """Parse a JSON payload from a model reply, tolerating markdown fences and truncated arrays."""
        clean = re.sub(r"```(?:json)?\s*|\s*```", "", text or "").strip()
        if not clean:
            return None
        try:
            return json.loads(clean)
        except Exception:
            pass
        # Truncated array: close common incomplete endings, then salvage complete objects
        if clean.lstrip().startswith("["):
            for suffix in ("]", "}", "}]", '"}]', '"} ]'):
                try:
                    return json.loads(clean + suffix)
                except Exception:
                    continue
            salvaged = AIService._salvage_json_array(clean)
            if salvaged is not None:
                logger.info(f"Salvaged {len(salvaged)} objects from truncated AI JSON array")
                return salvaged
        return None

    @staticmethod
    def _coerce_recommendation_list(data: Any) -> Optional[List[Dict[str, Any]]]:
        """Validate model output shape: must end up as a non-empty list of dicts with a title.

        Tolerates a dict wrapper like {"recommendations": [...]}."""
        if isinstance(data, dict):
            for key in ("recommendations", "results", "items", "titles", "data"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                # Single recommendation object with a title
                if str(data.get("title") or "").strip():
                    data = [data]
                else:
                    return None
        if not isinstance(data, list):
            return None
        valid = [
            rec for rec in data
            if isinstance(rec, dict) and str(rec.get("title") or "").strip()
        ]
        return valid or None

    def _normalize_prompt(self, user_prompt: str) -> str:
        """Pre-translation normalization for typos, slang, and otaku idioms."""
        text = user_prompt.lower()
        for pattern, replacement in SLANG_TYPO_MAP.items():
            text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
        return text

    def _is_indonesian_prompt(self, prompt: str) -> bool:
        if not prompt:
            return True
        id_words = {
            'cari', 'dengan', 'yang', 'dan', 'atau', 'tanpa', 'tidak', 'gak', 'ga', 'bgt', 'banget',
            'cowok', 'cewek', 'cerita', 'alur', 'tentang', 'bisa', 'mau', 'sama', 'juga', 'balas',
            'dendam', 'peka', 'paling', 'buat', 'untuk', 'mana', 'bukan', 'bebas', 'setiap', 'bikin',
            'nyari', 'ada', 'terlampiaskan', 'sengaja', 'kekuatannya', 'teman', 'temannya'
        }
        prompt_words = set(re.findall(r'\b[a-zA-Z]{2,}\b', prompt.lower()))
        return len(prompt_words.intersection(id_words)) > 0

    def _smart_fallback_parse(self, user_prompt: str, default_media_type: str) -> QueryParseResult:
        """
        Global Natural Language Translator, Normalizer & Concept Extractor.
        Translates ANY language prompt into English and maps core narrative & emotional tropes.
        NOTE: GoogleTranslator is synchronous — must be called via run_in_executor in async context.
        """
        normalized_prompt = self._normalize_prompt(user_prompt)
        prompt_lower = normalized_prompt.lower()
        m_type = "manga" if "manga" in prompt_lower else default_media_type

        # Synchronous translation — runs in thread to avoid blocking event loop
        try:
            translated = GoogleTranslator(source='auto', target='en').translate(normalized_prompt)
            logger.info(f"Global Translator translated prompt: '{user_prompt}' -> '{translated}'")
        except Exception as e:
            logger.warning(f"Translation failed, using original text: {str(e)}")
            translated = normalized_prompt

        mapped_keywords = []
        combined_text = f"{user_prompt} {normalized_prompt} {translated}".lower()
        
        for pattern, keywords in GLOBAL_TROPE_INTENT_MAP.items():
            if re.search(pattern, combined_text):
                for kw in keywords:
                    if kw not in mapped_keywords:
                        mapped_keywords.append(kw)

        raw_words = re.findall(r'\b[a-zA-Z]{3,}\b', translated.lower())
        clean_words = [w for w in raw_words if w not in ENGLISH_STOP_WORDS]

        # Map precise AniList tags and genres from combined prompt text
        extracted_tags = []
        extracted_genres = []
        matched_kw_titles = []

        if re.search(r'\b(sins|sin|dosa|7 dosa|tujuh dosa|deadly sins|7 deadly|major sins|sinful)\b', combined_text):
            extracted_tags.extend(["Demons", "Super Power", "Magic", "Fantasy", "Action"])
            extracted_genres.extend(["Action", "Fantasy", "Adventure"])
            matched_kw_titles.append("Nanatsu Taizai")

        # Solo Leveling
        if re.search(r'(solo leveling|sung jinwoo|hunter.*e-rank|e-rank|tentara bayangan|shadow monarch|dungeon ganda)', combined_text):
            extracted_tags.extend(["Necromancy", "Overpowered", "Dungeon", "Action", "Super Power"])
            extracted_genres.extend(["Action", "Fantasy", "Adventure"])
            matched_kw_titles.append("Solo Leveling")

        # Mushoku Tensei
        if re.search(r'(mushoku tensei|rudeus|jobless reincarnation|pengangguran.*34|bayi.*sihir)', combined_text):
            extracted_tags.extend(["Isekai", "Reincarnation", "Magic", "Adventure"])
            extracted_genres.extend(["Action", "Fantasy", "Adventure"])
            matched_kw_titles.append("Mushoku Tensei Jobless Reincarnation")

        # Classroom of the Elite
        if re.search(r'(classroom of the elite|youzitsu|ayanokouji|poin bulanan|kelas d|memanipulasi.*belakang layar)', combined_text):
            extracted_tags.extend(["School", "Mind Games", "Psychological", "Male Protagonist"])
            extracted_genres.extend(["Drama", "Psychological"])
            matched_kw_titles.append("Classroom of the Elite")

        # Chainsaw Man
        if re.search(r'(chainsaw|gergaji|gergaji mesin|pochita|denji|pemburu iblis|keselamatan publik)', combined_text):
            extracted_tags.extend(["Demons", "Gore", "Action", "Super Power"])
            extracted_genres.extend(["Action", "Supernatural"])
            matched_kw_titles.append("Chainsaw Man")

        # Bleach / Shinigami
        if re.search(r'(bleach|shinigami|dewa kematian|hollow|ichigo|gadis pedang)', combined_text):
            extracted_tags.extend(["Supernatural", "Swordplay", "Action", "Super Power"])
            extracted_genres.extend(["Action", "Supernatural"])
            matched_kw_titles.append("Bleach")

        # No Game No Life
        if re.search(r'(no game no life|ngnl|blank|sora.*shiro|dewa.*permainan|perselisihan.*game)', combined_text):
            extracted_tags.extend(["Isekai", "Mind Games", "Gaming", "Ecchi"])
            extracted_genres.extend(["Comedy", "Fantasy", "Ecchi"])
            matched_kw_titles.append("No Game No Life")

        # Dr. Stone
        if re.search(r'(dr stone|doctor stone|senku|pembekuan batu|peradaban.*nol|ilmu pengetahuan|sains)', combined_text):
            extracted_tags.extend(["Post-Apocalyptic", "Science", "Educational", "Survival"])
            extracted_genres.extend(["Adventure", "Sci-Fi", "Comedy"])
            matched_kw_titles.append("Dr. STONE")

        # Oshi no Ko
        if re.search(r'(oshi no ko|anak idol|idol.*reinkarnasi|anak kembar.*idol|pembunuhan.*idol|industri hiburan)', combined_text):
            extracted_tags.extend(["Reincarnation", "Showbiz", "Idol", "Mystery", "Tragedy"])
            extracted_genres.extend(["Drama", "Mystery", "Supernatural"])
            matched_kw_titles.append("Oshi no Ko")

        # Code Geass
        if re.search(r'(code geass|lelouch|zero|pangeran terbuang|memerintah|geass)', combined_text):
            extracted_tags.extend(["Mecha", "Military", "Mind Games", "Super Power", "Anti-Hero"])
            extracted_genres.extend(["Action", "Sci-Fi", "Drama"])
            matched_kw_titles.append("Code Geass Lelouch")

        # Initial D
        if re.search(r'(initial d|ae86|pengantar tahu|tofu.*balapan|pembalap liar|balap mobil|toyota ae86)', combined_text):
            extracted_tags.extend(["Cars", "Motor Vehicles", "Sports"])
            extracted_genres.extend(["Sports", "Drama"])
            matched_kw_titles.append("Initial D")

        if re.search(r'\b(summoned|dipanggil|dunia lain|isekai|pahlawan|hero|another world)\b', combined_text):
            extracted_tags.extend(["Isekai", "Summoned", "Overpowered", "Magic", "Reincarnation"])
            extracted_genres.extend(["Action", "Fantasy", "Adventure"])

        if re.search(r'\b(assassin|hitman|pembunuh|taubat|tobat|berubah baik|repented|killer|former assassin|bayaran)\b', combined_text) and not re.search(r'(chainsaw|pochita|oshi no ko)', combined_text):
            extracted_tags.extend(["Assassin", "Anti-Hero", "Rehabilitation", "Action", "Martial Arts"])
            extracted_genres.extend(["Action", "Adventure", "Drama"])

        if re.search(r'\b(arrogant|sombong|angkuh|cocky|smug|pride|prideful)\b', combined_text):
            extracted_tags.extend(["Anti-Hero", "Super Power", "Magic", "School"])
            extracted_genres.extend(["Action", "Fantasy"])

        if re.search(r'\b(hides|hide|hidden|secret|disguise|menyembunyikan|sembunyi|pura-pura|lemah|rahasia)\b', combined_text) and not re.search(r'(dr stone|senku|classroom of the elite)', combined_text):
            extracted_tags.extend(["Super Power", "Isekai", "Magic", "School"])
            extracted_genres.extend(["Action", "Fantasy"])
            mapped_keywords.extend(["person in hiding", "secret identity", "hiding power"])
            matched_kw_titles.append("The Eminence in Shadow")

        if re.search(r'\b(war|warfare|ancient|peperangan|zaman kuno|perang|kerajaan|militer|military|colossal|kolosal)\b', combined_text) and not re.search(r'\b(ahli obat|apoteker|pharmacist|kusuriya)\b', combined_text):
            extracted_tags.extend(["War", "Military", "Historical", "Kingdom"])
            extracted_genres.extend(["Action", "Historical", "Fantasy", "Drama"])

        if re.search(r'\b(rich|wealth|wealthy|millionaire|billionaire|money|uang|kaya|hambur|hamburkan|sultan|mewah)\b', combined_text):
            extracted_tags.extend(["Wealth", "Economics", "Workplace"])
            extracted_genres.extend(["Comedy", "Mystery", "Slice of Life"])
            matched_kw_titles.append("Fugou Keiji Balance Unlimited")

        if re.search(r'\b(ghost|ghosts|spirit|spirits|hantu|roh|gaib|melihat hantu|melihat roh|yokai|youkai)\b', combined_text) and not re.search(r'(shinigami|bleach|hollow)', combined_text):
            extracted_tags.extend(["Supernatural", "Ghost", "Youkai", "Horror"])
            extracted_genres.extend(["Supernatural", "Horror", "Comedy"])
            matched_kw_titles.append("Mieruko Natsume Yuujinchou Mob Psycho")

        if re.search(r'\b(time loop|time travel|perjalanan waktu|pengulang waktu|memutar waktu|looping|loop|terlempar.*masa lalu|smp|tertabrak|selamatkan.*pacar)\b', combined_text):
            extracted_tags.extend(["Time Manipulation", "Time Loop", "Time Travel", "Tragedy", "Psychological"])
            extracted_genres.extend(["Sci-Fi", "Drama", "Psychological"])
            matched_kw_titles.append("Tokyo Revengers Erased Steins Gate")

        if re.search(r'\b(pura-pura pacaran|pacar sewaan|kontrak|fake relationship|fake dating|contract marriage)\b', combined_text):
            extracted_tags.extend(["Fake Relationship", "Arranged Marriage", "Romance", "Cohabitation"])
            extracted_genres.extend(["Romance", "Comedy"])
            matched_kw_titles.append("Nisekoi")
            matched_kw_titles.append("Kanojo Okarishimasu")

        if re.search(r'\b(gambling|judi|adu otak|mind games|psychological games|kakegurui)\b', combined_text):
            extracted_tags.extend(["Mind Games", "Gambling", "School", "Psychological"])
            extracted_genres.extend(["Psychological", "Drama", "Mystery"])

        if re.search(r'\b(dokter|doctor|obat|farmasi|pharmacist|medical|apoteker|ahli obat|diculik.*istana|kasus racun)\b', combined_text) and not re.search(r'(oshi no ko|anak idol)', combined_text):
            extracted_tags.extend(["Medicine", "Workplace", "Historical", "Investigation"])
            extracted_genres.extend(["Slice of Life", "Drama", "Mystery", "Historical"])
            matched_kw_titles.append("Kusuriya no Hitorigoto Apothecary Diaries")

        if re.search(r'\b(mafia|crime|kejahatan|kriminal|geng|gang|gangster|yakuza|bos mafia)\b', combined_text) and not re.search(r'(chainsaw|pochita)', combined_text):
            extracted_tags.extend(["Crime", "Gang", "Yakuza", "Mafia"])
            extracted_genres.extend(["Action", "Drama", "Thriller"])

        if re.search(r'\b(sepak bola|soccer|football|bluelock|haikyuu|olahraga)\b', combined_text):
            extracted_tags.extend(["Sports", "Soccer", "Athletics", "School"])
            extracted_genres.extend(["Sports", "Drama"])

        if re.search(r'\b(detektif|detective|kasus|pembunuhan|misteri|murder|mystery|penyelidikan)\b', combined_text) and not re.search(r'\b(ahli obat|apoteker|kusuriya)\b', combined_text):
            extracted_tags.extend(["Detective", "Mystery", "Crime", "Investigation"])
            extracted_genres.extend(["Mystery", "Thriller"])

        if re.search(r'\b(band|musik|music|gitar|guitarist|pemalu|shy|bocchi)\b', combined_text):
            extracted_tags.extend(["Music", "Band", "School"])
            extracted_genres.extend(["Music", "Comedy", "Slice of Life"])

        if re.search(r'(virtual reality|vr game|game virtual|terjebak.*game|trapped.*game|game online|mmorpg)', combined_text):
            extracted_tags.extend(["Virtual World", "Video Games", "Trapped in a Video Game", "MMORPG"])
            extracted_genres.extend(["Action", "Fantasy", "Sci-Fi"])
            matched_kw_titles.append("Overlord Log Horizon Sword Art Online")

        # Disambiguated Crossdressing / Dormitory (Strictly excluding 'otome game')
        if re.search(r'(nyamar|disguise|crossdress|penyamaran|kembaran|asrama.*cowo|asrama.*laki|all-boys|all boys|cross-dressing)', combined_text) and not re.search(r'(villainess|game otome|otome game)', combined_text):
            extracted_tags.extend(["Crossdressing", "Gender Bending", "Reverse Harem", "Twins", "School", "Dormitory"])
            extracted_genres.extend(["Comedy", "Romance"])
            matched_kw_titles.append("Kenka Bancho Otome Ouran High School Host Club")

        # Otome Game / Villainess (Strictly separated from crossdressing)
        if re.search(r'(villainess|penjahat wanita|game otome|otome game|ditakdirkan mati|bertahan hidup)', combined_text):
            extracted_tags.extend(["Otome Game", "Villainess", "Reincarnation", "Isekai", "Nobility"])
            extracted_genres.extend(["Comedy", "Fantasy", "Romance"])
            matched_kw_titles.append("Hamefura Otome Game Villainess")

        if re.search(r'(mata-mata|spy|keluarga palsu|membaca pikiran|telepati)', combined_text):
            extracted_tags.extend(["Spy", "Family Life", "Telepathy", "Adopted Children", "Assassin"])
            extracted_genres.extend(["Action", "Comedy"])
            matched_kw_titles.append("Spy x Family")

        if re.search(r'(otaku.*robot|mecha|programmer|merancang.*robot|robot mecha)', combined_text):
            extracted_tags.extend(["Mecha", "Isekai", "Reincarnation", "Engineering"])
            extracted_genres.extend(["Action", "Sci-Fi", "Fantasy"])
            matched_kw_titles.append("Knight's & Magic")

        if re.search(r'(raja iblis|devil|part-timer|restoran cepat saji|fast food|terdampar)', combined_text):
            extracted_tags.extend(["Reverse Isekai", "Demons", "Workplace", "Comedy"])
            extracted_genres.extend(["Comedy", "Fantasy"])
            matched_kw_titles.append("Hataraku Maou-sama Devil Part Timer")

        if re.search(r'(pensiun|pensiun pahlawan|desa|slow life|banished|hidup tenang)', combined_text):
            extracted_tags.extend(["Slow Life", "Countryside", "Retired", "Fantasy"])
            extracted_genres.extend(["Fantasy", "Slice of Life"])
            matched_kw_titles.append("Banished from the Heros Party Shin no Nakama")

        if re.search(r'(makhluk abadi|immortal|ratusan tahun|emosi manusia|frieren|beyond journey)', combined_text):
            extracted_tags.extend(["Immortal", "Elves", "Travel", "Philosophy", "Fantasy"])
            extracted_genres.extend(["Fantasy", "Drama", "Adventure"])
            matched_kw_titles.append("Sousou no Frieren Fumetsu no Anata e")

        if re.search(r'(sekolah berasrama|boarding school|dua negara|berpura-pura benci|diam-diam pacaran|juliet)', combined_text):
            extracted_tags.extend(["Boarding School", "Secret Relationship", "Enemies to Lovers", "School"])
            extracted_genres.extend(["Romance", "Comedy"])
            matched_kw_titles.append("Kishuku Gakkou no Juliet Boarding School Juliet")

        if re.search(r'\b(merchant|saudagar|pedagang|bisnis|trade|trading|ekonomi)\b', combined_text):
            extracted_tags.extend(["Economics", "Workplace", "Travel"])
            extracted_genres.extend(["Fantasy", "Adventure", "Slice of Life"])

        if re.search(r'\b(revenge|dendam|balas)\b', combined_text):
            extracted_tags.extend(["Revenge", "Anti-Hero"])
            extracted_genres.append("Action")

        if re.search(r'\b(viking|vikings|vinland)\b', combined_text):
            extracted_tags.extend(["Viking", "Historical"])
            matched_kw_titles.append("Vinland Saga")

        if re.search(r'\b(romance|romantic|romantis|cinta|peka)\b', combined_text):
            extracted_tags.extend(["Dense Protagonist", "Romance"])
            extracted_genres.append("Romance")

        if re.search(r'\b(family|keluarga|orphan|alone|sendirian)\b', combined_text) and not re.search(r'(spy|keluarga palsu)', combined_text):
            extracted_tags.extend(["Orphan", "Tragedy"])

        if re.search(r'\b(cooking|koki|memasak|food|kuliner|makanan)\b', combined_text):
            extracted_tags.extend(["Food", "Cooking"])
            extracted_genres.append("Gourmet")

        if re.search(r'\b(comedy|komedi|lucu|konyol|humor)\b', combined_text):
            extracted_tags.extend(["Comedy", "Slapstick"])
            extracted_genres.append("Comedy")

        if re.search(r'\b(sekolah|school|murid|siswa|pelajar)\b', combined_text):
            extracted_tags.extend(["School", "School Life"])
            extracted_genres.append("School")

        if re.search(r'\b(slice of life|santai|kehidupan sehari-hari|sehari-hari)\b', combined_text):
            extracted_tags.append("Slice of Life")
            extracted_genres.append("Slice of Life")

        if re.search(r'\b(petualangan|adventure|petualang|jelajah|menjelajahi)\b', combined_text):
            extracted_tags.extend(["Adventure", "Travel"])
            extracted_genres.append("Adventure")

        if re.search(r'\b(horor|horror|seram|menyeramkan)\b', combined_text):
            extracted_tags.append("Horror")
            extracted_genres.append("Horror")

        if re.search(r'\b(olahraga|sports|olahragawan|pertandingan)\b', combined_text):
            extracted_tags.append("Sports")
            extracted_genres.append("Sports")

        if re.search(r'\b(misteri|mystery|teka-teki|kasus)\b', combined_text):
            extracted_tags.append("Mystery")
            extracted_genres.append("Mystery")

        if re.search(r'\b(fantasy|fantasi)\b', combined_text):
            extracted_genres.append("Fantasy")

        if re.search(r'\b(action|aksi)\b', combined_text):
            extracted_genres.append("Action")

        # Deduplicate tags & genres
        final_tags = list(dict.fromkeys(extracted_tags))
        final_genres = list(dict.fromkeys(extracted_genres))

        final_keywords = clean_words + mapped_keywords
        unique_keywords = []
        for kw in final_keywords:
            if kw not in unique_keywords and len(kw) >= 3:
                unique_keywords.append(kw)

        if not unique_keywords:
            unique_keywords = ["fantasy"] if m_type == "manga" else ["action"]

        search_keywords = unique_keywords[:5]

        # Prefer extracted keywords for search. Famous-title hints are only a last resort
        # when keywords are too thin — otherwise every "hide power" query becomes
        # "The Eminence in Shadow" and crowds out better matches via the +100 title boost.
        keyword_clean = " ".join(search_keywords[:3]).strip()
        if keyword_clean:
            clean_kw = keyword_clean
        elif matched_kw_titles:
            clean_kw = matched_kw_titles[0]
        else:
            clean_kw = ""

        hint_titles: List[str] = []
        for raw_hint in matched_kw_titles:
            expanded = _HINT_TITLE_EXPAND.get(raw_hint)
            if expanded:
                hint_titles.extend(expanded)
            else:
                hint_titles.append(raw_hint)
        hint_titles = list(dict.fromkeys([h for h in hint_titles if str(h).strip()]))

        logger.info(f"Global Dynamic Engine -> Tags: {final_tags}, Genres: {final_genres}, Clean Keyword: '{clean_kw}'")

        return QueryParseResult(
            media_type=m_type,
            keywords=search_keywords,
            target_tropes=unique_keywords,
            exclude_tropes=[],
            genres=final_genres,
            anilist_tags=final_tags,
            clean_keyword=clean_kw,
            english_paraphrase=str(translated or "").strip(),
            hint_titles=hint_titles,
        )

    async def parse_query(self, user_prompt: str, default_media_type: str = "anime") -> QueryParseResult:
        """
        Parses user prompt using the local concept extractor.

        (The AI path was intentionally removed here: parse_query is only reached when
        recommend() already failed, so a second AI call would just waste quota.)
        """
        import asyncio
        import functools
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            functools.partial(self._smart_fallback_parse, user_prompt, default_media_type)
        )

    @staticmethod
    def _clean_ai_title(title: str) -> str:
        """Normalize model titles so AniList/MAL search gets one clean name."""
        t = str(title or "").strip()
        if not t:
            return ""
        for sep in (" / ", " | ", " — ", " - "):
            if sep in t:
                # Keep the first form when the model dumps "Romaji / English"
                left, right = t.split(sep, 1)
                # Prefer the shorter romaji-looking side if both look like titles
                t = left.strip() if len(left.strip()) >= 3 else right.strip()
                break
        t = re.sub(r"\s+", " ", t).strip(" .")
        return t

    @staticmethod
    def _title_dedupe_key(title: str) -> str:
        t = AIService._clean_ai_title(title).lower()
        t = re.sub(r"[^a-z0-9\s]", "", t)
        # Collapse common EN/JP alias pairs to one key
        aliases = {
            "the apothecary diaries": "kusuriya no hitorigoto",
            "frieren beyond journeys end": "sousou no frieren",
            "to your eternity": "fumetsu no anata e",
            "rent a girlfriend": "kanojo okarishimasu",
        }
        compact = re.sub(r"\s+", " ", t).strip()
        return aliases.get(compact, compact)

    def _dedupe_recommendation_list(self, recs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        seen = set()
        out: List[Dict[str, Any]] = []
        for rec in recs:
            cleaned = self._clean_ai_title(rec.get("title") or "")
            if not cleaned:
                continue
            key = self._title_dedupe_key(cleaned)
            if key in seen:
                continue
            seen.add(key)
            item = dict(rec)
            item["title"] = cleaned
            out.append(item)
            if len(out) >= 4:
                break
        return out

    def _build_recommend_user_message(
        self, user_prompt: str, media: str, parse: QueryParseResult
    ) -> str:
        """Enrich the user turn so small models stop defaulting to popular wrong hits."""
        lines = [f"[media={media}]", f"User request: {user_prompt.strip()}"]
        paraphrase = (parse.english_paraphrase or "").strip()
        if paraphrase and paraphrase.lower() != user_prompt.strip().lower():
            lines.append(f"English paraphrase: {paraphrase}")
        tropes = [t for t in (parse.target_tropes or [])[:8] if t]
        tags = [t for t in (parse.anilist_tags or [])[:8] if t]
        if tropes or tags:
            bits = []
            if tropes:
                bits.append(", ".join(tropes))
            if tags:
                bits.append("tags=" + ", ".join(tags))
            lines.append("Detected tropes: " + " | ".join(bits))
        hints = [h for h in (parse.hint_titles or [])[:6] if h]
        if hints:
            lines.append(
                "HINT titles (use only if they truly fit; still add other strong matches): "
                + ", ".join(hints)
            )
        lines.append(
            "Return JSON array only. Prefer precise situation matches over popular titles."
        )
        return "\n".join(lines)

    async def recommend(self, user_prompt: str, media_type: str = "anime") -> Optional[List[Dict[str, Any]]]:
        """
        Calls primary AI (Groq/Grok, then Gemini) once to recommend titles with reasoning.
        Returns a validated list of dicts, or None so the caller can use the local engine.

        Identical prompts within AI_CACHE_TTL_SEC are served from an in-memory cache
        (zero tokens). System prompt is kept static so Groq can reuse prompt-prefix cache.
        Local trope extraction enriches the user message (hints + English paraphrase) so
        small free-tier models stop recommending popular-but-wrong titles.
        """
        if not self.is_ai_active():
            return None

        media = "manga" if (media_type or "").lower() == "manga" else "anime"
        cache_key = self._recommend_cache_key(user_prompt, media)
        cached = self._recommend_cache_get(cache_key)
        if cached is not None:
            logger.info(
                f"AI recommend cache HIT | media={media} | prompt='{user_prompt[:60]}' | n={len(cached)}"
            )
            return cached

        # Local extractor: translation + trope/hint titles (no LLM quota).
        parse = await self.parse_query(user_prompt, default_media_type=media)
        user_message = self._build_recommend_user_message(user_prompt, media, parse)

        reply = await self._call_llm(user_message, _RECOMMEND_SYSTEM_PROMPT, max_tokens=4096)
        if not reply:
            return None

        parsed = self._extract_json(reply)
        rec_list = self._coerce_recommendation_list(parsed)
        if rec_list is None:
            logger.warning(
                f"AI recommend returned unusable shape | provider={self.active_provider} "
                f"| len={len(reply)} | Raw: {reply[:300]}"
            )
            return None

        rec_list = self._dedupe_recommendation_list(rec_list)
        if not rec_list:
            return None

        rec_list = self._prefer_hint_titles(rec_list, parse.hint_titles or [], user_prompt)

        self._recommend_cache_put(cache_key, rec_list)
        logger.info(
            f"{self.active_provider} recommended {len(rec_list)} titles for query: '{user_prompt[:60]}'"
            f" | hints={len(parse.hint_titles or [])}"
        )
        return rec_list

    def _prefer_hint_titles(
        self,
        recs: List[Dict[str, Any]],
        hints: List[str],
        user_prompt: str,
    ) -> List[Dict[str, Any]]:
        """Boost / inject local trope hints so 8B filler titles don't crowd out exact matches."""
        if not hints:
            return recs[:4]

        hint_order = {
            self._title_dedupe_key(h): i for i, h in enumerate(hints) if h
        }
        hint_keys = set(hint_order)
        present = {self._title_dedupe_key(r.get("title") or "") for r in recs}

        is_id = self._is_indonesian_prompt(user_prompt)
        injected: List[Dict[str, Any]] = []
        for key, title in [(self._title_dedupe_key(h), h) for h in hints if h]:
            if key in present:
                continue
            why = (
                f"Cocok dengan situasi yang kamu cari — '{title}' sangat relevan dengan trope tersebut."
                if is_id
                else f"Strong match for your requested situation — '{title}' fits the core trope."
            )
            injected.append({
                "title": title,
                "match_score": 96,
                "why_it_matches": why,
            })
            present.add(key)
            if len(injected) >= 2:
                break

        merged = injected + list(recs)
        hint_recs: List[Dict[str, Any]] = []
        other_recs: List[Dict[str, Any]] = []
        for rec in merged:
            key = self._title_dedupe_key(rec.get("title") or "")
            if key in hint_keys:
                hint_recs.append(rec)
            elif int(rec.get("match_score") or 0) >= 90:
                # Keep only high-confidence non-hint extras; drop 8B filler.
                other_recs.append(rec)

        def hint_sort(rec: Dict[str, Any]):
            key = self._title_dedupe_key(rec.get("title") or "")
            return (
                -hint_order.get(key, 99),
                int(rec.get("match_score") or 0),
            )

        ordered = sorted(hint_recs, key=hint_sort, reverse=True) + sorted(
            other_recs, key=lambda r: int(r.get("match_score") or 0), reverse=True
        )
        return self._dedupe_recommendation_list(ordered)

    async def rerank_and_explain(
        self,
        user_prompt: str,
        target_tropes: List[str],
        exclude_tropes: List[str],
        candidates: List[Dict[str, Any]]
    ) -> Dict[Any, ItemEvaluation]:
        """
        Local (non-AI) reranker: builds evaluations with template-based explanations.

        This path only runs when the Gemini recommend flow already failed, so it
        deliberately makes no AI calls.
        """
        evals = {}
        for idx, item in enumerate(candidates):
            score = item.get("match_score") or max(65, 98 - (idx * 2))
            item_key = item.get("title", "").lower().strip()
            why_text = self._build_smart_explanation(item, target_tropes, user_prompt)
            
            ev = ItemEvaluation(
                mal_id=item.get("mal_id"),
                title=item.get("title", ""),
                match_score=score,
                why_it_matches=why_text,
                trope_tags=(item.get("tags") or item.get("genres") or [])[:3]
            )
            evals[item_key] = ev
            if item.get("title_english"):
                evals[item["title_english"].lower().strip()] = ev
            if item.get("mal_id"):
                evals[item["mal_id"]] = ev
            if item.get("anilist_id"):
                evals[item["anilist_id"]] = ev
        return evals

    def _build_smart_explanation(self, item: Dict[str, Any], target_tropes: Optional[List[str]] = None, user_prompt: str = "") -> str:
        """
        Fast, instant (<1ms) dynamic reasoning generator explaining why AI chose this item.
        Zero external blocking HTTP calls to ensure lightning-fast responses.
        """
        title = item.get("title", "")
        syn = item.get("synopsis", "").strip()
        tags = item.get("tags") or item.get("genres") or []
        is_id = self._is_indonesian_prompt(user_prompt)

        matching_labels = []
        if target_tropes:
            for t in tags:
                for kw in target_tropes:
                    if len(kw) >= 3 and kw.lower() in t.lower() and t not in matching_labels:
                        matching_labels.append(t)

        first_sent = ""
        if syn and not syn.startswith("No synopsis"):
            sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', syn) if len(s.strip()) > 15]
            if sentences:
                first_sent = sentences[0]
                if len(first_sent) < 50 and len(sentences) > 1:
                    first_sent += " " + sentences[1]

        if is_id:
            formatted_labels = [TAG_TRANSLATIONS_ID.get(lbl, lbl) for lbl in matching_labels[:3]]
        else:
            formatted_labels = matching_labels[:3]

        if first_sent and formatted_labels:
            labels_str = ", ".join(formatted_labels)
            if is_id:
                return f"Alasan dipilih: Serial '{title}' mengangkat alur cerita '{first_sent}' yang secara khusus berfokus pada {labels_str}."
            else:
                return f"Why selected: '{title}' features storyline '{first_sent}' focusing specifically on {labels_str}."
        elif formatted_labels:
            labels_str = ", ".join(formatted_labels)
            if is_id:
                return f"Alasan dipilih: Serial '{title}' menonjolkan elemen alur {labels_str} yang sangat relevan."
            else:
                return f"Why selected: '{title}' features core elements of {labels_str}."
        elif first_sent:
            prefix = "Alasan dipilih" if is_id else "Why selected"
            return f"{prefix}: {first_sent}"
        else:
            genres_str = ", ".join(tags[:3]) if tags else ("cerita utama" if is_id else "main storyline")
            if is_id:
                return f"Alasan dipilih: Serial '{title}' berfokus pada tema utama {genres_str}."
            else:
                return f"Why selected: '{title}' focuses on key themes in {genres_str}."
