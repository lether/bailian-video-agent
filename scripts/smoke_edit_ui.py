"""剪辑工作台 REST 实测：重排/剪切/叠化/字幕/BGM → 合成 → 抽帧目检烧录字幕。"""
import asyncio
import json
import sys
import urllib.request
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PID = "80c791acf59a46ee9a5c577ab1f69837"
SB = "59895ea3cc7a4d708557842eca423990"
BGM = "db4d563274c54c76b16f3139f14d7566"
BASE = "http://127.0.0.1:8765"


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=120))
    except urllib.error.HTTPError as e:
        return {"_status": e.code, **json.load(e)}


plan = post(f"/api/projects/{PID}/edit-plan", {
    "storyboard_id": SB, "order": [1, 0],
    "trims": [{"shot_idx": 1, "in_sec": 0.5, "out_sec": 3.0}],
    "seams": [{"after_idx": 0, "transition": "xfade", "fade_sec": 0.5}],
    "subtitles": [{"start_sec": 0, "end_sec": 2.5, "text": "你好，世界"},
                  {"start_sec": 3, "end_sec": 5, "text": "片尾字幕"}],
    "bgm_asset_id": BGM})
print("plan:", plan)
r = post(f"/api/edit-plans/{plan['edit_plan_id']}/compose", {"force": False})
if r.get("_status") == 409:
    print("gate 409 blocked:", r["detail"].get("blocked_shots"))
    r = post(f"/api/edit-plans/{plan['edit_plan_id']}/compose", {"force": True})
print("compose:", json.dumps(r, ensure_ascii=False)[:500])
assert "asset_id" in r, r

from backend.media import ffmpeg


async def frames():
    info = await ffmpeg.probe_info(r["path"])
    print("info:", info)
    await ffmpeg.run("-ss", "1.0", "-i", r["path"], "-frames:v", "1", "-q:v", "2",
                     "/tmp/sub_frame_1s.jpg")
    await ffmpeg.run("-ss", "4.0", "-i", r["path"], "-frames:v", "1", "-q:v", "2",
                     "/tmp/sub_frame_4s.jpg")
    print("frames ok")


asyncio.run(frames())