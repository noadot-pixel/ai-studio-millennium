"""운영 봇이 돌리는 publisher - 서버 안의 기록(studio_events)을 디스코드 채널에 보여 준다.

디스코드는 보는 창이다. 이 모듈은 기록을 읽기만 하고, 작업 자체에는 관여하지 않는다.
예외는 승인 버튼 하나: 서버 주인이 누른 결정만 approvals 표에 기록한다.

하는 일
- 이벤트 중계: 3초마다 커서 이후 이벤트를 읽어 라우팅 표대로 채널에 보낸다.
  디스코드가 일시적으로 실패하면 커서를 옮기지 않고 다음 주기에 다시 보낸다.
- 작업 카드: 카드 하나 = #작업-카드 포럼 글 하나, 상태는 포럼 태그.
- 이상 징후: 같은 지문의 오류는 새 글 대신 기존 메시지의 횟수·마지막 시각만 고친다.
- 승인: 버튼 메시지. 서버 주인만 누를 수 있고, 결정은 #감사-로그에도 남는다.
- 대시보드: 60초마다 고정 메시지 하나를 다시 그린다(서비스 상태는 systemctl로 직접 확인).
- 서비스 감시: 상태가 바뀔 때만 service.state 이벤트를 남긴다.
"""
import asyncio
import datetime
import glob
import io
import json
import logging
import os
import re
import subprocess
import time

import discord

import discord_layout
import shared_state
import studio_config
import studio_events as ev

HERE = os.path.dirname(os.path.abspath(__file__))
LAYOUT_MAP = os.path.join(HERE, "runtime", "discord_layout.json")
CURSOR = "discord"
POLL_SECONDS = 3
DASHBOARD_SECONDS = 60
MAX_LINE = 1800
NOTIFY_REPEATS_AT = {10, 100, 1000}

# 대시보드에 상태를 보여 주고, 바뀌면 이벤트를 남길 서비스(systemd --user)
# {systemd 유닛: 표시 이름} - 역할 봇 4개 + studio.json의 extra_services
WATCHED_SERVICES = {studio_config.service(r): studio_config.name(r) for r in studio_config.active_roles()}
WATCHED_SERVICES.update(studio_config.load().get("extra_services") or {})
OPS = studio_config.name("ops")

SEV_MARK = {"info": "", "notice": "🔔 ", "warn": "⚠️ ", "error": "🛑 ", "action": "🙋 "}
# card 이벤트 data.state -> 포럼 태그 이름(discord_layout.CARD_TAGS)
CARD_STATES = {"queued": "대기", "running": "진행", "check_failed": "검사 실패",
               "review": "리뷰", "done": "완료", "blocked": "막힘"}

log = logging.getLogger("studio_publisher")


# ---- 순수 함수 (테스트 대상) ----

