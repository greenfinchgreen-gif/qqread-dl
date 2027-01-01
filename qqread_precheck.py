# -*- coding: utf-8 -*-
"""qqread_precheck.py —— 逐章权限预检（下载整本前的必做步骤）。

【为什么要逐章预检】
QQ阅读一本书里各章的权限是**按章独立**的：VIP/付费章里，有的章用户单章
购买过（或整本购买 / 会员免费 / 书券兑换）→ 账号有权限；其余没买 → 无权限
（服务端只给 203 字试读）。

旧逻辑只看「第一个非免费章」的结果代表整本，并在并发下载时遇到任何一个
无权限章就停止整本 —— 这对「只买了部分章节」的账号不成立：已购章会被
一个没买的章节连坐丢掉，或者因为首个非免费章没买而整本跳过。

本模块在下载前逐章调 /api/book/read 判定，明确区分：
    free    免费章                   → 可抓取（明文）
    vip     账号有权限的 VIP/付费章   → 可抓取（Fock 解密 + 字体还原）
    denied  无权限（未购买/未订阅）   → 不可抓取（响应只有试读，绝不写入正文）
    error   请求失败                 → 本次不可抓取

预检只读、不改账号状态；结果写入 output/<书名>_预检.json，并在控制台打印汇总。

命令行用法：
    python qqread_precheck.py 22261199            # 按 bid 预检整本
    python qqread_precheck.py --search 剑来        # 取搜索结果第一条
    python qqread_precheck.py 22261199 --limit 50  # 只预检前 50 章
    python qqread_precheck.py 22261199 --all       # 打印全部逐章清单
"""
from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from queue import SimpleQueue

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import qqread_config as cfg   # noqa: E402,F401  凭据/缓存隔离层
import qqread_vip as vip      # noqa: E402
from qqread_output import book_stem, save_json

OUT_DIR = os.path.join(cfg.app_dir(), "output")

PRECHECK_WORKERS = 5      # 与下载并发数一致
PRECHECK_SLEEP = 0.05     # 单章错峰基数（秒）；比下载阶段轻，预检只读元数据

# chapter_rights 返回的状态 → 是否可抓取
FETCHABLE_STATES = ("free", "vip")
STATE_LABELS = {"free": "免费章", "vip": "有权限VIP章", "denied": "无权限", "error": "请求失败"}


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _probe(client, bid: str, cid: int) -> tuple[str, str, dict | None]:
    """单章探测：返回 (state, why, data)。请求异常归为 error，不抛出。"""
    try:
        data = client.read(bid, cid)
    except Exception as e:  # noqa: BLE001
        return "error", f"请求失败: {e}", None
    if isinstance(data, dict) and data.get("content") is not None and not isinstance(data["content"], str):
        return "error", "章节内容类型异常", None
    state, why = vip.chapter_rights(data)
    if state in FETCHABLE_STATES and not (data.get("content") or "").strip():
        return "error", "章节内容为空", None
    return state, why, data


