"""HTTP client for 信安竞赛·长城杯 (ccb.xctf.org.cn) Jeopardy CTF REST API.

Compliance notes:
- Contestants log in and confirm the official commitment personally in their browser.
- This client only reuses the contestant's imported session token (`cr_jwttoken` / `tenant`),
  never automates CAPTCHA or commitment forms, and applies polite request pacing.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urljoin, urlparse

import httpx

from .config import AppConfig, load_auth_data, save_auth_data
from .db import Database


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SUCCESS_CODE_RE = re.compile(r"^[A-Z]+-000000$")


class CcbError(Exception):
    """Base error for ccb-cli operations."""


class AuthRequiredError(CcbError):
    """Raised when JWT token is missing or expired (AD-000004 / HTTP 401)."""


class SceneBusyError(CcbError):
    """Raised when another worker holds the active dynamic scene."""

    def __init__(self, message: str, active_scene: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.active_scene = active_scene


def extract_race_id_from_input(raw: str) -> str:
    """Extract a 32-char race_id from a raw ID or full browser URL (e.g. `/flag/<race_id>/GuidePage`)."""
    s = (raw or "").strip()
    if not s:
        return ""
    if "://" in s or "/" in s or "?" in s:
        for pat in (
            r"/(?:flag|race|jeopardy|contest|challenge)/([0-9a-fA-F]{16,64})(?:/|$|\?)",
            r"[?&]race_id=([0-9a-fA-F\-_]{6,64})",
            r"\b([0-9a-fA-F]{32})\b",
        ):
            m = re.search(pat, s)
            if m:
                return m.group(1).strip()
    return s.strip("/ ")


def parse_browser_credentials(raw: str) -> dict[str, str]:
    """Accept either a raw JWT string, `JWT <token>`, `Bearer <token>`, or a full `document.cookie` string.

    Returns dict with `jwt_token`, optional `tenant`, and optional `cookies` dict.
    """
    text = raw.strip()
    if not text:
        raise CcbError("凭据内容不能为空。")

    # Strip leading prefixes if user copied header value
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if text.lower().startswith("authorization:"):
        text = text.split(":", 1)[1].strip()

    jwt_token = ""
    tenant = ""
    cookies: dict[str, str] = {}

    # Case 1: Looks like a standalone JWT (three dot-separated base64url segments, optionally prefixed by JWT/Bearer)
    bare = re.sub(r"^(?:JWT|Bearer)\s+", "", text, flags=re.I).strip()
    if ";" not in text and "=" not in bare and bare.count(".") == 2:
        jwt_token = bare
        return {"jwt_token": jwt_token, "tenant": tenant, "cookies": cookies}

    # Case 2: JSON dict pasted from storage/tools
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                jwt_token = str(obj.get("cr_jwttoken") or obj.get("jwt_token") or obj.get("token") or "").strip()
                tenant = str(obj.get("tenant") or "").strip()
                if jwt_token:
                    jwt_token = re.sub(r"^(?:JWT|Bearer)\s+", "", jwt_token, flags=re.I).strip()
                    return {"jwt_token": jwt_token, "tenant": tenant, "cookies": {}}
        except Exception:
            pass

    # Case 3: Standard browser Cookie string (`cr_jwttoken=...; tenant=...; ...`)
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        cookies[k] = v
        if k in ("cr_jwttoken", "Authorization", "token", "jwt_token"):
            jwt_token = re.sub(r"^(?:JWT|Bearer)\s+", "", unquote(v), flags=re.I).strip()
        elif k == "tenant":
            tenant = unquote(v).strip()

    if not jwt_token:
        raise CcbError(
            "未在粘贴内容中找到 `cr_jwttoken`（或有效的 JWT）。"
            "请在已登录的 ccb.xctf.org.cn 浏览器控制台运行 `copy(document.cookie)` 后直接粘贴。"
        )
    return {"jwt_token": jwt_token, "tenant": tenant, "cookies": cookies}


def decode_jwt_payload(jwt_token: str) -> dict[str, Any]:
    """Decode JWT payload without signature verification purely to read display username / exp."""
    try:
        parts = jwt_token.split(".")
        if len(parts) < 2:
            return {}
        b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(b64.encode("ascii"))
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class CcbClient:
    """Thread/process-safe JSON REST client for ccb.xctf.org.cn."""

    def __init__(self, config: AppConfig, db: Database | None = None) -> None:
        self.config = config
        self.db = db
        self.base_url = config.base_url.rstrip("/")
        self._lock_path = config.data_dir / "ccb_http.lock"
        self._jwt_token: str = ""
        self._tenant: str = ""
        self._cookies: dict[str, str] = {}
        self._auth_version: int = 0
        self._last_req_ts: float = 0.0
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(30.0, connect=15.0),
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        self._reload_auth()

    def close(self) -> None:
        self._client.close()

    @contextmanager
    def _http_lock(self, timeout_sec: float = 45.0) -> Iterator[None]:
        """Cross-process file lock + polite request pacing to respect competition platform limits."""
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + timeout_sec
        fh = None
        locked = False
        try:
            fh = open(self._lock_path, "a+b")
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise CcbError("等待跨进程 HTTP 锁超时，请稍后重试。")
                    time.sleep(0.05)
            # Polite minimum interval between API calls
            min_gap = max(0.0, self.config.min_request_interval_sec)
            if min_gap > 0 and self._last_req_ts > 0:
                wait = min_gap - (time.time() - self._last_req_ts)
                if wait > 0:
                    time.sleep(wait)
            yield
            self._last_req_ts = time.time()
        finally:
            if fh is not None:
                if locked:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass

    def _reload_auth(self) -> None:
        data = load_auth_data(self.config.auth_path)
        self._auth_version = int(data.get("auth_version") or 0)
        self._jwt_token = str(data.get("jwt_token") or "").strip()
        self._tenant = str(data.get("tenant") or "").strip()
        self._cookies = dict(data.get("cookies") or {})

    def _build_headers(self, *, auth: bool = True, referer: str | None = None) -> dict[str, str]:
        req_id = f"{int(time.time() * 1000)}{random.randint(1000000, 9999999)}"
        hdrs: dict[str, str] = {
            "X-Request-Id": req_id,
            "Accept-Language": "zh-CN",
            "Referer": referer or f"{self.base_url}/",
        }
        if self._tenant:
            hdrs["Tenant"] = self._tenant
        if auth and self._jwt_token:
            hdrs["Authorization"] = f"JWT {self._jwt_token}"
        return hdrs

    def import_credentials(self, raw: str) -> dict[str, Any]:
        parsed = parse_browser_credentials(raw)
        payload = decode_jwt_payload(parsed["jwt_token"])
        username = str(
            payload.get("username")
            or payload.get("nickname")
            or payload.get("name")
            or payload.get("sub")
            or ""
        ).strip()
        exp = payload.get("exp")
        with self._http_lock():
            existing = load_auth_data(self.config.auth_path)
            new_ver = int(existing.get("auth_version") or 0) + 1
            save_auth_data(
                self.config.auth_path,
                {
                    "auth_version": new_ver,
                    "jwt_token": parsed["jwt_token"],
                    "tenant": parsed["tenant"],
                    "cookies": parsed["cookies"],
                    "username": username,
                    "exp": exp,
                    "updated_at": time.time(),
                },
            )
            self._reload_auth()
        return self.check_auth()

    def clear_credentials(self) -> None:
        with self._http_lock():
            if self.config.auth_path.exists():
                self.config.auth_path.unlink(missing_ok=True)
            self._jwt_token = ""
            self._tenant = ""
            self._cookies = {}
        if self.db:
            self.db.set_meta("auth_verified", "0")
            self.db.set_meta("account_username", "")

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
        retries: int = 2,
    ) -> dict[str, Any]:
        if auth:
            self._reload_auth()
            if not self._jwt_token:
                raise AuthRequiredError("尚未导入登录凭据。请先在浏览器完成登录与承诺书确认，再导入 Cookie / JWT。")

        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            with self._http_lock():
                hdrs = self._build_headers(auth=auth)
                try:
                    resp = self._client.request(
                        method.upper(),
                        path,
                        params=params,
                        json=json_body,
                        headers=hdrs,
                    )
                except httpx.HTTPError as exc:
                    last_exc = exc
                    if attempt < retries:
                        time.sleep(0.8 * (attempt + 1))
                        continue
                    raise CcbError(f"网络请求失败 ({method} {path}): {exc}") from exc

            if resp.status_code in (502, 503, 504, 520, 521, 522, 524, 525) and attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue

            if resp.status_code == 401:
                if self.db:
                    self.db.set_meta("auth_verified", "0")
                raise AuthRequiredError("登录凭据已失效（HTTP 401），请重新从浏览器复制 Cookie / JWT 导入。")

            try:
                data = resp.json()
            except Exception as exc:
                raise CcbError(
                    f"接口返回非 JSON（HTTP {resp.status_code} {path}）: {resp.text[:200]}"
                ) from exc

            code = str(data.get("code") or "")
            msg = str(data.get("message") or data.get("msg") or "")
            if (
                code in ("AD-000004", "AD-002003")
                or ("未登录" in msg)
                or ("身份认证失败" in msg)
                or ("token" in msg.lower() and "expired" in msg.lower())
            ):
                if self.db:
                    self.db.set_meta("auth_verified", "0")
                raise AuthRequiredError(f"登录态已失效（{code or resp.status_code}）：{msg or '请重新导入凭据'}")

            if resp.status_code >= 400 and not (code and SUCCESS_CODE_RE.match(code)):
                raise CcbError(f"接口错误 ({resp.status_code} {code}): {msg or resp.text[:200]}")

            if code and not SUCCESS_CODE_RE.match(code):
                raise CcbError(f"平台返回错误 ({code}): {msg or json.dumps(data, ensure_ascii=False)[:200]}")

            return data

        raise CcbError(f"请求失败 ({method} {path}): {last_exc}")

    # ---- Auth & Public Event Discovery ----

    def check_auth(self, race_id: str | None = None) -> dict[str, Any]:
        self._reload_auth()
        if not self._jwt_token:
            if self.db:
                self.db.set_meta("auth_verified", "0")
            return {"authenticated": False, "username": None, "message": "未配置登录凭据"}

        payload = decode_jwt_payload(self._jwt_token)
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and exp < time.time():
            if self.db:
                self.db.set_meta("auth_verified", "0")
            return {"authenticated": False, "username": None, "message": "本地 JWT 已过期，请重新导入"}

        uname = str(
            payload.get("username")
            or payload.get("nickname")
            or payload.get("name")
            or payload.get("user_name")
            or ""
        ).strip()

        # Verify against live lightweight heartbeat endpoint (DRF heartbeat uses POST; fall back to GET)
        last_err: CcbError | None = None
        for method, body in (("POST", {}), ("GET", None)):
            try:
                res = self._request_json(
                    method,
                    "/api/ct/web/service/user/heartbeat/",
                    json_body=body,
                    auth=True,
                    retries=0,
                )
                d = res.get("data") if isinstance(res.get("data"), dict) else {}
                if not uname:
                    uname = str(d.get("username") or d.get("nickname") or d.get("name") or "已认证选手").strip()
                if self.db:
                    self.db.set_meta("auth_verified", "1")
                    self.db.set_meta("account_username", uname)
                return {
                    "authenticated": True,
                    "username": uname,
                    "exp": exp,
                    "message": "登录凭据有效",
                }
            except AuthRequiredError as exc:
                return {"authenticated": False, "username": None, "message": str(exc)}
            except CcbError as exc:
                last_err = exc
                continue

        # Fallback: if heartbeat method/path differs on this deployment (e.g. AD-002000),
        # verify against the active race's authenticated base/info endpoint.
        eff_race_id = race_id
        if not eff_race_id and self.db:
            eff_race_id = self.db.get_meta("active_race_id")
            if not eff_race_id:
                races = self.db.list_races()
                if races:
                    eff_race_id = str(races[0].get("race_id") or "").strip() or None
        if not eff_race_id:
            try:
                ev = self.fetch_event_detail()
                ev_races = ev.get("races") or []
                if ev_races and isinstance(ev_races[0], dict):
                    eff_race_id = str(ev_races[0].get("race_id") or ev_races[0].get("id") or "").strip() or None
            except CcbError:
                pass

        if eff_race_id:
            for check_fn in (self.get_race_base, self.get_race_info):
                try:
                    check_fn(eff_race_id)
                    final_name = uname or "已认证选手"
                    if self.db:
                        self.db.set_meta("auth_verified", "1")
                        self.db.set_meta("account_username", final_name)
                    return {
                        "authenticated": True,
                        "username": final_name,
                        "exp": exp,
                        "message": "登录凭据有效（赛事接口校验通过）",
                    }
                except AuthRequiredError as exc2:
                    return {"authenticated": False, "username": None, "message": str(exc2)}
                except CcbError as exc2:
                    last_err = exc2
                    continue

        return {"authenticated": False, "username": uname or None, "message": str(last_err or "校验失败")}

    def fetch_event_detail(self, event_id: str | None = None) -> dict[str, Any]:
        eid = event_id or self.config.event_id
        self._reload_auth()
        d: dict[str, Any] = {}
        # Prefer authenticated request when JWT is present so regional/private division races are visible
        if self._jwt_token:
            try:
                data = self._request_json("GET", f"/api/ad/community/public/events/{eid}/", auth=True, retries=1)
                d = data.get("data") or {}
            except (AuthRequiredError, CcbError):
                d = {}
        if not d:
            data = self._request_json("GET", f"/api/ad/community/public/events/{eid}/", auth=False)
            d = data.get("data") or {}
        # Fallback: if authenticated and public event detail returned empty races, probe private event route
        if self._jwt_token and not (d.get("races") or []):
            for alt_path in (f"/api/ad/community/events/{eid}/", f"/api/ct/web/events/{eid}/"):
                try:
                    alt = self._request_json("GET", alt_path, auth=True, retries=0)
                    alt_d = alt.get("data") or {}
                    if isinstance(alt_d, dict) and (alt_d.get("races") or []):
                        d = {**d, "races": alt_d["races"]}
                        break
                except (AuthRequiredError, CcbError):
                    continue
        return d

    # ---- Jeopardy Contest APIs (/api/ct/web/jeopardy_race/race/...) ----

    def enroll_race(self, race_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/api/ct/web/jeopardy_race/race/{race_id}/enroll/", auth=True)

    def get_race_base(self, race_id: str) -> dict[str, Any]:
        res = self._request_json("GET", f"/api/ct/web/jeopardy_race/race/{race_id}/base/", auth=True)
        return res.get("data") or {}

    def get_race_info(self, race_id: str) -> dict[str, Any]:
        res = self._request_json("GET", f"/api/ct/web/jeopardy_race/race/{race_id}/info/", auth=True)
        return res.get("data") or {}

    def list_checkpoints(self, race_id: str, direction: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if direction:
            params["direction"] = direction
        res = self._request_json(
            "GET", f"/api/ct/web/jeopardy_race/race/{race_id}/checkpoints/", params=params, auth=True
        )
        data = res.get("data")
        if isinstance(data, dict):
            items = list(data.get("list") or data.get("rows") or data.get("checkpoints") or [])
        elif isinstance(data, list):
            items = list(data)
        else:
            items = []

        # Merge checkpoints_extra map (status / online / solved_count / score overlays)
        try:
            extra_res = self._request_json(
                "GET", f"/api/ct/web/jeopardy_race/race/{race_id}/checkpoints_extra/", auth=True, retries=1
            )
            extra = extra_res.get("data")
            if isinstance(extra, dict):
                merged: list[dict[str, Any]] = []
                for it in items:
                    rid = str(it.get("resource_id") or it.get("id") or "")
                    ov = extra.get(rid)
                    if isinstance(ov, dict):
                        merged.append({**it, **ov})
                    else:
                        merged.append(it)
                items = merged
        except CcbError:
            pass
        return items

    def get_checkpoint_detail(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        res = self._request_json(
            "GET",
            f"/api/ct/web/jeopardy_race/race/{race_id}/checkpoints/{checkpoint_id}/",
            auth=True,
        )
        return res.get("data") or {}

    def start_scene(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        res = self._request_json(
            "POST",
            f"/api/ct/web/jeopardy_race/race/{race_id}/scenes/",
            json_body={"checkpoint_id": checkpoint_id},
            auth=True,
        )
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def get_scene_connection(
        self, race_id: str, checkpoint_id: str, *, reference: str = "302"
    ) -> dict[str, Any]:
        res = self._request_json(
            "GET",
            f"/api/ct/web/jeopardy_race/race/{race_id}/scenes/dynamic/{checkpoint_id}/",
            params={"reference": reference},
            auth=True,
        )
        return res.get("data") or {}

    def stop_scene(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        res = self._request_json(
            "DELETE",
            f"/api/ct/web/jeopardy_race/race/{race_id}/scenes/",
            json_body={"checkpoint_id": checkpoint_id},
            auth=True,
        )
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def extend_scene(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        """Request dynamic scene lifetime extension (tries standard XCTF/ADWorld delay endpoints)."""
        attempts: list[tuple[str, str, dict[str, Any] | None]] = [
            ("PUT", f"/api/ct/web/jeopardy_race/race/{race_id}/scenes/", {"checkpoint_id": checkpoint_id}),
            ("POST", f"/api/ct/web/jeopardy_race/race/{race_id}/scenes/delay/", {"checkpoint_id": checkpoint_id}),
            ("PUT", f"/api/ct/web/jeopardy_race/race/{race_id}/scenes/dynamic/{checkpoint_id}/", None),
        ]
        last_err: Exception | None = None
        for method, path, body in attempts:
            try:
                res = self._request_json(method, path, json_body=body, auth=True, retries=0)
                return res.get("data") if isinstance(res.get("data"), dict) else res
            except AuthRequiredError:
                raise
            except CcbError as exc:
                last_err = exc
                continue
        raise CcbError(f"靶机延时失败（请检查平台是否支持延时或直接在网页端点击延时）：{last_err}")

    def submit_flag(self, race_id: str, checkpoint_id: str, flag: str) -> dict[str, Any]:
        res = self._request_json(
            "POST",
            f"/api/ct/web/jeopardy_race/race/{race_id}/flag/",
            json_body={"checkpoint_id": checkpoint_id, "flag": flag},
            auth=True,
            retries=0,  # Never double-submit flags automatically
        )
        return res

    def list_notices(self, race_id: str) -> list[dict[str, Any]]:
        res = self._request_json(
            "GET",
            "/api/ct/web/jeopardy_race/race/notice/",
            params={"race_id": race_id},
            auth=True,
            retries=1,
        )
        data = res.get("data")
        if isinstance(data, dict):
            return list(data.get("list") or data.get("rows") or [])
        if isinstance(data, list):
            return data
        return []

    # ---- Lock-free resumable attachment download ----

    def download_attachment(
        self,
        url: str,
        dest_dir: Path,
        *,
        suggested_name: str | None = None,
    ) -> Path:
        """Download attachment without holding the API lock, with .part staging and Range resume."""
        self._reload_auth()
        full_url = urljoin(self.base_url + "/", url)
        dest_dir.mkdir(parents=True, exist_ok=True)
        parsed = urlparse(full_url)
        same_origin = parsed.netloc == urlparse(self.base_url).netloc

        base_name = (suggested_name or Path(unquote(parsed.path)).name or "attachment.bin").strip()
        base_name = re.sub(r'[\\/:*?"<>|]+', "_", base_name) or "attachment.bin"
        final_path = dest_dir / base_name
        part_path = dest_dir / f"{base_name}.part"

        if final_path.exists() and final_path.stat().st_size > 0:
            return final_path

        last_err: Exception | None = None
        for attempt in range(3):
            existing_size = part_path.stat().st_size if part_path.exists() else 0
            hdrs = {"User-Agent": USER_AGENT}
            if same_origin and self._jwt_token:
                hdrs["Authorization"] = f"JWT {self._jwt_token}"
                if self._tenant:
                    hdrs["Tenant"] = self._tenant
            if existing_size > 0:
                hdrs["Range"] = f"bytes={existing_size}-"

            try:
                with httpx.Client(
                    timeout=httpx.Timeout(connect=15.0, read=25.0, write=15.0, pool=15.0),
                    follow_redirects=True,
                ) as dl:
                    with dl.stream("GET", full_url, headers=hdrs) as resp:
                        if resp.status_code == 416 and existing_size > 0:
                            part_path.unlink(missing_ok=True)
                            continue
                        resp.raise_for_status()
                        ctype = (resp.headers.get("content-type") or "").lower()
                        if "text/html" in ctype:
                            raise CcbError(f"附件地址返回了 HTML 页面而非文件（{full_url}），可能需要重新登录或链接已失效。")

                        # Honor Content-Disposition filename if no suggested name
                        if not suggested_name:
                            cd = resp.headers.get("content-disposition") or ""
                            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.I)
                            if m:
                                cand = re.sub(r'[\\/:*?"<>|]+', "_", unquote(m.group(1)).strip())
                                if cand:
                                    final_path = dest_dir / cand

                        mode = "ab" if (resp.status_code == 206 and existing_size > 0) else "wb"
                        expected_len: int | None = None
                        cl = resp.headers.get("content-length")
                        if cl and cl.isdigit():
                            expected_len = int(cl) + (existing_size if mode == "ab" else 0)

                        with open(part_path, mode) as fh:
                            for chunk in resp.iter_bytes(chunk_size=65536):
                                if chunk:
                                    fh.write(chunk)

                        got_size = part_path.stat().st_size
                        if expected_len is not None and got_size < expected_len:
                            raise httpx.ReadError(
                                f"附件下载不完整 ({got_size}/{expected_len} bytes)"
                            )
                        os.replace(part_path, final_path)
                        return final_path
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
        raise CcbError(f"下载附件失败 ({full_url}): {last_err}")
