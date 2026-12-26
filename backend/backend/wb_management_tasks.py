"""Task execution, progress tracking and scheduler controls.

The proxy supplies live application state explicitly; this module never imports the launcher.
"""

import os
import time

import wb_settings


def get_tasks(app, query):
    cn_accounts = app.POOL.task_accounts("cn") if app.POOL else []
    if not cn_accounts:
        return {"tasks": [], "summary": {}, "accounts": [], "msg": "未找到参与任务的国内版账号"}
    uid = (query.get("uid") or [None])[0]
    acc = None
    if uid and uid != "all":
        target = app.POOL.get(uid) if app.POOL else None
        if target and target.realm == "cn":
            acc = target
    if not acc:
        acc = cn_accounts[0]
    tasks, summary = app.growth_snapshot(acc)
    if app.record_task_progress(acc.uid, tasks):
        app.save_task_progress()
    acct_list = []
    for a in cn_accounts:
        checkin = app.checkin_today_of(a)
        entry = app.task_progress_entry(a.uid)
        acct_list.append({
            "uid": a.uid,
            "nickname": a.nickname or a.uid[:8],
            "credits_remain": app.credits_remain_of(a),
            "tasks_done": entry["done"] if entry else None,
            "tasks_total": entry["total"] if entry else None,
            "progress_at": int(entry["at"]) if entry else None,
            "checkin_today": checkin["checkin_today"],
            "checkin_credit": checkin["checkin_credit"],
        })
    return {
        "tasks": tasks,
        "summary": summary,
        "account": acc.public(),
        "accounts": acct_list,
    }


def get_tasks_progress(app, handler, query):
    """`GET /tasks/progress?uids=a,b,c`：下拉里的「已完成 13/18」。

    只补缓存里没有的账号：每批最多 6 个、3 并发问上游，单个账号失败只把
    这一项标成 error，不影响同批其它账号。写进 TTL 缓存后，面板再开就
    不用再问上游。
    """
    if not handler._authorized():
        return
    raw = (query.get("uids") or [""])[0]
    wanted = []
    for uid in str(raw).split(","):
        uid = uid.strip()
        if uid and uid not in wanted:
            wanted.append(uid)
    accounts = app.POOL.task_accounts("cn") if app.POOL else []
    by_uid = {a.uid: a for a in accounts}
    # 先按真实账号过滤再截断：列表里带了失效 uid 时不能白占一个名额。
    targets = [by_uid[uid] for uid in wanted if uid in by_uid][:app.TASK_PROGRESS_BATCH]
    items = []
    pending = []
    for account in targets:
        uid = account.uid
        entry = app.task_progress_entry(uid)
        if entry:
            items.append({"uid": uid, "done": entry["done"],
                          "total": entry["total"],
                          "updated_at": int(entry["at"]),
                          "state": "cached"})
        else:
            pending.append(account)
    if pending:
        from concurrent.futures import ThreadPoolExecutor
        from wb_tasks import fetch_growth_tasks

        def _fetch(account):
            try:
                return account, fetch_growth_tasks(account), ""
            except Exception as exc:  # 单账号失败不拖垮整批
                return account, None, str(exc)[:120]

        with ThreadPoolExecutor(max_workers=3) as pool:
            for account, tasks, error in pool.map(_fetch, pending):
                if tasks is None:
                    items.append({"uid": account.uid, "done": None,
                                  "total": None, "updated_at": None,
                                  "state": "error", "error": error})
                    continue
                now = time.time()
                app.record_task_progress(account.uid, tasks)
                done, total = app.task_progress_counts(tasks)
                items.append({"uid": account.uid, "done": done,
                              "total": total, "updated_at": int(now),
                              "state": "fetched"})
        app.save_task_progress()
    return handler._json_panel(200, {"items": items})


