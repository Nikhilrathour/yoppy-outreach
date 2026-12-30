import os
import time
import requests
import threading



class QuotaExhaustedException(Exception):
    """Raised when ALL Gemini API keys in the pool have been exhausted (429/403)."""
    pass


_gemini_index = 0
_serper_index = 0
_gemini_lock = threading.Lock()
_serper_lock = threading.Lock()


def get_serper_keys():
    """
    Returns list of Serper API keys.
    Prioritizes key(s) configured in Dashboard Settings, then falls back / supplements
    with keys from SERPER_API_KEYS environment variable.
    """
    keys = []
    try:
        from models import Settings
        settings = Settings.query.first()
        if settings and settings.serper_api_key:
            for k in settings.serper_api_key.split(','):
                k = k.strip()
                if k and k not in keys:
                    keys.append(k)
    except Exception:
        pass

    env_val = os.getenv('SERPER_API_KEYS', '')
    for k in env_val.split(','):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)

    return keys

def get_gemini_keys():
    """
    Returns list of Gemini API keys.
    Prioritizes key(s) configured in Dashboard Settings, then falls back / supplements
    with keys from GEMINI_API_KEYS environment variable.
    """
    keys = []
    try:
        from models import Settings
        settings = Settings.query.first()
        if settings and settings.gemini_api_key:
            for k in settings.gemini_api_key.split(','):
                k = k.strip()
                if k and k not in keys:
                    keys.append(k)
    except Exception:
        pass

    env_val = os.getenv('GEMINI_API_KEYS', '')
    for k in env_val.split(','):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)

    return keys

def execute_with_gemini_fallback(prompt, response_mime_type="application/json"):
    """Send each request with its own credentials, even during parallel drafting."""
    global _gemini_index
    keys = get_gemini_keys()
    if not keys:
        raise ValueError("Set GEMINI_API_KEYS in .env or add a key in Settings.")

    model = os.getenv("GEMINI_MODEL") or "gemini-3.1-flash-lite"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": response_mime_type},
    }
    with _gemini_lock:
        start = _gemini_index
    for offset in range(len(keys)):
        index = (start + offset) % len(keys)
        response = requests.post(
            url, headers={"x-goog-api-key": keys[index]}, json=payload,
            timeout=(10, 90), allow_redirects=False,
        )
        if response.status_code in (403, 429):
            with _gemini_lock:
                _gemini_index = (index + 1) % len(keys)
            continue
        response.raise_for_status()
        candidates = response.json().get("candidates") or []
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if text.strip():
                return text
        raise ValueError("Gemini returned no text. Check the prompt and model settings.")
    raise QuotaExhaustedException("Gemini denied access or hit quota for all configured keys.")


def _execute_serper(payload, endpoint_url):
    """
    Generic Serper API request with key rotation.
    endpoint_url should be 'https://google.serper.dev/search' or 'https://google.serper.dev/maps'.
    """
    global _serper_index

    keys = get_serper_keys()
    if not keys:
        raise ValueError("No Serper API keys found in dashboard settings or .env.")

    with _serper_lock:
        start = _serper_index
    for offset in range(len(keys)):
        index = (start + offset) % len(keys)
        response = requests.post(
            endpoint_url, headers={"X-API-KEY": keys[index], "Content-Type": "application/json"},
            data=payload, timeout=10, allow_redirects=False,
        )
        if response.status_code in (403, 429) or (
            response.status_code == 400 and "Not enough credits" in response.text
        ):
            with _serper_lock:
                _serper_index = (index + 1) % len(keys)
            if offset < len(keys) - 1:
                time.sleep(1)
                continue
        response.raise_for_status()
        return response.json()


def execute_serper_fallback(payload):
    """Execute a Google Search request via Serper."""
    return _execute_serper(payload, "https://google.serper.dev/search")

def execute_serper_maps_fallback(payload):
    """Execute a Google Maps request via Serper."""
    return _execute_serper(payload, "https://google.serper.dev/maps")