def precheck_book(client, bid: str, chapters: list[dict] | None = None, title: str = "",
                  workers: int = PRECHECK_WORKERS, sleep: float = PRECHECK_SLEEP,
                  progress=None) -> dict:
    """逐章预检整本（或给定的章节子集）。

    参数：
      client    qqread_vip.Client
      bid       书籍 bid
      chapters  目录列表（缺省时自动调 client.chapters 拉取）
      title     书名（写报告用，缺省可用 bid 代替）
      workers   并发数
      sleep     单章错峰基数（秒）
      progress  progress(done, total) 回调，可选

    返回：
      {
        "bid", "title", "total",
        "counts": {"free": a, "vip": b, "denied": c, "error": d},
        "chapters": [{index, cid, name, catalog_free, purchased, state, reason,
                      content_len, chapterVipFlag, authStatus, encrypt, fontEncrypt}, ...],
        "fetchable": [可抓取的 cid...],   # state in (free, vip)
        "blocked":   [不可抓取的 cid...], # state in (denied, error)
        "data": {cid: 原始响应},          # 供下载阶段复用，避免二次请求
      }
    """
    if workers < 1 or sleep < 0:
        raise ValueError("workers 必须大于 0，sleep 不能为负数")
    if chapters is None:
        chapters = client.chapters(bid)
    total = len(chapters)
    rows: list[dict | None] = [None] * total
    data_by_cid: dict[int, dict] = {}
    done = 0

    def worker():
        try:
            for i, cid in iter(pending.get, None):
                if sleep:
                    time.sleep(sleep * (i % workers))   # 错峰限速（在 worker 线程内睡）
                state, why, data = _probe(client, bid, cid)
                completed.put((i, state, why, data))
        except BaseException as exc:
            completed.put(exc)  # 唤醒等待结果的调用线程，由它向外传播异常

    if total:
        pending = SimpleQueue()
        completed = SimpleQueue()
        with ThreadPoolExecutor(max_workers=workers) as pool, ExitStack() as stop:
            # 只预排一轮后续章节。按完成顺序补位，慢章不阻塞后续检查。
            submitted = 0
            while done < total:
                while submitted < total and submitted - done < 2 * workers:
                    pending.put((submitted, chapters[submitted]["cid"]))
                    if submitted < workers:
                        # 先登记退出信号，启动或进度回调失败时也能在关闭线程池前唤醒工作线程。
                        stop.callback(pending.put, None)
                        pool.submit(worker)
                    submitted += 1
                result = completed.get()
                if isinstance(result, BaseException):
                    raise result
                i, state, why, data = result
                c = chapters[i]
                cid = c["cid"]
                row = {
                    "index": i + 1,
                    "cid": cid,
                    "name": c.get("chapterName") or f"第{i + 1}章",
                    "catalog_free": 1 if c.get("free") == 1 else 0,
                    "purchased": c.get("purchased"),
                    "state": state,
                    "reason": why,
                    "content_len": len(data.get("content") or "") if isinstance(data, dict) else 0,
                }
                if isinstance(data, dict):
                    for k in ("chapterVipFlag", "authStatus", "encrypt",
                              "fontEncrypt", "totalWords", "buyType", "chapterPrice"):
                        row[k] = data.get(k)
                    data_by_cid[cid] = data
                rows[i] = row
                done += 1
                if progress:
                    progress(done, total)

    counts = {"free": 0, "vip": 0, "denied": 0, "error": 0}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    fetchable = [r["cid"] for r in rows if r["state"] in FETCHABLE_STATES]
    blocked = [r["cid"] for r in rows if r["state"] not in FETCHABLE_STATES]
    return {
        "bid": str(bid), "title": title, "total": total, "counts": counts,
        "chapters": rows, "fetchable": fetchable, "blocked": blocked, "data": data_by_cid,
    }


def summary_line(report: dict) -> str:
    """一行汇总（控制台输出 / 日志用）。"""
    c = report["counts"]
    return (f"共 {report['total']} 章：可抓取 {len(report['fetchable'])} 章"
            f"（免费 {c['free']} / 有权限VIP {c['vip']}），"
            f"不可抓取 {len(report['blocked'])} 章"
            f"（无权限 {c['denied']} / 请求失败 {c['error']}）")


def save_report(report: dict, out_dir: str | None = None) -> str:
    """把逐章预检结果写成 JSON（只含判定元数据，不含正文），返回文件路径。"""
    out_dir = out_dir or OUT_DIR
    safe = book_stem(report.get("title"), report["bid"])
    path = os.path.join(out_dir, f"{safe}_预检.json")
    c = report["counts"]
    chapters_out = []
    for r in report["chapters"]:
        chapters_out.append({
            "序号": r["index"],
            "cid": r["cid"],
            "章节名": r["name"],
            "目录标记": "免费" if r.get("catalog_free") else "VIP/付费",
            "已购买标记": r.get("purchased"),
            "判定": "可抓取" if r["state"] in FETCHABLE_STATES else "不可抓取",
            "状态": r["state"],
            "状态说明": STATE_LABELS.get(r["state"], r["state"]),
            "原因": r["reason"],
            "正文字符数": r.get("content_len"),
            "chapterVipFlag": r.get("chapterVipFlag"),
            "authStatus": r.get("authStatus"),
            "encrypt": r.get("encrypt"),
            "fontEncrypt": r.get("fontEncrypt"),
        })
    payload = {
        "书名": report.get("title") or "",
        "bid": str(report["bid"]),
        "预检时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        "总章数": report["total"],
        "汇总": {
            "可抓取": {"总数": len(report["fetchable"]), "免费章": c["free"], "有权限VIP章": c["vip"]},
            "不可抓取": {"总数": len(report["blocked"]), "无权限": c["denied"], "请求失败": c["error"]},
        },
        "章节": chapters_out,
    }
    return save_json(path, payload)


