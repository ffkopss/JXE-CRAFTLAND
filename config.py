"""Craftland match settings.

TOTAL_MATCHES = 0  -> UNLIMITED mode: sob ID diye jetori stop na korbo unlimited match khelbe.
    - Sob ID mile prothome map1 khelbe.
    - Map1 er wave shesh hole sob ID mile map2 khelbe, tarpor map3 ... sesh map er por abar map1.
    - Jotokhon stop na korbo (Ctrl+C / kill) loop cholte thakbe.
    - Kono map-complete exit, daily EXP limit stop, level limit stop ba 1-hour idle logout nai.

TOTAL_MATCHES = N (>0) -> finite mode (prottek ID N ta distinct map khele stop korbe).

Map kivabe dibe:
- map1, map2, map3 ... mapN naam e joto khushi variable add korte paro (khali string hole skip korbe).
- Chaile EXTRA_MAPS = ["CODE1", "CODE2"] list e o map add korte paro.
- Sob valid map number order e (map1, map2, map3 ...) sajano hobe.

Unlimited wave timing (shudhu unlimited mode e kaj kore):
- WAVE_MIN_SECONDS: eto second er age map switch hobe na (jate shob ID map1 e dhuke khelte pare).
- WAVE_MAX_SECONDS: ei somoy er moddhe map switch hobei, kono slow/stuck ID thakleo.
- WAVE_DONE_QUORUM: 0.70 mane 70% active ID oi map e 1ta match complete korle (min time porei) next map e jabe,
  ar queue e thaka ID gulo purano map cancel kore notun map e search korbe.
"""

import os
import re as _re

map1 = "BC3C3F02494B0FC3B93FFACB9E0E3390K886"
map2 = "67CA5B163437370B4C60FDD2E56E787DK886"
map3 = "67CA5B163437370B4C60FDD2E56E787DK886"
map4 = "D899C1E5BD2B949CD4D2A77B0EDB557BK886"
# Map add korte chaile niche map3, map4 ... uncomment kore code bosa:
# map3 = ""
# map4 = ""

# Extra map code list (optional)
EXTRA_MAPS = []

# ==================== MASTER MATCH LIMIT ====================
# 0 = UNLIMITED (jetori stop na korbo, shob ID diye wave map rotation e unlimited match)
# 2 = finite (2 ta map khelbe tarpor stop)
TOTAL_MATCHES = 0

UNLIMITED_MATCHES = (int(TOTAL_MATCHES) == 0)
# Effective target passed to progress tracker: <= 0 means unlimited (never completes).
TOTAL_REQUIRED = 0 if UNLIMITED_MATCHES else int(TOTAL_MATCHES)

# Wave rotation timing for unlimited mode (all IDs play the same map together)
WAVE_MIN_SECONDS = float(os.environ.get("WAVE_MIN_SECONDS", "15"))
WAVE_MAX_SECONDS = float(os.environ.get("WAVE_MAX_SECONDS", "90"))
WAVE_DONE_QUORUM = float(os.environ.get("WAVE_DONE_QUORUM", "0.7"))


def _collect_map_codes() -> tuple:
    found = []
    for key, val in list(globals().items()):
        m = _re.fullmatch(r"map(\d+)", str(key), flags=_re.IGNORECASE)
        if m and isinstance(val, str) and val.strip():
            found.append((int(m.group(1)), val.strip()))
    found.sort(key=lambda item: item[0])
    codes = [code for _, code in found]
    for extra in EXTRA_MAPS:
        if extra and str(extra).strip():
            codes.append(str(extra).strip())
    return tuple(codes)


MAP_CODES = _collect_map_codes()


def map_code_for_match(match_number: int) -> str:
    """Return configured map code for a 1-based match number (wraps forever when TOTAL_MATCHES=0)."""
    codes = list(MAP_CODES)
    if not codes:
        raise ValueError("no map codes configured")
    if match_number < 1:
        raise ValueError("match_number must be >= 1")
    if UNLIMITED_MATCHES:
        return codes[(match_number - 1) % len(codes)]
    if not 1 <= match_number <= TOTAL_MATCHES:
        raise ValueError(f"match_number must be between 1 and {TOTAL_MATCHES}")
    return MAP_CODES[match_number - 1] or MAP_CODES[0]
