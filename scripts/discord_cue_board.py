#!/usr/bin/env python3
"""Discord 展示步驟板：把展示的每一步貼到一個 Discord 頻道，每則訊息下面有 ▶️。
有人按 ▶️（或在頻道打那一步的按鍵，例如 3）就讓 Jarvis 直接執行那一步 —— 和 /cue 頁按鍵完全相同。
語音辨識失敗時的備援，同時也是一份步驟說明書。

只用 Python 標準函式庫；獨立程序，不改 Jarvis 本體。Jarvis（chat 服務）要先在跑。

  python3 scripts/discord_cue_board.py            # 貼出步驟（已貼過就沿用）並開始監聽
  python3 scripts/discord_cue_board.py --repost   # 重新貼一份
  python3 scripts/discord_cue_board.py --check    # 只檢查金鑰、頻道、Jarvis 連線，不貼文

設定（環境變數，或寫在金鑰檔裡）：
  DISCORD_BOT_TOKEN        機器人金鑰（金鑰檔：PROJECT_A_ENV_FILE，否則 <專案>/../.env、<專案>/.env）
  DISCORD_CUE_CHANNEL_ID   步驟板頻道 ID；沒設就試著在 DISCORD_CHANNEL_ID 的伺服器新建頻道，
                           沒有權限就改在該頻道開討論串，再不行就直接貼在 DISCORD_CHANNEL_ID
  PROJECT_A_CHAT_URL       Jarvis 位址（預設 http://localhost:$PROJECT_A_CHAT_PORT，8767）
  PROJECT_A_BOARD_SET      台詞版本（空白 = 14 句版；showcase = 展示版）
  PROJECT_A_BOARD_SPEAK    0 = 不要念出回覆（預設 1）
本程式從不印出金鑰。
"""
import argparse
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

API = "https://discord.com/api/v10"
PLAY, DONE, FAIL = "▶️", "✅", "⚠️"
REPO = Path(__file__).resolve().parent.parent
CONTROLS = [  # extra buttons below the script lines
    dict(key="ESC", label="⏸ 暫停手臂（等同說「停」）", control="stop"),
    dict(key="C", label="▶ 手臂繼續（等同說「繼續」）", control="resume"),
    dict(key="A", label="✅ 手動覆寫：同意目前的借用請求（Discord 物主沒反應時）", control="approve"),
    dict(key="D", label="❌ 手動覆寫：拒絕目前的借用請求", control="deny"),
]
WORDS = {"停": "ESC", "暫停": "ESC", "STOP": "ESC", "繼續": "C", "继续": "C", "同意": "A", "拒絕": "D"}


def log(text):
    print(time.strftime("%H:%M:%S ") + text, flush=True)


def load_env():
    """Environment first, then the key files (never printed)."""
    values = {}
    files = [os.getenv("PROJECT_A_ENV_FILE", ""), str(Path.home() / ".config/jarvis_lab/keys.env"),
             str(REPO.parent / ".env"), str(REPO / ".env")]
    for name in files:
        path = Path(name) if name else None
        if not path or not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    for key in ("DISCORD_BOT_TOKEN", "DISCORD_CUE_CHANNEL_ID", "DISCORD_CHANNEL_ID"):
        if os.getenv(key):
            values[key] = os.environ[key].strip()
    return values


class Discord:
    def __init__(self, token):
        self.token = token

    def call(self, method, path, body=None):
        for attempt in range(6):
            request = Request(API + path, method=method,
                              data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Bot " + self.token, "Content-Type": "application/json",
                                       "User-Agent": "DiscordBot (https://example.invalid/workbench, 1.0)"})
            try:
                with urlopen(request, timeout=10) as response:
                    raw = response.read()
                return json.loads(raw) if raw else None
            except HTTPError as error:
                if error.code == 429 and attempt < 5:  # rate limited: wait as told
                    try:
                        wait = float(json.loads(error.read() or b"{}").get("retry_after", 1.0))
                    except (ValueError, TypeError):
                        wait = 1.0
                    time.sleep(min(10.0, wait + 0.2))
                    continue
                raise
            except (URLError, OSError):
                if attempt >= 2:
                    raise
                time.sleep(0.6 * (attempt + 1))


