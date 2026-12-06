#!/usr/bin/env python3
"""inkgrind-15 并发双请求：清洗未完成时同时请求切换色相。

用法：
    python3 race_ig_f15_wash_duel.py [base_url]

默认 base_url 取环境变量 INKGRIND_BASE_URL，否则 http://127.0.0.1:13511。
脚本用同一登录会话同时发出两路切换请求，并校验：
  1. 未清洗：两路都不得成功（期望 422/409，禁止 2xx）；
  2. 正式色相切换行零增，分散釜当前色相仍停在上一色「紫罗兰」；
  3. 清洗戳齐后并发升正：只允许一路成功，正式行恰好一条。
任一断言失败则以退出码 1 结束，便于 CI 直接接线。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

KETTLE = 3
RESIDUE = "紫罗兰"
NEXT_HUE = "品红"
USERNAME = "mixer01"
PASSWORD = "mixer01"


class ApiClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"detail": raw}

    def get(self, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, {"detail": exc.read().decode("utf-8")}


def login(base_url: str) -> str:
    payload = json.dumps({"username": USERNAME, "password": PASSWORD}).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/auth/login",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body["token"]


def fire_concurrent(api: ApiClient, path: str, payload: dict) -> list[tuple[int, dict]]:
    barrier = threading.Barrier(2)

    def one() -> tuple[int, dict]:
        barrier.wait()
        return api.post(path, payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lambda _: one(), range(2)))


def main(base_url: str) -> int:
    failures: list[str] = []
    token = login(base_url)
    api = ApiClient(base_url, token)

    before = api.get(f"/api/kettles/{KETTLE}")[1]["kettle"]
    print(f"[前置] 试磨釜丙 current_hue={before.get('current_hue')} wash_complete={before.get('wash_complete')}")

    print("[场景一] 未清洗，两路并发正式切换色相 ...")
    duel = fire_concurrent(
        api,
        "/api/wash/switch-hue",
        {"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    codes = sorted(code for code, _ in duel)
    print(f"  响应码: {codes}")
    if any(200 <= code < 300 for code, _ in duel):
        failures.append("未清洗时存在一路切换成功（2xx），清洗闸失效")

    print("[场景二] 未清洗，两路并发影子意向 ...")
    intent_duel = fire_concurrent(
        api,
        "/api/wash/intent",
        {"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    print(f"  响应码: {sorted(code for code, _ in intent_duel)}")

    status, switches = api.get(f"/api/wash/switches/{KETTLE}")
    records = switches.get("records", []) if status == 200 else []
    print(f"[校验] 正式色相切换行数={len(records)}（期望 0）")
    if records:
        failures.append("未清洗却产生了正式色相切换行")

    kettle = api.get(f"/api/kettles/{KETTLE}")[1]["kettle"]
    print(f"[校验] 当前色相={kettle.get('current_hue')} grind_enabled={kettle.get('grind_enabled')}")
    if kettle.get("current_hue") != RESIDUE:
        failures.append(f"当前色相被提前改为 {kettle.get('current_hue')}，紫痕未留在釜上")
    if kettle.get("grind_enabled") is not False:
        failures.append("未清洗时开磨按钮未保持灰态")

    print("[场景三] 戳齐后两路并发升正 ...")
    api.post("/api/wash/start", {"kettle_no": KETTLE, "target_hue": NEXT_HUE})
    api.post("/api/wash/complete", {"kettle_no": KETTLE, "passed": True})
    promo = fire_concurrent(
        api,
        "/api/wash/promote",
        {"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    promo_codes = sorted(code for code, _ in promo)
    print(f"  响应码: {promo_codes}（期望 [200, 409]）")
    if promo_codes != [200, 409]:
        failures.append("并发升正未做到只允许一路成功")

    _, switches_after = api.get(f"/api/wash/switches/{KETTLE}")
    rows_after = switches_after.get("records", [])
    print(f"[校验] 升正后正式行数={len(rows_after)}（期望 1）")
    if len(rows_after) != 1:
        failures.append("正式色相切换行数量异常")

    if failures:
        print("\nRACE 判定：失败")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("\nRACE 判定：通过——清洗没完，下一色相没有开成。")
    return 0


if __name__ == "__main__":
    import shutil
    import subprocess
    import tempfile
    import time
    from pathlib import Path

    args = sys.argv[1:]
    spawn = "--spawn" in args
    args = [a for a in args if a != "--spawn"]
    url = args[0] if args else os.environ.get("INKGRIND_BASE_URL", "http://127.0.0.1:13511")

    proc = None
    tmp_dir = None
    if spawn:
        repo_root = Path(__file__).resolve().parent
        tmp_dir = tempfile.mkdtemp(prefix="ig15_duel_")
        db_path = os.path.join(tmp_dir, "duel.sqlite3")
        port = int(os.environ.get("INKGRIND_DUEL_PORT", "13599"))
        env = dict(os.environ, INKGRIND_DB=db_path)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "backend.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=repo_root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url + "/api/health", timeout=1):
                    break
            except OSError:
                time.sleep(0.3)
        else:
            proc.kill()
            shutil.rmtree(tmp_dir, ignore_errors=True)
            print("一次性服务启动超时", file=sys.stderr)
            sys.exit(2)

    try:
        code = main(url)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    sys.exit(code)
