"""Robot quét kênh TikTok cho Quảng Ninh Hub.

Mỗi lần chạy: đọc danh sách PG có link, lấy các video mới nhất của từng kênh
(số liệu công khai), so với lần quét trước để ra view/like TĂNG THÊM, rồi ghi
vào Supabase. Chạy lại trong cùng ngày không bị cộng trùng.
"""
import os, re, sys, time, random, json, unicodedata, traceback
from datetime import datetime, timedelta, timezone
import requests
from yt_dlp import YoutubeDL

URL = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
KEY = os.environ["SUPABASE_SECRET"].strip()
ONLY = (os.environ.get("ONLY_HANDLE") or "").strip().lstrip("@").lower()
KIND = os.environ.get("SCAN_KIND") or "manual"
VN = timezone(timedelta(hours=7))
LATEST, FIRST_TIME = 50, 120
FAST = bool(os.environ.get("ROBOT_FAST"))
S = requests.Session()
S.headers.update({"apikey": KEY, "Content-Type": "application/json"})
if not KEY.startswith("sb_"):
    S.headers["Authorization"] = "Bearer " + KEY


def api(method, path, body=None, prefer=None, params=None):
    h = {"Prefer": prefer} if prefer else {}
    r = S.request(method, URL + path, params=params, data=None if body is None else json.dumps(body), headers=h, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:300]}")
    return r.json() if r.text else None


def get_all(path, params):
    out, start = [], 0
    while True:
        r = S.get(URL + path, params=params, headers={"Range": f"{start}-{start+999}"}, timeout=60)
        if r.status_code >= 300:
            raise RuntimeError(f"GET {path}: {r.status_code} {r.text[:300]}")
        rows = r.json()
        out += rows
        if len(rows) < 1000:
            return out
        start += 1000


def fold(s):
    s = unicodedata.normalize("NFD", s or "")
    return "".join(c for c in s if unicodedata.category(c) != "Mn").replace("đ", "d").replace("Đ", "D").lower()


def vn_day(ts):
    return datetime.fromtimestamp(ts, VN).date() if ts else None


def fetch(handle, limit):
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": "in_playlist", "playlistend": limit,
            "socket_timeout": 30, "retries": 2, "extractor_retries": 2}
    with YoutubeDL(opts) as y:
        try:
            info = y.extract_info(f"https://www.tiktok.com/@{handle}", download=False)
        except Exception as ex:
            if "does not have any videos" in str(ex):
                return {"id": handle, "entries": []}, []
            raise
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")][:limit]
    return info, entries


