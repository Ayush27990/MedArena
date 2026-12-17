"""
Gemini Service - writes new MCQs with the Gemini API (and, for a second opinion, Groq).

Needs the GEMINI_API_KEY environment variable.
Optional: GEMINI_MODEL (default below), GEMINI_FALLBACK_MODEL, GEMINI_IMAGE_MODEL, GEMINI_REASSESS_MODEL, GEMINI_THINKING, GROQ_VISION_MODEL.

What is in here
  generate_mcqs        text MCQs on a topic (or based on a source text/poll)
  reassess_mcq         double-check an MCQ and fix a wrong answer key
  generate_image_mcqs  MCQs written by looking at a real image (and its caption)
Every function takes provider="gemini" (default) or provider="other" (Groq),
so the admin can ask a different AI for a second opinion.
"""

import os
import re
import random
import json
import base64
import asyncio
import time
import logging
import httpx

from config import GROQ_API_KEY, GROQ_MODEL_SMART, SUBJECTS, groq_params

logger = logging.getLogger(__name__)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# One or more keys. Use keys from DIFFERENT Google projects: the free limit is per project.
#   GEMINI_API_KEYS=keyA,keyB      (GEMINI_API_KEY is still read too)
GEMINI_KEYS = list(dict.fromkeys(
    k.strip() for k in (os.getenv("GEMINI_API_KEYS", "") + "," + GEMINI_API_KEY).split(",") if k.strip()))
_no_thinking: set = set()   # models that rejected a thinking setting
_cooldown: dict = {}      # (model, key number) -> time until it is skipped (after a 429)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
# Optional: a different (faster) model just for photos. Empty = same as GEMINI_MODEL.
GEMINI_IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "").strip()
# Gemini 4 models think at "high" by default, which is slow. low | medium | high
GEMINI_THINKING = os.getenv("GEMINI_THINKING", "low").strip().lower()
# Model used by the Reassess button (re-checking a question). Set empty to use GEMINI_MODEL.
GEMINI_REASSESS_MODEL = os.getenv("GEMINI_REASSESS_MODEL", "gemini-3.8-flash").strip()
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

GROQ_VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

PROVIDER_LABELS = {"gemini": "Gemini", "other": "Groq"}

# Telegram quiz poll limits
MAX_QUESTION = 300
MAX_IMAGE_QUESTION = 900      # image questions may be longer: they can go in a normal text message
MAX_OPTION = 100
MAX_EXPLANATION = 200


class GeminiError(Exception):
    """Raised when the AI cannot produce MCQs. The message is safe to show the admin."""


class _Unusable(GeminiError):
    """The AI says the image/caption cannot be used: retrying will not help."""


# ─────────────────────────────────────────────────────────────
# Prompts
# ─────────────────────────────────────────────────────────────

def _exam_and_style(level: str | None) -> tuple[str, str]:
    if level and "usmle" in level.lower():
        return ("USMLE Step 1 / Step 2 CK",
                "- USMLE style: a compact clinical vignette (age, sex, key findings) that asks for the "
                "mechanism, diagnosis or next best step. Keep it short: Telegram polls allow only 300 characters.")
    if level:
        return ("NEET PG / INICET",
                "- Prefer clinical-vignette or high-yield recall questions, in the style of recent NEET PG papers.")
    return ("NEET PG / INICET / FMGE",
            "- Prefer clinical-vignette or high-yield recall questions, in the style of recent NEET PG papers.")


def _avoid_block(avoid: list[str] | None) -> str:
    if not avoid:
        return ""
    lines = "\n".join(f"  * {q[:120]}" for q in avoid[:25])
    return f"\n- These questions already exist. Do NOT test the same concept again:\n{lines}"