def hhmm(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M")


def format_line(e):
    """이벤트 한 줄. 긴 본문은 잘라 내고 나머지는 첨부 파일로 보낸다(attachment_text)."""
    parts = [f"`{hhmm(e['ts'])}`", SEV_MARK.get(e["severity"], "") + f"**{e['source']}**"]
    if e.get("project"):
        parts.append(e["project"])
    if e.get("ref"):
        parts.append(f"`{e['ref']}`")
    text = e["text"]
    first = text.splitlines()[0] if text else ""
    line = " · ".join(parts) + " — " + first
    if len(line) > MAX_LINE:
        line = line[:MAX_LINE] + "…"
    return line


def attachment_text(e):
    """첨부로 붙일 긴 내용(여러 줄 본문, traceback, 명시적 attachment). 없으면 None."""
    data = json.loads(e["data"]) if e.get("data") else {}
    chunks = []
    if e["text"] and ("\n" in e["text"] or len(e["text"]) > 300):
        chunks.append(e["text"])
    for k in ("attachment", "traceback", "output"):
        if data.get(k):
            chunks.append(str(data[k]))
    return "\n\n".join(chunks) or None


def anomaly_text(e, count, first_ts):
    base = format_line(e)
    if count <= 1:
        return base
    return f"{base}\n× **{count}회** (처음 {hhmm(first_ts)}, 마지막 {hhmm(e['ts'])})"


def card_thread_name(e):
    data = json.loads(e["data"]) if e.get("data") else {}
    title = data.get("title") or e["text"].splitlines()[0]
    return f"{e['ref']} {title}"[:100]


def render_dashboard(services, conn, now=None):
    """대시보드 본문. services: {표시이름: 'active'|...}"""
    now = now or time.time()
    lines = [f"**스튜디오 현황** · 갱신 {datetime.datetime.fromtimestamp(now).strftime('%m-%d %H:%M')}", ""]
    lines.append("**서비스**")
    lines.append("  ".join(f"{'🟢' if st == 'active' else '🔴'} {name}" for name, st in services.items()))

    # 작업 카드: 카드별 마지막 상태를 프로젝트별로 센다
    rows = conn.execute(
        "SELECT project, ref, data FROM events WHERE kind LIKE 'card.%' AND ref IS NOT NULL ORDER BY id"
    ).fetchall()
    latest = {}
    for r in rows:
        st = (json.loads(r["data"]) if r["data"] else {}).get("state")
        if st:
            latest[(r["project"] or "-", r["ref"])] = st
    lines.append("")
    lines.append("**작업 카드**")
    if not latest:
        lines.append("아직 없음")
    else:
        by_proj = {}
        for (proj, _), st in latest.items():
            by_proj.setdefault(proj, {}).setdefault(st, 0)
            by_proj[proj][st] += 1
        for proj, counts in sorted(by_proj.items()):
            total = sum(counts.values())
            done = counts.get("done", 0)
            rest = ", ".join(f"{CARD_STATES.get(k, k)} {v}" for k, v in counts.items() if k != "done")
            lines.append(f"{proj}: 완료 {done}/{total}" + (f" ({rest})" if rest else ""))

    pending = conn.execute("SELECT COUNT(*) FROM approvals WHERE status = 'pending'").fetchone()[0]
    day = now - 86400
    anom = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT fingerprint) FROM events WHERE kind LIKE 'anomaly.%' AND ts > ?", (day,)
    ).fetchone()
    quota = conn.execute(
        "SELECT ref, text, ts FROM events WHERE kind LIKE 'quota.%' AND id IN "
        "(SELECT MAX(id) FROM events WHERE kind LIKE 'quota.%' GROUP BY ref)"
    ).fetchall()
    last_h = conn.execute(
        "SELECT text, ts FROM events WHERE kind LIKE 'harness.%' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    lines += ["", f"**승인 대기** {pending}건",
              f"**이상 징후 (24시간)** {anom[0]}건, 종류 {anom[1]}가지",
              "**구독 한도** " + ("; ".join(f"{q['ref']}: {q['text']}" for q in quota) if quota else "기록 없음"),
              "**마지막 하네스 기록** " + (f"`{hhmm(last_h['ts'])}` {last_h['text'][:120]}" if last_h else "없음")]
    return "\n".join(lines)


def service_states():
    out = {}
    for unit, name in WATCHED_SERVICES.items():
        try:
            r = subprocess.run(["systemctl", "--user", "is-active", unit],
                               capture_output=True, text=True, timeout=10)
            out[name] = r.stdout.strip() or "unknown"
        except Exception:
            out[name] = "unknown"
    return out


# ---- 디스코드 쪽 ----