class Jarvis:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.sid = ""

    def api(self, path, body=None, timeout=20):
        request = Request(self.base + path, method="GET" if body is None else "POST",
                          data=None if body is None else json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read() or b"{}")
        except HTTPError as error:
            try:
                detail = json.loads(error.read() or b"{}").get("error", "")
            except ValueError:
                detail = ""
            raise RuntimeError(detail or f"Jarvis 回應 {error.code}") from None

    def session(self):
        """The session the dashboards follow (the live voice session if any), else one of our own."""
        active = self.api("/api/active-session")
        if active.get("session_id"):
            self.sid = active["session_id"]
        elif not self.sid:
            self.sid = self.api("/api/session", {"user_id": ""})["session_id"]
        return self.sid, bool(active.get("voice_active"))

    def busy(self, sid):
        try:
            return bool(self.api("/api/state?session_id=" + sid).get("busy"))
        except RuntimeError:
            return False

    def say(self, cue, speak=True):
        if cue.get("scatter"):
            self.api("/api/demo/twin-scatter", {"scatter": cue["scatter"]})
        if cue.get("drop"):
            self.api("/api/demo/twin-drop", {"drop": cue["drop"], "only_if_missing": True})
        sid, voice = self.session()
        body = dict(session_id=sid, text=cue["say"], think=False, speaker=cue.get("speaker"), location="",
                    speak=bool(speak))
        try:
            self.api("/api/chat", body)
            return "已送出"
        except RuntimeError as error:
            if "語音對話進行中" not in str(error):
                raise
        # The microphone conversation is on: mute it, send this line, give the microphone back afterwards.
        self.api("/api/voice", dict(session_id=sid, action="mute"))
        time.sleep(0.6)
        self.api("/api/chat", body)

        def unmute():
            time.sleep(1.5)
            deadline = time.time() + 120
            while time.time() < deadline and self.busy(sid):
                time.sleep(0.5)
            try:
                self.api("/api/voice", dict(session_id=sid, action="unmute"))
            except RuntimeError:
                pass
        threading.Thread(target=unmute, daemon=True).start()
        return "已送出（麥克風暫時靜音，說完自動恢復）"

    def pending(self):
        requests = (self.api("/api/coordinator").get("requests") or [])
        return [item for item in requests if item.get("state") == "pending"]

    def fire(self, cue, speak=True):
        kind = cue.get("type")
        if cue.get("control") in ("stop", "resume"):
            sid, _ = self.session()
            self.api("/api/arm-control", dict(session_id=sid, command=cue["control"]))
            return "手臂已暫停" if cue["control"] == "stop" else "手臂繼續"
        if cue.get("control") in ("approve", "deny") or kind == "owner_reply":
            decision = cue.get("control") or cue.get("decision", "approve")
            waiting = self.pending()
            if len(waiting) != 1:
                raise RuntimeError("現在沒有（或不只一個）等待中的借用請求")
            self.api("/api/coordinator/override", dict(request_id=waiting[0]["id"], decision=decision, confirm=True))
            return "已代為" + ("同意" if decision == "approve" else "拒絕")
        if kind == "say":
            return self.say(cue, speak)
        if kind == "arm":
            sid, _ = self.session()
            self.api("/api/arm-control", dict(session_id=sid, command=cue["command"]))
            return "手臂指令已送出"
        if kind == "presence":
            self.api("/api/coordinator/presence", dict(user_id=cue["speaker"], away=cue["away"]))
            return "在場狀態已更新"
        if kind == "twin_drop":
            self.api("/api/demo/twin-drop", {"drop": cue["drop"], "only_if_missing": True})
            return "3D 桌面已放上物品"
        if kind == "twin_scatter":
            self.api("/api/demo/twin-scatter", {"scatter": cue["scatter"]})
            return "3D 桌面已移動物品"
        raise RuntimeError("不認得的步驟類型：" + str(kind))


def board_items(cues):
    """Every button on the board, in order: headings (no button), script lines, fallbacks, controls."""
    items = [dict(heading="📋 **" + cues.get("title", "Jarvis 展示步驟")[:150] + "**\n"
                  "每一步下面有 ▶️：按下去 = 讓 Jarvis 直接執行那一步（語音沒聽懂時用）。\n"
                  "同一步要再按一次：先取消 ▶️ 再點一次；或直接在這個頻道打那一步的按鍵（例如 `3`）。\n"
                  "執行成功機器人會加 ✅，失敗會加 ⚠️ 並回覆原因。")]
    number = 0
    for act in cues.get("acts", []):
        items.append(dict(heading="━━━━━━━━━━\n**" + act.get("name", "") + "**"))
        for cue in act.get("cues", []):
            number += 1
            items.append(dict(cue=cue, number=number))
    if cues.get("fallbacks"):
        items.append(dict(heading="━━━━━━━━━━\n**備援**"))
        for cue in cues["fallbacks"]:
            items.append(dict(cue=cue, number=0))
    items.append(dict(heading="━━━━━━━━━━\n**手臂與借用控制**"))
    for control in CONTROLS:
        items.append(dict(cue=dict(control), number=0))
    return items