def _build_prompt(topic: str, count: int, level: str | None = None,
                  avoid: list[str] | None = None, source: str | None = None) -> str:
    exam, style = _exam_and_style(level)

    source_block = ""
    if source:
        source_block = (
            "\n\nSOURCE MATERIAL (an MCQ, notes or a poll the admin sent). Write NEW question(s) that test the "
            "same concept or a closely related high-yield point. Do NOT copy the wording or the same stem. "
            "Use the source only as a guide; if it contains a factual error, ignore that part.\n"
            f"<<<\n{source[:4000]}\n>>>"
        )

    return f"""You are an expert medical examiner writing MCQs for {exam} preparation.

Write exactly {count} high-quality, exam-style MCQs on: {topic}{source_block}

Rules:
{style}
- Exactly 4 options per question. Exactly ONE is correct. Wrong options must be plausible.
- Never use \"All of the above\", \"None of the above\", \"Both A and B\" or any option that refers to other options.
- Be factually accurate according to standard textbooks. Do not invent facts. If unsure, skip that point.
- Do not repeat the same concept twice.{_avoid_block(avoid)}
- Question: at most 280 characters. Each option: at most 90 characters. No "A." / "B." prefixes inside options.
- Explanation: one or two short sentences, at most 180 characters, saying why the answer is correct.
- "correct" is a single letter: A, B, C or D.

Return ONLY a JSON array, no other text, no markdown. Each item:
{{"question": "...", "options": ["...", "...", "...", "..."], "correct": "A", "explanation": "..."}}"""


def _build_reassess_prompt(mcq: dict, has_image: bool, hint: str = "",
                           max_q: int = MAX_QUESTION, max_opt: int = MAX_OPTION) -> str:
    opts = "\n".join(f"{l}. {o}" for l, o in zip("ABCD", mcq["options"]))
    image_line = ("\nThe question refers to the attached image. Look at it carefully and use it.\n"
                  if has_image else "")
    if has_image and hint:
        image_line += f'The image was sent with this caption; read them together: "{hint[:1024]}"\n'
    return f"""You are a senior medical examiner double-checking an MCQ before it is published to students.
{image_line}
Question: {mcq['question']}
{opts}
Answer key given: {mcq['correct']}
Explanation given: {mcq.get('explanation') or '(none)'}

Task:
1. Solve the question yourself from standard textbooks FIRST. Only then compare with the key.
2. If the key is right and the question is sound, return it unchanged with "verdict": "ok".
3. If the key is wrong, or two options could be correct, or a fact in the question/explanation is wrong,
   FIX it with as few changes as possible (usually just "correct" and "explanation") and use "verdict": "fixed".
4. "note": one short sentence (at most 150 characters) saying what you checked or changed.

Limits: question at most {max_q} characters, each option at most {max_opt} characters, explanation at most 180 characters,
exactly 4 options, no "A." prefixes inside options, "correct" is one letter A-D.

Return ONLY one JSON object, no markdown:
{{"verdict": "ok", "question": "...", "options": ["...", "...", "...", "..."], "correct": "A", "explanation": "...", "note": "..."}}"""


def _caption_block(hint: str) -> str:
    if not hint:
        return "\n"
    return f"""
CAPTION sent together with the image:
<<<
{hint[:1024]}
>>>
Treat the image and the caption as ONE piece of material, never as two separate sources:
1. First work out how they relate. The caption may give the clinical history, name the diagnosis or topic,
   point to one part of the image, or ask for a particular kind of question.
2. Read the image in the light of the caption (history + findings, or the part of the page the caption points to).
3. Every question must use that link. For a medical picture, combine the caption's clues with what is visible,
   so that the solver has to use both. For a page of text, focus on the part of the page the caption refers to.
4. If the caption names the answer or diagnosis, do not reveal it in the question; ask about it or about its next step.
5. If the caption clearly does not match the image, do not force a link: return {{"error": "caption does not match the image: <short reason>"}}.
"""