# ---------------------------------------------------------------- CLI

def _print_rows(rows: list[dict], limit: int | None = None) -> None:
    for r in (rows if limit is None else rows[:limit]):
        ok = r["state"] in FETCHABLE_STATES
        print(f"  {r['index']:>4}  {'可抓取  ' if ok else '不可抓取'} [{r['state']:<6}] "
              f"{r['name']}  (cid={r['cid']}, {r['reason']})")


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="QQ阅读逐章权限预检（只读，不下载正文）")
    ap.add_argument("bid", nargs="?", help="书籍 bid（数字）；也可以用 --search")
    ap.add_argument("--search", "-s", help="按关键词搜索，取第一条结果")
    ap.add_argument("--limit", type=int, default=0, help="只预检前 N 章（0=全部）")
    ap.add_argument("--all", action="store_true", help="打印全部逐章清单（默认只打印汇总与前 15 章）")
    ap.add_argument("--json", action="store_true", help="在 stdout 末尾打印预检报告 JSON 路径")
    args = ap.parse_args(argv)

    cookies = vip.load_cookies()
    client = vip.Client(cookies)
    if cookies:
        try:
            home = client.homepage()
            _log(f"登录态：{home.get('nickname') or '(未返回昵称)'} "
                 f"memberType={home.get('memberType')}")
        except Exception as e:  # noqa: BLE001
            _log(f"登录态探测失败（继续）：{e}")
    else:
        _log("未配置凭据 → 匿名模式：可抓取的只有免费章")

    bid, title = args.bid, ""
    if args.search:
        j = client.get_json("booksearch/query",
                            {"keyWord": args.search, "pageNo": 1, "pageSize": 1})
        if j.get("code") != 0:
            _log(f"搜索失败 code={j.get('code')} msg={j.get('msg') or ''}")
            return 2
        book_list = (j.get("data") or {}).get("bookList") or []
        if not book_list:
            _log("无搜索结果")
            return 2
        bid = str(book_list[0].get("bid"))
        title = book_list[0].get("title") or ""
    if not bid:
        ap.error("需要 bid 或 --search 关键词")

    detail = client.detail(bid)
    title = detail.get("title") or title or bid
    chapters = client.chapters(bid)
    if not chapters:
        _log("目录为空")
        return 2
    if args.limit and args.limit > 0:
        chapters = chapters[:args.limit]

    _log(f"《{title}》(bid={bid}) 逐章权限预检：共 {len(chapters)} 章 …")
    t0 = time.time()
    state = {"last": 0}

    def prog(done: int, total: int) -> None:
        if done == total or done - state["last"] >= 100:
            state["last"] = done
            _log(f"  {done}/{total}")

    report = precheck_book(client, bid, chapters, title=title, progress=prog)
    report_path = save_report(report)

    print()
    print(f"《{title}》(bid={bid}) 预检完成（{time.time() - t0:.1f}s）")
    print("汇总：" + summary_line(report))
    print(f"逐章明细：{report_path}")
    print()
    rows = report["chapters"]
    if args.all:
        print("逐章清单（全部）：")
        _print_rows(rows)
    else:
        print("逐章清单（前 15 章；用 --all 看全部，完整明细见上面的 JSON）：")
        _print_rows(rows, 15)
        blocked = [r for r in rows if r["state"] not in FETCHABLE_STATES]
        if blocked and len(rows) > 15:
            print(f"  … 其中不可抓取章节（前 5 / 共 {len(blocked)}）：")
            _print_rows(blocked, 5)
    if args.json:
        print(report_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
