#!/usr/bin/env python3
"""End-to-end automated regression suite for HeatShield public_baseline_v1 (T30).

Runs entirely in-process against the ASGI app using an isolated temporary state
directory so immutable runtime inputs are never touched.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import urllib.parse

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_asgi_caller(app):
    def call(method: str, url: str, body: dict | None = None) -> tuple[int, dict]:
        parsed = urllib.parse.urlsplit(url)
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
        headers = [(b"host", b"127.0.0.1:18176")]
        if body is not None:
            headers.append((b"content-type", b"application/json"))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": parsed.path,
            "query_string": parsed.query.encode("utf-8"),
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 18176),
        }
        chunks: list[bytes] = []
        status_holder: list[int] = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                status_holder.append(int(msg["status"]))
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        asyncio.run(app(scope, receive, send))
        payload = json.loads(b"".join(chunks).decode("utf-8"))
        return status_holder[0], payload

    return call


def main() -> int:
    t_suite = time.perf_counter()
    checks: list[dict] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"[{name}] FAILED: {detail}")

    with tempfile.TemporaryDirectory(prefix="heatshield_reg_") as tmp_dir:
        os.environ["HEATSHIELD_PROFILE"] = "public_baseline_v1"
        os.environ["HEATSHIELD_RUNTIME_DATA_DIR"] = tmp_dir

        from heatshield_v1.release_profile import validate_public_data, validate_public_manifest
        from heatshield_v1.huawei_cloud.provisioning import dry_run_provisioning_plan

        manifest = validate_public_manifest(ROOT, strict_tree=True)
        validate_public_data(ROOT)
        record("release_manifest_strict_tree", True, f"files={len(manifest['files'])}")

        prov_plan = dry_run_provisioning_plan()
        prov_svcs = [s.get("service") for s in prov_plan.get("steps", [])]
        record("huawei_cloud_codearts_signers",
               prov_plan.get("signer_self_test_passed") is True
               and prov_plan.get("cloud_requests_made") is False
               and {"RDS", "REDIS", "OBS", "SWR", "ModelArts"}.issubset(set(prov_svcs)),
               f"{prov_plan.get('region', '')}:{','.join(prov_svcs)}")

        from app.backend.main import app
        call = _make_asgi_caller(app)

        st, health = call("GET", "/api/health")
        record("api_health",
               st == 200 and str(health.get("status", "")).upper() in {"OK", "DEGRADED", "READY", "HEALTHY"},
               f"status={st}, payload_status={health.get('status')}")

        st, presets = call("GET", "/api/demo/presets")
        preset_ids = [p["preset_id"] for p in presets.get("presets", [])]
        record("demo_presets_catalog", st == 200 and preset_ids == ["midday_6", "multicrew_10", "sunset_6"], ",".join(preset_ids))

        st, search_res = call("GET", "/api/places/search?q=" + urllib.parse.quote("学林"))
        record("offline_road_search", st == 200 and search_res.get("available") is True and len(search_res.get("results", [])) >= 1,
               search_res["results"][0]["name"])

        st, rev_res = call("GET", "/api/places/reverse?lon=120.3706&lat=30.3172")
        record("map_reverse_geocode", st == 200 and rev_res.get("available") is True and bool(rev_res.get("label")),
               f"{rev_res.get('label')} (snap={rev_res.get('snap_distance_m')}m)")

        st, dist_res = call("GET", "/api/analytics/road-distribution?day=2026-07-20")
        cohorts = dist_res.get("morphology_cohorts", [])
        record("road_analytics_distribution",
               st == 200 and dist_res.get("total_roads") == 18622 and len(cohorts) == 3
               and cohorts[0]["mean_rhes"] < cohorts[1]["mean_rhes"] < cohorts[2]["mean_rhes"],
               f"canopy_gradient={cohorts[0]['mean_rhes']}<{cohorts[1]['mean_rhes']}<{cohorts[2]['mean_rhes']}")

        st, ov_series = call("GET", "/api/overview/series?day=2026-07-20")
        record("overview_24h_series", st == 200 and ov_series.get("n") == 24, f"n={ov_series.get('n')}")

        midday_raw = json.loads((ROOT / "demo/supervisor_scenarios/xiasha_sanitation_midday_v1.json").read_text(encoding="utf-8"))
        t02_loc = next(t["location"] for t in midday_raw["tasks"] if t["task_id"] == "T02")
        st, ro = call("POST", "/api/routes/options", {
            "origin": [midday_raw["start_location"]["longitude"], midday_raw["start_location"]["latitude"]],
            "dest": [t02_loc["longitude"], t02_loc["latitude"]],
            "departure_utc": "2026-07-20T05:00:00Z",
        })
        low_expo = ro["low_heat"]["exposure_rhes_minutes"]
        fast_expo = ro["fastest"]["exposure_rhes_minutes"]
        saving_pct = (1.0 - low_expo / fast_expo) * 100.0
        record("pareto_routes_and_thermal_profile",
               st == 200 and saving_pct >= 10.0 and len(ro["low_heat"].get("thermal_profile", [])) >= 2
               and len(ro.get("shade_highlights", [])) >= 1,
               f"saving={saving_pct:.2f}%, profile_pts={len(ro['low_heat']['thermal_profile'])}, shade={len(ro['shade_highlights'])}")

        # Midday 6-task preset + dispatch + check-in + rolling-horizon dynamic re-schedule
        st, demo6 = call("POST", "/api/today/demo-tasks?weather=replay&preset=midday_6")
        record("activate_midday_6", st == 200 and len(demo6.get("tasks", [])) == 6, demo6.get("scenario_id", ""))

        st, sch6 = call("POST", "/api/schedule", {"plan": demo6["plan"], "compare_methods": True})
        by_m6 = {r["method"]: r for r in sch6.get("comparison", [])}
        record("schedule_midday_6",
               st == 200 and by_m6["heatshield_balanced"]["exposure_reduction_pct"] > 4.5
               and by_m6["heatshield_exposure"]["exposure_reduction_pct"] > 6.0,
               f"balanced=-{by_m6['heatshield_balanced']['exposure_reduction_pct']}%, low_heat=-{by_m6['heatshield_exposure']['exposure_reduction_pct']}%")

        st, sel6 = call("POST", "/api/daily-plan/select", {
            "schedule_run_id": sch6["schedule_run_id"],
            "selected_strategy": "heatshield_balanced",
            "scenario_id": demo6["scenario_id"],
        })
        first_tid = sel6["plan"]["tasks"][0]["task_id"]
        record("confirm_plan_with_legs", st == 200 and len(sel6["plan"].get("legs", [])) == 6, f"first={first_tid}")

        st, chk1 = call("POST", "/api/daily-plan/task-status", {
            "task_id": first_tid,
            "execution_status": "COMPLETED",
            "scenario_id": demo6["scenario_id"],
        })
        record("worker_task_checkin",
               st == 200 and chk1["plan"]["execution_summary"]["completed_count"] == 1,
               f"completed=1/{chk1['plan']['execution_summary']['total_count']}")

        # Rolling-Horizon Dynamic Re-schedule with locked T02 + temporary TMP07
        dyn_plan = dict(demo6["plan"])
        dyn_tasks = []
        for t in dyn_plan["tasks"]:
            nt = dict(t)
            if nt["task_id"] == first_tid:
                nt["constraints"] = {**(nt.get("constraints") or {}), "execution_status": "COMPLETED", "completed_order": 1}
            dyn_tasks.append(nt)
        dyn_tasks.append({
            "task_id": "TMP07",
            "title": "道路环境临时巡查 · 正德路",
            "location": {"name": "正德路", "longitude": 120.3635, "latitude": 30.3135},
            "earliest_start": "13:00",
            "latest_finish": "18:30",
            "expected_duration_minutes": 20.0,
            "priority": 1.0,
            "workload": "临时插单验证",
            "constraints": {},
            "provenance": {"task_source": "TEMPORARY", "real_work_order": False},
        })
        dyn_plan["tasks"] = dyn_tasks
        call("POST", "/api/daily-plan/invalidate", {
            "task_ids": [t["task_id"] for t in dyn_tasks],
            "scenario_id": demo6["scenario_id"],
        })
        st, sch_dyn = call("POST", "/api/schedule", {"plan": dyn_plan, "compare_methods": True})
        bal_seq = sch_dyn["schedule_variants"]["heatshield_balanced"]["sequence"]
        record("rolling_horizon_dynamic_reschedule",
               st == 200 and bal_seq[0] == first_tid and "TMP07" in bal_seq and len(bal_seq) == 7,
               f"seq={'->'.join(bal_seq)}")

        # Multi-crew 10-task preset verification
        t10 = time.perf_counter()
        st, demo10 = call("POST", "/api/today/demo-tasks?weather=replay&preset=multicrew_10")
        st_s10, sch10 = call("POST", "/api/schedule", {"plan": demo10["plan"], "compare_methods": True})
        dt10 = time.perf_counter() - t10
        by_m10 = {r["method"]: r for r in sch10.get("comparison", [])}
        record("multicrew_10tasks_2worker",
               st == 200 and st_s10 == 200 and by_m10["heatshield_balanced"]["completed"] == 10
               and by_m10["heatshield_balanced"]["window_violations"] == 0
               and by_m10["heatshield_balanced"]["exposure_reduction_pct"] > 10.0,
               f"elapsed={dt10:.2f}s, reduction=-{by_m10['heatshield_balanced']['exposure_reduction_pct']}%")

        # Realtime events & clean demo exit
        st_ev, ev_res = call("GET", "/api/events/poll?since=0")
        ev_types = {e["type"] for e in ev_res.get("events", [])}
        record("realtime_event_bus",
               st_ev == 200 and {"DEMO_CHANGED", "PLAN_CONFIRMED", "TASK_STATUS_UPDATED"}.issubset(ev_types),
               ",".join(sorted(ev_types)))

        st_ex, ex_res = call("POST", "/api/today/demo-tasks/exit")
        record("demo_clean_exit",
               st_ex == 200 and ex_res.get("demo_exit", {}).get("status") == "CLEARED" and ex_res.get("tasks") == [],
               ex_res.get("demo_exit", {}).get("status", ""))

        # From-0 user task creation -> schedule -> dispatch -> clear workflow (T44)
        st_add1, add1 = call("POST", "/api/today/tasks/items", {
            "tasks": [
                {"title": "道路环境巡检与记录 · 文溯南路", "road_name": "文溯南路", "longitude": 120.35385403099694, "latitude": 30.307488873888303, "road_id": "0a2b646d_00_002", "duration_minutes": 30},
                {"title": "道路环境巡检与记录 · 4号大街", "road_name": "4号大街", "longitude": 120.35777396479263, "latitude": 30.308032642892982, "road_id": "84a8496c_00_000", "duration_minutes": 30},
                {"title": "道路环境巡检与记录 · 学林街", "road_name": "学林街", "longitude": 120.3706324166811, "latitude": 30.317268032639337, "road_id": "ccec4550_00_003", "duration_minutes": 30},
            ],
        })
        st_sch_z, sch_z = call("POST", "/api/schedule", {"plan": add1["plan"], "compare_methods": True})
        st_sel_z, sel_z = call("POST", "/api/daily-plan/select", {
            "schedule_run_id": sch_z["schedule_run_id"],
            "selected_strategy": "heatshield_balanced",
            "scenario_id": add1["scenario_id"],
        })
        st_del_z, del_z = call("DELETE", "/api/today/tasks/items/T03")
        st_clr_z, clr_z = call("POST", "/api/today/tasks/clear")
        record("from_zero_user_task_crud_and_schedule",
               st_add1 == 200 and len(add1.get("tasks", [])) == 3
               and st_sch_z == 200 and sch_z.get("status") == "COMPUTED"
               and st_sel_z == 200 and sel_z.get("status") == "CONFIRMED"
               and st_del_z == 200 and len(del_z.get("tasks", [])) == 2
               and st_clr_z == 200 and clr_z.get("tasks") == [],
               f"created=3, solved=4, confirmed=OK, after_delete={len(del_z.get('tasks', []))}, cleared=0")

        # Spatio-Temporal Hybrid RAG Engine verification (T45-T48)
        st_rs, rag_st = call("GET", "/api/rag/stats")
        st_rq, rag_q = call("POST", "/api/rag/query", {
            "query": "4号大街附近有哪些城管爱心驿站？有空调和藿香正气水吗？",
            "temperature_c": 32.3,
            "active_road_names": ["4号大街", "学林街"],
            "lon": 120.3578,
            "lat": 30.3080,
            "top_k": 4,
        })
        st_rb, rag_br = call("POST", "/api/rag/schedule-brief", {
            "road_names": ["4号大街", "文溯南路", "9号大街", "笃信路", "19号大街", "学林街"],
            "worker_count": 2,
            "temperature_c": 32.3,
            "selected_strategy": "heatshield_balanced",
            "exposure_reduction_pct": 9.14,
        })
        record("spatio_temporal_hybrid_rag_engine",
               st_rs == 200 and rag_st.get("total_chunks") == 115
               and st_rq == 200 and len(rag_q.get("chunks", [])) == 4
               and any("4号大街" in c.get("title", "") for c in rag_q.get("chunks", []))
               and len(rag_q.get("recommended_roads", [])) >= 1
               and st_rb == 200 and "[1]" in rag_br.get("brief_text", "") and len(rag_br.get("citations", [])) >= 3,
               f"chunks={rag_st.get('total_chunks')}, top1={rag_q['chunks'][0]['chunk_id']}({rag_q['chunks'][0]['rrf_score']}), brief_cites={len(rag_br.get('citations', []))}")

        # Field heat-distress SOS -> nearest station -> Supervisor resolve + speech asset (T49-T50)
        st_sos, sos_res = call("POST", "/api/field/distress", {
            "worker_id": 1,
            "worker_label": "1号队员",
            "task_id": "T02",
            "task_title": "道路环境巡检与记录 · 4号大街",
            "road_name": "4号大街",
            "lon": 120.3578,
            "lat": 30.3080,
            "symptom": "头晕乏力",
            "scenario_id": "USER-TEST",
        })
        alert_id = (sos_res.get("alert") or {}).get("alert_id", "")
        nearest_st = sos_res.get("nearest_station") or {}
        st_ls, ls_res = call("GET", "/api/field/distress")
        st_resv, resv_res = call("POST", f"/api/field/distress/{alert_id}/resolve", {
            "action": "REASSIGN",
            "note": "主管已一键转派剩余任务并重排",
        })
        st_ev2, ev_res2 = call("GET", "/api/events/poll?since=0")
        ev_types2 = {e["type"] for e in ev_res2.get("events", [])}
        speech_asset_ok = (ROOT / "app" / "frontend" / "shared" / "speech-guide.js").is_file()
        record("field_distress_and_voice_assets",
               st_sos == 200 and (sos_res.get("alert") or {}).get("status") == "OPEN"
               and bool(nearest_st.get("title")) and "4号大街" in str(nearest_st.get("title"))
               and st_ls == 200 and ls_res.get("open_count", 0) >= 1
               and st_resv == 200 and (resv_res.get("alert") or {}).get("status") == "RESOLVED"
               and st_ev2 == 200 and {"FIELD_DISTRESS", "FIELD_DISTRESS_RESOLVED"}.issubset(ev_types2)
               and speech_asset_ok,
               f"alert={alert_id}, station={nearest_st.get('title')}, resolved=OK, speech_js={speech_asset_ok}")

        # Adversarial security, boundary validation & resolve idempotency (Check #21)
        st_fts, _ = call("POST", "/api/rag/query", {"query": 'AND OR NOT * " ( ) :'})
        st_bad_rag, _ = call("POST", "/api/rag/query", {"query": "驿站", "lon": 999, "lat": -999})
        st_bad_sos, _ = call("POST", "/api/field/distress", {"worker_id": 1, "lon": 999, "lat": 30.3})
        st_empty_sym, empty_sym_res = call("POST", "/api/field/distress", {"worker_id": 1, "symptom": "   "})
        st_dup_resv, dup_resv = call("POST", f"/api/field/distress/{alert_id}/resolve", {"action": "REASSIGN"})
        record("adversarial_security_and_idempotency",
               st_fts == 200 and st_bad_rag == 422 and st_bad_sos == 422
               and st_empty_sym == 200 and (empty_sym_res.get("alert") or {}).get("symptom") == "高温不适"
               and st_dup_resv == 200 and dup_resv.get("already_resolved") is True,
               "fts_bomb=200, oob_coords=422, blank_symptom_normalized=OK, resolve_idempotent=True")

    summary = {
        "passed": True,
        "total_checks": len(checks),
        "elapsed_seconds": round(time.perf_counter() - t_suite, 3),
        "checks": checks,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
