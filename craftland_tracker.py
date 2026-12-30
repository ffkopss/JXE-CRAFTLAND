# -*- coding: utf-8 -*-
"""Craftland Map & Mission Progress Tracker.

Handles:
1. Upfront Craftland map code verification & format auditing.
2. Per-account persistence (tracking which of the 20 distinct maps each account has completed).
3. Auto-skipping previously played maps upon restart or next match.
4. Auto-detecting invalid/deleted server maps and skipping them cleanly.
5. Exporting completed accounts to a structured success.json file.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import config

CRAFTLAND_MAP_REGEX = re.compile(r"^([0-9A-Fa-f]{32})(K\d{3,})$")


def normalize_map_code(raw_code: str) -> str:
    """Strip #, FREEFIRE prefixes, whitespace and URL query parameters."""
    c = str(raw_code or "").strip()
    c = re.sub(r"^(?:#?FREEFIRE)?", "", c, flags=re.IGNORECASE)
    c = re.sub(r"/.*$", "", c)
    return c.strip().lstrip("#")


def validate_map_code(raw_code: str) -> Dict[str, Any]:
    """Validate a Craftland share code and extract metadata."""
    clean = normalize_map_code(raw_code)
    if not clean:
        return {
            "valid": False,
            "raw_code": raw_code,
            "clean_code": "",
            "share_tag": "",
            "cluster": "",
            "hex_id": "",
            "reason": "Empty or missing map code",
        }

    match = CRAFTLAND_MAP_REGEX.match(clean)
    if not match:
        return {
            "valid": False,
            "raw_code": raw_code,
            "clean_code": clean,
            "share_tag": f"#FREEFIRE{clean}/1",
            "cluster": "",
            "hex_id": "",
            "reason": f"Invalid format (expected 32-hex chars followed by K and cluster digits, got len={len(clean)})",
        }

    hex_id, cluster = match.groups()
    return {
        "valid": True,
        "raw_code": raw_code,
        "clean_code": clean,
        "share_tag": f"#FREEFIRE{clean}/1",
        "cluster": cluster,
        "hex_id": hex_id.upper(),
        "reason": "OK",
    }


