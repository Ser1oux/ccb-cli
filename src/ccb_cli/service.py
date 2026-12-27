"""Business logic, guardrails, multi-worker coordination, and Rule-5 reasoning log exporter for ccb-cli."""

from __future__ import annotations

import json
import re
import tarfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .ccb_client import AuthRequiredError, CcbClient, CcbError, SceneBusyError, decode_jwt_payload, extract_race_id_from_input
from .config import AppConfig, DEFAULT_CONTEST_END, DEFAULT_CONTEST_START, load_auth_data
from .db import Database
from .hub_client import HubClient, load_hub_config, save_hub_config
from .recon import detect_hardware_specs, detect_wsl_tools, get_category_playbook, is_junk_path, run_auto_recon, sanitize_text


CLOUD_DRIVE_HOSTS = (
    "pan.baidu.com",
    "pan.quark.cn",
    "aliyundrive.com",
    "alipan.com",
    "lanzou",
    "123pan.com",
    "weiyun.com",
    "mega.nz",
)


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def slugify(text: str, max_len: int = 48) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|&;$`!#%^()+=\[\]{}\'~,\s]+', "_", (text or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return (cleaned or "challenge")[:max_len]


def extract_urls(text: str) -> list[str]:
    return re.findall(r"https?://[^\s<>\"')]+", text or "")


def detect_cloud_drive_url(urls: list[str]) -> str | None:
    for u in urls:
        low = u.lower()
        if any(h in low for h in CLOUD_DRIVE_HOSTS):
            return u
    return None


def _fmt_iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _extract_scene_domains(conn_data: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]], float | None]:
    """Parse `/scenes/dynamic/{checkpoint_id}/` response into primary target_url, domains list, and expires_at."""
    domains_obj = conn_data.get("domains") if isinstance(conn_data.get("domains"), dict) else {}
    out: list[dict[str, Any]] = []
    for kind in ("web", "pwn", "ssh", "other"):
        arr = domains_obj.get(kind)
        if not isinstance(arr, list):
            continue
        for item in arr:
            if isinstance(item, dict):
                entry = dict(item)
                entry.setdefault("kind", kind)
                if kind == "web" and entry.get("address") and not entry.get("url"):
                    entry["url"] = entry["address"]
                out.append(entry)
            elif isinstance(item, str) and item.strip():
                out.append({"kind": kind, "address": item.strip(), "url": item.strip() if kind == "web" else None})

    target_url: str | None = None
    for d in out:
        cand = d.get("url") or d.get("address")
        if cand:
            target_url = str(cand)
            break

    expires_at: float | None = None
    recycle = conn_data.get("recycle") or conn_data.get("left_time") or conn_data.get("remaining_time")
    if isinstance(recycle, (int, float)) and recycle > 0:
        expires_at = time.time() + float(recycle)
    return target_url, out, expires_at


def _parse_bool_strict(val: Any, *, allow_int_one: bool = False) -> bool:
    if type(val) is bool:
        return val
    if allow_int_one and isinstance(val, int) and val == 1:
        return True
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes"):
            return True
        if allow_int_one and low == "1":
            return True
    return False


def _parse_is_solved(item: dict[str, Any]) -> bool:
    """Strictly determine whether THIS user/team solved the challenge.
    Never treat global solve count (`solved: int`, e.g. 1/2/5 teams solved) or string `"false"` as self-solved!
    """
    for key in ("is_solved", "is_pass", "self_solved", "team_solved", "user_solved", "has_solved", "solved_by_me"):
        if key in item and item[key] is not None:
            return _parse_bool_strict(item[key], allow_int_one=True)
    # Bare `solved` is ONLY self-solved if strictly a JSON bool (`true`), NEVER an int count or solver list.
    if "solved" in item and type(item["solved"]) is bool:
        return bool(item["solved"])
    return False


def _parse_solves_count(item: dict[str, Any]) -> int:
    for key in ("solved_count", "solve_count", "pass_count", "solves"):
        v = item.get(key)
        if v is not None and type(v) is not bool:
            try:
                return max(0, int(v))
            except (TypeError, ValueError):
                pass
    sv = item.get("solved")
    if isinstance(sv, int) and type(sv) is not bool:
        return max(0, sv)
    if isinstance(sv, list):
        return len(sv)
    return 0


class CcbService:
    def __init__(
        self,
        config: AppConfig,
        client: CcbClient | None = None,
        hub: HubClient | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.db = Database(config.db_path)
        self.client = client or CcbClient(config, db=self.db)
        self.hub: HubClient | None = hub
        if self.hub is None and config.hub_url:
            self.hub = HubClient(
                config.hub_url,
                token=config.hub_token,
                machine_name=config.machine_name,
            )

    def close(self) -> None:
        self.client.close()
        if self.hub is not None:
            self.hub.close()

    def _qualify_worker(self, worker_id: str) -> str:
        if self.hub is not None:
            return self.hub.qualify_worker(worker_id)
        if self.config.machine_name and "/" not in worker_id:
            return f"{self.config.machine_name}/{worker_id}"
        return worker_id

    def _report_to_hub(self, ch: dict[str, Any]) -> None:
        if self.hub is None:
            return
        try:
            self.hub.report_status(
                race_id=ch["race_id"],
                challenge_id=ch["id"],
                status=ch["status"],
                worker_id=ch.get("worker_id"),
                title=ch.get("title"),
                category=ch.get("category"),
                score=float(ch.get("score") or 0),
                with_scene=bool(ch.get("with_scene")),
                remote_solved=bool(ch.get("remote_solved")),
                solve_source=ch.get("solve_source"),
                wrong_attempts=int(ch.get("wrong_attempts") or 0),
                skip_reason=ch.get("skip_reason"),
                accumulated_sec=float(ch.get("accumulated_sec") or 0.0),
            )
        except Exception:
            pass

    # ---- LAN Team Hub Management ----

    def hub_join(self, hub_url: str, *, token: str = "", machine_name: str = "") -> dict[str, Any]:
        import socket as _sock

        clean_url = hub_url.strip().rstrip("/")
        if not clean_url.startswith(("http://", "https://")):
            clean_url = "http://" + clean_url
        mname = (machine_name or _sock.gethostname() or "PC").strip()
        hc = HubClient(clean_url, token=token.strip(), machine_name=mname)
        try:
            info = hc.info()
        finally:
            hc.close()
        save_hub_config(
            self.config.hub_path,
            {"hub_url": clean_url, "hub_token": token.strip(), "machine_name": mname},
        )
        # Align local active race with Captain Hub automatically
        if info.get("active_race_id"):
            self.use_race(str(info["active_race_id"]), name=str(info.get("active_race_name") or ""))
        self.db.log_event("hub", f"已加入队长主机 Hub ({clean_url})，本机标识: {mname}")
        return {"joined": True, "hub_url": clean_url, "machine_name": mname, "hub_info": info}

    def hub_status(self) -> dict[str, Any]:
        saved = load_hub_config(self.config.hub_path)
        url = self.config.hub_url or str(saved.get("hub_url") or "")
        mname = self.config.machine_name or str(saved.get("machine_name") or "")
        if not url:
            return {"connected": False, "mode": "standalone", "message": "当前为单机模式（未连接队长主机 Hub）"}
        hc = self.hub or HubClient(url, token=self.config.hub_token or str(saved.get("hub_token") or ""), machine_name=mname)
        close_after = self.hub is None
        try:
            info = hc.info()
            return {"connected": True, "mode": "hub_client", "hub_url": url, "machine_name": mname, "hub_info": info}
        except CcbError as exc:
            return {"connected": False, "mode": "hub_client", "hub_url": url, "machine_name": mname, "error": str(exc)}
        finally:
            if close_after:
                hc.close()

    def hub_leave(self) -> dict[str, Any]:
        if self.config.hub_path.exists():
            self.config.hub_path.unlink(missing_ok=True)
        self.db.log_event("hub", "已退出局域网多机 Hub 模式，切回单机模式")
        return {"left": True, "mode": "standalone"}

    # ---- Active Race & Audit File ----

    def get_active_race_id(self) -> str | None:
        rid = self.db.get_meta("active_race_id")
        if rid:
            return rid
        races = self.db.list_races()
        if races:
            return str(races[0]["race_id"])
        return None

    def _require_race_id(self, race_id: str | None = None) -> str:
        rid = (race_id or self.get_active_race_id() or "").strip()
        if not rid:
            raise CcbError("尚未选择赛项。请先执行 `ccb race list` 并 `ccb race use <race_id>`。")
        return rid

    def _append_audit_jsonl(self, record: dict[str, Any]) -> None:
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        path = self.config.logs_dir / "reasoning_audit.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    # ---- Timers & Guardrails ----

    def compute_elapsed_sec(self, ch: dict[str, Any], now: float | None = None) -> float | None:
        acc = float(ch.get("accumulated_sec") or 0.0)
        if ch.get("solve_source") == "history" and acc == 0.0 and ch.get("active_session_start") is None:
            return None
        if ch.get("status") == "in_progress" and ch.get("active_session_start") is not None:
            ts = now or time.time()
            start_ts = float(ch["active_session_start"])
            last_act = float(ch.get("last_activity_at") or start_ts)
            eff_end = min(ts, last_act + self.config.idle_timeout_sec)
            return acc + max(0.0, eff_end - start_ts)
        return acc

    def _close_active_timer(self, ch: dict[str, Any], now: float) -> float:
        acc = float(ch.get("accumulated_sec") or 0.0)
        start_ts = ch.get("active_session_start")
        if start_ts is not None:
            last_act = float(ch.get("last_activity_at") or start_ts)
            if (now - last_act) > self.config.idle_timeout_sec:
                delta = max(0.0, last_act - float(start_ts))
            else:
                delta = max(0.0, now - float(start_ts))
            acc += delta
        return acc

    def reconcile_idle(self, now: float | None = None) -> list[str]:
        ts = now or time.time()
        affected: list[str] = []
        idle_limit = self.config.idle_timeout_sec
        solve_limit = self.config.max_solve_time_sec
        for ch in self.db.get_in_progress_challenges():
            start_ts = ch.get("active_session_start")
            last_act = float(ch.get("last_activity_at") or start_ts or ts)
            if start_ts is not None and (ts - last_act) > idle_limit:
                delta = max(0.0, last_act - float(start_ts))
                new_acc = float(ch.get("accumulated_sec") or 0.0) + delta
                self.db.update_challenge_fields(
                    ch["id"],
                    status="paused",
                    accumulated_sec=new_acc,
                    active_session_start=None,
                    updated_at=ts,
                )
                self.db.log_event(
                    "idle_pause",
                    f"题目 {ch['title']} 闲置超时已自动挂起",
                    race_id=ch["race_id"],
                    challenge_id=ch["id"],
                    now=ts,
                )
                affected.append(ch["id"])
                continue
            if solve_limit > 0 and start_ts is not None:
                elapsed = float(ch.get("accumulated_sec") or 0.0) + max(0.0, ts - float(start_ts))
                if elapsed >= solve_limit:
                    reason = f"单题耗时达到上限（{format_duration(solve_limit)}），自动移入暂缓攻坚"
                    self.db.update_challenge_fields(
                        ch["id"],
                        status="deferred",
                        skip_reason=reason,
                        accumulated_sec=elapsed,
                        active_session_start=None,
                        updated_at=ts,
                    )
                    cur_scene = self.db.get_active_scene(challenge_id=ch["id"])
                    if cur_scene:
                        self._stop_scene_for(ch["race_id"], ch["id"], reason="单题超时回收靶机")
                    self.db.log_event(
                        "defer",
                        f"题目 {ch['title']} {reason}",
                        race_id=ch["race_id"],
                        challenge_id=ch["id"],
                        now=ts,
                    )
                    affected.append(ch["id"])
        return affected

    def _serialize_challenge(self, ch: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        ts = now or time.time()
        elapsed = self.compute_elapsed_sec(ch, now=ts)
        extra_links: list[str] = []
        if ch.get("extra_links_json"):
            try:
                extra_links = json.loads(ch["extra_links_json"])
            except Exception:
                extra_links = []
        return {
            "id": ch["id"],
            "short_id": ch["id"][:8],
            "race_id": ch["race_id"],
            "title": ch["title"],
            "category": ch["category"],
            "score": ch["score"],
            "solves_count": ch["solves_count"],
            "online": bool(ch["online"]),
            "status": ch["status"],
            "worker_id": ch.get("worker_id"),
            "remote_solved": bool(ch["remote_solved"]),
            "solve_source": ch["solve_source"],
            "wrong_attempts": ch["wrong_attempts"],
            "max_wrong_attempts": self.config.max_wrong_attempts,
            "skip_reason": ch["skip_reason"],
            "with_scene": bool(ch["with_scene"]),
            "attachment_url": ch["attachment_url"],
            "attachment_name": ch["attachment_name"],
            "extra_links": extra_links,
            "flag_type": ch["flag_type"],
            "is_answer_limit": bool(ch["is_answer_limit"]),
            "description": ch["description"],
            "hint": ch["hint"],
            "workspace_path": ch["workspace_path"],
            "elapsed_sec": round(elapsed, 1) if elapsed is not None else None,
            "elapsed_human": format_duration(elapsed),
            "max_solve_time_sec": self.config.max_solve_time_sec,
            "started_at": ch["started_at"],
            "solved_at": ch["solved_at"],
            "updated_at": ch["updated_at"],
        }

    # ---- Auth ----

    def auth_status(self) -> dict[str, Any]:
        return self.client.check_auth(race_id=self.get_active_race_id())

    def auth_import(self, raw_credentials: str) -> dict[str, Any]:
        res = self.client.import_credentials(raw_credentials)
        self.db.log_event(
            "auth",
            f"导入浏览器会话凭据：{'校验通过' if res.get('authenticated') else '校验未通过'} ({res.get('message')})",
            details={"authenticated": res.get("authenticated"), "username": res.get("username")},
        )
        return res

    def auth_logout(self) -> dict[str, Any]:
        self.client.clear_credentials()
        self.db.log_event("auth", "已清除本地会话凭据")
        return {"logged_out": True}

    # ---- Races & Notices ----

    def sync_races(self, event_id: str | None = None) -> dict[str, Any]:
        eid = (event_id or self.config.event_id).strip()
        event = self.client.fetch_event_detail(eid)
        races = event.get("races") or []
        now = time.time()
        self.db.set_meta("event_id", eid)
        self.db.set_meta("event_name", str(event.get("name") or "信安竞赛·长城杯"))
        live_ids: set[str] = set()
        for rc in races:
            rid = str(rc.get("race_id") or rc.get("id") or "").strip()
            if not rid:
                continue
            live_ids.add(rid)
            self.db.upsert_race(
                race_id=rid,
                event_id=eid,
                name=str(rc.get("name") or rid),
                short_name=str(rc.get("short_name") or ""),
                category=int(rc.get("category") or 2),
                start_time=rc.get("start_time"),
                end_time=rc.get("end_time"),
                race_url=rc.get("race_url"),
                now=now,
            )
        # Prune delisted/removed pre-contest test races that have no local challenge records
        pruned = self.db.prune_stale_races(eid, live_ids)
        cur_active = self.db.get_meta("active_race_id")
        if cur_active and self.db.get_race(cur_active) is None:
            self.db.set_meta("active_race_id", "")
            self.db.set_meta("active_race_name", "")
            cur_active = ""
        # Auto-select active race if none selected yet (prefer currently ongoing race)
        if not cur_active and races:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            chosen = races[-1]
            for rc in races:
                st = str(rc.get("start_time") or "")
                et = str(rc.get("end_time") or "")
                if st and et and st <= now_str <= et:
                    chosen = rc
                    break
            self.use_race(str(chosen.get("race_id") or chosen.get("id")))

        all_races = self.db.list_races()
        self.db.log_event(
            "sync",
            f"同步赛事列表完成：官网返回 {len(live_ids)} 个赛项（本地共 {len(all_races)} 个"
            + (f"，已清理 {pruned} 个已下架测试赛项" if pruned else "")
            + "）",
        )
        return {
            "event_id": eid,
            "event_name": str(event.get("name") or ""),
            "active_race_id": self.get_active_race_id(),
            "pruned_stale": pruned,
            "races": all_races,
        }

    def use_race(self, race_id: str, name: str | None = None) -> dict[str, Any]:
        rid = extract_race_id_from_input(race_id)
        if not rid:
            raise CcbError("无法识别有效的 race_id，请直接粘贴 32 位赛项 ID 或浏览器进入比赛后的完整网址。")
        race = self.db.get_race(rid)
        if race is None:
            resolved_name = name or rid
            st_time = None
            en_time = None
            try:
                base = self.client.get_race_base(rid)
                if isinstance(base, dict):
                    resolved_name = str(base.get("name") or base.get("title") or resolved_name).strip() or resolved_name
                    st_time = base.get("start_time")
                    en_time = base.get("end_time")
            except Exception:
                pass
            self.db.upsert_race(
                race_id=rid,
                event_id=self.config.event_id,
                name=resolved_name,
                start_time=st_time,
                end_time=en_time,
            )
            race = self.db.get_race(rid)
        self.db.set_meta("active_race_id", rid)
        self.db.set_meta("active_race_name", str((race or {}).get("name") or rid))
        self.db.log_event("race", f"切换当前赛项为：{self.db.get_meta('active_race_name')} ({rid})", race_id=rid)
        return {"active_race_id": rid, "race": race}

    def sync_notices(self, race_id: str | None = None) -> dict[str, Any]:
        rid = self._require_race_id(race_id)
        items = self.client.list_notices(rid)
        now = time.time()
        for idx, n in enumerate(items):
            nid = str(n.get("id") or n.get("resource_id") or f"{rid}_{idx}")
            self.db.upsert_notice(
                notice_id=nid,
                race_id=rid,
                title=str(n.get("title") or n.get("name") or "赛事公告"),
                content=str(n.get("content") or n.get("notice") or n.get("desc") or ""),
                notice_type=str(n.get("type") or n.get("notice_type") or ""),
                created_time=str(n.get("create_time") or n.get("created_at") or ""),
                now=now,
            )
        return {"race_id": rid, "count": len(items), "notices": self.db.list_notices(race_id=rid)}

    # ---- Challenge Sync ----

    def sync_challenges(
        self,
        *,
        race_id: str | None = None,
        direction: str | None = None,
        solved_only: bool = False,
    ) -> dict[str, Any]:
        rid = self._require_race_id(race_id)
        items = self.client.list_checkpoints(rid, direction=direction)
        now = time.time()
        synced = 0
        solved_cnt = 0
        for it in items:
            cid = str(it.get("resource_id") or it.get("id") or "").strip()
            if not cid:
                continue
            title = str(it.get("name") or it.get("title") or cid).strip()
            cat = str(
                it.get("direction")
                or it.get("direction_name")
                or it.get("category")
                or it.get("type_name")
                or "Unknown"
            ).strip()
            score = float(it.get("score") or it.get("current_score") or 0)
            solves = _parse_solves_count(it)
            online = bool(it.get("online", True))
            with_scene = bool(it.get("with_scene") or it.get("is_dynamic") or it.get("has_scene"))
            is_solved = _parse_is_solved(it)
            if is_solved:
                solved_cnt += 1
            if solved_only and not is_solved:
                continue
            self.db.upsert_challenge_summary(
                challenge_id=cid,
                race_id=rid,
                title=title,
                category=cat,
                score=score,
                solves_count=solves,
                online=online,
                with_scene=with_scene,
                remote_solved=is_solved,
                now=now,
            )
            synced += 1

        self.db.set_meta("last_sync_at", str(now))
        if solved_only:
            self.db.set_meta("last_solved_sync_at", str(now))
        if self.hub is not None and items:
            try:
                race = self.db.get_race(rid)
                snap = [
                    {
                        "id": c["id"],
                        "title": c["title"],
                        "category": c["category"],
                        "score": c["score"],
                        "solves_count": c["solves_count"],
                        "online": bool(c["online"]),
                        "with_scene": bool(c["with_scene"]),
                        "remote_solved": bool(c["remote_solved"]),
                    }
                    for c in self.db.fetch_all_challenges(race_id=rid)
                ]
                self.hub.sync_snapshot(race_id=rid, race_name=str((race or {}).get("name") or rid), items=snap)
            except Exception:
                pass
        self.db.log_event(
            "sync",
            f"赛项同步完成：共拉取 {len(items)} 题，已解 {solved_cnt} 题"
            + ("（仅同步已解状态）" if solved_only else ""),
            race_id=rid,
            details={"total_remote": len(items), "synced": synced, "remote_solved": solved_cnt},
            now=now,
        )
        return {
            "race_id": rid,
            "total_remote": len(items),
            "challenges_synced": synced,
            "remote_solved_total": solved_cnt,
        }

    # ---- Query / Claim / Lifecycle ----

    def list_challenges(
        self,
        *,
        race_id: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.reconcile_idle()
        rid = race_id or self.get_active_race_id()
        now = time.time()
        rows, total = self.db.list_challenges(
            race_id=rid, category=category, status=status, search=search, limit=limit, offset=offset
        )
        return {
            "race_id": rid,
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [self._serialize_challenge(r, now=now) for r in rows],
        }

    def _resolve_ch(self, id_or_prefix: str) -> dict[str, Any]:
        ch = self.db.resolve_challenge(id_or_prefix, race_id=self.get_active_race_id())
        if ch is None:
            raise CcbError(f"未找到题目 `{id_or_prefix}`（请确认 ID 或先执行 `ccb sync`）。")
        return ch

    def _inspect_downloaded_files(self, paths: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p_str in paths:
            p = Path(p_str)
            info: dict[str, Any] = {
                "path": str(p),
                "name": p.name,
                "size_bytes": p.stat().st_size if p.exists() else 0,
            }
            if p.exists() and p.suffix.lower() == ".zip":
                try:
                    with zipfile.ZipFile(p) as zf:
                        names = zf.namelist()
                        info["zip_members"] = names[:40]
                        info["zip_total_entries"] = len(names)
                except Exception:
                    pass
            elif p.exists() and (p.name.lower().endswith(".tar.gz") or p.suffix.lower() in (".tgz", ".tar")):
                try:
                    with tarfile.open(p) as tf:
                        names = tf.getnames()
                        info["tar_members"] = names[:40]
                        info["tar_total_entries"] = len(names)
                except Exception:
                    pass
            out.append(info)
        return out

    def _write_workspace(self, ch: dict[str, Any], downloaded_files: list[str]) -> Path:
        race = self.db.get_race(ch["race_id"])
        race_slug = slugify((race or {}).get("short_name") or (race or {}).get("name") or ch["race_id"][:8], 32)
        chal_slug = f"{ch['id'][:8]}-{slugify(ch['title'], 36)}"
        ws = self.config.workspaces_dir / race_slug / chal_slug
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "attachments").mkdir(exist_ok=True)

        md_lines = [
            f"# [{ch['id'][:8]}] {ch['title']}",
            "",
            f"- **完整 ID**: `{ch['id']}`",
            f"- **赛项 ID**: `{ch['race_id']}`",
            f"- **分类**: {ch['category']}",
            f"- **分值**: {ch['score']}",
            f"- **动态靶机**: {'有' if ch['with_scene'] else '无'}",
            f"- **附件**: {ch['attachment_name'] or ch['attachment_url'] or '无'}",
            f"- **提交限次**: {'有' if ch['is_answer_limit'] else '默认'}",
            "",
            "## 题目描述",
            "",
            ch["description"] or "(无描述)",
            "",
            "## 本地已下载附件",
        ]
        if downloaded_files:
            for fp in downloaded_files:
                p = Path(fp)
                sz = p.stat().st_size if p.exists() else 0
                md_lines.append(f"- `{p.name}` ({sz} bytes) -> `{p}`")
        else:
            md_lines.append("- 无")

        (ws / "CHALLENGE.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        (ws / "challenge.json").write_text(
            json.dumps(self._serialize_challenge(ch), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return ws

    def refresh_detail(self, challenge_id: str, race_id: str | None = None) -> dict[str, Any]:
        existing = self.db.get_challenge(challenge_id)
        rid = race_id or (existing["race_id"] if existing else self._require_race_id())
        d = self.client.get_checkpoint_detail(rid, challenge_id)
        att = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
        att_url = att.get("url") or d.get("attachment_url")
        att_name = att.get("name") or d.get("attachment_name")
        desc = str(d.get("desc") or d.get("description") or d.get("content") or "")
        hint = str(d.get("hint") or d.get("tips") or "")
        extra_links = extract_urls(desc + "\n" + hint)
        detail_solves: int | None = None
        if any(k in d for k in ("solved_count", "solve_count", "pass_count", "solves")) or (
            isinstance(d.get("solved"), int) and type(d.get("solved")) is not bool
        ):
            detail_solves = _parse_solves_count(d)
        self.db.update_challenge_detail(
            challenge_id=challenge_id,
            race_id=rid,
            title=str(d.get("name") or d.get("title") or ""),
            category=str(d.get("direction") or d.get("category") or ""),
            score=float(d["score"]) if d.get("score") is not None else None,
            solves_count=detail_solves,
            description=desc,
            hint=hint,
            with_scene=bool(d.get("with_scene") or d.get("scene_config")),
            scene_config=d.get("scene_config") if isinstance(d.get("scene_config"), dict) else None,
            attachment_url=str(att_url) if att_url else None,
            attachment_name=str(att_name) if att_name else None,
            extra_links=extra_links,
            flag_type=str(d.get("flag_type") or "") or None,
            is_answer_limit=bool(d.get("is_answer_limit")),
            require_submit=bool(d.get("require_submit")),
            remote_solved=_parse_is_solved(d),
        )
        fresh = self.db.get_challenge(challenge_id)
        assert fresh is not None
        return fresh

    def show_challenge(self, id_or_prefix: str, *, refresh: bool = False, local_only: bool = False) -> dict[str, Any]:
        ch = self._resolve_ch(id_or_prefix)
        if (refresh or ch.get("detail_fetched_at") is None) and not local_only:
            try:
                ch = self.refresh_detail(ch["id"], race_id=ch["race_id"])
            except CcbError:
                pass
        data = self._serialize_challenge(ch)
        data["attempts"] = self.db.list_attempts(challenge_id=ch["id"], limit=20)
        data["reasoning_logs"] = self.db.list_reasoning_logs(challenge_id=ch["id"], limit=50)
        data["events"] = self.db.list_events(challenge_id=ch["id"], limit=30)
        return data

    def start_challenge(
        self,
        id_or_prefix: str,
        *,
        worker_id: str = "default",
        offline_only: bool = False,
        download: bool = True,
        start_env: bool = True,
        already_claimed: bool = False,
    ) -> dict[str, Any]:
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        cid = ch["id"]
        rid = ch["race_id"]

        # Refresh live detail before starting
        try:
            ch = self.refresh_detail(cid, race_id=rid)
        except AuthRequiredError:
            raise
        except CcbError:
            pass

        if ch["remote_solved"] or ch["status"] == "solved":
            self.db.update_challenge_fields(cid, status="solved", remote_solved=1, active_session_start=None)
            fresh_solved = self.db.get_challenge(cid) or ch
            self._report_to_hub(fresh_solved)
            return {
                "already_solved": True,
                "already_solved_by_team": True,
                "worker_id": self._qualify_worker(worker_id),
                "message": f"题目 {ch['title']} 已在平台解决（队友或历史已解），已自动跳过。",
                "challenge": self._serialize_challenge(fresh_solved),
            }

        # Defer newly discovered online scenes if offline_only
        if offline_only and ch["with_scene"]:
            self.db.update_challenge_fields(
                cid, status="todo", worker_id=None, active_session_start=None, updated_at=time.time()
            )
            fresh_todo = self.db.get_challenge(cid) or ch
            self._report_to_hub(fresh_todo)
            return {
                "deferred_online": True,
                "worker_id": self._qualify_worker(worker_id),
                "message": f"题目 {ch['title']} 需要动态靶机，已留给靶机子代理。",
                "challenge": self._serialize_challenge(fresh_todo),
            }

        # Check cloud drive link when no direct attachment & no scene
        extra_links = json.loads(ch["extra_links_json"] or "[]") if ch.get("extra_links_json") else []
        cloud_url = detect_cloud_drive_url([ch["attachment_url"] or "", *extra_links])
        if cloud_url and not ch["with_scene"] and (not ch["attachment_url"] or cloud_url == ch["attachment_url"]):
            reason = f"附件指向外部网盘，CLI 自动跳过：{cloud_url}"
            self.db.update_challenge_fields(
                cid, status="skipped", skip_reason=reason, active_session_start=None, updated_at=time.time()
            )
            fresh_skip = self.db.get_challenge(cid) or ch
            self._report_to_hub(fresh_skip)
            self.db.log_event("auto_skip", f"题目 {ch['title']} {reason}", race_id=rid, challenge_id=cid)
            return {
                "auto_skipped": True,
                "skip_reason": reason,
                "worker_id": self._qualify_worker(worker_id),
                "challenge": self._serialize_challenge(fresh_skip),
            }

        q_worker = self._qualify_worker(worker_id)
        # Auto-pause any OTHER in_progress challenge held by the SAME worker_id
        auto_paused: list[str] = []
        now = time.time()
        for active in self.db.get_in_progress_challenges(worker_id=q_worker):
            if active["id"] != cid:
                new_acc = self._close_active_timer(active, now)
                self.db.update_challenge_fields(
                    active["id"],
                    status="paused",
                    accumulated_sec=new_acc,
                    active_session_start=None,
                    updated_at=now,
                )
                self._report_to_hub(self.db.get_challenge(active["id"]) or active)
                auto_paused.append(active["id"])

        # Prepare workspace & download attachment BEFORE stamping timer
        ws = self._write_workspace(ch, [])
        downloaded_files: list[str] = []
        download_warning: str | None = None
        if download and ch.get("attachment_url"):
            try:
                p = self.client.download_attachment(
                    ch["attachment_url"],
                    ws / "attachments",
                    suggested_name=ch.get("attachment_name"),
                )
                downloaded_files.append(str(p))
            except Exception as exc:
                download_warning = str(exc)

        ws = self._write_workspace(ch, downloaded_files)

        # Start dynamic scene if needed
        scene_info: dict[str, Any] | None = None
        scene_busy = False
        scene_warning: str | None = None
        if start_env and ch["with_scene"]:
            try:
                scene_info = self.env_start(cid, worker_id=q_worker, wait_sec=0)
            except SceneBusyError as exc:
                scene_busy = True
                scene_warning = str(exc)
            except CcbError as exc:
                scene_warning = str(exc)

        # Capture cross-model handoff context BEFORE adding the new recon log
        prior_logs_raw = self.db.list_reasoning_logs(challenge_id=cid, limit=30)
        prior_logs = [
            {
                "timestamp": _fmt_iso(l["created_at"]),
                "worker_id": l.get("worker_id"),
                "stage": l["stage"],
                "summary": l["summary"],
                "content": l["content"][:1500],
            }
            for l in prior_logs_raw
        ]
        existing_scripts: list[dict[str, Any]] = []
        script_exts = {".py", ".sh", ".js", ".ts", ".c", ".cpp", ".go", ".rb", ".sage", ".ps1"}
        if ws.is_dir():
            for sp in sorted(ws.rglob("*")):
                if sp.is_file() and sp.suffix.lower() in script_exts and not str(sp.relative_to(ws)).startswith("attachments"):
                    try:
                        existing_scripts.append({"file": str(sp.relative_to(ws)).replace("\\", "/"), "size": sp.stat().st_size})
                    except OSError:
                        pass
        handoff: dict[str, Any] | None = None
        if prior_logs or existing_scripts or ch.get("skip_reason"):
            handoff = {
                "previous_skip_reason": ch.get("skip_reason"),
                "previous_logs": prior_logs,
                "existing_scripts": existing_scripts,
            }

        # Run fast 2-second zero-token auto-recon (RECON.md)
        recon_report = run_auto_recon(ws, target_url=(scene_info or {}).get("target_url"))
        latest_notices = [
            {"title": n["title"], "content": n["content"], "created_time": n.get("created_time")}
            for n in self.db.list_notices(race_id=rid, limit=3)
        ]

        # Stamp active timer now (after slow downloads/scene init/auto-recon!)
        stamp = time.time()
        self.db.update_challenge_fields(
            cid,
            status="in_progress",
            worker_id=q_worker,
            workspace_path=str(ws),
            active_session_start=stamp,
            last_activity_at=stamp,
            started_at=ch["started_at"] or stamp,
            updated_at=stamp,
        )
        fresh = self.db.get_challenge(cid)
        assert fresh is not None
        self._report_to_hub(fresh)
        self.db.log_event(
            "start",
            f"[{q_worker}] 开始做题 {ch['title']} ({ch['category']}, {ch['score']}分)",
            race_id=rid,
            challenge_id=cid,
            now=stamp,
        )
        self.add_reasoning_log(
            challenge_id=cid,
            worker_id=q_worker,
            stage="recon",
            summary=f"认领题目 {ch['title']} ({ch['category']})",
            content=f"工作区: {ws}\n附件: {', '.join(downloaded_files) or '无'}\n靶机: {(scene_info or {}).get('target_url') or '无'}\n自动预侦察: {len(recon_report.get('summary_lines') or [])} 项",
            race_id=rid,
            now=stamp,
        )
        return sanitize_text(
            {
                "already_solved": False,
                "auto_skipped": False,
                "worker_id": q_worker,
                "challenge": self._serialize_challenge(fresh, now=stamp),
                "workspace_path": str(ws),
                "downloaded_files": downloaded_files,
                "downloaded_files_info": self._inspect_downloaded_files(downloaded_files),
                "download_warning": download_warning,
                "scene": scene_info,
                "scene_busy": scene_busy,
                "scene_warning": scene_warning,
                "recon": recon_report,
                "playbook": get_category_playbook(fresh["category"]),
                "handoff": handoff,
                "latest_notices": latest_notices,
                "auto_paused_challenges": auto_paused,
            }
        )

    def race_solve(
        self,
        id_or_prefix: str,
        *,
        worker_id: str = "racer",
        download: bool = True,
    ) -> dict[str, Any]:
        """Multi-model racing mode (inspired by verialabs/ctf-agent BSidesSF 1st-place):
        Allows multiple AI models to attack the SAME hard/deferred challenge in parallel,
        each inside its own isolated `race_<worker>/` directory without clobbering files
        or kicking off other racers. First model to submit the correct flag wins!
        """
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        cid = ch["id"]
        rid = ch["race_id"]
        try:
            ch = self.refresh_detail(cid, race_id=rid)
        except AuthRequiredError:
            raise
        except CcbError:
            pass

        q_worker = self._qualify_worker(worker_id)
        if ch["remote_solved"] or ch["status"] == "solved":
            return sanitize_text(
                {
                    "already_solved": True,
                    "already_solved_by_team": True,
                    "worker_id": q_worker,
                    "message": f"题目 {ch['title']} 已被解出，无需赛马。",
                    "challenge": self._serialize_challenge(ch),
                }
            )

        ws = self._write_workspace(ch, [])
        downloaded_files: list[str] = []
        download_warning: str | None = None
        if download and ch.get("attachment_url"):
            try:
                p = self.client.download_attachment(
                    ch["attachment_url"],
                    ws / "attachments",
                    suggested_name=ch.get("attachment_name"),
                )
                downloaded_files.append(str(p))
            except Exception as exc:
                download_warning = str(exc)
        ws = self._write_workspace(ch, downloaded_files)

        # Create isolated per-racer work directory inside shared challenge workspace
        racer_dir = ws / f"race_{slugify(q_worker, max_len=24)}"
        racer_dir.mkdir(parents=True, exist_ok=True)

        # Gather all clues & scripts across previous attempts / sibling racers
        prior_logs = [
            {
                "timestamp": _fmt_iso(l["created_at"]),
                "worker_id": l.get("worker_id"),
                "stage": l["stage"],
                "summary": l["summary"],
                "content": l["content"][:1500],
            }
            for l in self.db.list_reasoning_logs(challenge_id=cid, limit=30)
        ]
        existing_scripts: list[dict[str, Any]] = []
        script_exts = {".py", ".sh", ".js", ".ts", ".c", ".cpp", ".go", ".rb", ".sage", ".ps1"}
        for sp in sorted(ws.rglob("*")):
            rel_sp = str(sp.relative_to(ws)).replace("\\", "/")
            if sp.is_file() and sp.suffix.lower() in script_exts and not rel_sp.startswith("attachments") and not is_junk_path(rel_sp):
                try:
                    existing_scripts.append({"file": rel_sp, "size": sp.stat().st_size})
                except OSError:
                    pass

        cur_scene = self.db.get_active_scene(challenge_id=cid)
        scene_info = self._serialize_scene(cur_scene) if cur_scene else None
        recon_report = run_auto_recon(ws, target_url=(scene_info or {}).get("target_url"))
        latest_notices = [
            {"title": n["title"], "content": n["content"], "created_time": n.get("created_time")}
            for n in self.db.list_notices(race_id=rid, limit=3)
        ]

        now = time.time()
        # Only flip todo/paused/deferred -> in_progress; never kick off an already-running primary worker
        if ch["status"] in ("todo", "paused", "deferred"):
            self.db.update_challenge_fields(
                cid,
                status="in_progress",
                worker_id=q_worker,
                workspace_path=str(ws),
                active_session_start=now,
                last_activity_at=now,
                started_at=ch["started_at"] or now,
                updated_at=now,
            )
        else:
            self.db.update_challenge_fields(cid, last_activity_at=now, updated_at=now)
        fresh = self.db.get_challenge(cid) or ch
        self.db.log_event("race", f"[赛马 {q_worker}] 加入并发攻坚 {ch['title']} (独立目录: {racer_dir.name})", race_id=rid, challenge_id=cid, now=now)
        return sanitize_text(
            {
                "race_mode": True,
                "already_solved": False,
                "worker_id": q_worker,
                "challenge": self._serialize_challenge(fresh, now=now),
                "shared_workspace_path": str(ws),
                "racer_dir": str(racer_dir),
                "downloaded_files": downloaded_files,
                "download_warning": download_warning,
                "scene": scene_info,
                "recon": recon_report,
                "playbook": get_category_playbook(fresh["category"]),
                "handoff": {
                    "previous_skip_reason": ch.get("skip_reason"),
                    "previous_logs": prior_logs,
                    "existing_scripts": existing_scripts,
                },
                "latest_notices": latest_notices,
            }
        )

    def claim_next_and_start(
        self,
        *,
        worker_id: str = "default",
        race_id: str | None = None,
        category: str | None = None,
        exclude_category: str | None = None,
        offline_only: bool = False,
        include_paused: bool = False,
        only_deferred: bool = False,
        first_blood: bool = False,
        strategy: str = "solves",
        min_solves: int = 0,
        download: bool = True,
        start_env: bool = True,
        max_auto_skips: int = 15,
    ) -> dict[str, Any]:
        self.reconcile_idle()
        rid = race_id or self.get_active_race_id()
        if not rid and self.hub is None:
            rid = self._require_race_id(race_id)
        auto_skipped_list: list[dict[str, Any]] = []
        for _ in range(max_auto_skips):
            if self.hub is not None:
                hub_res = self.hub.claim(
                    race_id=rid,
                    worker_id=worker_id,
                    category=category,
                    exclude_category=exclude_category,
                    offline_only=offline_only,
                    include_paused=include_paused,
                    only_deferred=only_deferred,
                    first_blood=first_blood,
                    strategy=strategy,
                    min_solves=min_solves,
                )
                claimed = hub_res.get("claimed")
                if claimed is None:
                    return {
                        "picked": None,
                        "worker_id": self._qualify_worker(worker_id),
                        "auto_skipped_challenges": auto_skipped_list,
                        "message": hub_res.get("message") or "队长主机队列暂无可认领题目。",
                    }
                # Seed local SQLite mirror so start_challenge / submit work seamlessly locally
                rid = str(hub_res.get("race_id") or claimed.get("race_id") or rid or "")
                self.db.upsert_challenge_summary(
                    challenge_id=str(claimed["id"]),
                    race_id=rid,
                    title=str(claimed.get("title") or claimed["id"]),
                    category=str(claimed.get("category") or "Unknown"),
                    score=float(claimed.get("score") or 0),
                    solves_count=int(claimed.get("solves_count") or 0),
                    online=bool(claimed.get("online", True)),
                    with_scene=bool(claimed.get("with_scene", False)),
                    remote_solved=bool(claimed.get("remote_solved", False)),
                )
            else:
                assert rid is not None
                claimed = self.db.atomic_claim_next(
                    race_id=rid,
                    worker_id=worker_id,
                    category=category,
                    exclude_category=exclude_category,
                    offline_only=offline_only,
                    include_paused=include_paused,
                    only_deferred=only_deferred,
                    first_blood=first_blood,
                    strategy=strategy,
                    min_solves=min_solves,
                )
                if claimed is None:
                    return {
                        "picked": None,
                        "worker_id": worker_id,
                        "auto_skipped_challenges": auto_skipped_list,
                        "message": "当前筛选条件下没有可认领的待做题目（可先执行 `ccb sync` 或放宽筛选）。",
                    }
            res = self.start_challenge(
                str(claimed["id"]),
                worker_id=worker_id,
                offline_only=offline_only,
                download=download,
                start_env=start_env,
                already_claimed=True,
            )
            if res.get("deferred_online"):
                continue
            if res.get("auto_skipped") or res.get("already_solved"):
                auto_skipped_list.append(
                    {"id": claimed["id"], "title": claimed["title"], "reason": res.get("skip_reason") or res.get("message")}
                )
                continue
            res["auto_skipped_challenges"] = auto_skipped_list
            return res
        return {
            "picked": None,
            "worker_id": worker_id,
            "auto_skipped_challenges": auto_skipped_list,
            "message": "连续跳过多道题目，请检查赛项题库状态。",
        }

    def claim_batch(
        self,
        *,
        count: int,
        prefix: str = "sub",
        race_id: str | None = None,
        category: str | None = None,
        exclude_category: str | None = None,
        offline_only: bool = False,
        include_paused: bool = False,
        only_deferred: bool = False,
        first_blood: bool = False,
        strategy: str = "solves",
        min_solves: int = 0,
        download: bool = True,
        start_env: bool = False,
    ) -> dict[str, Any]:
        self.reconcile_idle()
        rid = self._require_race_id(race_id)
        assignments: list[dict[str, Any]] = []
        active_workers = {c.get("worker_id") for c in self.db.get_in_progress_challenges() if c.get("worker_id")}
        seq = 1
        for _ in range(max(1, count) * 4):
            if len(assignments) >= count:
                break
            while f"{prefix}-{seq}" in active_workers:
                seq += 1
            wid = f"{prefix}-{seq}"
            res = self.claim_next_and_start(
                worker_id=wid,
                race_id=rid,
                category=category,
                exclude_category=exclude_category,
                offline_only=offline_only,
                include_paused=include_paused,
                only_deferred=only_deferred,
                first_blood=first_blood,
                strategy=strategy,
                min_solves=min_solves,
                download=download,
                start_env=start_env and len(assignments) == 0,
            )
            if "challenge" not in res:
                break
            active_workers.add(wid)
            assignments.append(res)
            seq += 1
        return {"requested": count, "claimed_count": len(assignments), "assignments": assignments}

    def list_workers(self) -> dict[str, Any]:
        if self.hub is not None:
            return self.hub.workers()
        self.reconcile_idle()
        now = time.time()
        active_scenes = self.db.list_active_scenes()
        scene_cids = {s["challenge_id"] for s in active_scenes}
        workers = []
        for ch in self.db.get_in_progress_challenges():
            ser = self._serialize_challenge(ch, now=now)
            workers.append(
                {
                    "worker_id": ch.get("worker_id") or "default",
                    "challenge_id": ch["id"],
                    "short_id": ch["id"][:8],
                    "title": ch["title"],
                    "category": ch["category"],
                    "score": ch["score"],
                    "wrong_attempts": ch["wrong_attempts"],
                    "elapsed_sec": ser["elapsed_sec"],
                    "elapsed_human": ser["elapsed_human"],
                    "workspace_path": ch["workspace_path"],
                    "holds_scene": ch["id"] in scene_cids,
                }
            )
        ser_scenes = [self._serialize_scene(s) for s in active_scenes]
        return {
            "active_workers_count": len(workers),
            "workers": workers,
            "active_scene": ser_scenes[0] if ser_scenes else None,
            "active_scenes": ser_scenes,
            "scene_limit": self.db.get_scene_limit_config(),
        }

    # ---- Dynamic Scene Management ----

    def _serialize_scene(self, sc: dict[str, Any]) -> dict[str, Any]:
        domains = []
        if sc.get("domains_json"):
            try:
                domains = json.loads(sc["domains_json"])
            except Exception:
                domains = []
        return {
            "race_id": sc["race_id"],
            "challenge_id": sc["challenge_id"],
            "challenge_title": sc.get("challenge_title"),
            "category": sc.get("category"),
            "worker_id": sc.get("worker_id") or sc.get("challenge_worker_id"),
            "target_url": sc.get("target_url"),
            "domains": domains,
            "raw_info": sc.get("raw_info"),
            "started_at": sc.get("started_at"),
            "expires_at": sc.get("expires_at"),
        }

    @staticmethod
    def _is_scene_limit_error(msg: str) -> bool:
        low = (msg or "").lower()
        keywords = (
            "同时", "上限", "最多", "数量", "只能开", "已开启", "先关闭", "先销毁", "销毁已有",
            "limit", "maximum", "too many", "exceed", "already running", "destroy", "quota", "running container",
        )
        return any(k in low for k in keywords)

    @staticmethod
    def _parse_explicit_scene_limit(msg: str) -> int | None:
        m = re.search(r"(?:最多|只能|同时|上限|limit|max)[^\d]{0,8}(\d{1,2})\s*(?:个|台|套|scene|container|env)?", msg or "", re.I)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 8:
                return val
        return None

    def env_limit(self, *, mode: str | None = None, max_scenes: int | None = None) -> dict[str, Any]:
        """Query or update dynamic multi-scene concurrency limit (`auto` or manual `1..8`)."""
        if mode is None and max_scenes is None:
            return self.db.get_scene_limit_config()
        if mode == "auto" and max_scenes is None:
            cfg = self.db.set_scene_limit_config(mode="auto", clear_discovered=True)
            self.db.log_event("env_limit", f"动态靶机上限已切换为：{cfg['label']}")
            return cfg
        eff_mode = mode or "manual"
        cfg = self.db.set_scene_limit_config(
            mode=eff_mode,
            max_scenes=max_scenes,
            discovered=False if eff_mode == "manual" else None,
            reason="用户手动设定" if eff_mode == "manual" else None,
        )
        self.db.log_event("env_limit", f"动态靶机上限已更新为：{cfg['label']}")
        return cfg

    def env_status(self) -> dict[str, Any]:
        scenes = self.db.list_active_scenes()
        lim = self.db.get_scene_limit_config()
        if not scenes:
            return {"active": False, "count": 0, "scene": None, "scenes": [], "scene_limit": lim}
        refreshed: list[dict[str, Any]] = []
        for sc in scenes:
            cur = sc
            if not sc.get("target_url"):
                try:
                    conn_data = self.client.get_scene_connection(sc["race_id"], sc["challenge_id"])
                    target_url, domains, expires_at = _extract_scene_domains(conn_data)
                    if target_url or domains:
                        self.db.set_active_scene(
                            race_id=sc["race_id"],
                            challenge_id=sc["challenge_id"],
                            target_url=target_url,
                            domains=domains,
                            raw_info=json.dumps(conn_data, ensure_ascii=False)[:1000],
                            started_at=sc["started_at"],
                            expires_at=expires_at or sc["expires_at"],
                            worker_id=sc.get("worker_id"),
                        )
                        cur = self.db.get_active_scene(challenge_id=sc["challenge_id"]) or sc
                except CcbError:
                    pass
            refreshed.append(self._serialize_scene(cur))
        return {
            "active": bool(refreshed),
            "count": len(refreshed),
            "scene": refreshed[0] if refreshed else None,
            "scenes": refreshed,
            "scene_limit": lim,
        }

    def env_start(
        self,
        id_or_prefix: str,
        *,
        worker_id: str = "default",
        wait_sec: int = 0,
        force: bool = False,
        poll_ready_sec: int = 12,
    ) -> dict[str, Any]:
        ch = self._resolve_ch(id_or_prefix)
        cid = ch["id"]
        rid = ch["race_id"]
        q_worker = self._qualify_worker(worker_id)

        deadline = time.time() + max(0, wait_sec)
        while True:
            if self.hub is not None:
                try:
                    self.hub.scene_acquire(race_id=rid, challenge_id=cid, worker_id=q_worker, force=force)
                    break
                except SceneBusyError:
                    if time.time() >= deadline:
                        raise
                    time.sleep(2.0)
                    continue

            lim = self.db.get_scene_limit_config()
            cap = int(lim["effective_limit"])
            active_scenes = self.db.list_active_scenes()
            # Already running for this challenge -> reuse
            if any(s["challenge_id"] == cid for s in active_scenes):
                break
            # Same worker switching to a new challenge -> stop that worker's previous scene first
            own_prev = [s for s in active_scenes if (s.get("worker_id") or s.get("challenge_worker_id")) == q_worker]
            if own_prev:
                for prev in own_prev:
                    self._stop_scene_for(prev["race_id"], prev["challenge_id"], reason=f"[{q_worker}] 切换至题目 {ch['title']}")
                active_scenes = self.db.list_active_scenes()
            if len(active_scenes) < cap:
                break
            if force and active_scenes:
                victim = active_scenes[0]
                self._stop_scene_for(victim["race_id"], victim["challenge_id"], reason=f"强制腾位给题目 {ch['title']}")
                break
            if time.time() >= deadline:
                holders = ", ".join(f"{s.get('worker_id') or '?'}({s.get('challenge_title') or s['challenge_id'][:6]})" for s in active_scenes[:4])
                raise SceneBusyError(
                    f"动态靶机池已满 ({len(active_scenes)}/{cap}，{lim['label']})，当前占用：{holders}。请先切离线题、等待释放或传 --force。",
                    active_scene=self._serialize_scene(active_scenes[0]),
                )
            time.sleep(2.0)

        try:
            start_res = self.client.start_scene(rid, cid)
        except CcbError as exc:
            err_msg = str(exc)
            active_now = self.db.list_active_scenes()
            lim_now = self.db.get_scene_limit_config()
            if self._is_scene_limit_error(err_msg) or (len(active_now) >= 1 and ("环境" in err_msg or "靶机" in err_msg or "scene" in err_msg.lower())):
                if lim_now["mode"] == "auto":
                    explicit = self._parse_explicit_scene_limit(err_msg)
                    learned = explicit if explicit is not None else max(1, len(active_now))
                    self.db.set_scene_limit_config(
                        mode="auto",
                        max_scenes=learned,
                        discovered=True,
                        reason=err_msg[:140],
                    )
                    self.db.log_event(
                        "env_limit",
                        f"🎯 自动探测到平台同时开启靶机上限为 {learned} 个（平台提示：{err_msg[:100]}），已自动锁定防撞！",
                        race_id=rid,
                        challenge_id=cid,
                    )
                if self.hub is not None:
                    try:
                        self.hub.scene_release(challenge_id=cid)
                    except Exception:
                        pass
                raise SceneBusyError(
                    f"平台返回靶机数量上限提示（已自动锁定上限）：{err_msg}",
                    active_scene=self._serialize_scene(active_now[0]) if active_now else None,
                ) from exc
            raise

        # Poll dynamic connection endpoint briefly until domains appear
        target_url: str | None = None
        domains: list[dict[str, Any]] = []
        expires_at: float | None = None
        conn_data: dict[str, Any] = {}
        poll_deadline = time.time() + max(0, poll_ready_sec)
        while True:
            try:
                conn_data = self.client.get_scene_connection(rid, cid)
                target_url, domains, expires_at = _extract_scene_domains(conn_data)
                if target_url or domains:
                    break
            except CcbError:
                pass
            if time.time() >= poll_deadline:
                break
            time.sleep(1.5)

        now = time.time()
        self.db.set_active_scene(
            race_id=rid,
            challenge_id=cid,
            target_url=target_url,
            domains=domains,
            raw_info=json.dumps(conn_data or start_res, ensure_ascii=False)[:1000],
            started_at=now,
            expires_at=expires_at,
            worker_id=q_worker,
            now=now,
        )
        if self.hub is not None:
            try:
                self.hub.scene_update(
                    race_id=rid,
                    challenge_id=cid,
                    worker_id=q_worker,
                    target_url=target_url,
                    domains=domains,
                    raw_info=json.dumps(conn_data or start_res, ensure_ascii=False)[:1000],
                    expires_at=expires_at,
                )
            except Exception:
                pass
        self.db.log_event(
            "env_start",
            f"[{q_worker}] 启动靶机 {ch['title']} -> {target_url or '启动中（稍后 env status 查看）'}",
            race_id=rid,
            challenge_id=cid,
            now=now,
        )
        fresh = self.db.get_active_scene(challenge_id=cid)
        assert fresh is not None
        out = self._serialize_scene(fresh)
        out["active_scenes_count"] = len(self.db.list_active_scenes())
        out["scene_limit"] = self.db.get_scene_limit_config()
        return out

    def _stop_scene_for(self, race_id: str, challenge_id: str, reason: str = "") -> dict[str, Any]:
        msg = "已清理本地靶机记录"
        try:
            self.client.stop_scene(race_id, challenge_id)
            msg = "已通知平台销毁靶机"
        except CcbError as exc:
            msg = f"远程销毁返回提示（已清理本地状态）：{exc}"
        self.db.clear_active_scene(challenge_id)
        if self.hub is not None:
            try:
                self.hub.scene_release(challenge_id=challenge_id)
            except Exception:
                pass
        self.db.log_event(
            "env_stop",
            f"关闭靶机 ({challenge_id[:8]})：{reason or msg}",
            race_id=race_id,
            challenge_id=challenge_id,
        )
        return {"stopped": True, "challenge_id": challenge_id, "message": msg}

    def env_stop(self, id_or_prefix: str | None = None, *, all_scenes: bool = False) -> dict[str, Any]:
        if all_scenes:
            scenes = self.db.list_active_scenes()
            if not scenes:
                return {"stopped": False, "stopped_count": 0, "message": "当前无运行中靶机"}
            results = [self._stop_scene_for(s["race_id"], s["challenge_id"], reason="一键销毁全部靶机") for s in scenes]
            return {"stopped": True, "stopped_count": len(results), "results": results}
        if id_or_prefix:
            ch = self._resolve_ch(id_or_prefix)
            return self._stop_scene_for(ch["race_id"], ch["id"], reason="手动关闭靶机")
        sc = self.db.get_active_scene()
        if not sc:
            return {"stopped": False, "message": "当前无运行中靶机"}
        return self._stop_scene_for(sc["race_id"], sc["challenge_id"], reason="手动关闭靶机")

    def env_extend(self, id_or_prefix: str | None = None) -> dict[str, Any]:
        if id_or_prefix:
            ch = self._resolve_ch(id_or_prefix)
            rid, cid, title = ch["race_id"], ch["id"], ch["title"]
            sc = self.db.get_active_scene(challenge_id=cid)
        else:
            sc = self.db.get_active_scene()
            if not sc:
                raise CcbError("当前无运行中靶机可延时。")
            rid, cid, title = sc["race_id"], sc["challenge_id"], sc.get("challenge_title") or sc["challenge_id"][:8]

        res = self.client.extend_scene(rid, cid)
        # Refresh dynamic connection to read updated recycle / expires_at
        expires_at: float | None = sc.get("expires_at") if sc else None
        target_url = sc.get("target_url") if sc else None
        domains: list[dict[str, Any]] = []
        if sc and sc.get("domains_json"):
            try:
                domains = json.loads(sc["domains_json"])
            except Exception:
                domains = []
        try:
            conn_data = self.client.get_scene_connection(rid, cid)
            new_url, new_domains, new_exp = _extract_scene_domains(conn_data)
            if new_url:
                target_url = new_url
            if new_domains:
                domains = new_domains
            if new_exp:
                expires_at = new_exp
        except CcbError:
            pass
        if isinstance(res, dict):
            rec = res.get("recycle") or res.get("left_time") or res.get("remaining_time")
            if isinstance(rec, (int, float)) and rec > 0:
                expires_at = time.time() + float(rec)

        self.db.set_active_scene(
            race_id=rid,
            challenge_id=cid,
            target_url=target_url,
            domains=domains,
            raw_info=json.dumps(res, ensure_ascii=False)[:1000],
            started_at=(sc or {}).get("started_at") or time.time(),
            expires_at=expires_at,
            worker_id=(sc or {}).get("worker_id"),
        )
        if self.hub is not None:
            try:
                self.hub.scene_update(
                    race_id=rid,
                    challenge_id=cid,
                    worker_id=(sc or {}).get("worker_id") or "default",
                    target_url=target_url,
                    domains=domains,
                    raw_info=json.dumps(res, ensure_ascii=False)[:1000],
                    expires_at=expires_at,
                )
            except Exception:
                pass
        self.db.log_event("env_extend", f"已延长动态靶机寿命：{title}", race_id=rid, challenge_id=cid)
        fresh = self.db.get_active_scene(challenge_id=cid)
        return {"extended": True, "scene": self._serialize_scene(fresh) if fresh else None, "raw": res}

    # ---- Pause / Resume / Defer / Giveup / Reset ----

    def pause_challenge(self, id_or_prefix: str) -> dict[str, Any]:
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        now = time.time()
        new_acc = self._close_active_timer(ch, now)
        self.db.update_challenge_fields(
            ch["id"], status="paused", accumulated_sec=new_acc, active_session_start=None, updated_at=now
        )
        fresh = self.db.get_challenge(ch["id"]) or ch
        self._report_to_hub(fresh)
        self.db.log_event("pause", f"暂停题目 {ch['title']}", race_id=ch["race_id"], challenge_id=ch["id"], now=now)
        return {"paused": True, "challenge": self._serialize_challenge(fresh, now=now)}

    def resume_challenge(self, id_or_prefix: str, worker_id: str | None = None) -> dict[str, Any]:
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        now = time.time()
        eff_worker = self._qualify_worker(worker_id or ch.get("worker_id") or "default")
        self.db.update_challenge_fields(
            ch["id"],
            status="in_progress",
            worker_id=eff_worker,
            active_session_start=ch["active_session_start"] or now,
            last_activity_at=now,
            started_at=ch["started_at"] or now,
            updated_at=now,
        )
        fresh = self.db.get_challenge(ch["id"]) or ch
        self._report_to_hub(fresh)
        self.db.log_event("resume", f"[{eff_worker}] 恢复题目 {ch['title']}", race_id=ch["race_id"], challenge_id=ch["id"], now=now)
        return {"resumed": True, "worker_id": eff_worker, "challenge": self._serialize_challenge(fresh, now=now)}

    def defer_challenge(self, id_or_prefix: str, reason: str = "") -> dict[str, Any]:
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        if ch["status"] == "solved":
            raise CcbError(f"题目 {ch['title']} 已解出，无需移入暂缓攻坚。")
        now = time.time()
        new_acc = self._close_active_timer(ch, now)
        eff_reason = reason.strip() or "题目可解但过于繁杂/耗时较长，暂缓攻坚"
        self.db.update_challenge_fields(
            ch["id"],
            status="deferred",
            skip_reason=eff_reason,
            accumulated_sec=new_acc,
            active_session_start=None,
            updated_at=now,
        )
        fresh = self.db.get_challenge(ch["id"]) or ch
        self._report_to_hub(fresh)
        cur_scene = self.db.get_active_scene(challenge_id=ch["id"])
        stopped = self._stop_scene_for(ch["race_id"], ch["id"], reason="暂缓攻坚回收靶机") if cur_scene else None
        self.db.log_event("defer", f"移入暂缓攻坚 {ch['title']}：{eff_reason}", race_id=ch["race_id"], challenge_id=ch["id"], now=now)
        self.add_reasoning_log(
            challenge_id=ch["id"],
            worker_id=ch.get("worker_id"),
            stage="note",
            summary="暂缓攻坚",
            content=eff_reason,
            race_id=ch["race_id"],
            now=now,
        )
        return {"deferred": True, "stopped_scene": stopped, "challenge": self._serialize_challenge(fresh, now=now)}

    def giveup_challenge(self, id_or_prefix: str, reason: str = "", *, complex_defer: bool = False) -> dict[str, Any]:
        if complex_defer:
            res = self.defer_challenge(id_or_prefix, reason=reason)
            res["given_up"] = False
            return res
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        now = time.time()
        new_acc = self._close_active_timer(ch, now)
        eff_reason = reason.strip() or "主动放弃"
        self.db.update_challenge_fields(
            ch["id"],
            status="given_up",
            skip_reason=eff_reason,
            accumulated_sec=new_acc,
            active_session_start=None,
            updated_at=now,
        )
        fresh = self.db.get_challenge(ch["id"]) or ch
        self._report_to_hub(fresh)
        cur_scene = self.db.get_active_scene(challenge_id=ch["id"])
        stopped = self._stop_scene_for(ch["race_id"], ch["id"], reason="放弃题目回收靶机") if cur_scene else None
        self.db.log_event("giveup", f"放弃题目 {ch['title']}：{eff_reason}", race_id=ch["race_id"], challenge_id=ch["id"], now=now)
        return {"given_up": True, "stopped_scene": stopped, "challenge": self._serialize_challenge(fresh, now=now)}

    def reset_challenge(self, id_or_prefix: str) -> dict[str, Any]:
        self.reconcile_idle()
        ch = self._resolve_ch(id_or_prefix)
        if ch["status"] == "solved" and ch.get("solve_source") == "cli":
            raise CcbError(f"题目 {ch['title']} 已由本机 CLI 提交解出，不支持重置。")
        now = time.time()
        self.db.update_challenge_fields(
            ch["id"],
            status="todo",
            remote_solved=0,
            solve_source=None,
            worker_id=None,
            wrong_attempts=0,
            skip_reason=None,
            active_session_start=None,
            updated_at=now,
        )
        fresh = self.db.get_challenge(ch["id"]) or ch
        self._report_to_hub(fresh)
        self.db.log_event("reset", f"重置题目 {ch['title']} 为待做", race_id=ch["race_id"], challenge_id=ch["id"], now=now)
        return {"reset": True, "challenge": self._serialize_challenge(fresh, now=now)}

    # ---- Flag Submission ----

    def submit_flag(self, id_or_prefix: str, flag: str) -> dict[str, Any]:
        self.reconcile_idle()
        clean_flag = flag.strip()
        # Auto-strip accidental wrapping markdown backticks or quotes
        if len(clean_flag) >= 2 and clean_flag[0] == clean_flag[-1] and clean_flag[0] in ("`", '"', "'"):
            clean_flag = clean_flag[1:-1].strip()
        if not clean_flag:
            raise CcbError("Flag 不能为空。")
        ch = self._resolve_ch(id_or_prefix)
        cid = ch["id"]
        rid = ch["race_id"]
        now = time.time()

        # Pre-submit sanity guardrail: prevent burning 5-attempt quota on accidental tracebacks / HTML / huge blobs
        bad_markers = ("Traceback (most recent call last)", "<!DOCTYPE", "<html", "SyntaxError:", "FileNotFoundError:")
        if "\n" in clean_flag or "\r" in clean_flag or len(clean_flag) > 200 or any(m in clean_flag for m in bad_markers):
            return {
                "correct": False,
                "sanity_blocked": True,
                "auto_skipped": False,
                "wrong_attempts": ch["wrong_attempts"],
                "remaining_attempts": max(0, self.config.max_wrong_attempts - ch["wrong_attempts"]),
                "message": "提交内容包含换行、超长字符或疑似程序报错/HTML，已本地拦截，未消耗平台提交次数！请提取纯净 Flag 后重试。",
                "challenge": self._serialize_challenge(ch, now=now),
            }

        if ch["status"] == "solved" or ch["remote_solved"]:
            return {
                "correct": True,
                "already_solved": True,
                "already_solved_by_team": bool(ch["remote_solved"] and ch["status"] != "solved"),
                "message": "该题已标记为已解决（本机或队友已解）。",
                "challenge": self._serialize_challenge(ch, now=now),
            }

        if ch["status"] == "skipped":
            return {
                "correct": False,
                "auto_skipped": True,
                "blocked": True,
                "wrong_attempts": ch["wrong_attempts"],
                "max_wrong_attempts": self.config.max_wrong_attempts,
                "message": "该题已达错次上限并被跳过，请先 reset 或切换下一题。",
                "challenge": self._serialize_challenge(ch, now=now),
            }

        if self.db.has_wrong_attempt(cid, clean_flag):
            return {
                "correct": False,
                "duplicate_flag": True,
                "auto_skipped": False,
                "wrong_attempts": ch["wrong_attempts"],
                "remaining_attempts": max(0, self.config.max_wrong_attempts - ch["wrong_attempts"]),
                "message": "该 Flag 此前已提交且判定错误，本次已本地拦截，未消耗平台次数。",
                "challenge": self._serialize_challenge(ch, now=now),
            }

        res = self.client.submit_flag(rid, cid, clean_flag)
        payload = res.get("data") if isinstance(res.get("data"), dict) else {}
        is_pass = (
            _parse_bool_strict(payload.get("is_pass"), allow_int_one=True)
            or _parse_bool_strict(payload.get("is_solved"), allow_int_one=True)
            or _parse_bool_strict(payload.get("correct"), allow_int_one=True)
        )
        is_dup = bool(payload.get("is_duplicate"))
        score_awarded = payload.get("score")
        msg = str(res.get("message") or ("Flag 正确！" if is_pass else "Flag 错误"))

        self.db.record_attempt(
            race_id=rid,
            challenge_id=cid,
            flag_submitted=clean_flag,
            is_correct=is_pass,
            is_duplicate=is_dup,
            score=float(score_awarded) if isinstance(score_awarded, (int, float)) else None,
            message=msg,
            now=now,
        )

        if is_pass:
            new_acc = self._close_active_timer(ch, now)
            self.db.update_challenge_fields(
                cid,
                status="solved",
                remote_solved=1,
                solve_source="cli",
                accumulated_sec=new_acc,
                active_session_start=None,
                last_activity_at=now,
                solved_at=now,
                updated_at=now,
            )
            fresh_ok = self.db.get_challenge(cid) or ch
            self._report_to_hub(fresh_ok)
            cur_scene = self.db.get_active_scene(challenge_id=cid)
            stopped = self._stop_scene_for(rid, cid, reason="解题成功回收靶机") if cur_scene else None
            self.db.log_event(
                "submit_ok",
                f"题目 {ch['title']} Flag 正确！得分 {score_awarded or ch['score']}，耗时 {format_duration(new_acc)}",
                race_id=rid,
                challenge_id=cid,
                now=now,
            )
            self.add_reasoning_log(
                challenge_id=cid,
                worker_id=ch.get("worker_id"),
                stage="flag",
                summary=f"Flag 验证通过 (+{score_awarded or ch['score']} 分)",
                content=f"提交 Flag: `{clean_flag}` -> 平台返回: {msg}",
                race_id=rid,
                now=now,
            )
            return {
                "correct": True,
                "is_duplicate": is_dup,
                "score": score_awarded,
                "auto_skipped": False,
                "message": msg,
                "stopped_scene": stopped,
                "challenge": self._serialize_challenge(fresh_ok, now=now),
            }

        new_wrong = int(ch["wrong_attempts"] or 0) + 1
        auto_skipped = new_wrong >= self.config.max_wrong_attempts
        stopped = None
        if auto_skipped:
            new_acc = self._close_active_timer(ch, now)
            reason = f"错误提交达到上限（{new_wrong}/{self.config.max_wrong_attempts}），自动跳过"
            self.db.update_challenge_fields(
                cid,
                status="skipped",
                wrong_attempts=new_wrong,
                skip_reason=reason,
                accumulated_sec=new_acc,
                active_session_start=None,
                last_activity_at=now,
                updated_at=now,
            )
            fresh_w = self.db.get_challenge(cid) or ch
            self._report_to_hub(fresh_w)
            cur_scene = self.db.get_active_scene(challenge_id=cid)
            if cur_scene:
                stopped = self._stop_scene_for(rid, cid, reason="错误超限回收靶机")
            self.db.log_event("auto_skip", f"题目 {ch['title']} {reason}", race_id=rid, challenge_id=cid, now=now)
        else:
            self.db.update_challenge_fields(cid, wrong_attempts=new_wrong, last_activity_at=now, updated_at=now)
            fresh_w = self.db.get_challenge(cid) or ch
            self._report_to_hub(fresh_w)
            self.db.log_event(
                "submit_wrong",
                f"题目 {ch['title']} Flag 错误 ({new_wrong}/{self.config.max_wrong_attempts})：{msg}",
                race_id=rid,
                challenge_id=cid,
                now=now,
            )
        return {
            "correct": False,
            "auto_skipped": auto_skipped,
            "wrong_attempts": new_wrong,
            "max_wrong_attempts": self.config.max_wrong_attempts,
            "remaining_attempts": max(0, self.config.max_wrong_attempts - new_wrong),
            "message": msg,
            "stopped_scene": stopped,
            "challenge": self._serialize_challenge(fresh_w, now=now),
        }

    # ---- Rule-5 Reasoning Logs & Judge Audit Export ----

    def add_reasoning_log(
        self,
        *,
        challenge_id: str | None,
        stage: str,
        content: str,
        summary: str = "",
        worker_id: str | None = None,
        artifacts: list[str] | None = None,
        race_id: str | None = None,
        now: float | None = None,
        forward_to_hub: bool = True,
    ) -> dict[str, Any]:
        ts = now or time.time()
        resolved_cid: str | None = None
        rid = race_id or self.get_active_race_id() or "default"
        if challenge_id:
            ch = self.db.resolve_challenge(challenge_id, race_id=self.get_active_race_id())
            if ch:
                resolved_cid = ch["id"]
                rid = ch["race_id"]
            else:
                resolved_cid = challenge_id
        q_worker = self._qualify_worker(worker_id) if worker_id else None
        eff_summary = summary.strip() or content.strip().splitlines()[0][:80]
        log_id = self.db.add_reasoning_log(
            race_id=rid,
            challenge_id=resolved_cid,
            worker_id=q_worker,
            stage=stage.strip() or "analysis",
            summary=eff_summary,
            content=content,
            artifacts=artifacts,
            now=ts,
        )
        self._append_audit_jsonl(
            {
                "id": log_id,
                "timestamp": _fmt_iso(ts),
                "ts": round(ts, 3),
                "race_id": rid,
                "challenge_id": resolved_cid,
                "worker_id": q_worker,
                "stage": stage,
                "summary": eff_summary,
                "content": content,
                "artifacts": artifacts or [],
            }
        )
        if forward_to_hub and self.hub is not None:
            try:
                self.hub.push_log(
                    race_id=rid,
                    challenge_id=resolved_cid,
                    worker_id=q_worker,
                    stage=stage.strip() or "analysis",
                    summary=eff_summary,
                    content=content,
                    artifacts=artifacts,
                )
            except Exception:
                pass
        return {"log_id": log_id, "race_id": rid, "challenge_id": resolved_cid, "stage": stage, "timestamp": _fmt_iso(ts)}

    def export_reasoning_logs(self, race_id: str | None = None) -> dict[str, Any]:
        """Export Rule-5 complete LLM reasoning analysis logs (JSONL + Markdown) for judge submission."""
        rid = race_id or self.get_active_race_id() or "all"
        race = self.db.get_race(rid) if rid != "all" else None
        logs = self.db.list_reasoning_logs(race_id=None if rid == "all" else rid, limit=10000)
        chals = self.db.fetch_all_challenges(race_id=None if rid == "all" else rid)
        chal_map = {c["id"]: c for c in chals}

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        tag = rid[:8] if rid != "all" else "all"
        self.config.exports_dir.mkdir(parents=True, exist_ok=True)
        jsonl_path = self.config.exports_dir / f"reasoning_log_{tag}_{stamp}.jsonl"
        md_path = self.config.exports_dir / f"reasoning_log_{tag}_{stamp}.md"

        with open(jsonl_path, "w", encoding="utf-8") as fh:
            for row in logs:
                fh.write(
                    json.dumps(
                        {
                            "id": row["id"],
                            "timestamp": _fmt_iso(row["created_at"]),
                            "race_id": row["race_id"],
                            "challenge_id": row["challenge_id"],
                            "challenge_title": row.get("challenge_title"),
                            "category": row.get("category"),
                            "worker_id": row.get("worker_id"),
                            "stage": row["stage"],
                            "summary": row["summary"],
                            "content": row["content"],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

        # Group by challenge for clean judge-readable Markdown report
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in logs:
            key = str(row.get("challenge_id") or "_general")
            grouped.setdefault(key, []).append(row)

        lines = [
            f"# 信安竞赛·长城杯 完整大模型推理分析日志",
            "",
            f"- **赛项名称**: {(race or {}).get('name') or rid}",
            f"- **赛项 ID**: `{rid}`",
            f"- **导出时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **日志总条数**: {len(logs)}",
            f"- **已解题目数**: {sum(1 for c in chals if c['status'] == 'solved')} / {len(chals)}",
            "",
            "---",
            "",
        ]
        for cid, entries in grouped.items():
            ch = chal_map.get(cid)
            header = f"## [{cid[:8]}] {ch['title']} ({ch['category']} · {ch['status']})" if ch else "## 通用 / 赛项级日志"
            lines.append(header)
            lines.append("")
            for e in entries:
                who = f" `{e['worker_id']}`" if e.get("worker_id") else ""
                lines.append(f"### [{_fmt_iso(e['created_at'])}] `{e['stage']}`{who} — {e['summary']}")
                lines.append("")
                lines.append(e["content"])
                lines.append("")

        md_path.write_text("\n".join(lines), encoding="utf-8")
        self.db.log_event(
            "export",
            f"已导出裁判审查用完整推理分析日志（共 {len(logs)} 条）：{md_path.name}",
            race_id=None if rid == "all" else rid,
        )
        return {
            "race_id": rid,
            "logs_count": len(logs),
            "markdown_path": str(md_path),
            "jsonl_path": str(jsonl_path),
        }

    def export_writeup(self, race_id: str | None = None) -> dict[str, Any]:
        """Generate a judge-ready Markdown Write-up draft compiling all solved challenges, flags, logs, and solver scripts."""
        rid = race_id or self.get_active_race_id() or "all"
        race = self.db.get_race(rid) if rid != "all" else None
        all_chals = self.db.fetch_all_challenges(race_id=None if rid == "all" else rid)
        solved_chals = [c for c in all_chals if c["status"] == "solved"]
        solved_chals.sort(key=lambda c: (str(c.get("category") or "").lower(), -(float(c.get("score") or 0)), c["title"]))

        logs = self.db.list_reasoning_logs(race_id=None if rid == "all" else rid, limit=10000)
        logs_by_cid: dict[str, list[dict[str, Any]]] = {}
        for row in logs:
            if row.get("challenge_id"):
                logs_by_cid.setdefault(str(row["challenge_id"]), []).append(row)

        attempts = self.db.list_attempts(race_id=None if rid == "all" else rid, limit=10000)
        flag_by_cid: dict[str, str] = {}
        for a in attempts:
            if a.get("is_correct") and a.get("challenge_id"):
                flag_by_cid[str(a["challenge_id"])] = str(a.get("flag_submitted") or "")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        tag = rid[:8] if rid != "all" else "all"
        self.config.exports_dir.mkdir(parents=True, exist_ok=True)
        wu_path = self.config.exports_dir / f"writeup_{tag}_{stamp}.md"

        script_exts = {".py", ".sh", ".js", ".ts", ".c", ".cpp", ".go", ".rb", ".sage", ".ps1"}
        lang_map = {".py": "python", ".sh": "bash", ".js": "javascript", ".ts": "typescript", ".c": "c", ".cpp": "cpp", ".go": "go", ".rb": "ruby", ".sage": "python", ".ps1": "powershell"}

        total_score = sum(float(c.get("score") or 0) for c in solved_chals)
        lines = [
            f"# 信安竞赛·长城杯 Write-up 初稿",
            "",
            f"- **赛项名称**: {(race or {}).get('name') or rid}",
            f"- **生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **已解题目**: {len(solved_chals)} / {len(all_chals)}（总得分 `{round(total_score, 1)}`）",
            "",
            "## 解题总览",
            "",
            "| 方向 | 题目 | 分值 | 来源 | 耗时 | Flag |",
            "| --- | --- | ---: | --- | ---: | --- |",
        ]
        for c in solved_chals:
            cid = str(c["id"])
            fl = flag_by_cid.get(cid) or ("(平台已解)" if c.get("solve_source") == "history" else "-")
            src = "AI / CLI" if c.get("solve_source") == "cli" else "平台记录"
            el = format_duration(self.compute_elapsed_sec(c))
            lines.append(f"| {c['category']} | {c['title']} | {c['score']} | {src} | {el} | `{fl}` |")

        lines.extend(["", "---", ""])
        embedded_scripts = 0
        for idx, c in enumerate(solved_chals, start=1):
            cid = str(c["id"])
            fl = flag_by_cid.get(cid) or ""
            lines.append(f"## {idx}. [{c['category']}] {c['title']} ({c['score']} 分)")
            lines.append("")
            if fl:
                lines.append(f"- **Flag**: `{fl}`")
            if c.get("worker_id"):
                lines.append(f"- **执行代理**: `{c['worker_id']}`")
            lines.append(f"- **耗时**: {format_duration(self.compute_elapsed_sec(c))}")
            lines.append("")
            if c.get("description"):
                lines.extend(["### 题目描述", "", c["description"].strip(), ""])

            c_logs = logs_by_cid.get(cid) or []
            if c_logs:
                lines.extend(["### 推理分析过程", ""])
                for lg in c_logs:
                    lines.append(f"- **[{_fmt_iso(lg['created_at'])}] `{lg['stage']}` — {lg['summary']}**")
                    lines.append("")
                    lines.append(lg["content"].strip())
                    lines.append("")

            # Embed solver scripts from workspace (small text scripts only, skip huge data files)
            ws = Path(c["workspace_path"]) if c.get("workspace_path") else None
            if ws and ws.is_dir():
                scripts: list[Path] = []
                for p in sorted(ws.rglob("*")):
                    if not p.is_file():
                        continue
                    if p.suffix.lower() not in script_exts:
                        continue
                    if p.name.lower() in ("challenge.json", "readme.md"):
                        continue
                    try:
                        if 0 < p.stat().st_size <= 16384:
                            scripts.append(p)
                    except OSError:
                        continue
                    if len(scripts) >= 4:
                        break
                if scripts:
                    lines.extend(["### 解题脚本", ""])
                    for sp in scripts:
                        rel = sp.relative_to(ws)
                        lang = lang_map.get(sp.suffix.lower(), "")
                        code = sp.read_text(encoding="utf-8", errors="replace").rstrip()
                        lines.append(f"#### `{rel}`")
                        lines.append("")
                        lines.append(f"```{lang}")
                        lines.append(code)
                        lines.append("```")
                        lines.append("")
                        embedded_scripts += 1
            lines.extend(["---", ""])

        wu_path.write_text("\n".join(lines), encoding="utf-8")
        self.db.log_event(
            "export",
            f"已生成赛后 Write-up 初稿（{len(solved_chals)} 题 / {embedded_scripts} 份脚本）：{wu_path.name}",
            race_id=None if rid == "all" else rid,
        )
        return {
            "race_id": rid,
            "solved_count": len(solved_chals),
            "embedded_scripts": embedded_scripts,
            "writeup_path": str(wu_path),
        }

    def doctor(self) -> dict[str, Any]:
        """Pre-contest 1-second readiness check: auth/JWT lifetime, races, Hub, and local CTF solver toolchain."""
        import shutil
        import subprocess

        now = time.time()
        auth_file = load_auth_data(self.config.auth_path)
        exp = auth_file.get("exp")
        if not exp and auth_file.get("jwt_token"):
            exp = decode_jwt_payload(str(auth_file["jwt_token"])).get("exp")
        token_rem = (float(exp) - now) if isinstance(exp, (int, float)) else None

        auth = self.auth_status()
        races_info: dict[str, Any] = {"ok": False, "count": 0, "active_race_id": self.get_active_race_id()}
        try:
            r_res = self.sync_races()
            races_info = {
                "ok": True,
                "count": len(r_res.get("races") or []),
                "active_race_id": r_res.get("active_race_id"),
                "races": [
                    {"race_id": r["race_id"], "name": r["name"], "start_time": r.get("start_time"), "end_time": r.get("end_time")}
                    for r in (r_res.get("races") or [])
                ],
            }
        except Exception as exc:
            races_info["error"] = str(exc)

        py_exe = shutil.which("python") or shutil.which("python3")
        py_mods_wanted = [
            "Crypto", "gmpy2", "sympy", "z3", "PIL", "scapy", "requests",
            "bs4", "openpyxl", "docx", "capstone", "pwn", "numpy", "scipy",
            "pypdf", "py7zr", "rarfile", "qrcode", "cv2", "jwt",
        ]
        py_mods: dict[str, bool] = {}
        py_version = None
        if py_exe:
            probe_code = (
                "import json, sys; mods=" + json.dumps(py_mods_wanted) + "; "
                "out={}; "
                "\nfor m in mods:\n"
                "  try: __import__(m); out[m]=True\n"
                "  except Exception: out[m]=False\n"
                "print(json.dumps({'version': sys.version.split()[0], 'mods': out}))"
            )
            try:
                proc = subprocess.run([py_exe, "-c", probe_code], capture_output=True, text=True, timeout=15)
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                    py_version = parsed.get("version")
                    py_mods = parsed.get("mods") or {}
            except Exception:
                pass

        tools_check = {
            t: bool(shutil.which(t))
            for t in ("python", "uv", "node", "git", "ffmpeg", "wsl", "7z", "tshark", "exiftool")
        }
        wsl_info = detect_wsl_tools(force_refresh=True)
        missing_mods = [m for m, ok in py_mods.items() if not ok]
        recs: list[str] = []
        if not auth.get("authenticated"):
            recs.append("尚未认证：请在浏览器登录 ccb.xctf.org.cn 完成承诺书后，复制 document.cookie 导入。")
        elif token_rem is not None and token_rem < 900:
            recs.append(f"JWT 凭据剩余 {format_duration(token_rem)}，建议立即重新从浏览器复制 Cookie 续期！")
        if missing_mods:
            recs.append(f"建议补充安装 Python 解题库：{', '.join(missing_mods)}")
        if wsl_info.get("available") and wsl_info.get("missing"):
            recs.append(f"检测到 WSL ({', '.join(wsl_info['distros'])})，可选补装 Linux 工具：{', '.join(wsl_info['missing'][:8])}")
        if not recs:
            recs.append("全部体检项通过，随时可开赛抢一血！")

        return {
            "ready": bool(auth.get("authenticated")) and bool(races_info.get("ok")),
            "auth": {
                **auth,
                "exp": exp,
                "token_remaining_sec": round(token_rem, 1) if token_rem is not None else None,
                "token_remaining_human": format_duration(token_rem) if token_rem is not None else None,
            },
            "races": races_info,
            "hub": self.hub_status(),
            "local_python": {
                "executable": py_exe,
                "version": py_version,
                "installed_count": sum(1 for v in py_mods.values() if v),
                "total_checked": len(py_mods_wanted),
                "missing": missing_mods,
                "modules": py_mods,
            },
            "wsl": wsl_info,
            "cli_tools": tools_check,
            "recommendations": recs,
        }

    # ---- Stats & Dashboard Overview ----

    def get_stats(self, race_id: str | None = None) -> dict[str, Any]:
        self.reconcile_idle()
        now = time.time()
        rid = race_id or self.get_active_race_id()
        all_rows = self.db.fetch_all_challenges(race_id=rid)
        total = len(all_rows)
        counts = {
            "todo": 0,
            "in_progress": 0,
            "paused": 0,
            "solved": 0,
            "deferred": 0,
            "skipped": 0,
            "given_up": 0,
        }
        solved_cli = 0
        solved_history = 0
        total_score = 0.0
        earned_score = 0.0
        total_time_sec = 0.0
        cli_times: list[float] = []
        in_progress_list: list[dict[str, Any]] = []
        by_category: dict[str, dict[str, Any]] = {}

        for ch in all_rows:
            st = ch["status"]
            if st in counts:
                counts[st] += 1
            sc = float(ch.get("score") or 0)
            total_score += sc
            elapsed = self.compute_elapsed_sec(ch, now=now)
            if elapsed is not None:
                total_time_sec += elapsed
            is_solved = st == "solved"
            if is_solved:
                earned_score += sc
            is_cli = is_solved and ch.get("solve_source") == "cli"
            is_hist = is_solved and ch.get("solve_source") != "cli"
            if is_cli:
                solved_cli += 1
                if elapsed is not None:
                    cli_times.append(elapsed)
            elif is_hist:
                solved_history += 1
            if st == "in_progress":
                in_progress_list.append(self._serialize_challenge(ch, now=now))

            cat = ch["category"] or "Unknown"
            cb = by_category.setdefault(
                cat,
                {
                    "category": cat,
                    "total": 0,
                    "solved": 0,
                    "solved_cli": 0,
                    "solved_history": 0,
                    "in_progress": 0,
                    "deferred": 0,
                    "skipped": 0,
                    "given_up": 0,
                    "total_time_sec": 0.0,
                    "_cli_times": [],
                },
            )
            cb["total"] += 1
            if is_solved:
                cb["solved"] += 1
            if is_cli:
                cb["solved_cli"] += 1
                if elapsed is not None:
                    cb["_cli_times"].append(elapsed)
            if is_hist:
                cb["solved_history"] += 1
            if st in ("in_progress", "deferred", "skipped", "given_up"):
                cb[st] += 1
            if elapsed is not None:
                cb["total_time_sec"] += elapsed

        cat_list = []
        for b in by_category.values():
            times = b.pop("_cli_times")
            avg = (sum(times) / len(times)) if times else None
            b["completion_rate"] = round((b["solved"] / b["total"] * 100.0), 1) if b["total"] else 0.0
            b["total_time_sec"] = round(b["total_time_sec"], 1)
            b["total_time_human"] = format_duration(b["total_time_sec"])
            b["avg_cli_solve_sec"] = round(avg, 1) if avg is not None else None
            b["avg_cli_solve_human"] = format_duration(avg)
            cat_list.append(b)
        cat_list.sort(key=lambda x: (-x["total"], x["category"].lower()))

        avg_cli = (sum(cli_times) / len(cli_times)) if cli_times else None
        meta = self.db.get_all_meta()
        scene_state = self.env_status()
        races = self.db.list_races()
        active_race = self.db.get_race(rid) if rid else None

        # Read JWT expiration for proactive renewal warnings on dashboard
        auth_file = load_auth_data(self.config.auth_path)
        auth_exp = auth_file.get("exp")
        if not auth_exp and auth_file.get("jwt_token"):
            auth_exp = decode_jwt_payload(str(auth_file["jwt_token"])).get("exp")
        token_rem = (float(auth_exp) - now) if isinstance(auth_exp, (int, float)) else None

        # Contest window for live 8-hour countdown (prefer active race if its end_time is in the future, else official Dec 27 prelims)
        c_start = DEFAULT_CONTEST_START
        c_end = DEFAULT_CONTEST_END
        if active_race and active_race.get("start_time") and active_race.get("end_time"):
            try:
                end_dt = datetime.strptime(str(active_race["end_time"])[:19], "%Y-%m-%d %H:%M:%S")
                if end_dt.timestamp() > now:
                    c_start = str(active_race["start_time"])[:19]
                    c_end = str(active_race["end_time"])[:19]
            except Exception:
                pass

        return {
            "generated_at": now,
            "event_id": meta.get("event_id") or self.config.event_id,
            "event_name": meta.get("event_name") or "信安竞赛·长城杯",
            "active_race_id": rid,
            "active_race": active_race,
            "races": races,
            "account_username": meta.get("account_username"),
            "is_logged_in": meta.get("auth_verified") == "1",
            "auth_exp": auth_exp,
            "token_remaining_sec": round(token_rem, 1) if token_rem is not None else None,
            "token_remaining_human": format_duration(token_rem) if token_rem is not None else None,
            "token_expiring_soon": bool(token_rem is not None and 0 < token_rem < 900),
            "contest_window": {"start_time": c_start, "end_time": c_end},
            "last_sync_at": float(meta["last_sync_at"]) if meta.get("last_sync_at") else None,
            "reasoning_logs_count": self.db.count_reasoning_logs(race_id=rid),
            "notices": self.db.list_notices(race_id=rid, limit=10),
            "config": {
                "max_wrong_attempts": self.config.max_wrong_attempts,
                "max_solve_time_sec": self.config.max_solve_time_sec,
                "idle_timeout_sec": self.config.idle_timeout_sec,
            },
            "summary": {
                "total": total,
                "solved": counts["solved"],
                "solved_cli": solved_cli,
                "solved_history": solved_history,
                "in_progress": counts["in_progress"],
                "paused": counts["paused"],
                "todo": counts["todo"],
                "deferred": counts["deferred"],
                "skipped": counts["skipped"],
                "given_up": counts["given_up"],
                "earned_score": round(earned_score, 1),
                "total_score": round(total_score, 1),
                "completion_rate": round((counts["solved"] / total * 100.0), 1) if total else 0.0,
                "total_time_sec": round(total_time_sec, 1),
                "total_time_human": format_duration(total_time_sec),
                "avg_cli_solve_sec": round(avg_cli, 1) if avg_cli is not None else None,
                "avg_cli_solve_human": format_duration(avg_cli),
            },
            "current_challenges": in_progress_list,
            "active_scene": scene_state["scene"] if scene_state["active"] else None,
            "active_scenes": scene_state.get("scenes") or [],
            "scene_limit": scene_state.get("scene_limit"),
            "by_category": cat_list,
        }

    def get_scaling_plan(
        self,
        *,
        race_id: str | None = None,
        lane: str | None = None,
        agents: int = 3,
        min_per_agent: int = 4,
    ) -> dict[str, Any]:
        """Compute dynamic subagent concurrency per Agent lane from live hardware specs + remaining queue depth.

        Guarantees a minimum floor (`min_per_agent >= 4`) while scaling up when the queue is deep and
        hardware has headroom, or scaling down to the floor under high RAM pressure.
        """
        hw = detect_hardware_specs()
        floor = max(4, int(min_per_agent))
        num_agents = max(1, int(agents))
        cpu = int(hw["cpu_cores"])
        ram_total = float(hw["ram_total_gb"] or 16.0)
        ram_avail = hw["ram_avail_gb"]
        mem_load = hw["mem_load_pct"]
        tier = str(hw["tier"])
        total_cap = max(floor * num_agents, int(hw["recommended_total_workers"]))

        rid = race_id or self.get_active_race_id()
        rows = self.db.list_challenges(race_id=rid, limit=2000)[0] if rid else []
        total_chals = len(rows)

        def _cat_is(ch: dict[str, Any], keys: tuple[str, ...]) -> bool:
            c = (ch.get("category") or "").lower()
            return any(k in c for k in keys)

        misc_keys = ("misc", "杂项")
        excluded_for_static = ("web", "pwn", "二进制", "crypto", "密码")
        core_keys = ("web", "crypto", "密码", "rev", "逆向")

        lane_rows: dict[str, list[dict[str, Any]]] = {
            "misc": [r for r in rows if not r.get("with_scene") and not _cat_is(r, excluded_for_static)],
            "core": [r for r in rows if _cat_is(r, core_keys)],
            "flex": [r for r in rows if not _cat_is(r, misc_keys) and not _cat_is(r, core_keys)],
            "general": rows,
        }

        # Hardware-tuned base & burst ceilings per lane (always >= floor=4)
        if tier == "workstation":
            base_map = {"misc": 8, "core": 10, "flex": 6, "general": 12}
            burst_map = {"misc": 10, "core": 12, "flex": 8, "general": 14}
        elif tier == "high":
            base_map = {"misc": 6, "core": 8, "flex": 5, "general": 10}
            burst_map = {"misc": 8, "core": 10, "flex": 7, "general": 12}
        elif tier == "balanced":
            base_map = {"misc": 5, "core": 6, "flex": 4, "general": 8}
            burst_map = {"misc": 7, "core": 8, "flex": 6, "general": 10}
        else:
            base_map = {"misc": 4, "core": 4, "flex": 4, "general": 6}
            burst_map = {"misc": 5, "core": 6, "flex": 5, "general": 8}

        mem_high = bool((mem_load is not None and mem_load >= 88) or (ram_avail is not None and ram_avail < 1.8))
        mem_comfortable = bool((mem_load is None or mem_load < 78) and (ram_avail is None or ram_avail >= 3.5))

        lanes_out: dict[str, Any] = {}
        for lname, lrows in lane_rows.items():
            todo_cnt = sum(1 for r in lrows if r["status"] == "todo")
            paused_cnt = sum(1 for r in lrows if r["status"] == "paused")
            deferred_cnt = sum(1 for r in lrows if r["status"] == "deferred")
            active_cnt = sum(1 for r in lrows if r["status"] == "in_progress")
            scene_todo = sum(1 for r in lrows if r["status"] == "todo" and r.get("with_scene"))
            offline_todo = todo_cnt - scene_todo

            start_n = max(floor, base_map[lname])
            max_n = max(start_n, burst_map[lname])

            if mem_high:
                rec = floor
                action = "scale_down_memory"
                reason = f"当前内存负载偏高 ({mem_load}% / 可用 {ram_avail}GB)，建议收敛至保底 {floor} 路防止卡顿。"
            elif total_chals == 0:
                rec = start_n
                action = "standby_ready"
                reason = f"按本机配置 ({cpu}C / {ram_total}GB RAM) 建议 {start_n} 路起步，开赛同步后按剩余题量在 {floor}~{max_n} 路间自动扩缩容。"
            elif todo_cnt == 0 and paused_cnt == 0 and deferred_cnt == 0:
                rec = floor
                action = "overflow_or_race"
                reason = f"本赛道已清零！建议保持 {floor} 路立刻转入跨赛道补位，或对残余高分防 AK 题启动 `ccb race-solve` 赛马。"
            elif todo_cnt >= start_n * 3 and mem_comfortable:
                rec = min(max_n, max(start_n + 1, floor))
                action = "scale_up"
                reason = f"本赛道待做积压 {todo_cnt} 题且硬件余量充裕，建议扩容至 {rec} 路全速冲刺！"
            elif todo_cnt < floor and (paused_cnt + deferred_cnt) > 0:
                rec = floor
                action = "hold_and_mix_deferred"
                reason = f"本赛道新题仅剩 {todo_cnt} 道，保持 {floor} 路并让富余子代理同步接管挂起/暂缓攻坚题。"
            else:
                rec = start_n
                action = "hold"
                reason = f"按本机配置 ({cpu}C / {ram_total}GB) 与当前待做 {todo_cnt} 题，保持 {rec} 路稳定推进。"

            lanes_out[lname] = {
                "lane": lname,
                "min_workers": floor,
                "start_workers": start_n,
                "max_workers": max_n,
                "recommended_now": rec,
                "action": action,
                "reason": reason,
                "queue": {
                    "todo": todo_cnt,
                    "offline_todo": offline_todo,
                    "scene_todo": scene_todo,
                    "paused": paused_cnt,
                    "deferred": deferred_cnt,
                    "in_progress": active_cnt,
                },
            }

        lane_aliases = {"codex": "misc", "zcode": "core", "kimi": "flex"}
        raw_sel = lane.lower().strip() if lane else None
        selected = lane_aliases.get(raw_sel, raw_sel) if raw_sel else None
        result: dict[str, Any] = {
            "race_id": rid,
            "hardware": hw,
            "min_per_agent": floor,
            "agents": num_agents,
            "recommended_total_workers": total_cap,
            "lanes": lanes_out,
        }
        if selected and selected in lanes_out:
            result["selected_lane"] = lanes_out[selected]
        return sanitize_text(result)