def main():
    now = datetime.now(VN)
    # Lần quét lúc 0h–4h sáng tính cho ngày hôm trước, các lần quét khác (30 phút/lần) tính cho hôm nay.
    scan_day = (now - timedelta(days=1)).date() if now.hour < 4 else now.date()
    month_start = scan_day.replace(day=1)
    settings = {r["key"]: r["value"] for r in api("GET", "qn_setting", params={"select": "key,value"})}
    # Có thể nhập nhiều hashtag, cách nhau bằng dấu cách hoặc dấu phẩy.
    # Video có ít nhất 1 hashtag trong danh sách thì được tính.
    tags = ["#" + t.lstrip("#") for t in re.split(r"[\s,;]+", fold(str(settings.get("hashtag") or ""))) if t.strip("#")]
    tag = " ".join(tags)
    tag_only = bool(settings.get("hashtag_only")) and bool(tags)
    try:
        count_from = datetime.strptime(str(settings.get("count_from") or "2000-01-01"), "%Y-%m-%d").date()
    except ValueError:
        count_from = datetime(2000, 1, 1).date()

    pgs = get_all("qn_pg", {"select": "id,handle", "active": "eq.true", "handle": "not.is.null"})
    if ONLY:
        pgs = [p for p in pgs if p["handle"] == ONLY]
    channels = {c["handle"]: c for c in get_all("qn_channel", {"select": "*"})}
    scan = api("POST", "qn_scan", {"day": str(scan_day), "kind": KIND, "total": len(pgs)}, prefer="return=representation")[0]
    print(f"Ngày {scan_day} · {len(pgs)} kênh · hashtag {tag or '(không)'}" + (f" · chỉ tính video có hashtag từ {count_from}" if tag_only else ""), flush=True)

    ok = failed = new_videos_total = 0
    queue, retry = list(pgs), []
    for attempt in (1, 2):
        for pg in queue:
            h = pg["handle"]
            ch = channels.get(h) or {"handle": h, "scanned_once": False}
            first = not ch.get("scanned_once")
            try:
                info, entries = fetch(h, FIRST_TIME if first else LATEST)
                if info is None:
                    raise RuntimeError("Không đọc được video")
                ids = [e["id"] for e in entries]
                old = {}
                for i in range(0, len(ids), 80):
                    chunk = ids[i:i+80]
                    if chunk:
                        for r in api("GET", "qn_video", params={"select": "id,views,likes,has_hashtag,posted_at", "id": "in.(" + ",".join(chunk) + ")"}):
                            old[r["id"]] = r
                daily, rows, missing_stats = {}, [], 0
                for e in entries:
                    views, likes = e.get("view_count"), e.get("like_count")
                    if views is None:
                        missing_stats += 1
                        continue
                    likes = likes or 0
                    posted = vn_day(e.get("timestamp"))
                    prev = old.get(e["id"])
                    text = (e.get("title") or e.get("description") or "")[:500]
                    folded = fold(text)
                    has_tag = any(t in folded for t in tags)
                    counted = (has_tag or not tag_only) and posted is not None and posted >= count_from \
                        and not (first and posted < month_start)
                    # Video đã có trong hệ thống nhưng trước đây chưa được tính (ví dụ vừa đổi hashtag)
                    # thì tính như video mới: cộng toàn bộ view/like và số video.
                    counted_before = bool(prev) and (bool(prev.get("has_hashtag")) or not tag_only)
                    if counted and counted_before:
                        d = daily.setdefault(scan_day, [0, 0, 0])
                        d[0] += max(0, views - (prev["views"] or 0))
                        d[1] += max(0, likes - (prev["likes"] or 0))
                    elif counted:
                        key = posted if month_start <= posted <= scan_day else scan_day
                        d = daily.setdefault(key, [0, 0, 0])
                        d[0] += views
                        d[1] += likes
                        if posted >= month_start:
                            d[2] += 1
                            new_videos_total += 1
                    rows.append({"id": e["id"], "handle": h, "pg_id": pg["id"],
                                 "posted_at": datetime.fromtimestamp(e["timestamp"], timezone.utc).isoformat() if e.get("timestamp") else None,
                                 "title": text, "views": views, "likes": likes,
                                 "comments": e.get("comment_count") or 0, "shares": e.get("repost_count") or 0,
                                 "has_hashtag": has_tag,
                                 "updated_at": datetime.now(timezone.utc).isoformat()})
                if entries and missing_stats == len(entries):
                    raise RuntimeError("TikTok không trả số view của video")
                if rows:
                    api("POST", "qn_video?on_conflict=id", rows, prefer="resolution=merge-duplicates")
                if daily:
                    days = sorted(daily)
                    cur = {r["day"]: r for r in api("GET", "qn_pg_daily", params={"select": "*", "pg_id": f"eq.{pg['id']}", "day": f"gte.{days[0]}"})}
                    up = []
                    for k in days:
                        c = cur.get(str(k), {})
                        v = daily[k]
                        up.append({"pg_id": pg["id"], "day": str(k),
                                   "new_views": (c.get("new_views") or 0) + v[0],
                                   "new_likes": (c.get("new_likes") or 0) + v[1],
                                   "new_videos": (c.get("new_videos") or 0) + v[2]})
                    api("POST", "qn_pg_daily?on_conflict=pg_id,day", up, prefer="resolution=merge-duplicates")
                stamp = datetime.now(timezone.utc).isoformat()
                api("POST", "qn_channel?on_conflict=handle", [{"handle": h, "status": "ok", "error": None, "error_since": None,
                    "last_try": stamp, "last_ok": stamp, "scanned_once": True,
                    "followers": info.get("channel_follower_count"), "video_count": len(entries)}], prefer="resolution=merge-duplicates")
                ok += 1
                print(f"OK  @{h}: {len(entries)} video" + (f", {missing_stats} thiếu số liệu" if missing_stats else ""), flush=True)
            except Exception as ex:
                msg = str(ex).replace("\n", " ")[:400]
                if attempt == 1:
                    retry.append(pg)
                    print(f"LỖI @{h} (thử lại sau): {msg}", flush=True)
                else:
                    failed += 1
                    stamp = datetime.now(timezone.utc).isoformat()
                    api("POST", "qn_channel?on_conflict=handle", [{"handle": h, "status": "error", "error": msg,
                        "error_since": ch.get("error_since") or stamp, "last_try": stamp,
                        "scanned_once": bool(ch.get("scanned_once"))}], prefer="resolution=merge-duplicates")
                    print(f"LỖI @{h}: {msg}", flush=True)
            time.sleep(0 if FAST else random.uniform(2.0, 4.5))
        if not retry or attempt == 2:
            break
        print(f"Chờ 3 phút rồi quét lại {len(retry)} kênh lỗi…", flush=True)
        time.sleep(0 if FAST else 180)
        queue, retry = retry, []

    api("PATCH", f"qn_scan?id=eq.{scan['id']}", {"finished_at": datetime.now(timezone.utc).isoformat(),
        "ok": ok, "failed": failed, "new_videos": new_videos_total})
    print(f"Xong: {ok} OK, {failed} lỗi, {new_videos_total} video mới", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