def audit_configured_maps(map_codes: Sequence[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Audit all configured map codes upfront.
    Returns (valid_maps, invalid_maps) with 1-based index numbers.
    """
    valid_list: List[Dict[str, Any]] = []
    invalid_list: List[Dict[str, Any]] = []

    seen_clean = set()
    for idx, raw in enumerate(map_codes, start=1):
        info = validate_map_code(raw)
        info["index"] = idx
        if not info["valid"]:
            invalid_list.append(info)
            continue
        clean = info["clean_code"]
        if clean in seen_clean:
            info["valid"] = False
            info["reason"] = "Duplicate map code in configuration list"
            invalid_list.append(info)
            continue
        seen_clean.add(clean)
        valid_list.append(info)

    return valid_list, invalid_list


class FleetMapWaveCoordinator:
    """Global fleet-wide map rotation shared by ALL account workers in this process.

    Used when TOTAL_MATCHES == 0 (unlimited mode):
    - Wave 0: every ID plays map #1 together.
    - When quorum of active IDs finishes map #1 (after WAVE_MIN_SECONDS), or
      WAVE_MAX_SECONDS passes, the whole fleet switches to map #2 together.
    - After the last map it wraps back to map #1 and repeats forever.
    """

    PARTICIPANT_TTL_SEC = 300.0

    def __init__(self) -> None:
        self.wave_index = 0
        self.round_number = 1
        self.wave_started_at = time.monotonic()
        self.last_seen: Dict[str, float] = {}
        self.done_uids: set[str] = set()
        self.total_matches_completed = 0
        self.waves_completed = 0
        self.on_wave_switch: Optional[Callable[[str], None]] = None

    def _emit(self, msg: str) -> None:
        if self.on_wave_switch is not None:
            try:
                self.on_wave_switch(msg)
                return
            except Exception:
                pass
        print(f"[MAP-WAVE] {msg}", flush=True)

    def _prune_participants(self, now: float) -> None:
        stale = [u for u, ts in self.last_seen.items() if (now - ts) > self.PARTICIPANT_TTL_SEC]
        for u in stale:
            self.last_seen.pop(u, None)
            self.done_uids.discard(u)

    def _maybe_advance(self, valid_maps: List[Dict[str, Any]]) -> None:
        if not valid_maps:
            return
        now = time.monotonic()
        self._prune_participants(now)
        elapsed = now - self.wave_started_at
        min_s = max(1.0, float(getattr(config, "WAVE_MIN_SECONDS", 15.0)))
        max_s = max(min_s, float(getattr(config, "WAVE_MAX_SECONDS", 90.0)))
        quorum = min(1.0, max(0.1, float(getattr(config, "WAVE_DONE_QUORUM", 0.7))))
        participants = len(self.last_seen)
        done_cnt = len(self.done_uids)

        reason = ""
        if len(valid_maps) > 1:
            if elapsed >= max_s:
                reason = f"time cap {elapsed:.0f}s reached ({done_cnt}/{participants} IDs finished)"
            elif elapsed >= min_s and participants > 0 and (done_cnt / max(1, participants)) >= quorum:
                reason = f"{done_cnt}/{participants} active IDs completed this map ({done_cnt * 100 // max(1, participants)}%)"

        if not reason:
            return

        prev_idx = self.wave_index % len(valid_maps)
        prev_info = valid_maps[prev_idx]
        self.waves_completed += 1
        self.wave_index = (self.wave_index + 1) % len(valid_maps)
        self.round_number += 1
        self.wave_started_at = now
        self.done_uids.clear()
        next_info = valid_maps[self.wave_index]
        self._emit(
            f"Round {self.round_number - 1} done ({reason}) -> Round {self.round_number}: ALL IDs now playing "
            f"Map #{next_info.get('index', self.wave_index + 1)} [{str(next_info.get('clean_code', ''))[:14]}...] "
            f"(was Map #{prev_info.get('index', prev_idx + 1)})"
        )

    def get_current_map(
        self,
        valid_maps: List[Dict[str, Any]],
        uid: Optional[str] = None,
        exclude_maps: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not valid_maps:
            return None
        self._maybe_advance(valid_maps)
        idx = self.wave_index % len(valid_maps)
        info = valid_maps[idx]
        if uid is not None:
            uid_s = str(uid)
            now = time.monotonic()
            self.last_seen[uid_s] = now
        if exclude_maps:
            excluded = {normalize_map_code(x).split("#")[0] for x in exclude_maps if x}
            if normalize_map_code(info.get("clean_code", "")) in excluded:
                return None
        return info

    def note_match_completed(self, uid: str, map_code: str, valid_maps: List[Dict[str, Any]]) -> None:
        if not valid_maps:
            return
        now = time.monotonic()
        self._prune_participants(now)
        uid_s = str(uid)
        self.last_seen[uid_s] = now
        self.total_matches_completed += 1
        cur = valid_maps[self.wave_index % len(valid_maps)]
        cur_clean = normalize_map_code(cur.get("clean_code", "")).split("#")[0]
        done_clean = normalize_map_code(map_code).split("#")[0]
        if cur_clean and cur_clean == done_clean:
            self.done_uids.add(uid_s)
        # Check wave advancement promptly right after completions too
        self._maybe_advance(valid_maps)

    def status(self, valid_maps: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not valid_maps:
            return {"unlimited": True, "map_count": 0}
        self._maybe_advance(valid_maps)
        now = time.monotonic()
        self._prune_participants(now)
        cur = valid_maps[self.wave_index % len(valid_maps)]
        min_s = max(1.0, float(getattr(config, "WAVE_MIN_SECONDS", 15.0)))
        max_s = max(min_s, float(getattr(config, "WAVE_MAX_SECONDS", 90.0)))
        elapsed = now - self.wave_started_at
        participants = len(self.last_seen)
        done_cnt = len(self.done_uids)
        quorum = min(1.0, max(0.1, float(getattr(config, "WAVE_DONE_QUORUM", 0.7))))
        if len(valid_maps) <= 1:
            next_switch_in = 0.0
        elif participants > 0 and (done_cnt / participants) >= quorum:
            next_switch_in = max(0.0, min(max_s - elapsed, min_s - elapsed))
        else:
            next_switch_in = max(0.0, max_s - elapsed)
        return {
            "unlimited": True,
            "round": self.round_number,
            "wave_index": (self.wave_index % len(valid_maps)),
            "current_map_index": cur.get("index", (self.wave_index % len(valid_maps)) + 1),
            "current_map_code": cur.get("clean_code", ""),
            "map_count": len(valid_maps),
            "participants": participants,
            "done_this_map": done_cnt,
            "elapsed_sec": int(elapsed),
            "next_switch_in_sec": int(next_switch_in),
            "total_matches_completed_tracked": self.total_matches_completed,
            "waves_completed": self.waves_completed,
        }


FLEET_WAVE_COORDINATOR = FleetMapWaveCoordinator()


class CraftlandProgressTracker:
    """Manages persistent mission tracking for Craftland 20-map runs."""

    def __init__(self, data_dir: Optional[Path] = None):
        self.data_dir = data_dir or (Path(__file__).resolve().parent / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.progress_file = self.data_dir / "craftland_progress.json"
        self.success_json = self.data_dir / "success.json"
        self.success_txt = self.data_dir / "success.txt"
        self._loaded_mtime_ns = -1
        self._cache: Dict[str, Any] = self._load()
        self._dirty_keys: set[str] = set()
        self._sync_success_txt()

    def _mark_prog_dirty(self, prog: Dict[str, Any]) -> None:
        for k, v in self._cache.items():
            if v is prog:
                self._dirty_keys.add(k)

    def _load(self) -> Dict[str, Any]:
        try:
            mtime_ns = self.progress_file.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        if self.progress_file.exists():
            try:
                loaded = json.loads(self.progress_file.read_text(encoding="utf-8"))
                self._loaded_mtime_ns = mtime_ns
                return loaded if isinstance(loaded, dict) else {}
            except Exception:
                pass
        self._loaded_mtime_ns = mtime_ns
        return {}

    def _mtime_ns(self) -> int:
        try:
            return self.progress_file.stat().st_mtime_ns
        except OSError:
            return 0

    def _save(self) -> None:
        latest = self._load()
        for key in self._dirty_keys:
            if key in self._cache:
                latest[key] = self._cache[key]
        self._cache = latest
        self._dirty_keys.clear()
        content = json.dumps(self._cache, indent=2)
        for attempt in range(6):
            try:
                tmp = self.progress_file.with_name(
                    f"{self.progress_file.stem}.{os.getpid()}.{id(self)}.{attempt}.tmp"
                )
                tmp.write_text(content, encoding="utf-8")
                tmp.replace(self.progress_file)
                self._loaded_mtime_ns = self._mtime_ns()
                return
            except PermissionError:
                time.sleep(0.04 * (attempt + 1))
            except Exception:
                pass

    def _refresh(self) -> None:
        """Merge on-disk updates from other live account workers."""
        if not self._dirty_keys and self._mtime_ns() == self._loaded_mtime_ns:
            return
        latest = self._load()
        for key in self._dirty_keys:
            if key in self._cache:
                latest[key] = self._cache[key]
        self._cache = latest

    def get_account_progress(self, uid: str) -> Dict[str, Any]:
        self._refresh()
        uid_str = str(uid)
        if uid_str in self._cache:
            return self._cache[uid_str]
        # Check by linked alias
        for p in self._cache.values():
            if str(p.get("auth_uid") or "") == uid_str or str(p.get("account_id") or "") == uid_str:
                return p
        self._cache[uid_str] = {
            "uid": uid_str,
            "completed_maps": [],
            "errored_maps": [],
            "completed_all": False,
            "created_at": time.time(),
            "last_updated": time.time(),
        }
        self._dirty_keys.add(uid_str)
        self._save()
        return self._cache[uid_str]

    def is_account_completed(self, uid: str, total_required: int = 20) -> bool:
        # total_required <= 0 means unlimited continuous mode: never "completed".
        if total_required is None or int(total_required) <= 0:
            return False
        # A read-only completion check must not create an empty progress record.
        self._refresh()
        uid_str = str(uid)
        prog = self._cache.get(uid_str)
        if not prog:
            for p in self._cache.values():
                if str(p.get("auth_uid") or "") == uid_str or str(p.get("account_id") or "") == uid_str:
                    prog = p
                    break
        if prog:
            distinct_completed = {normalize_map_code(c).split("#")[0] for c in prog.get("completed_maps", []) if c}
            if len(distinct_completed) >= total_required:
                return True
        # Check canonical success file by uid or account_id strictly if records have distinct maps >= total_required
        if self.success_json.exists():
            for item in self.get_all_success_accounts():
                if str(item.get("uid") or "") == uid_str or str(item.get("account_id") or "") == uid_str:
                    comp_maps = item.get("completed_maps")
                    if isinstance(comp_maps, list):
                        distinct_success = {normalize_map_code(c).split("#")[0] for c in comp_maps if c}
                        if len(distinct_success) >= total_required:
                            return True
                    elif isinstance(comp_maps, (int, float)) and comp_maps >= total_required:
                        if prog:
                            distinct_completed = {normalize_map_code(c).split("#")[0] for c in prog.get("completed_maps", []) if c}
                            if len(distinct_completed) >= total_required:
                                return True
                        else:
                            return True
        return False

    def get_next_unplayed_map(
        self,
        uid: str,
        valid_maps: List[Dict[str, Any]],
        total_required: int = 20,
        exclude_maps: Optional[Sequence[str]] = None,
        advance: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return the next map to play for this UID.

        Unlimited mode (total_required <= 0, i.e. config.TOTAL_MATCHES == 0):
        ALL IDs play the current global wave map together (map1 by all IDs ->
        map2 by all IDs -> ... -> back to map1, forever).
        Finite mode: next unplayed distinct map for this UID.
        """
        if not valid_maps:
            return None

        uid_str = str(uid)
        excluded_clean = set()
        if exclude_maps:
            excluded_clean = {normalize_map_code(x).split("#")[0] for x in exclude_maps if x}

        if total_required is None or int(total_required) <= 0:
            return FLEET_WAVE_COORDINATOR.get_current_map(
                valid_maps, uid=uid_str, exclude_maps=exclude_maps
            )

        prog = self.get_account_progress(uid_str)
        completed = prog.get("completed_maps", [])
        completed_distinct = {normalize_map_code(c).split("#")[0] for c in completed if c}
        if len(completed_distinct) >= total_required:
            return None

        errored_clean = {normalize_map_code(e).split("#")[0] for e in prog.get("errored_maps", [])}

        # 1. First priority: try unplayed distinct valid maps not in-flight
        for map_info in valid_maps:
            clean = map_info["clean_code"]
            if clean not in completed_distinct and clean not in errored_clean and clean not in excluded_clean:
                return map_info

        # 2. Priority 2: retry any unplayed maps that had temporary server rejections (e.g. status 47) and not excluded
        unplayed_maps = [
            m for m in valid_maps
            if m["clean_code"] not in completed_distinct and m["clean_code"] not in excluded_clean
        ]
        if unplayed_maps:
            # Clear errored status for unplayed maps so they are retried immediately
            prog["errored_maps"] = []
            self._dirty_keys.add(str(uid))
            self._save()
            return unplayed_maps[0]

        return None

    def record_map_completed(
        self,
        uid: str,
        map_code: str,
        map_name: str = "",
        account_creds: Optional[Dict[str, Any]] = None,
        total_required: int = 20,
    ) -> bool:
        """
        Record a successfully completed map for this UID.
        Unlimited mode (total_required <= 0): increments total_matches_completed, keeps
        completed_all=False and never writes to success.json (returns False).
        Finite mode: marks completed_all and appends to success files when total reached.
        """
        unlimited = total_required is None or int(total_required) <= 0
        uid_str = str(uid)
        clean = normalize_map_code(map_code).split("#")[0]
        prog = self.get_account_progress(uid_str)
        completed = prog.setdefault("completed_maps", [])

        # Maintain strict distinct maps list without #replay tags
        distinct_list = []
        for c in completed:
            c_clean = normalize_map_code(c).split("#")[0]
            if c_clean and c_clean not in distinct_list:
                distinct_list.append(c_clean)

        if clean and clean not in distinct_list:
            distinct_list.append(clean)

        prog["completed_maps"] = distinct_list
        self._mark_prog_dirty(prog)
        if uid_str in self._cache:
            self._dirty_keys.add(uid_str)

        # Store identity aliases inside the progress record
        if account_creds:
            if account_creds.get("auth_uid"):
                prog["auth_uid"] = str(account_creds["auth_uid"]).strip()
            if account_creds.get("account_id"):
                prog["account_id"] = str(account_creds["account_id"]).strip()
        self._mark_prog_dirty(prog)

        prog["last_updated"] = time.time()
        if unlimited:
            prog["total_matches_completed"] = int(prog.get("total_matches_completed") or 0) + 1
            prog["completed_all"] = False
            self._save()
            return False

        is_done = len(distinct_list) >= total_required
        newly_completed = is_done and not prog.get("completed_all")
        if newly_completed:
            prog["completed_all"] = True
            prog["completed_at"] = time.time()
            self.save_success_account(uid_str, account_creds, total_required=total_required)
        elif not is_done and prog.get("completed_all"):
            # Correct any false completion flag
            prog["completed_all"] = False

        self._save()
        return newly_completed

    def record_map_error(self, uid: str, map_code: str, reason: str = "") -> None:
        """Record an unplayable/deleted/rejected map to skip it for this UID.

        In unlimited wave mode (TOTAL_MATCHES == 0) maps are shared by the whole fleet
        and rotated globally, so transient per-account errors never blacklist a map.
        """
        if int(getattr(config, "TOTAL_MATCHES", 1)) == 0:
            return
        uid_str = str(uid)
        clean = normalize_map_code(map_code).split("#")[0]
        prog = self.get_account_progress(uid_str)
        errored = prog.setdefault("errored_maps", [])
        if clean and clean not in errored:
            errored.append(clean)
        self._dirty_keys.add(uid_str)
        prog["last_updated"] = time.time()
        self._save()

    def sanitize_false_errors(self, valid_clean_codes: Optional[Any] = None) -> int:
        """Clear false errored maps and strip fake replay tags so 20 distinct maps are played."""
        self._refresh()
        cleaned_count = 0
        valid_set = {normalize_map_code(c) for c in valid_clean_codes} if valid_clean_codes else None
        for uid_key, prog in list(self._cache.items()):
            if not isinstance(prog, dict):
                continue
            completed = prog.get("completed_maps", [])
            distinct_comp = []
            for c in completed:
                cc = normalize_map_code(c).split("#")[0]
                if cc and cc not in distinct_comp:
                    distinct_comp.append(cc)
            if len(distinct_comp) != len(completed):
                prog["completed_maps"] = distinct_comp
                self._dirty_keys.add(uid_key)
                cleaned_count += 1

            unlimited_cfg = int(getattr(config, "TOTAL_MATCHES", 1)) == 0
            if unlimited_cfg or len(distinct_comp) < 20:
                if prog.get("completed_all"):
                    prog["completed_all"] = False
                    self._dirty_keys.add(uid_key)
                    cleaned_count += 1
                errored = prog.get("errored_maps", [])
                if errored:
                    prog["errored_maps"] = []
                    self._dirty_keys.add(uid_key)
                    cleaned_count += 1
        if cleaned_count > 0:
            self._save()
        return cleaned_count

    def _lookup_password(self, uid_or_account_id: str) -> str:
        """Look up password from users.json or accounts.json if missing."""
        target = str(uid_or_account_id).strip()
        if not target:
            return ""
        # 1. Check users.json in data_dir
        users_file = self.data_dir / "users.json"
        if users_file.exists():
            try:
                users_data = json.loads(users_file.read_text(encoding="utf-8"))
                for uobj in users_data.values():
                    if isinstance(uobj, dict):
                        for acc in uobj.get("accounts", []):
                            if not isinstance(acc, dict):
                                continue
                            if str(acc.get("uid", "")).strip() == target or str(acc.get("account_id", "")).strip() == target:
                                pw = str(acc.get("password") or "").strip()
                                if pw:
                                    return pw
            except Exception:
                pass

        # 2. Check accounts.json in parent directory
        acc_file = self.data_dir.parent / "accounts.json"
        if acc_file.exists():
            try:
                acc_data = json.loads(acc_file.read_text(encoding="utf-8"))
                if isinstance(acc_data, list):
                    for acc in acc_data:
                        if not isinstance(acc, dict):
                            continue
                        if str(acc.get("uid", "")).strip() == target or str(acc.get("account_id", "")).strip() == target:
                            pw = str(acc.get("password") or "").strip()
                            if pw:
                                return pw
            except Exception:
                pass
        return ""

    def save_success_account(self, uid: str, creds: Optional[Dict[str, Any]] = None, total_required: int = 20) -> None:
        """Store one structured completed-account record in success.json."""
        uid_str = str(uid)
        prog = self.get_account_progress(uid_str)
        distinct_completed = {normalize_map_code(c).split("#")[0] for c in prog.get("completed_maps", []) if c}
        # Strict requirement: Must have at least total_required distinct maps completed for follower qualification
        if len(distinct_completed) < total_required:
            return

        creds = creds or {}
        uid_val = str(creds.get("auth_uid") or creds.get("uid") or uid_str).strip()
        pwd_val = str(creds.get("auth_password") or creds.get("password") or "").strip()
        acc_id_val = str(creds.get("account_id") or uid_str).strip()

        if not pwd_val:
            pwd_val = self._lookup_password(uid_val) or self._lookup_password(acc_id_val)

        entry = {
            "uid": uid_val,
            "password": pwd_val,
            "account_id": acc_id_val,
            "name": str(creds.get("nickname") or creds.get("name") or ""),
            "team": str(creds.get("team_name") or creds.get("team") or ""),
            "region": str(creds.get("region") or ""),
            "type": str(creds.get("auth_type") or creds.get("type") or "guest"),
            "completed_maps": len(distinct_completed),
            "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "timestamp": time.time(),
        }

        # Keep the JSON output canonical and update records idempotently.
        success_list = []
        if self.success_json.exists():
            try:
                success_list = json.loads(self.success_json.read_text(encoding="utf-8"))
                if not isinstance(success_list, list):
                    success_list = []
            except Exception:
                success_list = []

        success_key = entry["account_id"] or entry["uid"]
        for index, item in enumerate(success_list):
            if str(item.get("account_id") or item.get("uid") or "") == success_key:
                success_list[index] = {**item, **entry}
                break
        else:
            success_list.append(entry)
        success_content = json.dumps(success_list, indent=2, ensure_ascii=False)
        for attempt in range(6):
            try:
                tmp = self.success_json.with_name(
                    f"{self.success_json.stem}.{os.getpid()}.{id(self)}.{attempt}.tmp"
                )
                tmp.write_text(success_content, encoding="utf-8")
                tmp.replace(self.success_json)
                self._write_success_txt(success_list)
                break
            except PermissionError:
                time.sleep(0.04 * (attempt + 1))
            except Exception:
                pass

    def _write_success_txt(self, success_list: List[Dict[str, Any]]) -> None:
        """Write completed guest credentials as stable UID:PASS lines."""
        lines = []
        seen = set()
        for item in success_list:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("uid") or "").strip()
            password = str(item.get("password") or "").strip()
            if not uid or not password or uid in seen:
                continue
            seen.add(uid)
            lines.append(f"{uid}:{password}")
        txt_content = "\n".join(lines) + ("\n" if lines else "")
        for attempt in range(6):
            try:
                tmp = self.success_txt.with_name(
                    f"{self.success_txt.stem}.{os.getpid()}.{id(self)}.{attempt}.tmp"
                )
                tmp.write_text(txt_content, encoding="utf-8")
                tmp.replace(self.success_txt)
                break
            except PermissionError:
                time.sleep(0.04 * (attempt + 1))
            except Exception:
                pass

    def _sync_success_txt(self) -> None:
        """Rebuild the text export from the canonical success JSON on startup."""
        if not self.success_json.exists():
            return
        try:
            success_list = json.loads(self.success_json.read_text(encoding="utf-8"))
            if isinstance(success_list, list):
                self._write_success_txt(success_list)
        except Exception:
            pass

    def get_all_success_accounts(self) -> List[Dict[str, Any]]:
        if self.success_json.exists():
            try:
                data = json.loads(self.success_json.read_text(encoding="utf-8"))
                return data if isinstance(data, list) else []
            except Exception:
                pass
        return []