class Publisher:
    def __init__(self, client, guild_id, db_path=None):
        self.client = client
        self.guild_id = guild_id
        self.db_path = db_path
        self.channels = {}
        self.last_services = None
        self.conducted_ids = discord_layout.channel_ids("conducted")
        self._state_mtimes = {}
        self._tasks = []

    def load_map(self):
        with open(LAYOUT_MAP, encoding="utf-8") as f:
            self.channels = {k: int(v) for k, v in json.load(f).items()}

    def start(self):
        if self._tasks:
            return  # on_ready가 재연결 때마다 다시 불려도 루프는 하나만
        self.load_map()
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._relay_loop()), loop.create_task(self._dashboard_loop())]

    async def channel(self, key):
        cid = self.channels.get(key)
        if not cid:
            return None
        return self.client.get_channel(cid) or await self.client.fetch_channel(cid)

    # -- 메시지 id 기억 --
    def _get_msg(self, key):
        conn = ev.connect(self.db_path)
        try:
            r = conn.execute("SELECT * FROM pub_messages WHERE key = ?", (key,)).fetchone()
            return dict(r) if r else None
        finally:
            conn.close()

    def _put_msg(self, key, channel_id, message_id, count=1, first_ts=None, last_ts=None):
        conn = ev.connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO pub_messages (key, channel_id, message_id, count, first_ts, last_ts)"
                    " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET channel_id=excluded.channel_id,"
                    " message_id=excluded.message_id, count=excluded.count, last_ts=excluded.last_ts",
                    (key, channel_id, message_id, count, first_ts, last_ts),
                )
        finally:
            conn.close()

    # -- 중계 루프 --
    async def _relay_loop(self):
        while True:
            try:
                await self.relay_once()
            except Exception:
                log.exception("publisher 중계 루프 오류")
            try:
                await self.refresh_state_pins()
            except Exception:
                log.exception("공유 상태 고정 메시지 갱신 오류")
            await asyncio.sleep(POLL_SECONDS)

    async def relay_once(self):
        for e in ev.fetch_after(CURSOR, limit=50, db_path=self.db_path):
            try:
                await self.publish(e)
            except discord.HTTPException as err:
                if isinstance(err, (discord.Forbidden, discord.NotFound)):
                    # 채널이 없거나 권한이 없으면 다시 해도 같다 - 건너뛰고 기록만
                    log.error(f"이벤트 {e['id']} 게시 불가({err.status}), 건너뜀: {err}")
                else:
                    return  # 일시적 실패: 커서를 옮기지 않고 다음 주기에 이 이벤트부터 다시
            ev.advance(CURSOR, e["id"], db_path=self.db_path)

    async def publish(self, e):
        posted = None
        self._repeat_count = 1
        for key in ev.routes_for(e["kind"], e["severity"]):
            if key == "notify":
                continue
            if key == "cards":
                posted = await self._publish_card(e)
            elif key == "anomalies":
                posted = await self._publish_anomaly(e)
            elif key == "approvals":
                posted = await self._publish_approval(e)
            else:
                posted = await self._send(key, format_line(e), attachment_text(e))
        # 같은 오류의 반복은 #알림을 도배하지 않게 처음, 10·100·1000번째에만 알린다
        if self._repeat_count > 1 and self._repeat_count not in NOTIFY_REPEATS_AT:
            return
        if "notify" in ev.routes_for(e["kind"], e["severity"]):
            line = format_line(e)
            if posted is not None:
                line += f"\n→ {posted.jump_url}"
            await self._send("notify", line)

    async def _send(self, key, content, attach=None, view=None):
        ch = await self.channel(key)
        if ch is None:
            return None
        kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
        if attach:
            kwargs["file"] = discord.File(io.BytesIO(attach.encode("utf-8")), filename="detail.txt")
        if view:
            kwargs["view"] = view
        return await ch.send(content, **kwargs)

    async def _publish_anomaly(self, e):
        fp = e.get("fingerprint")
        prev = self._get_msg(f"anomaly:{fp}") if fp else None
        if prev:
            count = prev["count"] + 1
            self._repeat_count = count
            try:
                ch = await self.channel("anomalies")
                msg = await ch.fetch_message(prev["message_id"])
                await msg.edit(content=anomaly_text(e, count, prev["first_ts"]))
                self._put_msg(f"anomaly:{fp}", prev["channel_id"], prev["message_id"], count,
                              prev["first_ts"], e["ts"])
                return msg
            except discord.NotFound:
                pass  # 원래 메시지가 지워졌으면 새로 올린다
        msg = await self._send("anomalies", anomaly_text(e, 1, e["ts"]), attachment_text(e))
        if msg is not None and fp:
            self._put_msg(f"anomaly:{fp}", msg.channel.id, msg.id, 1, e["ts"], e["ts"])
        return msg

    async def _publish_card(self, e):
        forum = await self.channel("cards")
        if forum is None or not e.get("ref"):
            return await self._send("harness-log", format_line(e))
        data = json.loads(e["data"]) if e.get("data") else {}
        tag_name = CARD_STATES.get(data.get("state"))
        tags = [t for t in forum.available_tags if t.name == tag_name][:1]
        key = f"card:{e.get('project') or '-'}:{e['ref']}"
        prev = self._get_msg(key)
        thread = None
        if prev:
            try:
                thread = self.client.get_channel(prev["channel_id"]) or await self.client.fetch_channel(prev["channel_id"])
            except discord.NotFound:
                thread = None
        if thread is None:
            created = await forum.create_thread(name=card_thread_name(e), content=format_line(e),
                                               applied_tags=tags,
                                               allowed_mentions=discord.AllowedMentions.none())
            self._put_msg(key, created.thread.id, created.message.id)
            return created.message
        if thread.archived:
            await thread.edit(archived=False)
        if tags:
            await thread.edit(applied_tags=tags)
        attach = attachment_text(e)
        kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
        if attach:
            kwargs["file"] = discord.File(io.BytesIO(attach.encode("utf-8")), filename="detail.txt")
        return await thread.send(format_line(e), **kwargs)

    async def _publish_approval(self, e):
        data = json.loads(e["data"]) if e.get("data") else {}
        aid = data.get("approval_id")
        if aid is None:
            return await self._send("approvals", format_line(e))
        a = ev.get_approval(aid, db_path=self.db_path)
        gate = a["gate"]
        lines = [f"🙋 **{gate} {ev.GATES[gate]}** · {a['project'] or '-'}" + (f" · `{a['ref']}`" if a["ref"] else ""),
                 f"**{a['title']}**"]
        if a["detail"]:
            lines.append(a["detail"][:1200])
        if a["content_hash"]:
            lines.append(f"내용 해시 `{a['content_hash'][:16]}` (내용이 바뀌면 다시 승인해야 합니다)")
        if a["status"] != "pending":
            lines.append(f"(이미 {a['status']})")
            return await self._send("approvals", "\n".join(lines))
        msg = await self._send("approvals", "\n".join(lines), view=approval_view(aid))
        if msg is not None:
            self._put_msg(f"approval:{aid}", msg.channel.id, msg.id)
        return msg

    async def handle_approval_click(self, interaction):
        """custom_id: studio:approve:<id> / studio:reject:<id>"""
        _, action, aid = interaction.data["custom_id"].split(":")
        aid = int(aid)
        if interaction.guild is None or interaction.user.id != interaction.guild.owner_id:
            await interaction.response.send_message(f"승인은 서버 주인({studio_config.human()})만 할 수 있어요.", ephemeral=True)
            return
        status = "approved" if action == "approve" else "rejected"
        ok = ev.decide_approval(aid, status, interaction.user.id, db_path=self.db_path)
        a = ev.get_approval(aid, db_path=self.db_path)
        if not ok:
            await interaction.response.send_message(f"이미 처리된 요청이에요 ({a['status'] if a else '없음'}).",
                                                    ephemeral=True)
            return
        label = "✅ 승인됨" if status == "approved" else "❌ 반려됨"
        content = interaction.message.content + f"\n{label} · {datetime.datetime.now().strftime('%m-%d %H:%M')}"
        await interaction.response.edit_message(content=content, view=None)
        ev.emit(f"audit.{status}", f"{a['gate']} {a['title']} - {label}", source=OPS, severity="info",
                project=a["project"], ref=a["ref"], data={"approval_id": aid, "by": str(interaction.user.id)},
                db_path=self.db_path)

    # -- 공유 상태 고정 메시지 (#기획 + 프로젝트 포럼 스레드) --
    def _state_targets(self):
        """(채널 id, .md 경로 또는 None) 목록. 채널은 선언에서, 스레드는 state/thread-<id>.md 파일에서."""
        out = []
        for cid in self.conducted_ids:
            ch = self.client.get_channel(cid)
            if ch is not None:
                out.append((cid, shared_state.paths_for_channel(ch)[1]))
        for md in glob.glob(os.path.join(shared_state.PROJECTS_DIR, "*", "state", "thread-*.md")):
            m = re.search(r"thread-(\d+)\.md$", md)
            if m:
                out.append((int(m.group(1)), md))
        return out

    async def refresh_state_pins(self):
        """공유 상태 .md가 바뀐 곳만 그 채널/스레드의 고정 메시지를 고친다."""
        for cid, md in self._state_targets():
            try:
                mtime = os.path.getmtime(md)
            except FileNotFoundError:
                continue
            if self._state_mtimes.get(cid) == mtime:
                continue
            try:
                ch = self.client.get_channel(cid) or await self.client.fetch_channel(cid)
            except (discord.NotFound, discord.Forbidden):
                self._state_mtimes[cid] = mtime  # 지워진 스레드 - 다시 시도하지 않음
                continue
            if getattr(ch, "archived", False):
                await ch.edit(archived=False)  # 보관된 스레드의 메시지는 고칠 수 없다
            with open(md, encoding="utf-8") as f:
                content = state_pin_text(f.read(), os.path.relpath(md, HERE))
            prev = self._get_msg(f"state:{cid}")
            msg = None
            if prev:
                try:
                    msg = await ch.fetch_message(prev["message_id"])
                    await msg.edit(content=content)
                except discord.NotFound:
                    msg = None
            if msg is None:
                msg = await ch.send(content, allowed_mentions=discord.AllowedMentions.none())
                try:
                    await msg.pin()
                except discord.HTTPException:
                    pass
                self._put_msg(f"state:{cid}", ch.id, msg.id)
            self._state_mtimes[cid] = mtime

    # -- 대시보드 + 서비스 감시 --
    async def _dashboard_loop(self):
        while True:
            try:
                await self.refresh_dashboard()
            except Exception:
                log.exception("대시보드 갱신 오류")
            await asyncio.sleep(DASHBOARD_SECONDS)

    async def refresh_dashboard(self):
        services = await asyncio.to_thread(service_states)
        self._watch_services(services)
        conn = ev.connect(self.db_path)
        try:
            text = render_dashboard(services, conn)
        finally:
            conn.close()
        ch = await self.channel("dashboard")
        if ch is None:
            return
        prev = self._get_msg("dashboard")
        if prev:
            try:
                msg = await ch.fetch_message(prev["message_id"])
                if msg.content != text:
                    await msg.edit(content=text)
                return
            except discord.NotFound:
                pass
        msg = await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
        try:
            await msg.pin()
        except discord.HTTPException:
            pass
        self._put_msg("dashboard", ch.id, msg.id)

    def _watch_services(self, services):
        """처음 본 상태는 기준으로만 삼고(중단 상태면 알림), 이후에는 바뀔 때만 이벤트."""
        prev = self.last_services
        self.last_services = dict(services)
        for name, st in services.items():
            before = prev.get(name) if prev else None
            if prev is None and st == "active":
                continue
            if before == st:
                continue
            if st == "active":
                ev.emit("service.state", f"{name} 복구됨 ({before} → active)", source=OPS,
                        severity="notice", ref=name, data={"state": st}, db_path=self.db_path)
            else:
                ev.emit("service.state", f"{name} 중단 ({before or '시작 시'} → {st})", source=OPS,
                        severity="error", ref=name, data={"state": st}, db_path=self.db_path)


def state_pin_text(md_text, rel_path):
    """공유 상태 .md -> 고정 메시지 본문(제목 줄은 바꾸고, 2000자 제한 안으로)."""
    body = md_text.split("\n", 1)[1].strip() if md_text.startswith("#") else md_text.strip()
    head = "📌 **공유 상태** · AI들이 이 내용을 기준으로 이어 말합니다\n\n"
    text = head + body
    if len(text) > 1900:
        text = text[:1850].rsplit("\n", 1)[0] + f"\n…(전체: `{rel_path}`)"
    return text


def approval_view(aid):
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="승인", style=discord.ButtonStyle.success,
                                    custom_id=f"studio:approve:{aid}"))
    view.add_item(discord.ui.Button(label="반려", style=discord.ButtonStyle.danger,
                                    custom_id=f"studio:reject:{aid}"))
    return view
