#!/usr/bin/env python3
"""第 3 层监控：结局B（原货被放行→取消计划单→拉回重换）事件巡检。

纯只读 D3（不打开浏览器、不做任何写操作），只消费 ego-budan.js 追加的
plan-rescue-events.jsonl，按订单聚合成一集，经 MAC糖果 发群：
  - 失败（cancel_failed / rescue_rework_failed）：永远立即发，@提交人+客服；
  - 成功（rescue_rework_success）：前 SUCCESS_VERBOSE_UNTIL 次成功也发（上线初期人工旁站核对），
    累计干净成功达到阈值后，成功集静默（只落本地），只报失败/异常；
  - 进行中（已检测到原货/已取消计划单/暂未回待审核，本轮未见终态）：发一条进度；
另外检测僵尸锁（/tmp/d3-budan.lock 持锁进程已死且锁龄 >15 分钟）并告警（去重，锁消失后复位）。

由 cron d3-rescue-watch 每 10 分钟调起：python3 plan-rescue-watch.py
状态文件 plan-rescue-watch-state.json（已处理事件键、成功计数、僵尸锁告警去重）。
"""
import json, os, subprocess, sys, datetime, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    from d3config import ATABLE_BASE, NOTIFY_GROUP, ROBOT_CODE, TABLE_STAFF as STAFF_TABLE
except Exception:
    ATABLE_BASE = "REPLACE_WITH_YOUR_BASE_ID"
    NOTIFY_GROUP = "REPLACE_WITH_YOUR_GROUP_CONVERSATION_ID"
    ROBOT_CODE = "REPLACE_WITH_YOUR_ROBOT_CODE"
    STAFF_TABLE = "REPLACE_WITH_TABLE_ID_STAFF"
EVENTS = os.path.join(HERE, "plan-rescue-events.jsonl")
STATE = os.path.join(HERE, "plan-rescue-watch-state.json")
LOCK_DIR = "/tmp/d3-budan.lock"
STAFF_PLATFORM_FIELD = "6O9aB0Z"
STAFF_USER_FIELD = "pbTluRY"

# 累计多少次“干净成功”后，成功集不再发群（只报失败）。代总定稿：先成功也报，几轮无误后降级。
SUCCESS_VERBOSE_UNTIL = 5
EVENT_TTL_DAYS = 14
STALE_LOCK_MIN = 15
STAGE_CN = {    "detected_original_goods": "检测到原货计划单",
    "plan_cancelled": "已取消计划单（拉回待审核）",
    "rescue_not_back_in_pending": "计划单已取消，暂未回待审核（下轮自动补）",
    "rescue_rework_success": "拉回后换货+审核成功",
    "rescue_rework_failed": "拉回后重做失败",
    "cancel_failed": "取消计划单失败",
}
TERMINAL_OK = "rescue_rework_success"
TERMINAL_FAIL = ("cancel_failed", "rescue_rework_failed")

now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("seen", {})            # event key -> ts(ISO)
    st.setdefault("okCount", 0)          # 已确认干净成功的订单集数
    st.setdefault("notifiedOkCodes", []) # 已计入/已播报成功的单号，防同一单重复计数
    st.setdefault("staleLockAlerted", False)
    return st


def save_state(st):
    # 裁剪过期事件键
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=EVENT_TTL_DAYS)
    kept = {}
    for k, ts in st.get("seen", {}).items():
        try:
            if datetime.datetime.fromisoformat(ts) >= cutoff:
                kept[k] = ts
        except Exception:
            pass
    st["seen"] = kept
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def prune_events_file():
    """只保留近 EVENT_TTL_DAYS 天事件（append-only 文件，原子重写）。"""
    if not os.path.exists(EVENTS):
        return
    try:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=EVENT_TTL_DAYS)
        kept = []
        for line in open(EVENTS):
            line = line.strip()
            if not line:
                continue
            try:
                ts = json.loads(line).get("ts", "")
                if datetime.datetime.fromisoformat(ts) >= cutoff:
                    kept.append(line)
            except Exception:
                kept.append(line)
        tmp = EVENTS + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
        os.replace(tmp, EVENTS)
    except Exception:
        pass


_cs_cache = None