def _build_image_prompt(hint: str, level: str | None, avoid: list[str] | None, count: int = 1) -> str:
    exam, _ = _exam_and_style(level)
    hint_line = _caption_block(hint)
    subjects = ", ".join(s for s in SUBJECTS if s != "Other")
    return f"""You are an expert medical examiner writing an IMAGE-BASED MCQs for {exam} preparation.
Look carefully at the attached image.{hint_line}
Decide what kind of image it is:
- A medical picture (clinical photo, X-ray, CT, MRI, ultrasound, ECG, fundus, histology/pathology slide, specimen,
  instrument, structure, anatomy diagram, graph, flowchart, table): write MCQ(s) that CANNOT be answered without
  looking at the image, and set "uses_image": true.
- Mostly text (notes, a screenshot of a question, a textbook page): set "uses_image": false and write new MCQ(s)
  on the same concepts. Such a question must make sense WITHOUT the image.

Rules:
- Use ONLY what is clearly visible/readable in the image (plus the caption). Never invent findings.
  If the image is too blurry, cropped or unclear for a reliable question, return {{"error": "short reason"}} instead.
- If the image has arrows or labels, refer to them naturally ("the structure marked by the arrows").
- Never reveal the answer inside the question text.
- Exactly 4 options, ONE correct, plausible wrong options. No "A." prefixes inside options.
- Question: ideally at most 280 characters (a short clinical vignette up to {MAX_IMAGE_QUESTION} characters is allowed
  only when really needed). Each option: at most 90 characters.
- Explanation: at most 180 characters, saying why the answer is correct.
- "subject" must be one of: {subjects}
- "topic": a short specific topic, at most 60 characters.
- Be factually accurate according to standard textbooks.{_avoid_block(avoid)}

Write exactly {count} MCQ(s). Each must test a DIFFERENT point (for example: identification, mechanism,
associated finding, investigation, management). The instructions above apply to every one of them.

Return ONLY a JSON array with {count} item(s), no markdown (or only the {{"error": ...}} object):
[{{"uses_image": true, "subject": "...", "topic": "...", "question": "...", "options": ["...", "...", "...", "..."], "correct": "A", "explanation": "..."}}]"""


# ─────────────────────────────────────────────────────────────
# Parsing / cleaning
# ─────────────────────────────────────────────────────────────

