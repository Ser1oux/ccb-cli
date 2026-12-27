"""Unit tests for ccb-cli core client, state machine, concurrency, deferred partition, Rule-5 logs, and dashboard."""

from __future__ import annotations

import base64
import concurrent.futures
import json
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from ccb_cli.ccb_client import CcbError, SceneBusyError, decode_jwt_payload, extract_race_id_from_input, parse_browser_credentials
from ccb_cli.config import AppConfig
from ccb_cli.dashboard.app import create_app
from ccb_cli.service import CcbService


class FakeCcbClient:
    def __init__(self) -> None:
        self.started_scenes: list[str] = []
        self.stopped_scenes: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []
        self.correct_flags = {
            "chk-crypto-001": "flag{crypto_ok}",
            "chk-web-001": "flag{web_ok}",
        }

    def close(self) -> None:
        pass

    def check_auth(self, race_id: str | None = None) -> dict[str, Any]:
        return {"authenticated": True, "username": "team_alpha", "message": "ok"}

    def fetch_event_detail(self, event_id: str | None = None) -> dict[str, Any]:
        return {
            "id": event_id or "evt1",
            "name": "第四届长城杯",
            "races": [
                {
                    "race_id": "race-demo-001",
                    "name": "场景实操-演示赛",
                    "short_name": "演示赛",
                    "category": 2,
                    "start_time": "2026-12-22 00:00:00",
                    "end_time": "2026-12-26 00:00:00",
                    "race_url": "/saas/contest/web/contest/flag/race-demo-001/GuidePage",
                }
            ],
        }

    def list_checkpoints(self, race_id: str, direction: str | None = None) -> list[dict[str, Any]]:
        return [
            {
                "resource_id": "chk-crypto-001",
                "name": "EasyRSA",
                "direction": "Crypto",
                "score": 100,
                "solved_count": 42,
                "online": True,
                "with_scene": False,
                "is_solved": False,
            },
            {
                "resource_id": "chk-web-001",
                "name": "WebWarmup",
                "direction": "Web",
                "score": 150,
                "solved_count": 30,
                "online": True,
                "with_scene": True,
                "is_solved": False,
            },
            {
                "resource_id": "chk-done-001",
                "name": "SignIn",
                "direction": "Misc",
                "score": 50,
                "solved_count": 200,
                "online": True,
                "with_scene": False,
                "is_solved": True,
            },
        ]

    def get_checkpoint_detail(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        if checkpoint_id == "chk-web-001":
            return {
                "resource_id": checkpoint_id,
                "name": "WebWarmup",
                "direction": "Web",
                "desc": "Find the flag on the web server.",
                "with_scene": True,
                "is_solved": False,
            }
        return {
            "resource_id": checkpoint_id,
            "name": "EasyRSA" if checkpoint_id == "chk-crypto-001" else checkpoint_id,
            "direction": "Crypto",
            "desc": "Factor n and decrypt c.",
            "with_scene": False,
            "is_solved": checkpoint_id == "chk-done-001",
        }

    def start_scene(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        self.started_scenes.append(checkpoint_id)
        return {"started": True}

    def get_scene_connection(self, race_id: str, checkpoint_id: str, *, reference: str = "302") -> dict[str, Any]:
        return {
            "recycle": 1800,
            "domains": {
                "web": [{"address": "http://10.0.0.1:8080"}],
                "pwn": [],
            },
        }

    def stop_scene(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        self.stopped_scenes.append(checkpoint_id)
        return {"stopped": True}

    def extend_scene(self, race_id: str, checkpoint_id: str) -> dict[str, Any]:
        return {"extended": True, "recycle": 3600}

    def submit_flag(self, race_id: str, checkpoint_id: str, flag: str) -> dict[str, Any]:
        self.submit_calls.append((checkpoint_id, flag))
        ok = self.correct_flags.get(checkpoint_id) == flag
        return {
            "code": "AD-000000",
            "message": "提交成功" if ok else "Flag错误",
            "data": {"is_pass": ok, "is_duplicate": False, "score": 100 if ok else 0},
        }

    def list_notices(self, race_id: str) -> list[dict[str, Any]]:
        return [{"id": "n1", "title": "比赛提示", "content": "第5条要求提交完整推理日志", "create_time": "2026-12-25 12:00:00"}]


def _make_fake_jwt(payload: dict[str, Any]) -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    p = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{h}.{p}.sig"


def test_parse_browser_credentials_formats() -> None:
    tok = _make_fake_jwt({"username": "ser1oux", "exp": int(time.time()) + 3600})
    p1 = parse_browser_credentials(f"language=zh-CN; tenant=ccb01; cr_jwttoken={tok}; other=1")
    assert p1["jwt_token"] == tok
    assert p1["tenant"] == "ccb01"

    p2 = parse_browser_credentials(f"JWT {tok}")
    assert p2["jwt_token"] == tok

    p3 = parse_browser_credentials(tok)
    assert p3["jwt_token"] == tok
    assert decode_jwt_payload(tok)["username"] == "ser1oux"


def test_full_lifecycle_guardrails_and_rule5_logs(tmp_path: Path) -> None:
    cfg = AppConfig.load(root_dir=tmp_path)
    fake = FakeCcbClient()
    svc = CcbService(cfg, client=fake)  # type: ignore[arg-type]

    # Sync races & challenges
    r_res = svc.sync_races()
    assert r_res["active_race_id"] == "race-demo-001"
    s_res = svc.sync_challenges()
    assert s_res["total_remote"] == 3
    assert s_res["remote_solved_total"] == 1

    # Start web challenge -> boots scene and extracts URL
    st_web = svc.start_challenge("chk-web-001", worker_id="sub-scene", download=False, start_env=True)
    assert st_web["scene"]["target_url"] == "http://10.0.0.1:8080"

    # Manual limit=1 enforces strict single-scene lock -> another worker gets SceneBusyError
    svc.env_limit(mode="manual", max_scenes=1)
    try:
        svc.env_start("chk-crypto-001", worker_id="sub-2", wait_sec=0)
        assert False, "Expected SceneBusyError"
    except SceneBusyError:
        pass

    # Auto-discovery mode allows concurrent scenes and learns real platform limit on error!
    svc.env_limit(mode="auto")
    orig_start = fake.start_scene

    def _limited_start(rid: str, cid: str) -> dict[str, Any]:
        if cid == "chk-crypto-001":
            raise CcbError("每个账号同时最多只能开启 1 个动态靶机，请先销毁已有环境")
        return orig_start(rid, cid)

    fake.start_scene = _limited_start  # type: ignore[method-assign]
    try:
        svc.env_start("chk-crypto-001", worker_id="sub-2", wait_sec=0)
        assert False, "Expected auto-discovered SceneBusyError"
    except SceneBusyError:
        pass
    fake.start_scene = orig_start  # type: ignore[method-assign]
    lim_after = svc.env_limit()
    assert lim_after["discovered"] is True and lim_after["effective_limit"] == 1

    # Extend active scene & verify updated recycle lifetime
    ext_res = svc.env_extend("chk-web-001")
    assert ext_res["extended"] is True
    assert ext_res["scene"] is not None

    # Record Rule-5 reasoning log
    log_res = svc.add_reasoning_log(
        challenge_id="chk-web-001",
        worker_id="sub-scene",
        stage="analysis",
        summary="定位到接口逻辑",
        content="分析目标参数处理过程并构造验证请求，成功获取 flag。",
    )
    assert log_res["log_id"] > 0

    # Duplicate wrong flag is locally intercepted; 5 wrong flags auto-skip and stop scene
    r1 = svc.submit_flag("chk-web-001", "flag{bad1}")
    assert r1["correct"] is False and r1["wrong_attempts"] == 1
    r_dup = svc.submit_flag("chk-web-001", "flag{bad1}")
    assert r_dup["duplicate_flag"] is True and r_dup["wrong_attempts"] == 1
    assert len(fake.submit_calls) == 1

    for i in range(2, 6):
        r = svc.submit_flag("chk-web-001", f"flag{{bad{i}}}")
    assert r["auto_skipped"] is True
    assert r["challenge"]["status"] == "skipped"
    assert svc.db.get_active_scene() is None
    assert "chk-web-001" in fake.stopped_scenes

    # Solve crypto challenge cleanly
    svc.start_challenge("chk-crypto-001", worker_id="sub-1", download=False, start_env=False)
    ok = svc.submit_flag("chk-crypto-001", "flag{crypto_ok}")
    assert ok["correct"] is True
    assert ok["challenge"]["solve_source"] == "cli"

    # Export Rule-5 reasoning logs (Markdown + JSONL) and Write-up draft
    exp = svc.export_reasoning_logs()
    assert exp["logs_count"] >= 4
    assert Path(exp["markdown_path"]).exists()
    assert Path(exp["jsonl_path"]).exists()
    md_text = Path(exp["markdown_path"]).read_text(encoding="utf-8")
    assert "EasyRSA" in md_text and "WebWarmup" in md_text

    wu = svc.export_writeup()
    assert wu["solved_count"] == 2
    assert Path(wu["writeup_path"]).exists()
    wu_text = Path(wu["writeup_path"]).read_text(encoding="utf-8")
    assert "flag{crypto_ok}" in wu_text and "EasyRSA" in wu_text

    # Pre-contest doctor check
    doc = svc.doctor()
    assert doc["ready"] is True
    assert doc["races"]["ok"] is True

    # Notices sync
    n_res = svc.sync_notices()
    assert n_res["count"] == 1
    svc.close()


def test_parallel_atomic_claim_and_deferred_partition(tmp_path: Path) -> None:
    cfg = AppConfig.load(root_dir=tmp_path)
    fake = FakeCcbClient()
    svc = CcbService(cfg, client=fake)  # type: ignore[arg-type]
    svc.use_race("race-par-001", name="并行测试赛")

    for i in range(6):
        svc.db.upsert_challenge_summary(
            challenge_id=f"cid-{i:03d}",
            race_id="race-par-001",
            title=f"Crypto #{i}",
            category="Crypto",
            score=100 + i * 10,
            solves_count=50 - i,
            with_scene=False,
        )

    def _claim(idx: int) -> str | None:
        row = svc.db.atomic_claim_next(race_id="race-par-001", worker_id=f"w-{idx}", offline_only=True)
        return row["id"] if row else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        claimed = [r for r in ex.map(_claim, range(6)) if r is not None]
    assert len(claimed) == 6
    assert len(set(claimed)) == 6

    # Defer 2 challenges
    d1 = svc.defer_challenge("cid-000", reason="大数格规约耗时过长")
    assert d1["challenge"]["status"] == "deferred"
    d2 = svc.giveup_challenge("cid-001", reason="繁杂多阶段逆向", complex_defer=True)
    assert d2["deferred"] is True and d2["challenge"]["status"] == "deferred"

    # Normal claim skips deferred; only_deferred=True claims highest solves deferred
    assert svc.db.atomic_claim_next(race_id="race-par-001", worker_id="w-x") is None
    reclaimed = svc.db.atomic_claim_next(race_id="race-par-001", worker_id="w-rev", only_deferred=True)
    assert reclaimed is not None and reclaimed["id"] == "cid-000"

    # Dashboard API & static asset checks
    svc.close()
    tc = TestClient(create_app(cfg))
    assert tc.get("/").status_code == 200
    assert "信安竞赛·长城杯" in tc.get("/").text
    assert tc.get("/static/fonts.css").status_code == 200
    r_bg = tc.get("/static/BG.webp")
    assert r_bg.status_code == 200 and r_bg.headers["content-type"].startswith("image/webp")
    r_font = tc.get("/static/fonts/manrope-latin.woff2")
    assert r_font.status_code == 200 and r_font.headers["content-type"].startswith("font/woff2")
    assert tc.get("/static/../app.py").status_code == 404
    assert tc.get("/api/overview").json()["summary"]["deferred"] == 1
    r_def = tc.post("/api/actions/defer/cid-000", json={"reason": "面板手动移入"})
    assert r_def.status_code == 200
    assert tc.get("/api/challenges?status=deferred").json()["total"] == 2
    r_exp = tc.post("/api/actions/export-log")
    assert r_exp.status_code == 200
    assert r_exp.json()["logs_count"] >= 2
    r_wu = tc.post("/api/actions/export-writeup")
    assert r_wu.status_code == 200
    assert "writeup_path" in r_wu.json()
    ov = tc.get("/api/overview").json()
    assert "contest_window" in ov and "token_expiring_soon" in ov
    assert ov.get("version") == "0.3.10"
    assert extract_race_id_from_input("https://ccb.xctf.org.cn/saas/contest/web/contest/flag/a9cd628d795d5a6b68eeebd7e26795e2/GuidePage") == "a9cd628d795d5a6b68eeebd7e26795e2"
    r_url = tc.post("/api/races/use", json={"race_id": "https://ccb.xctf.org.cn/saas/contest/web/contest/flag/0123456789abcdef0123456789abcdef/GuidePage"})
    assert r_url.status_code == 200 and r_url.json()["active_race_id"] == "0123456789abcdef0123456789abcdef"
    assert ov.get("scene_limit", {}).get("mode") == "auto"
    r_lim = tc.post("/api/actions/env/limit", json={"mode": "manual", "max_scenes": 2})
    assert r_lim.status_code == 200 and r_lim.json()["effective_limit"] == 2
    tc.post("/api/actions/env/limit", json={"mode": "auto"})
    sc = ov.get("scaling")
    assert sc is not None and sc["min_per_agent"] >= 4
    assert set(sc["lanes"].keys()) == {"misc", "core", "flex", "general"}
    assert all(lane["recommended_now"] >= 4 for lane in sc["lanes"].values())
    r_sc = tc.get("/api/scale-plan?lane=misc")
    assert r_sc.status_code == 200 and r_sc.json()["selected_lane"]["lane"] == "misc"
    r_sc_alias = tc.get("/api/scale-plan?lane=codex")
    assert r_sc_alias.status_code == 200 and r_sc_alias.json()["selected_lane"]["lane"] == "misc"


def test_multi_pc_lan_hub_zero_collision_and_log_aggregation(tmp_path: Path) -> None:
    """Simulate 1 Captain Hub PC + 2 Teammate PCs each running multiple agents simultaneously."""
    import httpx
    from ccb_cli.hub_client import HubClient

    # Captain PC setup with team token
    cap_cfg = AppConfig.load(root_dir=tmp_path / "captain")
    cap_cfg.hub_token = "team-secret-2026"
    cap_svc = CcbService(cap_cfg, client=FakeCcbClient())  # type: ignore[arg-type]
    cap_svc.use_race("race-team-01", name="团队正式初赛")
    for i in range(4):
        cap_svc.db.upsert_challenge_summary(
            challenge_id=f"team-ch-{i}",
            race_id="race-team-01",
            title=f"Chal #{i}",
            category="Crypto",
            score=100,
            solves_count=10 - i,
            with_scene=(i == 3),
        )
    cap_svc.close()

    hub_app = create_app(cap_cfg)

    def _make_hub_client(machine: str) -> HubClient:
        hc = HubClient("http://testserver", token="team-secret-2026", machine_name=machine)
        hc._client.close()
        hc._client = TestClient(hub_app)  # type: ignore[assignment]
        return hc

    # PC-2 and PC-3 each have their own isolated local DB & own FakeCcbClient (personal account!)
    pc2_fake = FakeCcbClient()
    pc2_fake.correct_flags["team-ch-0"] = "flag{pc2_solved}"
    pc2_svc = CcbService(
        AppConfig.load(root_dir=tmp_path / "pc2"),
        client=pc2_fake,  # type: ignore[arg-type]
        hub=_make_hub_client("PC-2"),
    )
    pc3_svc = CcbService(
        AppConfig.load(root_dir=tmp_path / "pc3"),
        client=FakeCcbClient(),  # type: ignore[arg-type]
        hub=_make_hub_client("PC-3"),
    )

    # PC-2 claims offline challenge -> gets team-ch-0 as PC-2/sub-1
    c2 = pc2_svc.claim_next_and_start(worker_id="sub-1", race_id="race-team-01", offline_only=True, download=False, start_env=False)
    assert c2["challenge"]["id"] == "team-ch-0"
    assert c2["worker_id"] == "PC-2/sub-1"

    # PC-3 claims offline challenge using the SAME local worker name "sub-1" -> gets team-ch-1 as PC-3/sub-1 (ZERO collision!)
    c3 = pc3_svc.claim_next_and_start(worker_id="sub-1", race_id="race-team-01", offline_only=True, download=False, start_env=False)
    assert c3["challenge"]["id"] == "team-ch-1"
    assert c3["worker_id"] == "PC-3/sub-1"

    # Cross-PC multi-scene pool + limit=1 enforcement on Captain Hub
    cap_svc2 = CcbService(cap_cfg, client=FakeCcbClient())  # type: ignore[arg-type]
    cap_svc2.env_limit(mode="manual", max_scenes=1)
    cap_svc2.close()
    pc2_svc.db.upsert_challenge_summary(challenge_id="team-ch-3", race_id="race-team-01", title="Chal #3", category="Web", with_scene=True)
    pc3_svc.db.upsert_challenge_summary(challenge_id="team-ch-2", race_id="race-team-01", title="Chal #2", category="Web", with_scene=True)
    sc = pc2_svc.env_start("team-ch-3", worker_id="sub-scene", poll_ready_sec=1)
    assert sc["target_url"] == "http://10.0.0.1:8080"
    try:
        pc3_svc.env_start("team-ch-2", worker_id="sub-scene", wait_sec=0, poll_ready_sec=0)
        assert False, "Expected cross-PC SceneBusyError"
    except SceneBusyError:
        pass
    # Raising Hub scene limit to 2 allows PC-2 and PC-3 to hold 2 scenes concurrently!
    cap_svc3 = CcbService(cap_cfg, client=FakeCcbClient())  # type: ignore[arg-type]
    cap_svc3.env_limit(mode="manual", max_scenes=2)
    cap_svc3.close()
    sc2 = pc3_svc.env_start("team-ch-2", worker_id="sub-scene", wait_sec=0, poll_ready_sec=1)
    assert sc2["target_url"] == "http://10.0.0.1:8080"

    # PC-2 logs Rule-5 reasoning and submits correct flag -> Captain Hub sees solved + aggregated reasoning logs!
    pc2_svc.add_reasoning_log(challenge_id="team-ch-0", worker_id="sub-1", stage="analysis", summary="PC2数学分析", content="因式分解恢复明文")
    ok = pc2_svc.submit_flag("team-ch-0", "flag{pc2_solved}")
    assert ok["correct"] is True

    # Captain Hub exports merged team reasoning logs across PC-2 & PC-3!
    cap_check = CcbService(cap_cfg, client=FakeCcbClient())  # type: ignore[arg-type]
    hub_ch0 = cap_check.db.get_challenge("team-ch-0")
    assert hub_ch0 is not None and hub_ch0["status"] == "solved"
    exp = cap_check.export_reasoning_logs(race_id="race-team-01")
    md_text = Path(exp["markdown_path"]).read_text(encoding="utf-8")
    assert "PC-2/sub-1" in md_text and "PC-3/sub-1" in md_text and "PC2数学分析" in md_text

    pc2_svc.close()
    pc3_svc.close()
    cap_check.close()


def test_first_blood_claim_order(tmp_path: Path) -> None:
    cfg = AppConfig.load(root_dir=tmp_path)
    svc = CcbService(cfg, client=FakeCcbClient())  # type: ignore[arg-type]
    svc.use_race("race-fb", name="一血测试赛")

    svc.db.upsert_challenge_summary(challenge_id="fb-popular", race_id="race-fb", title="Popular", category="Crypto", score=100, solves_count=50)
    svc.db.upsert_challenge_summary(challenge_id="fb-zero-hard", race_id="race-fb", title="ZeroHard", category="Crypto", score=400, solves_count=0)
    svc.db.upsert_challenge_summary(challenge_id="fb-zero-easy", race_id="race-fb", title="ZeroEasy", category="Crypto", score=100, solves_count=0)
    svc.db.upsert_challenge_summary(challenge_id="fb-one-solve", race_id="race-fb", title="OneSolve", category="Crypto", score=150, solves_count=1)

    # First-blood mode picks 0-solve lowest-score first, then 0-solve higher-score, then 1-solve, then 50-solve!
    c1 = svc.db.atomic_claim_next(race_id="race-fb", worker_id="w1", first_blood=True)
    c2 = svc.db.atomic_claim_next(race_id="race-fb", worker_id="w2", first_blood=True)
    c3 = svc.db.atomic_claim_next(race_id="race-fb", worker_id="w3", first_blood=True)
    c4 = svc.db.atomic_claim_next(race_id="race-fb", worker_id="w4", first_blood=True)
    assert [c["id"] for c in (c1, c2, c3, c4) if c] == ["fb-zero-easy", "fb-zero-hard", "fb-one-solve", "fb-popular"]
    svc.close()


def test_category_include_and_exclude_filters_with_zh_aliases(tmp_path: Path) -> None:
    cfg = AppConfig.load(root_dir=tmp_path)
    svc = CcbService(cfg, client=FakeCcbClient())  # type: ignore[arg-type]
    svc.use_race("race-cat", name="方向分流测试")

    svc.db.upsert_challenge_summary(challenge_id="c-crypto", race_id="race-cat", title="RSA", category="密码学", score=100, solves_count=0, with_scene=False)
    svc.db.upsert_challenge_summary(challenge_id="c-web", race_id="race-cat", title="SQLi", category="Web安全", score=100, solves_count=0, with_scene=True)
    svc.db.upsert_challenge_summary(challenge_id="c-pwn", race_id="race-cat", title="Heap", category="PWN", score=100, solves_count=0, with_scene=True)
    svc.db.upsert_challenge_summary(challenge_id="c-misc", race_id="race-cat", title="Traffic", category="安全杂项", score=100, solves_count=0, with_scene=False)
    svc.db.upsert_challenge_summary(challenge_id="c-rev", race_id="race-cat", title="CrackMe", category="逆向工程", score=100, solves_count=0, with_scene=False)

    # Codex (Astra 6.3): offline + exclude Crypto,Web,PWN -> ONLY gets Misc & Reverse (skips 密码学, Web安全, PWN!)
    a1 = svc.db.atomic_claim_next(race_id="race-cat", worker_id="codex-1", offline_only=True, exclude_category="Crypto,Web,PWN", first_blood=True)
    a2 = svc.db.atomic_claim_next(race_id="race-cat", worker_id="codex-2", offline_only=True, exclude_category="Crypto,Web,PWN", first_blood=True)
    a3 = svc.db.atomic_claim_next(race_id="race-cat", worker_id="codex-3", offline_only=True, exclude_category="Crypto,Web,PWN", first_blood=True)
    assert {a1["id"], a2["id"]} == {"c-misc", "c-rev"}  # type: ignore[index]
    assert a3 is None

    # Other models (Claude/Antigravity): --category Web,PWN,Crypto -> gets all 3 remaining!
    b1 = svc.db.atomic_claim_next(race_id="race-cat", worker_id="claude-1", category="Web,PWN,Crypto", first_blood=True)
    b2 = svc.db.atomic_claim_next(race_id="race-cat", worker_id="agy-1", category="Web,PWN,Crypto", first_blood=True)
    b3 = svc.db.atomic_claim_next(race_id="race-cat", worker_id="agy-2", category="Web,PWN,Crypto", first_blood=True)
    assert {b1["id"], b2["id"], b3["id"]} == {"c-crypto", "c-web", "c-pwn"}  # type: ignore[index]
    svc.close()


def test_championship_roi_recon_handoff_and_flag_guardrail(tmp_path: Path) -> None:
    cfg = AppConfig.load(root_dir=tmp_path)
    fake = FakeCcbClient()
    fake.correct_flags["roi-1s"] = "flag{roi_second_blood}"
    svc = CcbService(cfg, client=fake)  # type: ignore[arg-type]
    svc.use_race("race-roi", name="冠军夺冠测试赛")

    svc.db.upsert_challenge_summary(challenge_id="roi-0s-hard", race_id="race-roi", title="ZeroHard", category="Misc", score=400, solves_count=0)
    svc.db.upsert_challenge_summary(challenge_id="roi-0s-easy", race_id="race-roi", title="ZeroEasy", category="Misc", score=100, solves_count=0)
    svc.db.upsert_challenge_summary(challenge_id="roi-1s", race_id="race-roi", title="OneSolve", category="Misc", score=300, solves_count=1)
    svc.db.upsert_challenge_summary(challenge_id="roi-2s", race_id="race-roi", title="TwoSolve", category="Misc", score=250, solves_count=2)
    svc.db.upsert_challenge_summary(challenge_id="roi-50s", race_id="race-roi", title="Popular", category="Misc", score=100, solves_count=50)

    # ROI order: 1-solve (2nd blood!) -> 2-solve (3rd blood!) -> 0-solve low score -> 0-solve high score -> multi-solve
    r1 = svc.db.atomic_claim_next(race_id="race-roi", worker_id="w1", strategy="roi")
    r2 = svc.db.atomic_claim_next(race_id="race-roi", worker_id="w2", strategy="roi")
    r3 = svc.db.atomic_claim_next(race_id="race-roi", worker_id="w3", strategy="roi")
    r4 = svc.db.atomic_claim_next(race_id="race-roi", worker_id="w4", strategy="roi")
    r5 = svc.db.atomic_claim_next(race_id="race-roi", worker_id="w5", strategy="roi")
    assert [x["id"] for x in (r1, r2, r3, r4, r5) if x] == ["roi-1s", "roi-2s", "roi-0s-easy", "roi-0s-hard", "roi-50s"]

    # Auto-recon + cross-model handoff
    svc.sync_notices()
    st1 = svc.start_challenge("roi-1s", worker_id="kimi-1", download=False, start_env=False)
    ws = Path(st1["workspace_path"])
    # Drop a fake .jpg containing PNG header + embedded ZIP + flag clue + a helper script
    (ws / "mystery.jpg").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10" + b"IEND\xaeB`\x82PK\x03\x04flag{embedded_hint}")
    (ws / "solve_wip.py").write_text("print('halfway clue')\n", encoding="utf-8")
    svc.add_reasoning_log(challenge_id="roi-1s", worker_id="kimi-1", stage="analysis", summary="发现尾藏ZIP", content="PNG尾部有PK头")
    svc.defer_challenge("roi-1s", reason="Kimi 额度不足，移交 ZCode")

    # ZCode reclaims deferred challenge -> gets instant recon + handoff + latest_notices!
    st2 = svc.claim_next_and_start(worker_id="zcode-1", only_deferred=True, download=False, start_env=False)
    assert st2["challenge"]["id"] == "roi-1s"
    assert st2["handoff"] is not None
    assert any("发现尾藏ZIP" in lg["summary"] for lg in st2["handoff"]["previous_logs"])
    assert any(s["file"] == "solve_wip.py" for s in st2["handoff"]["existing_scripts"])
    assert st2["recon"]["files_scanned"] >= 2
    assert any("EXTENSION MISMATCH" in line for line in st2["recon"]["summary_lines"])
    assert any("flag{embedded_hint}" in h for h in st2["recon"]["instant_hits"])
    assert Path(st2["recon"]["recon_path"]).exists()
    assert len(st2["latest_notices"]) == 1

    # Flag sanity guardrail blocks traceback garbage without burning attempts; strips backticks on real flag
    bad = svc.submit_flag("roi-1s", "Traceback (most recent call last):\nValueError: oops")
    assert bad["sanity_blocked"] is True
    assert bad["wrong_attempts"] == 0
    ok = svc.submit_flag("roi-1s", "`flag{roi_second_blood}`")
    assert ok["correct"] is True

    # Surrogate Unicode sanitization gate + WSL path helper + multi-model racing mode (race_solve)
    from ccb_cli.recon import detect_wsl_tools, sanitize_text, win_to_wsl_path

    assert win_to_wsl_path(r"C:\Users\Demo\workspaces\q1") == "/mnt/c/Users/Demo/workspaces/q1"
    wsl_probe = detect_wsl_tools()
    assert isinstance(wsl_probe.get("available"), bool)

    dirty = sanitize_text({"name": "bad\ud800file\x00.png", "arr": ["ok", "x\udfffy"]})
    assert "\ud800" not in dirty["name"] and "\x00" not in dirty["name"]
    assert "\udfff" not in dirty["arr"][1]

    fake.correct_flags["roi-0s-hard"] = "flag{racer_won}"
    rc1 = svc.race_solve("roi-0s-hard", worker_id="codex-race", download=False)
    rc2 = svc.race_solve("roi-0s-hard", worker_id="zcode-race", download=False)
    assert rc1["race_mode"] is True and rc2["race_mode"] is True
    assert rc1["racer_dir"] != rc2["racer_dir"]
    assert Path(rc1["racer_dir"]).is_dir() and Path(rc2["racer_dir"]).is_dir()
    assert len(rc1["playbook"]) >= 3
    win = svc.submit_flag("roi-0s-hard", "flag{racer_won}")
    assert win["correct"] is True
    after = svc.race_solve("roi-0s-hard", worker_id="kimi-race", download=False)
    assert after["already_solved"] is True
    svc.close()


def test_builtin_zero_dep_ctf_toolkit(tmp_path: Path) -> None:
    import base64
    import codecs
    import zipfile
    from ccb_cli.toolkit import attack_rsa, decode_onion, inspect_binary_strings

    # 1. Multi-layer onion decoder: flag -> ROT13 -> Hex -> Base32 -> Base64
    secret = "flag{onion_peeled_ok}"
    s1 = codecs.encode(secret, "rot_13")
    s2 = s1.encode().hex()
    s3 = base64.b32encode(s2.encode()).decode()
    s4 = base64.b64encode(s3.encode()).decode()
    dec = decode_onion(s4)
    assert dec["found_flag"] is True
    assert any(secret in h["flags"] for h in dec["flag_hits"])

    # 2. RSA attacks: Small-e, Fermat close primes, Common Modulus, Wiener
    msg_int = int.from_bytes(b"flag{rsa_fast}", "big")
    # Small-e (e=3, m^3 < n)
    n_big = (1 << 1024) + 1234567
    r_se = attack_rsa(n=n_big, e=3, c=pow(msg_int, 3, n_big))
    assert r_se["solved"] is True and "flag{rsa_fast}" in r_se["plaintext"]["text"]

    # Fermat close primes
    p_f, q_f = 10000000000000000051, 10000000000000000069  # primes differing by 18
    # Use verified twin-like primes
    p_f, q_f = 1000000007, 1000000009
    n_f = p_f * q_f
    m_small = int.from_bytes(b"ccb{ok}", "big")
    r_fm = attack_rsa(n=n_f, e=65537, c=pow(m_small, 65537, n_f))
    assert r_fm["solved"] is True and "ccb{ok}" in r_fm["plaintext"]["text"]

    # Common Modulus Attack
    e1, e2 = 17, 65537
    r_cm = attack_rsa(n=n_big, e=e1, e2=e2, c=pow(msg_int, e1, n_big), c2=pow(msg_int, e2, n_big))
    assert r_cm["solved"] is True and "flag{rsa_fast}" in r_cm["plaintext"]["text"]

    # 3. Cross-platform strings + crypto constant fingerprint + embedded ZIP carver
    z_tmp = tmp_path / "inner.zip"
    with zipfile.ZipFile(z_tmp, "w") as zf:
        zf.writestr("secret.txt", "flag{carved_from_png}")
    poly = tmp_path / "polyglot.png"
    poly.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x9e\x37\x79\xb9" + b"hello_flag{inline_hit}_world" + z_tmp.read_bytes())
    st = inspect_binary_strings(poly, carve=True)
    assert any("TEA" in c for c in st["crypto_constants"])
    assert any("flag{inline_hit}" in h for h in st["flag_hits"])
    assert len(st["carved_files"]) == 1
    assert (tmp_path / "polyglot_carved" / "extracted_0" / "secret.txt").read_text(encoding="utf-8") == "flag{carved_from_png}"

    # 4. v0.3.1 dogfood upgrades: JS packer, PKCS#1 v1.5 unpad, multi-file ZIP no-FP, __MACOSX skip
    from ccb_cli.recon import run_auto_recon

    packed_js = "eval(function(p,a,c,k,e,d){return p}('0{1}',2,2,'ccb|js_ok'.split('|'),0,{}))"
    assert decode_onion(packed_js)["found_flag"] is True
    pkcs_raw = b"\x00\x02" + (b"\x22" * 16) + b"\x00" + b"ccb{pkcs1_ok}"
    r_pad = attack_rsa(n=n_big, e=3, c=pow(int.from_bytes(pkcs_raw, "big"), 3, n_big))
    assert r_pad["solved"] is True and r_pad["plaintext"]["text"] == "ccb{pkcs1_ok}"
    mz = tmp_path / "multi.zip"
    with zipfile.ZipFile(mz, "w") as zf:
        zf.writestr("a.py", "print('ccb{zip_peek_ok}')")
        zf.writestr("b.txt", "second")
    assert inspect_binary_strings(mz)["embedded_zip_offsets"] == []
    ws_r = tmp_path / "ws_r"
    (ws_r / "__MACOSX").mkdir(parents=True)
    (ws_r / "__MACOSX" / "._junk.py").write_bytes(b"\x00\x05\x16\x07junk")
    (ws_r / "CHALLENGE.md").write_text("# ignored", encoding="utf-8")
    (ws_r / "multi.zip").write_bytes(mz.read_bytes())
    rc = run_auto_recon(ws_r)
    assert all("__MACOSX" not in c["file"] and "CHALLENGE.md" not in c["file"] for c in rc["code_previews"])
    assert any("a.py" in c["file"] for c in rc["code_previews"])
    assert any("ccb{zip_peek_ok}" in h for h in rc["instant_hits"])


def test_check_auth_post_heartbeat_and_ad002000_fallback(tmp_path: Path) -> None:
    import httpx
    from ccb_cli.ccb_client import CcbClient
    from ccb_cli.db import Database

    cfg = AppConfig.load(root_dir=tmp_path)
    db = Database(cfg.db_path)
    db.set_meta("active_race_id", "723aec37ad1f7a17df7e5ade9128340d")
    tok = _make_fake_jwt({"username": "player_01", "exp": int(time.time()) + 3600})

    # Case 1: POST heartbeat succeeds directly
    seen_methods: list[tuple[str, str]] = []

    def handler_post_ok(request: httpx.Request) -> httpx.Response:
        seen_methods.append((request.method, request.url.path))
        if request.url.path.endswith("/heartbeat/") and request.method == "POST":
            return httpx.Response(200, json={"code": "AD-000000", "data": {"username": "player_01"}})
        return httpx.Response(405, json={"code": "AD-002000", "message": "接口方法不被允许"})

    cli1 = CcbClient(cfg, db=db)
    cli1._client.close()
    cli1._client = httpx.Client(base_url=cfg.base_url, transport=httpx.MockTransport(handler_post_ok))
    res1 = cli1.import_credentials(f"tenant=ccb; cr_jwttoken={tok}")
    assert res1["authenticated"] is True
    assert res1["username"] == "player_01"
    assert seen_methods[0] == ("POST", "/api/ct/web/service/user/heartbeat/")
    cli1.close()

    # Case 2: Both POST and GET heartbeat return AD-002000 -> auto-fallback to active_race_id /base/
    seen_fallback: list[tuple[str, str]] = []

    def handler_fallback(request: httpx.Request) -> httpx.Response:
        seen_fallback.append((request.method, request.url.path))
        if request.url.path.endswith("/heartbeat/"):
            return httpx.Response(200, json={"code": "AD-002000", "message": "接口方法不被允许"})
        if request.url.path.endswith("/race/723aec37ad1f7a17df7e5ade9128340d/base/"):
            return httpx.Response(200, json={"code": "AD-000000", "data": {"name": "初赛"}})
        return httpx.Response(404, json={"code": "AD-404", "message": "not found"})

    cli2 = CcbClient(cfg, db=db)
    cli2._client.close()
    cli2._client = httpx.Client(base_url=cfg.base_url, transport=httpx.MockTransport(handler_fallback))
    res2 = cli2.check_auth()
    assert res2["authenticated"] is True
    assert "赛事接口校验通过" in res2["message"]
    assert ("GET", "/api/ct/web/jeopardy_race/race/723aec37ad1f7a17df7e5ade9128340d/base/") in seen_fallback
    cli2.close()

    # Case 3: AD-002003 (jwt invalid) fails immediately as unauthenticated
    def handler_unauth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "AD-002003", "message": "身份认证失败"})

    cli3 = CcbClient(cfg, db=db)
    cli3._client.close()
    cli3._client = httpx.Client(base_url=cfg.base_url, transport=httpx.MockTransport(handler_unauth))
    res3 = cli3.check_auth()
    assert res3["authenticated"] is False
    assert "AD-002003" in res3["message"]
    cli3.close()


def test_solved_count_int_not_misread_as_self_solved_and_self_heals(tmp_path: Path) -> None:
    cfg = AppConfig.load(root_dir=tmp_path)
    fake = FakeCcbClient()

    # Simulate live platform returning integer `solved` (global teams solved!) + string `"false"`
    def _live_like_checkpoints(race_id: str, direction: str | None = None) -> list[dict[str, Any]]:
        return [
            {"resource_id": "chk-web-1", "name": "Web1", "direction": "Web", "score": 200, "solved": 3, "online": True},
            {"resource_id": "chk-ai-1", "name": "AI1", "direction": "AI", "score": 200, "solved": 1, "is_solved": "false", "online": True},
            {"resource_id": "chk-pwn-1", "name": "Pwn1", "direction": "Pwn", "score": 500, "solved": 0, "is_solved": True, "online": True},
        ]

    fake.list_checkpoints = _live_like_checkpoints  # type: ignore[method-assign]
    svc = CcbService(cfg, client=fake)  # type: ignore[arg-type]
    svc.use_race("race-live-01", name="初赛")

    # Pre-seed a stale false-positive `history` solved record (as created by v0.3.9)
    svc.db.upsert_challenge_summary(
        challenge_id="chk-web-1",
        race_id="race-live-01",
        title="Web1",
        category="Web",
        score=200,
        solves_count=0,
        remote_solved=True,
    )
    assert svc.db.get_challenge("chk-web-1")["status"] == "solved"  # type: ignore[index]

    # Syncing in v0.3.10 MUST NOT mark integer `solved: 3` / `is_solved: "false"` as solved,
    # MUST extract solves_count=3 and 1, AND MUST self-heal stale `history` back to `todo`!
    res = svc.sync_challenges()
    assert res["remote_solved_total"] == 1
    c_web = svc.db.get_challenge("chk-web-1")
    c_ai = svc.db.get_challenge("chk-ai-1")
    c_pwn = svc.db.get_challenge("chk-pwn-1")
    assert c_web is not None and c_web["status"] == "todo" and c_web["remote_solved"] == 0 and c_web["solves_count"] == 3
    assert c_ai is not None and c_ai["status"] == "todo" and c_ai["remote_solved"] == 0 and c_ai["solves_count"] == 1
    assert c_pwn is not None and c_pwn["status"] == "solved" and c_pwn["remote_solved"] == 1
    svc.close()