def cs_user_ids():
    global _cs_cache
    if _cs_cache is not None:
        return _cs_cache
    try:
        r = subprocess.run(
            ["dws", "aitable", "record", "query",
             "--base-id", ATABLE_BASE, "--table-id", STAFF_TABLE, "--format", "json"],
            capture_output=True, text=True, timeout=60)
        uids = []
        for rec in json.loads(r.stdout or "{}").get("data", {}).get("records", []) or []:
            cells = rec.get("cells", {})
            if cells.get(STAFF_PLATFORM_FIELD) == "客服":
                for u in cells.get(STAFF_USER_FIELD, []) or []:
                    uid = u.get("userId") if isinstance(u, dict) else None
                    if uid and uid not in uids:
                        uids.append(uid)
        _cs_cache = uids
    except Exception:
        _cs_cache = []
    return _cs_cache


def send(title, body, at_ids=None):
    if DRY_RUN:
        print("\n----[DRY-RUN 发送] " + title + (" @" + ",".join(at_ids or []) if at_ids else ""))
        print(body)
        return
    cmd = ["dws", "chat", "message", "send-by-bot",
           "--robot-code", ROBOT_CODE, "--group", NOTIFY_GROUP,
           "--title", title, "--text", body]
    if at_ids:
        cmd += ["--at-user-ids", ",".join(at_ids)]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception:
        pass


def check_stale_lock(st):
    """僵尸锁告警：锁存在、持锁 shell PID 已死、锁龄 >15 分钟（说明上轮被 SIGKILL 且没被接管清理）。"""
    msg = None
    if not os.path.isdir(LOCK_DIR):
        st["staleLockAlerted"] = False      # 锁已消失，复位去重
        return
    try:
        pid = int(open(os.path.join(LOCK_DIR, "pid")).read().strip())
    except Exception:
        pid = -1
    alive = pid > 0
    if alive:
        try:
            os.kill(pid, 0)
        except Exception:
            alive = False
    age_min = None
    try:
        start = int(open(os.path.join(LOCK_DIR, "start")).read().strip())
        age_min = (int(time.time()) - start) // 60
    except Exception:
        pass
    if not alive and (age_min is None or age_min >= STALE_LOCK_MIN) and not st["staleLockAlerted"]:
        msg = ("### ⚠️ 补单自动化疑似卡死（僵尸锁）\n\n"
               f"- `/tmp/d3-budan.lock` 持锁进程(PID {pid})已不存在，锁龄约 {age_min if age_min is not None else '?'} 分钟。\n"
               "- 正常情况下下个 5 分钟轮会自动杀孤儿 ego 并接管；若连续收到本条，需人工检查 ego-browser 进程与 D3 现场。\n\n"
               f"巡检时间: {now}")
        send("⚠️ 补单自动化僵尸锁告警", msg)
        st["staleLockAlerted"] = True


def fmt_ts(ts):
    """ISO(UTC) -> 北京时间字符串 YYYY-MM-DD HH:MM:SS。"""
    try:
        dt = datetime.datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return (ts or "")[:19].replace("T", " ")


def _at(ep, include_cs):
    ids = []
    sid = ep.get("submitterId") or ""
    if sid:
        ids.append(sid)
    if include_cs:
        for uid in cs_user_ids():
            if uid not in ids:
                ids.append(uid)
    return ids