def tasks_run(app, payload):
    if not app.POOL:
        return {"ok": False, "msg": "账号池不可用"}
    app.invalidate_tasks_cache()          # 跑完任务状态就变了，别再端旧快照
    uid = payload.get("uid")
    if uid and uid != "all":
        target = app.POOL.get(uid)
        if not target or target.realm != "cn":
            return {"ok": False, "msg": "未找到指定的国内版账号"}
        targets = [target]
    else:
        targets = app.POOL.task_accounts("cn")
    targets = [a for a in targets if a is not None]
    if not targets:
        return {"ok": False, "msg": "未找到参与任务的国内版账号"}
    from wb_tasks import run_growth_tasks
    claim = payload.get("claim", True) is not False
    combined_logs = []
    total_credit = 0
    for i, acc in enumerate(targets):
        uid_str = acc.uid[:8] if acc.uid else "?"
        nick = acc.nickname or uid_str
        combined_logs.append(f"====== 正在为账号 [{nick} ({acc.uid})] 执行全自动成长任务 ({i+1}/{len(targets)}) ======")
        res = run_growth_tasks(acc, gap=1.0, claim=claim)
        # run_growth_tasks() reports its total as "earned_credit";
        # reading the old "credit_added" name silently summed zeros
        # and the dashboard always showed "+0 积分".
        total_credit += res.get("earned_credit") or 0
        for l in res.get("logs") or []:
            combined_logs.append(f"  {l}")
        if i < len(targets) - 1:
            time.sleep(1.5)
    combined_logs.append(f"====== 全部 {len(targets)} 个账号任务执行完毕，累计新增积分: +{total_credit} ======")
    app.add_log_entry(f"[任务福利] 批量成长任务执行完成，共 {len(targets)} 个账号，新增积分 +{total_credit}", tag="tasks")
    return {
        "ok": True,
        "credit_added": total_credit,
        "logs": combined_logs,
        "accounts_count": len(targets)
    }


def tasks_night(app, payload):
    """Run the daily night-owl task only.

    Kept separate from /tasks/run: that endpoint is the one-time / event
    task pipeline, while black_cat is a daily task with its own 23:00-08:00
    window. Mixing them made a one-time run consume a daily quota silently.
    """
    if not app.POOL:
        return {"ok": False, "msg": "账号池不可用"}
    app.invalidate_tasks_cache()
    uid = payload.get("uid")
    if uid and uid != "all":
        target = app.POOL.get(uid)
        if not target or target.realm != "cn":
            return {"ok": False,
                                          "msg": "未找到指定的国内版账号"}
        targets = [target]
    else:
        targets = app.POOL.task_accounts("cn")
    targets = [a for a in targets if a is not None]
    if not targets:
        return {"ok": False,
                                      "msg": "未找到参与任务的国内版账号"}

    from wb_tasks import run_night_growth
    results = []
    all_ok = True
    for i, acc in enumerate(targets):
        uid_str = acc.uid[:8] if acc.uid else "?"
        nick = acc.nickname or uid_str
        res = run_night_growth(acc)
        ok = res.get("ok") is not False
        all_ok = all_ok and ok
        results.append({
            "uid": acc.uid,
            "nickname": nick,
            "ok": ok,
            "logs": res.get("logs") or [],
            "earned_credit": res.get("earned_credit") or 0,
        })
        for line in res.get("logs") or []:
            app.add_log_entry(f"[任务福利] 账号 [{nick}] 夜猫子任务: {line}",
                          tag="tasks")
        if i < len(targets) - 1:
            time.sleep(1.0)

    summary = chr(10).join(
        "%s: %s" % (r["nickname"],
                    (r["logs"][-1] if r["logs"] else
                     ("完成" if r["ok"] else "未完成")))
        for r in results)
    return {
        "ok": all_ok,
        "results": results,
        "msg": summary,
        "accounts_count": len(targets),
    }


