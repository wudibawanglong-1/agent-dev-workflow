#!/usr/bin/env python3
"""Select and continue existing local Codex chats through the official queue API."""

import argparse
import collections
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time
import uuid


REAL_CODEX_HOME = Path.home() / ".codex"
CODEX_BINARY = Path(
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
    "CodexCLI.app/Contents/MacOS/codex"
)
READ_METHODS = {"thread/list", "thread/read", "thread/turns/list", "thread/queue/list", "project/list"}


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def thread_uuid(value):
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须使用所选聊天的 UUID，不能使用序号或模糊标题") from exc


class AppServer:
    def __init__(self):
        if not CODEX_BINARY.is_file():
            raise RuntimeError("未找到 Codex 桌面版自带的 CLI；请检查应用安装位置")
        # Aily uses a private CODEX_HOME. Always query the actual desktop history.
        env = {k: v for k, v in os.environ.items() if not k.startswith("AILY_")}
        env["CODEX_HOME"] = str(REAL_CODEX_HOME)
        self.process = subprocess.Popen(
            [str(CODEX_BINARY), "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=str(Path.home()),
        )
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = b""
        self.lines = collections.deque()
        self.next_id = 0

    def __enter__(self):
        try:
            self.request("initialize", {
                "clientInfo": {"name": "aily-codex-reuse", "version": "1.0.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.write({"jsonrpc": "2.0", "method": "initialized"})
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.selector.close()
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def write(self, value):
        self.process.stdin.write((json.dumps(value) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method, params):
        # Never start, fork, resume, or execute a turn in this separate process.
        if method not in READ_METHODS | {"initialize", "thread/queue/add"}:
            raise RuntimeError("禁止的 App Server 操作：" + method)
        self.next_id += 1
        request_id = self.next_id
        self.write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + 30
        while True:
            while self.lines:
                response = json.loads(self.lines.popleft())
                if response.get("id") != request_id:
                    continue
                if "error" in response:
                    raise RuntimeError(response["error"].get("message", "App Server 请求失败"))
                return response["result"]
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise TimeoutError(method + " 超时；发送结果可能未知，请核对队列，禁止自动重发")
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError("Codex App Server 已退出；禁止自动新建聊天或重发")
            parts = (self.buffer + chunk).split(b"\n")
            self.buffer = parts.pop()
            self.lines.extend(line for line in parts if line.strip())


def metadata(thread):
    return {
        "id": thread["id"],
        "title": thread.get("name") or "（未命名聊天）",
        "cwd": thread.get("cwd"),
        "updatedAt": thread.get("updatedAt"),
        "link": "codex://threads/" + thread["id"],
    }


def chat_selection(server, threads, next_cursor):
    projects = []
    cursor = None
    while True:
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = server.request("project/list", params)
        projects.extend(page["data"])
        cursor = page.get("nextCursor")
        if not cursor:
            break
    by_id = {p["id"]: p for p in projects}
    groups = {}
    for thread in threads:
        project = by_id.get(thread.get("projectId"))
        if project is None and thread.get("cwd"):
            cwd = Path(thread["cwd"])
            matches = [(len(Path(root["path"]).parts), p)
                       for p in projects for root in p["roots"]
                       if cwd.is_relative_to(Path(root["path"]))]
            if matches:
                project = max(matches, key=lambda match: match[0])[1]
        project_id = project["id"] if project else None
        group = groups.setdefault(project_id, {
            "projectId": project_id,
            "projectName": project["name"] if project else "其他聊天",
            "threads": [],
        })
        group["threads"].append(metadata(thread))

    def label(value):
        # Titles remain data even if they contain Markdown or line breaks.
        return re.sub(r"([\\`*_\[\]<>#])", r"\\\1", " ".join(value.split()))

    ordered = [g for g in groups.values() if g["projectId"] is not None]
    ordered += [g for g in groups.values() if g["projectId"] is None]
    numbered = []
    blocks = ["选择要继续的聊天，回复编号即可。"]
    for group in ordered:
        lines = ["**" + label(group["projectName"]) + "**"]
        for thread in group["threads"]:
            thread["number"] = len(numbered) + 1
            numbered.append(thread)
            lines.append(str(thread["number"]) + " · " + label(thread["title"]))
        blocks.append("\n".join(lines))
    if not numbered:
        blocks = ["暂无匹配的聊天，可以换关键词搜索。"]
    if next_cursor:
        blocks.append("还有更多，回复「更多」或「搜索 关键词」。")
    return {"threads": numbered, "groups": ordered,
            "displayMarkdown": "\n\n".join(blocks),
            "nextCursor": next_cursor, "selectionRequired": True}


def get_thread(server, thread_id):
    thread = server.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
    if thread["id"] != thread_id:
        raise RuntimeError("返回的聊天 ID 与用户选择不一致，已停止")
    if thread.get("archived"):
        raise RuntimeError("所选聊天已归档，请用户重新选择")
    return thread


def wake(thread_id):
    # This URL tells the desktop app to consume its existing thread's queue.
    subprocess.run(
        ["/usr/bin/open", "-g", "-b", "com.openai.codex", "codex://threads/wake/" + thread_id],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
    )


def run(server, args):
    if args.command == "list":
        params = {"limit": args.limit, "sortKey": "updated_at", "archived": False,
                  "sourceKinds": [], "modelProviders": [], "currentAccountOnly": True}
        if args.cursor:
            params["cursor"] = args.cursor
        if args.search:
            params["searchTerm"] = args.search
        result = server.request("thread/list", params)
        # No previews: old user prompts may contain credentials or cookies.
        emit(chat_selection(server, result["data"], result.get("nextCursor")))
        return

    thread = get_thread(server, args.thread)
    if args.command == "check":
        queue = server.request("thread/queue/list", {"threadId": args.thread, "limit": 100})
        emit({"thread": metadata(thread), "queueApiAvailable": True,
              "queuedMessages": [{"id": q["id"], "clientUserMessageId": q["clientUserMessageId"]}
                                 for q in queue["data"]], "nextCursor": queue.get("nextCursor")})
    elif args.command == "read":
        params = {"threadId": args.thread, "limit": args.limit, "itemsView": "full"}
        if args.cursor:
            params["cursor"] = args.cursor
        result = server.request("thread/turns/list", params)
        turns = []
        for turn in result["data"]:
            messages = []
            for item in turn["items"]:
                if item["type"] == "userMessage":
                    messages.append({"type": "userMessage", "clientId": item.get("clientId"),
                                     "text": "\n".join(c.get("text", "") for c in item["content"]
                                                       if c.get("type") == "text")[:args.max_chars]})
                elif item["type"] == "agentMessage":
                    messages.append({"type": "agentMessage", "phase": item.get("phase"),
                                     "text": item["text"][:args.max_chars]})
            turns.append({"id": turn["id"], "status": turn["status"],
                          "startedAt": turn.get("startedAt"), "messages": messages,
                          "error": turn.get("error")})
        emit({"thread": metadata(thread), "turns": turns, "nextCursor": result.get("nextCursor")})
    elif args.command == "send":
        if args.thread == os.environ.get("CODEX_THREAD_ID"):
            raise RuntimeError("不能向当前控制聊天派发自身任务，请用户选择另一个已有聊天")
        prompt = sys.stdin.read()
        if not prompt.strip():
            raise RuntimeError("任务正文为空，未发送")
        # A stable ID lets callers reconcile an uncertain submission without resending.
        emit({"event": "submitting", "threadId": args.thread, "clientUserMessageId": args.message_id})
        result = server.request("thread/queue/add", {
            "threadId": args.thread, "clientUserMessageId": args.message_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
        })
        receipt = result["queuedSubmission"]
        emit({"event": "queued", "threadId": args.thread, "queueId": receipt["id"],
              "clientUserMessageId": receipt["clientUserMessageId"]})
        try:
            wake(args.thread)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("消息已入队，但桌面唤醒失败；仅重试 wake，禁止重新 send") from exc
        emit({"event": "wake_requested", "threadId": args.thread,
              "note": "唤醒请求已提交，尚不能据此判定任务已开始或完成；请用 read/check 核实"})
    elif args.command == "wake":
        wake(args.thread)
        emit({"event": "wake_requested", "threadId": args.thread})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="列出已有聊天，不执行任务")
    listing.add_argument("--limit", type=int, choices=range(1, 101), default=20)
    listing.add_argument("--cursor")
    listing.add_argument("--search")
    for name in ("check", "read", "send", "wake"):
        command = sub.add_parser(name)
        command.add_argument("thread", type=thread_uuid)
        if name in ("send", "wake"):
            command.add_argument("--selected", action="store_true", required=True,
                                 help="仅在用户已从本次列表明确选择目标聊天后使用")
        if name == "send":
            command.add_argument("--prompt-stdin", action="store_true", required=True)
            command.add_argument("--message-id", type=thread_uuid, required=True)
        if name == "read":
            command.add_argument("--limit", type=int, choices=range(1, 21), default=3)
            command.add_argument("--cursor")
            command.add_argument("--max-chars", type=int, choices=range(1, 20001), default=4000)
    args = parser.parse_args()
    try:
        with AppServer() as server:
            run(server, args)
    except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as exc:
        emit({"error": str(exc), "automaticNewChat": False})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