def main():
    prune_events_file()
    st = load_state()
    check_stale_lock(st)

    episodes = {}   # orderCode -> {stages:[...], submitterId, recordId, type}
    new_count = 0
    if os.path.exists(EVENTS):
        for line in open(EVENTS):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            key = "%s|%s|%s" % (ev.get("ts", ""), ev.get("orderCode", ""), ev.get("stage", ""))
            if key in st["seen"]:
                continue
            st["seen"][key] = ev.get("ts", "")
            new_count += 1
            code = ev.get("orderCode", "")
            ep = episodes.setdefault(code, {"stages": [], "submitterId": "", "recordId": "", "type": ""})
            ep["stages"].append(ev)
            if ev.get("submitterId"):
                ep["submitterId"] = ev["submitterId"]
            if ev.get("recordId"):
                ep["recordId"] = ev["recordId"]
            if ev.get("type"):
                ep["type"] = ev["type"]

    msgs = []
    for code, ep in episodes.items():
        stages = sorted(ep["stages"], key=lambda x: x.get("ts", ""))
        names = [s.get("stage", "") for s in stages]
        failed = [n for n in names if n in TERMINAL_FAIL]
        ok = TERMINAL_OK in names
        detail = []
        for s in stages:
            detail.append(f"  - {STAGE_CN.get(s.get('stage'), s.get('stage'))}（{fmt_ts(s.get('ts',''))}）")
        if failed:
            at_ids = _at(ep, True)   # 失败 @提交人+客服
            at_prefix = (" ".join("@" + x for x in at_ids) + "\n\n") if at_ids else ""
            head = "### 🚨 结局B自动救回失败（原货放行单），需人工立即处理"
            lines = [head]
            lines.append(f"- 订单号: {code}")
            if ep.get("type"):
                lines.append(f"- 类型: {ep['type']}")
            lines.append("- 自动救回过程：")
            lines += detail
            for s in stages:
                if s.get("stage") in TERMINAL_FAIL and s.get("error"):
                    lines.append(f"- 失败原因: {s['error']}")
                g = s.get("goods")
                if s.get("stage") == "detected_original_goods" and g:
                    skus = ",".join(x.get("outerId", "") for x in g if isinstance(x, dict))
                    if skus:
                        lines.append(f"- 计划单中原货: {skus}")
            lines.append("- 请立即在 D3 手动取消计划单拉回、换成 FF000748 运费链接2 后审核，避免原货被仓库真发。")
            lines.append("")
            lines.append(f"巡检时间: {now}")
            send("🚨 结局B自动救回失败需人工", at_prefix + "\n".join(lines), at_ids)
            msgs.append(f"FAIL {code}")
        elif ok:
            if code not in st["notifiedOkCodes"]:
                st["notifiedOkCodes"].append(code)
                st["okCount"] += 1
            # 前若干次成功也播报，供人工旁站核对；之后静默。成功只 @提交人，不 @客服全员。
            if st["okCount"] <= SUCCESS_VERBOSE_UNTIL:
                at_ids = _at(ep, False)
                at_prefix = (" ".join("@" + x for x in at_ids) + "\n\n") if at_ids else ""
                lines = ["### ✅ 结局B自动救回成功（上线观察期，请顺手核对 D3）"]
                lines.append(f"- 订单号: {code}")
                if ep.get("type"):
                    lines.append(f"- 类型: {ep['type']}")
                lines.append("- 自动救回过程：")
                lines += detail
                d3id = next((s.get("d3Id") for s in stages if s.get("d3Id")), "")
                if d3id:
                    lines.append(f"- 重换货后审核通过，D3单: {d3id}")
                lines.append("- 请核对出库计划单货品行确为 FF000748 运费链接2、仓库不会发原货。")
                lines.append("")
                lines.append(f"巡检时间: {now}（成功观察计数 {st['okCount']}/{SUCCESS_VERBOSE_UNTIL}，之后成功集静默）")
                send("✅ 结局B自动救回成功（观察期）", at_prefix + "\n".join(lines), at_ids)
                msgs.append(f"OK {code}")
            else:
                msgs.append(f"OK(silent) {code}")
        else:
            # 进行中，未见终态：只发群消息，不 @ 人（按事件去重，每集只播一次进度）
            lines = ["### ⏳ 结局B自动救回进行中"]
            lines.append(f"- 订单号: {code}")
            if ep.get("type"):
                lines.append(f"- 类型: {ep['type']}")
            lines.append("- 目前进度：")
            lines += detail
            lines.append("- 下个 5 分钟轮会继续处理；若长时间停在此状态请关注。")
            lines.append("")
            lines.append(f"巡检时间: {now}")
            send("⏳ 结局B自动救回进行中", "\n".join(lines))
            msgs.append(f"PROGRESS {code}")

    save_state(st)
    if new_count == 0 and not msgs:
        print("no new rescue events")
    else:
        print("new events=%d; %s" % (new_count, "; ".join(msgs) if msgs else "state updated"))


if __name__ == "__main__":
    DRY_RUN = "--dry-run" in sys.argv
    # dry-run 用临时状态/事件文件，不污染生产（可用 RESCUE_WATCH_EVENTS 覆盖）
    if DRY_RUN:
        STATE = STATE + ".dryrun"
        globals()["EVENTS"] = os.environ.get("RESCUE_WATCH_EVENTS", EVENTS + ".dryrun")
    main()