def tasks_sweep(app, payload):
    """Pure accept+claim sweep endpoint (single uid or all active CN accounts)."""
    if not app.POOL:
        return {"ok": False, "msg": "账号池不可用"}
    app.invalidate_tasks_cache()
    uid = (payload or {}).get("uid")
    if uid and uid != "all":
        target = app.POOL.get(uid)
        if not target or target.realm != "cn":
            return {"ok": False, "msg": "未找到指定的国内版账号"}
        targets = [target]
    else:
        targets = [a for a in app.POOL.task_accounts("cn") if a is not None]
    if not targets:
        return {"ok": False, "msg": "未找到参与任务的国内版账号"}

    from wb_tasks import sweep_growth_tasks
    results = []
    total_accepted = 0
    total_claimed = 0
    total_credit = 0
    total_failed = 0
    for i, acc in enumerate(targets):
        res = sweep_growth_tasks(acc)
        results.append(res)
        total_accepted += int(res.get("accepted") or 0)
        total_claimed += int(res.get("claimed") or 0)
        total_credit += int(res.get("credit_added") or 0)
        total_failed += int(res.get("failed") or 0)
        nick = res.get("nickname") or (acc.uid[:8] if acc.uid else "?")
        if res.get("accepted") or res.get("claimed") or res.get("failed"):
            app.add_log_entry(f"[任务福利] 账号 [{nick}] 补领清扫: {res.get('msg')}",
                              level="INFO" if res.get("ok") else "WARN", tag="tasks")
        if i < len(targets) - 1:
            time.sleep(0.3)

    if len(targets) == 1:
        msg = results[0].get("msg") or "清扫完成"
    else:
        msg = "补领清扫完成（%d 号）：接取 %d 项，领取 %d 项%s%s" % (
            len(targets), total_accepted, total_claimed,
            (" (+%d 积分)" % total_credit) if total_credit else "",
            ("，失败 %d" % total_failed) if total_failed else "",
        )
    return {
        "ok": total_failed == 0,
        "accepted": total_accepted,
        "claimed": total_claimed,
        "credit_added": total_credit,
        "failed": total_failed,
        "results": results,
        "logs": [l for r in results for l in (r.get("logs") or [])],
        "msg": msg,
        "accounts_count": len(targets),
    }


def tasks_claim(app, payload):
    if not app.POOL:
        return {"ok": False, "msg": "账号池不可用"}
    uid = payload.get("uid")
    code = str(payload.get("code") or "").strip()
    if not uid or uid == "all":
        return {"ok": False, "msg": "请先选择一个国内版账号"}
    if not code:
        return {"ok": False, "msg": "缺少任务代码"}
    target = app.POOL.get(uid)
    if not target or target.realm != "cn":
        return {"ok": False, "msg": "未找到指定的国内版账号"}
    from wb_tasks import claim_task
    res = claim_task(target, code)
    app.invalidate_tasks_cache()
    return {
        "ok": bool(res.get("ok")),
        "msg": res.get("msg") or ("领取成功" if res.get("ok") else "领取失败"),
        "credit": res.get("credit", 0),
    }


def tasks_streak_bonus(app, payload):
    if not app.POOL:
        return {"ok": False, "msg": "账号池不可用"}
    app.invalidate_tasks_cache()
    uid = payload.get("uid")
    if uid and uid != "all":
        target = app.POOL.get(uid)
        if not target or target.realm != "cn":
            return {"ok": False, "msg": "未找到指定的国内版账号"}
        targets = [target]
    else:
        targets = app.POOL.task_accounts("cn")
    targets = [a for a in targets if a is not None]
    if not targets:
        return {"ok": False, "msg": "未找到参与任务的国内版账号"}
    from wb_tasks import run_streak_bonus
    results = []
    for i, acc in enumerate(targets):
        uid_str = acc.uid[:8] if acc.uid else "?"
        nick = acc.nickname or uid_str
        res = run_streak_bonus(acc)
        results.append(f"{nick}: {res.get('msg')}")
        app.add_log_entry(f"[任务福利] 账号 [{nick}] 连登管家与抽奖: {res.get('msg')}", tag="tasks")
        if i < len(targets) - 1:
            time.sleep(1.0)
    return {"ok": True, "msg": chr(10).join(results)}


def tasks_travel(app, payload):
    if not app.POOL:
        return {"ok": False, "msg": "账号池不可用"}
    app.invalidate_tasks_cache()          # 同上：旅行会改任务/体力状态
    uid = payload.get("uid")
    if uid and uid != "all":
        target = app.POOL.get(uid)
        if not target or target.realm != "cn":
            return {"ok": False, "msg": "未找到指定的国内版账号"}
        targets = [target]
    else:
        targets = app.POOL.task_accounts("cn")
    targets = [a for a in targets if a is not None]
    if not targets:
        return {"ok": False, "msg": "未找到参与任务的国内版账号"}
    from wb_tasks import do_cat_travel
    results = []
    for i, acc in enumerate(targets):
        uid_str = acc.uid[:8] if acc.uid else "?"
        nick = acc.nickname or uid_str
        res = do_cat_travel(acc)
        results.append({
            "uid": acc.uid,
            "nickname": nick,
            "action": res.get("action"),
            "msg": res.get("msg") or "",
            # do_cat_travel() returns the amount as "credit".
            "reward_credit": res.get("credit", 0)
        })
        if i < len(targets) - 1:
            time.sleep(1.0)
    summary_msg = chr(10).join([f"{r['nickname']}: {r['msg']}" for r in results])
    for r in results:
        app.add_log_entry(f"[任务福利] 账号 [{r['nickname']}] 猫猫旅行: {r['msg']}", tag="tasks")
    return {
        "ok": True,
        "results": results,
        "msg": summary_msg,
        "accounts_count": len(targets)
    }