def render(item, speakers):
    if "heading" in item:
        return item["heading"]
    cue = item["cue"]
    if cue.get("control"):
        return f"`{cue['key']}`　{cue['label']}"
    who = speakers.get(cue.get("speaker", ""), cue.get("speaker_name", ""))
    head = (f"**第 {item['number']} 句**" if item["number"] else "**備援**") + f"　`{cue.get('key', '')}`　{cue.get('label', '')}"
    lines = [head]
    if cue.get("say"):
        lines.append(f"🗣 {who}：「Jarvis，{cue['say']}」")
    if cue.get("expect"):
        lines.append("👀 預期：" + cue["expect"][:300])
    if cue.get("note"):
        lines.append("📝 " + cue["note"][:300])
    return "\n".join(lines)[:1900]


def signature(items, speakers):
    return hashlib.sha256("\x00".join(render(item, speakers) for item in items).encode()).hexdigest()[:16]


def find_channel(discord, env):
    """Returns (channel_id, how). Tries: given id → new channel → thread → the existing channel."""
    if env.get("DISCORD_CUE_CHANNEL_ID"):
        return env["DISCORD_CUE_CHANNEL_ID"], "指定的頻道"
    base = env.get("DISCORD_CHANNEL_ID", "")
    if not base:
        raise SystemExit("沒有頻道：請設 DISCORD_CUE_CHANNEL_ID（在 Discord 對頻道按右鍵 → 複製頻道 ID）")
    guild = (discord.call("GET", f"/channels/{base}") or {}).get("guild_id")
    try:
        if guild:
            for channel in discord.call("GET", f"/guilds/{guild}/channels") or []:
                if channel.get("name") == "jarvis-demo-steps" and channel.get("type") == 0:
                    return channel["id"], "已有的 #jarvis-demo-steps"
            created = discord.call("POST", f"/guilds/{guild}/channels", {"name": "jarvis-demo-steps", "type": 0})
            return created["id"], "新建的 #jarvis-demo-steps"
    except HTTPError as error:
        log(f"不能新建頻道（Discord 回應 {error.code}：機器人沒有「管理頻道」權限），改試討論串")
    try:
        if guild:  # reuse the thread from an earlier run
            for thread in (discord.call("GET", f"/guilds/{guild}/threads/active") or {}).get("threads", []):
                if thread.get("name") == "jarvis-demo-steps" and str(thread.get("parent_id")) == str(base):
                    return thread["id"], "已有的討論串 jarvis-demo-steps"
    except (HTTPError, URLError, OSError):
        pass
    try:
        thread = discord.call("POST", f"/channels/{base}/threads",
                              {"name": "jarvis-demo-steps", "type": 11, "auto_archive_duration": 1440})
        return thread["id"], "原頻道裡新開的討論串 jarvis-demo-steps"
    except HTTPError as error:
        log(f"不能開討論串（Discord 回應 {error.code}），直接貼在原本的通知頻道")
    return base, "原本的通知頻道"


def post_board(discord, channel, items, speakers):
    posted = {}
    for index, item in enumerate(items):
        message = discord.call("POST", f"/channels/{channel}/messages",
                               {"content": render(item, speakers), "allowed_mentions": {"parse": []}})
        if "cue" in item:
            posted[message["id"]] = index
            time.sleep(0.35)
            discord.call("PUT", f"/channels/{channel}/messages/{message['id']}/reactions/{quote(PLAY)}/@me")
        time.sleep(0.9)  # 5 messages per 5 s per channel
    return posted


def react(discord, channel, message_id, emoji):
    try:
        discord.call("PUT", f"/channels/{channel}/messages/{message_id}/reactions/{quote(emoji)}/@me")
    except (HTTPError, URLError, OSError):
        pass