def _strip_noise(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    return text.replace("```json", "").replace("```", "").strip()


def _extract_json_array(text: str) -> list:
    text = _strip_noise(text)
    a, b = text.find("["), text.rfind("]")
    if a == -1 or b == -1 or b < a:
        raise GeminiError("The AI did not return a list of MCQs. Please try again.")
    try:
        data = json.loads(text[a:b + 1])
    except json.JSONDecodeError:
        raise GeminiError("The AI's reply was cut off or broken. Please try again.")
    if not isinstance(data, list):
        raise GeminiError("The AI's reply was not a list. Please try again.")
    return data


def _extract_json_object(text: str) -> dict:
    text = _strip_noise(text)
    a, b = text.find("{"), text.rfind("}")
    if a == -1 or b == -1 or b < a:
        raise GeminiError("The AI did not return a usable answer. Please try again.")
    try:
        data = json.loads(text[a:b + 1])
    except json.JSONDecodeError:
        raise GeminiError("The AI's reply was cut off or broken. Please try again.")
    if not isinstance(data, dict):
        raise GeminiError("The AI's reply was not in the expected format. Please try again.")
    return data


def _clean_one(item, max_question: int = MAX_QUESTION, max_option: int = MAX_OPTION) -> dict | None:
    """Return a clean MCQ dict that Telegram can post, or None if it is unusable."""
    try:
        q = str(item.get("question", "")).strip()
        opts = [re.sub(r"^\s*[A-Da-d][.)]\s+", "", str(o)).strip() for o in item.get("options", [])]
        correct = str(item.get("correct", "")).strip().upper()[:1]
        expl = str(item.get("explanation", "") or "").strip()
    except (AttributeError, TypeError):
        return None

    valid = (
        q
        and len(q) <= max_question
        and len(opts) == 4
        and all(o and len(o) <= max_option for o in opts)
        and len({o.lower() for o in opts}) == 4
        and correct in ("A", "B", "C", "D")
        and not has_bad_option(opts)
    )
    if not valid:
        return None
    if len(expl) > MAX_EXPLANATION:
        expl = expl[:MAX_EXPLANATION - 1].rstrip() + "…"
    return {"question": q, "options": opts, "correct": correct, "explanation": expl}


_BAD_OPTION = re.compile(
    r"\b(all|none|both|neither)\b.{0,12}\b(above|these|of the)\b|\bboth\b|\bneither\b"
    r"|\boption\s+[a-e]\b|^\s*[a-e]\s*(and|&|,)\s*[a-e]\s*$", re.IGNORECASE)


def has_bad_option(options) -> bool:
    """True for options like 'All of the above' / 'None of the above' / 'Both A and B'."""
    return any(_BAD_OPTION.search(str(o)) for o in options)


def shuffle_options(mcq: dict) -> dict:
    """Randomise where the right answer sits (the AI puts it at A far too often).
    The 'correct' letter is recalculated."""
    opts = list(mcq.get("options") or [])
    letter = str(mcq.get("correct", "")).strip().upper()[:1]
    if len(opts) != 4 or letter not in ("A", "B", "C", "D"):
        return mcq
    right = opts[ord(letter) - 65]
    random.shuffle(opts)
    mcq["options"] = opts
    mcq["correct"] = "ABCD"[opts.index(right)]
    return mcq


def _clean_mcqs(raw_items: list) -> tuple[list[dict], int]:
    """Keep only MCQs that Telegram can post as a quiz. Returns (good, dropped_count)."""
    good, dropped, seen = [], 0, set()
    for item in raw_items:
        mcq = _clean_one(item)
        if not mcq or mcq["question"].lower() in seen:
            dropped += 1
            continue
        seen.add(mcq["question"].lower())
        good.append(shuffle_options(mcq))
    return good, dropped


def _match_subject(value) -> str | None:
    v = str(value or "").strip().lower()
    for s in SUBJECTS:
        if s.lower() == v:
            return s
    return None


# ─────────────────────────────────────────────────────────────
# Talking to the AI (Gemini or Groq)
# ─────────────────────────────────────────────────────────────

def _shrink_image(image: bytes, mime: str):
    """Big photos make Gemini slower. Resize to 1600px on the long side. Falls back to the original."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(image))
        if max(im.size) <= 1600 and len(image) < 1_500_000:
            return image, mime
        im.thumbnail((1600, 1600))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return image, mime


async def _ask_gemini(prompt: str, image: bytes | None, mime: str, temperature: float,
                      model_override: str = "") -> str:
    if not GEMINI_KEYS:
        raise GeminiError("GEMINI_API_KEY is not set on the host. Add it in the environment variables and restart.")

    first = model_override or (GEMINI_IMAGE_MODEL if image and mime.startswith("image/") else "") or GEMINI_MODEL
    models = [first]
    fallback = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()
    for extra in ([fallback] if fallback else []) + ([GEMINI_MODEL] if model_override else []):
        if extra and extra not in models:
            models.append(extra)
    if image and mime.startswith("image/"):
        image, mime = _shrink_image(image, mime)

    parts = []
    if image:
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(image).decode()}})
    parts.append({"text": prompt})

    # Every (model, key) pair, best first. A pair that just got a 429 is skipped for a minute.
    combos = [(m, i) for m in models for i in range(len(GEMINI_KEYS))]
    now = time.monotonic()
    ready = [c for c in combos if _cooldown.get(c, 0) <= now]
    combos = ready or combos
    waits = [3]                 # one short retry on a busy/network error, then move on
    last_error = "Gemini is busy right now. Please try again in a few minutes."

    for n, (model, ki) in enumerate(combos):
        is_last = n == len(combos) - 1
        headers = {"x-goog-api-key": GEMINI_KEYS[ki], "Content-Type": "application/json"}
        tag = f"{model}, key {ki + 1}"
        url = GEMINI_URL.format(model=model)
        gen_config = {"temperature": temperature}
        if (model.startswith(("gemini-4", "gemini-3.8")) and model not in _no_thinking
                and GEMINI_THINKING in ("low", "medium", "high")):
            gen_config["thinkingConfig"] = {"thinkingLevel": GEMINI_THINKING}
        payload = {"contents": [{"parts": parts}], "generationConfig": gen_config}
        for attempt in range(len(waits) + 1):
            try:
                # PDFs take longer to read. Anything else that takes 40s is stuck: move on.
                async with httpx.AsyncClient(timeout=90 if mime == "application/pdf" else 40) as client:
                    r = await client.post(url, headers=headers, json=payload)
            except httpx.TimeoutException:
                logger.warning(f"Gemini too slow ({tag}): no answer in time, trying the next key/model")
                last_error = "Gemini took too long to answer. Please try again."
                _cooldown[(model, ki)] = time.monotonic() + 30
                break  # next model/key at once, no retry here
            except httpx.HTTPError as e:
                logger.error(f"Gemini network error ({tag}, try {attempt + 1}): {type(e).__name__}: {e}")
                last_error = "Could not reach Gemini. Please try again."
                if attempt < len(waits):
                    await asyncio.sleep(waits[attempt])
                    continue
                break  # next model/key

            if r.status_code in (429, 500, 502, 503, 504):
                logger.warning(f"Gemini busy ({tag}, try {attempt + 1}): HTTP {r.status_code}")
                last_error = ("Gemini rate limit reached. Try again in a minute." if r.status_code == 429
                              else "Gemini is busy right now. Please try again in a few minutes.")
                if r.status_code == 429:
                    _cooldown[(model, ki)] = time.monotonic() + 60
                    if not is_last:
                        break  # limit reached: switch to the next key/model at once
                if attempt < len(waits):
                    await asyncio.sleep(waits[attempt])
                    continue
                break  # next model/key

            if r.status_code != 200:
                logger.error(f"Gemini HTTP {r.status_code} ({tag}): {r.text[:500]}")
                if r.status_code == 400 and "thinkingConfig" in gen_config:
                    _no_thinking.add(model)          # this model does not accept it: retry without
                    gen_config.pop("thinkingConfig", None)
                    continue
                if r.status_code == 404:
                    last_error = "Gemini model not found. Set GEMINI_MODEL to a model that exists in your account."
                elif r.status_code in (400, 401, 403):
                    last_error = "Gemini rejected the request (check GEMINI_API_KEY and GEMINI_MODEL)."
                    if r.status_code in (401, 403):
                        _cooldown[(model, ki)] = time.monotonic() + 300   # bad key: skip it for a while
                else:
                    last_error = f"Gemini error {r.status_code}."
                break  # next model/key (another one may still work)

            try:
                parts_out = r.json()["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts_out)
            except (KeyError, IndexError, ValueError, TypeError) as e:
                logger.error(f"Gemini bad response ({tag}): {type(e).__name__}: {e}")
                last_error = "Gemini returned an empty or blocked answer. Try a different topic or image."
                break
            if not text.strip():
                last_error = "Gemini returned an empty answer. Please try again."
                break
            return text

    raise GeminiError(last_error)


async def _ask_groq(prompt: str, image: bytes | None, mime: str, temperature: float) -> str:
    if not GROQ_API_KEY:
        raise GeminiError("GROQ_API_KEY is not set on the host, so the second AI is not available.")

    if mime == "application/pdf" and image:
        raise GeminiError("Groq cannot read PDF files directly.")
    model = GROQ_VISION_MODEL if image else GROQ_MODEL_SMART
    if image:
        content = [
            {"type": "image_url",
             "image_url": {"url": f"data:{mime};base64,{base64.b64encode(image).decode()}"}},
            {"type": "text", "text": prompt},
        ]
    else:
        content = prompt

    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": model, "messages": [{"role": "user", "content": content}],
               "temperature": min(temperature, 0.6), **groq_params(model, 4000)}
    waits = [2, 4, 8]
    last_error = "Groq is busy right now. Please try again in a minute."

    for attempt in range(len(waits) + 1):
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                r = await client.post(GROQ_URL, headers=headers, json=payload)
        except httpx.HTTPError as e:
            logger.error(f"Groq network error (try {attempt + 1}): {type(e).__name__}: {e}")
            last_error = "Could not reach Groq. Please try again."
            if attempt < len(waits):
                await asyncio.sleep(waits[attempt])
                continue
            break

        if r.status_code in (429, 500, 502, 503, 504):
            logger.warning(f"Groq busy (try {attempt + 1}): HTTP {r.status_code}")
            if attempt < len(waits):
                await asyncio.sleep(waits[attempt])
                continue
            break

        if r.status_code != 200:
            logger.error(f"Groq HTTP {r.status_code} ({model}): {r.text[:500]}")
            raise GeminiError(f"Groq error {r.status_code} (model {model}).")

        try:
            return r.json()["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, ValueError, TypeError):
            raise GeminiError("Groq returned an empty answer. Please try again.")

    raise GeminiError(last_error)


async def _ask(prompt: str, provider: str = "gemini", image: bytes | None = None,
               mime: str = "image/jpeg", temperature: float = 0.6, model: str = "") -> str:
    if provider == "other":
        return await _ask_groq(prompt, image, mime, temperature)
    return await _ask_gemini(prompt, image, mime, temperature, model)


# ─────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────

async def generate_mcqs(topic: str, count: int = 5, level: str | None = None,
                        avoid: list[str] | None = None, source: str | None = None,
                        provider: str = "gemini", pdf: bytes | None = None,
                        hint: str = "") -> tuple[list[dict], int]:
    """
    Ask the AI for `count` MCQs on `topic` (optionally guided by `source` text or a PDF).
    If some come back unusable, it asks again for just the missing ones.
    Returns (mcqs, dropped). Raises GeminiError only if it got no usable question at all.
    """
    got: list[dict] = []
    dropped = 0
    last = GeminiError("The questions were not usable. Please try again.")
    for attempt in range(3):
        need = count - len(got)
        seen = [m["question"] for m in got] + list(avoid or [])
        prompt = _build_prompt(topic, need, level, seen, source)
        if pdf:
            prompt += (
                "\n\nThe SOURCE MATERIAL is the attached PDF. It may be notes (typed, scanned or handwritten) "
                "with no MCQs in it. Read all pages, including handwriting, tables and diagrams, and write NEW "
                "MCQs from what it teaches, spread across different sections. Every question must make sense "
                "without seeing the PDF.")
            if hint:
                prompt += (f"\nThe admin sent this caption with the PDF; follow it when choosing what to ask: "
                           f"\"{hint[:1024]}\"")
        try:
            if pdf:
                text = await _ask(prompt, provider, image=pdf, mime="application/pdf")
            else:
                text = await _ask(prompt, provider)
            items = _extract_json_array(text)
        except GeminiError as e:
            last = e
            if got:
                break
            if attempt == 2:
                break
            await asyncio.sleep(1)
            continue
        good, bad = _clean_mcqs(items)
        dropped += bad
        have = {m["question"].lower() for m in got}
        got += [m for m in good if m["question"].lower() not in have]
        if len(got) >= count:
            break
        last = GeminiError("The AI's questions were not usable. Please try again.")
    if got:
        return got[:count], dropped
    raise last


async def reassess_mcq(mcq: dict, provider: str = "gemini",
                       image: bytes | None = None, hint: str = "",
                       bank: bool = False) -> tuple[dict, str]:
    """
    Ask the AI to double-check an MCQ (and fix a wrong answer key).
    Returns (fixed_mcq, note). fixed_mcq only has question/options/correct/explanation.
    """
    # bank=True: a stored question, which may be longer than a Telegram poll allows
    max_q = MAX_IMAGE_QUESTION if image else MAX_QUESTION
    max_opt = MAX_OPTION
    if bank:
        max_q = max(MAX_IMAGE_QUESTION, len(mcq["question"]))
        max_opt = max([MAX_OPTION] + [len(o) for o in mcq["options"]])
    prompt = _build_reassess_prompt(mcq, bool(image), hint, max_q, max_opt)
    last = GeminiError("The re-check was not usable. Please try again.")
    for attempt in range(2):
        text = await _ask(prompt, provider, image=image, temperature=0.2, model=GEMINI_REASSESS_MODEL)
        try:
            obj = _extract_json_object(text)
        except GeminiError as e:
            last = e
            await asyncio.sleep(1)
            continue
        fixed = _clean_one(obj, max_q, max_opt)
        if fixed:
            return fixed, str(obj.get("note", "") or "").strip()[:200]
        last = GeminiError("The AI's corrected question was not usable. Please try again.")
    raise last


async def generate_image_mcqs(image: bytes, count: int = 4, mime: str = "image/jpeg", hint: str = "",
                              level: str | None = None, avoid: list[str] | None = None,
                              provider: str = "gemini") -> list[dict]:
    """
    Write `count` MCQs by looking at a real image (linked to its caption, if any).
    Each item: {question, options, correct, explanation, uses_image, subject, topic}.
    uses_image=False means the question works without the picture (e.g. a page of notes).
    Raises GeminiError (also when the image is too unclear or the caption does not match).
    """
    got: list[dict] = []
    last = GeminiError("The image question was not usable. Please try again.")
    for attempt in range(3):
        need = count - len(got)
        seen = [m["question"] for m in got] + list(avoid or [])
        prompt = _build_image_prompt(hint, level, seen, need)
        try:
            text = _strip_noise(await _ask(prompt, provider, image=image, mime=mime, temperature=0.5))
            first_brace, first_bracket = text.find("{"), text.find("[")
            if first_brace != -1 and (first_bracket == -1 or first_brace < first_bracket):
                obj = _extract_json_object(text)
                if obj.get("error"):
                    if got:
                        break
                    raise _Unusable(f"This image can't be used for a question: {str(obj['error'])[:200]}")
                items = [obj]
            else:
                items = _extract_json_array(text)
        except _Unusable:
            raise
        except GeminiError as e:
            last = e
            if got or attempt == 2:
                break
            await asyncio.sleep(1)
            continue

        for obj in items:
            if not isinstance(obj, dict):
                continue
            uses_image = obj.get("uses_image") not in (False, "false", "False", 0)
            mcq = _clean_one(obj, MAX_IMAGE_QUESTION if uses_image else MAX_QUESTION)
            if mcq and mcq["question"].lower() not in {m["question"].lower() for m in got}:
                shuffle_options(mcq)
                mcq["uses_image"] = uses_image
                mcq["subject"] = _match_subject(obj.get("subject"))
                mcq["topic"] = str(obj.get("topic", "") or "").strip()[:60]
                got.append(mcq)
        if len(got) >= count:
            break
        last = GeminiError("The AI's image questions were not usable. Please try again.")
    if got:
        return got[:count]
    raise last


async def generate_image_mcq(image: bytes, mime: str = "image/jpeg", hint: str = "",
                             level: str | None = None, avoid: list[str] | None = None,
                             provider: str = "gemini") -> dict:
    """ONE image question (used by battle mode)."""
    return (await generate_image_mcqs(image, 1, mime, hint, level, avoid, provider))[0]