def scheduler_trigger(app, handler, payload):
    if app.SCHEDULER:
        result = app.SCHEDULER.trigger_now()
        if getattr(app.SCHEDULER, "_managed", False) and isinstance(result, dict):
            result = dict(result)
            ctl = getattr(app, "_HYBRID_CONTROL", None)
            triggered = False
            if ctl is not None and getattr(ctl, "managed_panel", False):
                try:
                    ctl.token_keepalive_run()
                    triggered = True
                except Exception:
                    triggered = False
            result["token_keepalive_triggered"] = triggered
            if triggered:
                result["msg"] = "已触发巡检保活（含托管 Token 主动保活到点检查）"
        return handler._json_panel(200, result)
    return handler._json(200, {"ok": False, "msg": "调度器未初始化"})


def scheduler_keepalive_view(app):
    """Panel snapshot of token keepalive config plus live Go keepalive status.

    Reads are bounded (loopback admin timeout) and never raise: the scheduler bar
    polls this alongside the legacy scheduler status on every dashboard refresh.
    """
    pool = getattr(app, "POOL", None)
    directory = (getattr(pool, "dir", "") if pool is not None else "") or getattr(app, "ACCOUNTS_DIR", "") or ""
    cfg = wb_settings.token_keepalive(directory)
    managed = bool(getattr(getattr(app, "SCHEDULER", None), "_managed", False))
    if not managed:
        managed = os.environ.get("WB_GO_PARENT") == "1"
    out = dict(cfg, managed=managed, runtime=None)
    if not managed:
        return out
    ctl = getattr(app, "_HYBRID_CONTROL", None)
    if ctl is None or not getattr(ctl, "managed_panel", False):
        out["runtime"] = {"ok": False, "error": "网关控制通道未就绪"}
        return out
    try:
        raw = ctl.token_keepalive_status()
    except Exception:
        out["runtime"] = {"ok": False, "error": "网关保活状态暂不可用"}
        return out
    if not isinstance(raw, dict):
        out["runtime"] = {"ok": False, "error": "网关保活状态格式异常"}
        return out
    clean = {}
    for key in ("ok", "managed", "running", "enabled", "inflight"):
        if type(raw.get(key)) is bool:
            clean[key] = raw[key]
    for key in ("lead_hours", "idle_hours"):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            clean[key] = value
    for key in ("spacing_seconds", "last_check_at", "last_success_at",
                "last_refresh_started_at", "total_refreshed",
                "total_revoked_detected", "next_due_in_sec", "last_error_at"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            clean[key] = value
    for key in ("last_error", "last_error_uid8"):
        value = raw.get(key)
        if isinstance(value, str) and len(value) <= 120:
            clean[key] = value
    out["runtime"] = clean
    return out


def quota_scan_run(app, handler):
    """Check the watched quota lines right now, ignoring the 6h interval.

    Still refuses anything the scanner considers off limits: a line already
    carrying a 429 window belongs to wb_window_probe, and forcing another
    request at it would only confirm what the panel already shows.
    """
    if app.POOL is None:
        return handler._error(503, "account pool unavailable")
    try:
        import wb_quota_scan
        sent = wb_quota_scan.run_due(app.POOL, log=lambda msg: app.add_log_entry(
            "[额度查询] %s" % msg, tag="scheduler"), force=True)
    except Exception as exc:
        return handler._error(500, "quota scan failed: %s" % exc,
                           "server_error")
    return handler._json(200, {
        "ok": True,
        "sent": sent,
        "msg": ("已查询 %d 条配额线" % sent) if sent
               else "没有需要查询的配额线（未勾选模型或都已到下一次查询时刻）",
    })


def scheduler_toggle(app, handler, payload):
    if app.SCHEDULER:
        app.SCHEDULER.enabled = not app.SCHEDULER.enabled
        app.SCHEDULER.log(f"用户切换调度器状态为: {'启用' if app.SCHEDULER.enabled else '暂停'}")
        return handler._json_panel(200, app.SCHEDULER.status())
    return handler._json(200, {"ok": False, "msg": "调度器未初始化"})