def main():
    parser = argparse.ArgumentParser(description="Discord 展示步驟板")
    parser.add_argument("--repost", action="store_true", help="重新貼一份步驟")
    parser.add_argument("--check", action="store_true", help="只檢查，不貼文")
    args = parser.parse_args()
    env = load_env()
    if not env.get("DISCORD_BOT_TOKEN"):
        raise SystemExit("找不到 DISCORD_BOT_TOKEN（金鑰檔或環境變數）；請到 /keys 頁填 Discord 機器人金鑰")
    discord = Discord(env["DISCORD_BOT_TOKEN"])
    jarvis = Jarvis(os.getenv("PROJECT_A_CHAT_URL") or "http://localhost:" + os.getenv("PROJECT_A_CHAT_PORT", "8767"))
    speak = os.getenv("PROJECT_A_BOARD_SPEAK", "1") != "0"
    cue_set = os.getenv("PROJECT_A_BOARD_SET", "").strip()
    me = discord.call("GET", "/users/@me")
    log("Discord 機器人：" + me.get("username", "?"))
    cues = jarvis.api("/api/cues" + ("?set=" + quote(cue_set) if cue_set else ""))
    if not cues.get("ok"):
        raise SystemExit("Jarvis 的台詞檔有錯：" + "；".join(cues.get("errors") or [])[:300])
    speakers = cues.get("speakers") or {}
    items = board_items(cues)
    log(f"Jarvis 連線正常，台詞 {sum(1 for item in items if 'cue' in item and item['number'])} 句")
    channel, how = find_channel(discord, env)
    log("步驟板位置：" + how)
    if args.check:
        log("檢查完成（沒有貼文）")
        return
    state_path = Path(os.getenv("PROJECT_A_BOARD_STATE") or Path.home() / ".config/jarvis_lab/discord_board.json")
    state = {}
    if state_path.is_file() and not args.repost:
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    sign = signature(items, speakers)
    if not args.repost and (state.get("channel") != channel or state.get("signature") != sign):
        # Another computer (or an earlier run) may already have posted this exact board: adopt it.
        wanted = {render(item, speakers).strip(): index for index, item in enumerate(items) if "cue" in item}
        try:
            found = {str(message["id"]): wanted[(message.get("content") or "").strip()]
                     for message in discord.call("GET", f"/channels/{channel}/messages?limit=100") or []
                     if (message.get("author") or {}).get("id") == me.get("id")
                     and (message.get("content") or "").strip() in wanted}
        except (HTTPError, URLError, OSError):
            found = {}
        if len(set(found.values())) == len(wanted):
            state = dict(channel=channel, signature=sign, messages=found)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state), encoding="utf-8")
            log("頻道裡已經有同一份步驟，直接沿用")
    if state.get("channel") != channel or state.get("signature") != sign or not state.get("messages"):
        log("貼出步驟（約 30–40 秒）…")
        state = dict(channel=channel, signature=sign, messages=post_board(discord, channel, items, speakers))
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        log("步驟已貼好")
    else:
        log("沿用上次貼的步驟")
    messages = {str(key): int(value) for key, value in state["messages"].items()}
    keys = {}
    for index, item in enumerate(items):
        if "cue" in item and item["cue"].get("key"):
            keys.setdefault(str(item["cue"]["key"]).upper(), index)
    counts, last_seen, first = {}, max(messages, key=int), True
    log("開始監聽：按 ▶️ 或在頻道打按鍵。Ctrl+C 結束。")

    def trigger(index, message_id, source):
        cue = items[index]["cue"]
        name = cue.get("label") or cue.get("say") or cue.get("key")
        try:
            result = jarvis.fire(cue, speak)
            log(f"執行（{source}）：{name} → {result}")
            react(discord, channel, message_id, DONE)
        except (RuntimeError, URLError, OSError, KeyError) as error:
            log(f"失敗（{source}）：{name} → {error}")
            react(discord, channel, message_id, FAIL)
            try:
                discord.call("POST", f"/channels/{channel}/messages",
                             {"content": f"{FAIL} 「{str(name)[:60]}」沒有執行：{str(error)[:200]}",
                              "allowed_mentions": {"parse": []}})
            except (HTTPError, URLError, OSError):
                pass

    while True:
        try:
            recent = discord.call("GET", f"/channels/{channel}/messages?limit=100") or []
        except (HTTPError, URLError, OSError) as error:
            log("讀不到頻道，稍後再試：" + str(error)[:120])
            time.sleep(5)
            continue
        fired = []
        for message in recent:
            mid = str(message.get("id"))
            if mid in messages:
                count = next((item.get("count", 0) for item in message.get("reactions") or []
                              if (item.get("emoji") or {}).get("name") == PLAY), 0)
                if not first and count > counts.get(mid, 1):
                    fired.append((messages[mid], mid, "按了 ▶️"))
                counts[mid] = count
            elif (int(mid) > int(last_seen) and not first
                  and (message.get("author") or {}).get("id") != me.get("id")):
                text = (message.get("content") or "").strip().upper()
                key = WORDS.get(text, text)
                if key in keys:
                    fired.append((keys[key], mid, "打了 " + text))
        if recent:
            last_seen = max([last_seen] + [str(message["id"]) for message in recent], key=int)
        first = False
        for index, mid, source in reversed(fired):  # oldest first
            trigger(index, mid, source)
        time.sleep(1.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
