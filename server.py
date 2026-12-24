"""
Asmena PRB 11.0.0 — сервер друзей, взводов, кланов и подбора игроков.

Что делает:
  * выдаёт каждому игроку постоянный UID (8 цифр) и секретный токен;
  * поиск игрока по UID, заявки в друзья, список друзей со статусом «в сети»;
  * взвод: приглашение друзей, лидер, запуск матча (дуэль / кооператив / 3 на 3);
  * быстрый поиск игры (очередь по режимам);
  * ретрансляция сообщений матча между игроками (relay), так что игрокам
    не нужно обмениваться кодами;
  * кланы: создание, список кланов, состав, роли (глава / офицер / участник),
    приглашения друзей, заявки на вступление, исключение, смена названия и иконки.

Запуск:
    pip install -r requirements.txt
    uvicorn server:app --host 0.0.0.0 --port 8000

Если рядом с server.py лежит arena.html, сервер сам раздаёт игру по адресу «/»,
и друзьям достаточно открыть ссылку в браузере.
Логика (класс Hub) не зависит от FastAPI — её можно тестировать отдельно.
"""
import asyncio
import json
import os
import random
import re
import secrets
import sqlite3
import time

DB_PATH = os.environ.get("ASMENA_DB", "asmena.db")
MODES = {"duel": {"min": 2, "max": 2}, "coop": {"min": 1, "max": 4}, "tvt": {"min": 2, "max": 6}, "raid": {"min": 1, "max": 6}}
QUEUE_MIN = {"duel": 2, "coop": 2, "tvt": 2, "raid": 2}   # минимум игроков при поиске
QUEUE_WAIT = 8.0                                # сек. ожидания, после которого запускаем неполную комнату
SQUAD_MAX = 6
CLAN_MAX = 30                                   # максимум участников клана
CLAN_ICONS = 8                                  # число иконок клана (0..7)
ROLE_RANK = {"member": 0, "officer": 1, "leader": 2}
CATEGORIES = ("gold", "wins", "kills", "pvpWins", "rank", "surv")
EXTRA = ("bossWins", "raidWins", "bestStreak", "titles", "magic")   # доп. цифры для просмотра профиля


AVATAR_RE = re.compile(r"data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+")


def avatar_hash(s):
    """Тот же FNV-1a, что и в arena.html."""
    h = 2166136261
    for ch in s:
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return "p%05x" % (h & 0xFFFFF)


def clean_name(s):
    s = " ".join(str(s or "").split())[:12]
    return s or "Игрок"


def clean_clan_name(s):
    s = " ".join(str(s or "").split())
    s = "".join(ch for ch in s if ch not in "<>&\"'`\\")[:16].strip()
    return s if len(s) >= 3 else None


def clean_clan_tag(s):
    s = "".join(ch for ch in str(s or "") if ch.isalnum())[:4].upper()
    return s if len(s) >= 2 else None


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS scores(uid TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS avatars(uid TEXT PRIMARY KEY, h TEXT, d TEXT);
            CREATE TABLE IF NOT EXISTS users(uid TEXT PRIMARY KEY, token TEXT, name TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS friends(a TEXT, b TEXT, PRIMARY KEY(a,b));
            CREATE TABLE IF NOT EXISTS requests(frm TEXT, too TEXT, PRIMARY KEY(frm,too));
            CREATE TABLE IF NOT EXISTS clans(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, tag TEXT, icon INTEGER, created REAL);
            CREATE TABLE IF NOT EXISTS clan_members(uid TEXT PRIMARY KEY, cid INTEGER, role TEXT, joined REAL);
            CREATE TABLE IF NOT EXISTS clan_invites(cid INTEGER, uid TEXT, frm TEXT, kind TEXT, PRIMARY KEY(cid,uid,kind));
            """
        )
        # метка базы: если диск стёрли, она меняется, и кланы восстанавливаются с телефонов
        self.db.execute("INSERT OR IGNORE INTO meta VALUES('epoch',?)", (secrets.token_hex(6),))
        self.db.commit()
        self.epoch = self.db.execute("SELECT v FROM meta WHERE k='epoch'").fetchone()[0]

    # ---------- аватары из галереи ----------
    def set_avatar(self, uid, d):
        if not isinstance(d, str) or len(d) > 30000 or not AVATAR_RE.fullmatch(d):
            return False
        self.db.execute("INSERT OR REPLACE INTO avatars VALUES(?,?,?)", (uid, avatar_hash(d), d))
        self.db.commit()
        return True

    def avatar(self, h):
        r = self.db.execute("SELECT d FROM avatars WHERE h=?", (h,)).fetchone()
        return r[0] if r else ""

    def look(self, uid):
        pf = self.score(uid).get("pf", {})
        return {"av": pf.get("av", "a0"), "fr": pf.get("fr", "f1")}

    # ---------- восстановление после потери базы ----------
    def restore(self, uid, clan, friends):
        if isinstance(friends, dict) and friends.get("ep") != self.epoch and isinstance(friends.get("ids"), list):
            for f in friends["ids"][:100]:
                f = str(f)
                if f != uid and len(f) == 8 and f.isdigit():
                    self.add_friends(uid, f)
        if not isinstance(clan, dict) or clan.get("ep") == self.epoch or self.clan_of(uid):
            return
        name, tag = clean_clan_name(clan.get("name")), clean_clan_tag(clan.get("tag"))
        if not name or not tag:
            return
        icon = clan.get("icon")
        icon = icon if type(icon) is int and 0 <= icon < CLAN_ICONS else 0
        role = clan.get("role") if clan.get("role") in ROLE_RANK else "member"
        same = [c for c in self.clans() if c["tag"] == tag and c["name"].lower() == name.lower()]
        if same:
            cid = same[0]["id"]
            if self.clan_count(cid) >= CLAN_MAX:
                return
            if role == "leader" and any(r == "leader" for _, r in self.clan_members(cid)):
                role = "officer"
            self.add_member(uid, cid, role)
        elif not self.clan_taken(name, tag):
            cid = self.create_clan(uid, name, tag, icon)
            self.set_role(uid, role)

    def set_score(self, uid, data):
        self.db.execute("INSERT OR REPLACE INTO scores VALUES(?,?)", (uid, json.dumps(data)))
        self.db.commit()

    def score(self, uid):
        r = self.db.execute("SELECT data FROM scores WHERE uid=?", (uid,)).fetchone()
        try:
            return json.loads(r[0]) if r else {}
        except ValueError:
            return {}

    def touch(self, uid):
        """Запоминает время последнего визита (рейтинг при этом остаётся в базе и виден офлайн)."""
        d = self.score(uid)
        if d:
            d["seen"] = int(time.time())
            self.set_score(uid, d)

    def top(self, cat):
        # LEFT JOIN: в рейтинге видны ВСЕ зарегистрированные игроки, даже если их нет в сети
        rows = self.db.execute("SELECT u.uid,u.name,s.data FROM users u LEFT JOIN scores s ON u.uid=s.uid")
        tags = self.tag_map()
        out = []
        for uid, name, data in rows:
            try:
                d = json.loads(data) if data else {}
            except ValueError:
                d = {}
            pf = d.get("pf", {})
            if uid in tags:
                pf = dict(pf, tg=tags[uid])
            out.append({"uid": uid, "name": name, "v": d.get(cat, 0), "pf": pf})
        out.sort(key=lambda x: -x["v"])
        return out

    def medal(self, uid):
        """Лучшее место (1-3) игрока среди всех категорий: (место, категория)."""
        best = (0, "")
        for cat in CATEGORIES:
            for i, r in enumerate(self.top(cat)[:3]):
                if r["uid"] == uid and r["v"] > 0 and (best[0] == 0 or i + 1 < best[0]):
                    best = (i + 1, cat)
        return best

    def new_user(self, name):
        while True:
            uid = str(random.randint(10_000_000, 99_999_999))
            if not self.get(uid):
                break
        token = secrets.token_hex(16)
        self.db.execute("INSERT INTO users VALUES(?,?,?,?)", (uid, token, name, time.time()))
        self.db.commit()
        return uid, token

    def restore_user(self, uid, token, name):
        self.db.execute("INSERT OR IGNORE INTO users VALUES(?,?,?,?)", (uid, token, name, time.time()))
        self.db.commit()

    def get(self, uid):
        r = self.db.execute("SELECT uid,token,name FROM users WHERE uid=?", (uid,)).fetchone()
        return {"uid": r[0], "token": r[1], "name": r[2]} if r else None

    def set_name(self, uid, name):
        self.db.execute("UPDATE users SET name=? WHERE uid=?", (name, uid))
        self.db.commit()

    def friends(self, uid):
        return [r[0] for r in self.db.execute("SELECT b FROM friends WHERE a=?", (uid,))]

    def are_friends(self, a, b):
        return self.db.execute("SELECT 1 FROM friends WHERE a=? AND b=?", (a, b)).fetchone() is not None

    def add_friends(self, a, b):
        self.db.execute("INSERT OR IGNORE INTO friends VALUES(?,?)", (a, b))
        self.db.execute("INSERT OR IGNORE INTO friends VALUES(?,?)", (b, a))
        self.db.commit()

    def remove_friends(self, a, b):
        self.db.execute("DELETE FROM friends WHERE (a=? AND b=?) OR (a=? AND b=?)", (a, b, b, a))
        self.db.commit()

    def add_req(self, frm, to):
        self.db.execute("INSERT OR IGNORE INTO requests VALUES(?,?)", (frm, to))
        self.db.commit()

    def del_req(self, frm, to):
        self.db.execute("DELETE FROM requests WHERE frm=? AND too=?", (frm, to))
        self.db.commit()

    def has_req(self, frm, to):
        return self.db.execute("SELECT 1 FROM requests WHERE frm=? AND too=?", (frm, to)).fetchone() is not None

    def reqs_in(self, uid):
        return [r[0] for r in self.db.execute("SELECT frm FROM requests WHERE too=?", (uid,))]

    def reqs_out(self, uid):
        return [r[0] for r in self.db.execute("SELECT too FROM requests WHERE frm=?", (uid,))]

    # ---------- кланы ----------
    def tag_map(self):
        return dict(self.db.execute("SELECT m.uid, c.tag FROM clan_members m JOIN clans c ON c.id=m.cid").fetchall())

    def clan_of(self, uid):
        r = self.db.execute("SELECT cid FROM clan_members WHERE uid=?", (uid,)).fetchone()
        return r[0] if r else None

    def role_of(self, uid):
        r = self.db.execute("SELECT role FROM clan_members WHERE uid=?", (uid,)).fetchone()
        return r[0] if r else None

    def clan(self, cid):
        r = self.db.execute("SELECT id,name,tag,icon,created FROM clans WHERE id=?", (cid,)).fetchone()
        return {"id": r[0], "name": r[1], "tag": r[2], "icon": r[3], "created": r[4]} if r else None

    def clans(self):
        rows = self.db.execute("SELECT id,name,tag,icon,created FROM clans").fetchall()
        return [{"id": r[0], "name": r[1], "tag": r[2], "icon": r[3], "created": r[4]} for r in rows]

    def clan_members(self, cid):
        rows = self.db.execute("SELECT uid,role FROM clan_members WHERE cid=? ORDER BY joined", (cid,)).fetchall()
        rows.sort(key=lambda r: -ROLE_RANK.get(r[1], 0))
        return rows

    def clan_count(self, cid):
        return self.db.execute("SELECT COUNT(*) FROM clan_members WHERE cid=?", (cid,)).fetchone()[0]

    def clan_taken(self, name, tag, skip=None):
        for c in self.clans():
            if c["id"] == skip:
                continue
            if c["name"].lower() == name.lower():
                return "Клан с таким названием уже есть"
            if c["tag"] == tag:
                return "Такое определение (тег) уже занято"
        return None

    def create_clan(self, uid, name, tag, icon):
        cur = self.db.execute("INSERT INTO clans(name,tag,icon,created) VALUES(?,?,?,?)", (name, tag, icon, time.time()))
        cid = cur.lastrowid
        self.db.execute("INSERT OR REPLACE INTO clan_members VALUES(?,?,?,?)", (uid, cid, "leader", time.time()))
        self.db.execute("DELETE FROM clan_invites WHERE uid=?", (uid,))
        self.db.commit()
        return cid

    def edit_clan(self, cid, name, tag, icon):
        self.db.execute("UPDATE clans SET name=?, tag=?, icon=? WHERE id=?", (name, tag, icon, cid))
        self.db.commit()

    def add_member(self, uid, cid, role="member"):
        self.db.execute("INSERT OR REPLACE INTO clan_members VALUES(?,?,?,?)", (uid, cid, role, time.time()))
        self.db.execute("DELETE FROM clan_invites WHERE uid=?", (uid,))
        self.db.commit()

    def set_role(self, uid, role):
        self.db.execute("UPDATE clan_members SET role=? WHERE uid=?", (role, uid))
        self.db.commit()

    def remove_member(self, uid):
        self.db.execute("DELETE FROM clan_members WHERE uid=?", (uid,))
        self.db.commit()

    def delete_clan(self, cid):
        self.db.execute("DELETE FROM clan_members WHERE cid=?", (cid,))
        self.db.execute("DELETE FROM clan_invites WHERE cid=?", (cid,))
        self.db.execute("DELETE FROM clans WHERE id=?", (cid,))
        self.db.commit()

    def cinv_add(self, cid, uid, frm, kind):
        self.db.execute("INSERT OR REPLACE INTO clan_invites VALUES(?,?,?,?)", (cid, uid, frm, kind))
        self.db.commit()

    def cinv_has(self, cid, uid, kind):
        return self.db.execute("SELECT 1 FROM clan_invites WHERE cid=? AND uid=? AND kind=?", (cid, uid, kind)).fetchone() is not None

    def cinv_del(self, cid, uid, kind=None):
        if kind:
            self.db.execute("DELETE FROM clan_invites WHERE cid=? AND uid=? AND kind=?", (cid, uid, kind))
        else:
            self.db.execute("DELETE FROM clan_invites WHERE cid=? AND uid=?", (cid, uid))
        self.db.commit()

    def cinvs_for(self, uid):
        return self.db.execute("SELECT cid,frm FROM clan_invites WHERE uid=? AND kind='inv'", (uid,)).fetchall()

    def cinv_count(self, cid):
        return self.db.execute("SELECT COUNT(*) FROM clan_invites WHERE cid=? AND kind='inv'", (cid,)).fetchone()[0]

    def creqs(self, cid):
        return [r[0] for r in self.db.execute("SELECT uid FROM clan_invites WHERE cid=? AND kind='req'", (cid,))]



class Conn:
    def __init__(self, send_text):
        self._send = send_text
        self.uid = None
        self.alive = True

    async def send(self, obj):
        if not self.alive:
            return
        try:
            await self._send(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            self.alive = False


class Hub:
    HANDLERS = {
        "find", "av_set", "av_get", "freq", "facc", "fdec", "frem", "name", "ping",
        "sq_inv", "sq_join", "sq_decline", "sq_leave", "sq_kick", "sq_start",
        "queue", "unqueue", "mleave", "rl", "stats", "top", "prof",
        "cl_get", "cl_create", "cl_edit", "cl_list", "cl_view", "cl_inv", "cl_acc", "cl_dec", "cl_join",
        "cl_racc", "cl_rdec", "cl_pro", "cl_dem", "cl_xfer", "cl_kick", "cl_leave",
    }

    def __init__(self, store):
        self.store = store
        self.online = {}                 # uid -> Conn
        self.squads = {}                 # sid -> {leader, members[], inv:set}
        self.squad_of = {}               # uid -> sid
        self.queues = {m: [] for m in MODES}   # mode -> [{members, ts}]
        self.matches = {}                # mid -> {mode, members[]}
        self.match_of = {}               # uid -> mid

    # ---------- утилиты ----------
    def name(self, uid):
        u = self.store.get(uid)
        return u["name"] if u else "?"

    async def to(self, uid, obj):
        c = self.online.get(uid)
        if c:
            await c.send(obj)

    def queue_of(self, uid):
        for mode, q in self.queues.items():
            for e in q:
                if uid in e["members"]:
                    return mode, e
        return None, None

    def build_state(self, uid):
        fr = []
        for f in self.store.friends(uid):
            if not self.store.get(f):
                continue
            fr.append({"uid": f, "name": self.name(f), "online": f in self.online, "squad": self.squad_of.get(f),
                       "cl": 1 if self.store.clan_of(f) else 0, **self.store.look(f)})
        fr.sort(key=lambda x: (not x["online"], x["name"].lower()))
        sq = None
        sid = self.squad_of.get(uid)
        if sid:
            s = self.squads[sid]
            sq = {
                "sid": sid,
                "leader": s["leader"],
                "members": [{"uid": m, "name": self.name(m), **self.store.look(m)} for m in s["members"]],
            }
        qm, _ = self.queue_of(uid)
        return {
            "t": "state",
            "friends": fr,
            "req_in": [{"uid": u, "name": self.name(u), **self.store.look(u)} for u in self.store.reqs_in(uid)],
            "ep": self.store.epoch,
            "req_out": [{"uid": u, "name": self.name(u)} for u in self.store.reqs_out(uid)],
            "squad": sq,
            "queue": qm,
            "inmatch": uid in self.match_of,
        }

    async def push(self, uid):
        if uid in self.online:
            await self.to(uid, self.build_state(uid))

    async def push_many(self, uids):
        for u in set(uids):
            await self.push(u)

    async def presence(self, uid, online):
        for f in self.store.friends(uid):
            await self.to(f, {"t": "presence", "uid": uid, "online": online})

    # ---------- соединение ----------
    async def handle(self, c, m):
        t = m.get("t")
        if t == "auth":
            return await self.auth(c, m)
        if not c.uid or t not in self.HANDLERS:
            return
        await getattr(self, "h_" + t)(c, m)

    async def auth(self, c, m):
        uid = str(m.get("uid") or "")
        token = str(m.get("token") or "")
        u = self.store.get(uid) if uid else None
        if u and secrets.compare_digest(u["token"], token):
            pass
        elif (not u and len(uid) == 8 and uid.isdigit() and len(token) == 32
              and all(ch in "0123456789abcdef" for ch in token)):
            # база была потеряна (например, бесплатный хостинг стёр диск) —
            # восстанавливаем аккаунт с тем же UID, друзей придётся добавить заново
            self.store.restore_user(uid, token, clean_name(m.get("name")))
            u = self.store.get(uid)
        else:
            uid, token = self.store.new_user(clean_name(m.get("name")))
            u = self.store.get(uid)
        name = clean_name(m.get("name") or u["name"])
        if name != u["name"]:
            self.store.set_name(uid, name)
        old = self.online.get(uid)
        if old and old is not c:
            old.alive = False
            await self.disconnect(old, notify=False)
        c.uid = uid
        self.online[uid] = c
        self.store.restore(uid, m.get("clbk"), m.get("frbk"))
        await c.send({"t": "authok", "uid": uid, "token": token, "name": name, "ep": self.store.epoch})
        await self.push(uid)
        await self.push_clan(uid)
        await self.presence(uid, True)
        # участники восстановленного клана сразу видят вернувшегося
        cid = self.store.clan_of(uid)
        if cid:
            for u2, _ in self.store.clan_members(cid):
                if u2 != uid:
                    await self.push_clan(u2)

    async def disconnect(self, c, notify=True):
        uid = c.uid
        c.alive = False
        if not uid or self.online.get(uid) is not c:
            return
        del self.online[uid]
        try:
            self.store.touch(uid)
        except Exception:
            pass
        await self.unqueue_user(uid)
        await self.leave_squad(uid)
        await self.leave_match(uid)
        if notify:
            await self.presence(uid, False)

    # ---------- рейтинг ----------
    def save_stats(self, uid, m):
        s = m.get("s")
        if not isinstance(s, dict):
            return False
        data = {}
        for k in CATEGORIES + EXTRA:
            x = s.get(k)
            data[k] = max(0, min(x, 10**9)) if type(x) is int else 0
        pf = m.get("pf") if isinstance(m.get("pf"), dict) else {}
        clean = lambda key, n: "".join(ch for ch in str(pf.get(key) or "") if ch not in "<>&\"'")[:n]
        lv = pf.get("lv")
        data["pf"] = {"n": clean("n", 12), "tg": clean("tg", 4), "av": clean("av", 6) or "a0",
                      "fr": clean("fr", 8) or "f1", "dc": clean("dc", 10) or "none", "bn": clean("bn", 8) or "b0",
                      "bg": pf.get("bg") & 31 if type(pf.get("bg")) is int else 0,
                      "eq": clean("eq", 14), "cl": clean("cl", 10), "lv": max(0, min(lv, 100000)) if type(lv) is int else 0}
        ctag = self.store.tag_map().get(uid)
        if ctag:
            data["pf"]["tg"] = ctag
        data["seen"] = int(time.time())
        self.store.set_score(uid, data)
        return True

    async def h_stats(self, c, m):
        if not self.save_stats(c.uid, m):
            return
        p, cat = self.store.medal(c.uid)
        await c.send({"t": "medal", "p": p, "c": cat})

    def top_payload(self, cat, uid=None):
        rows = self.store.top(cat)
        me = next((i + 1 for i, r in enumerate(rows) if r["uid"] == uid), 0) if uid else 0
        return {"t": "top", "cat": cat, "rows": rows[:50], "me": me}

    def prof_payload(self, uid, viewer=None):
        u = self.store.get(uid) if uid and uid.isdigit() else None
        if not u:
            return {"t": "prof", "uid": uid, "none": True}
        d = self.store.score(uid)
        places = {}
        for cat in CATEGORIES:
            places[cat] = next((i + 1 for i, r in enumerate(self.store.top(cat)) if r["uid"] == uid), 0)
        rel = None
        if viewer and viewer != uid:
            if self.store.are_friends(viewer, uid):
                rel = "friend"
            elif self.store.has_req(viewer, uid):
                rel = "sent"
            elif self.store.has_req(uid, viewer):
                rel = "incoming"
        pf = dict(d.get("pf", {}))
        cl = None
        cid = self.store.clan_of(uid)
        if cid:
            c = self.store.clan(cid)
            if c:
                cl = {"id": cid, "name": c["name"], "tag": c["tag"], "icon": c["icon"], "role": self.store.role_of(uid)}
                pf["tg"] = c["tag"]
        return {"t": "prof", "uid": uid, "name": u["name"], "online": uid in self.online, "pf": pf, "clan": cl,
                "s": {k: d.get(k, 0) for k in CATEGORIES + EXTRA}, "seen": d.get("seen", 0), "pl": places, "rel": rel}

    async def h_av_set(self, c, m):
        self.store.set_avatar(c.uid, m.get("d"))

    async def h_av_get(self, c, m):
        h = str(m.get("h") or "")[:6]
        d = self.store.avatar(h)
        if d:
            await c.send({"t": "av", "h": h, "d": d})

    async def h_prof(self, c, m):
        await c.send(self.prof_payload(str(m.get("uid") or "").strip()[:12], c.uid))

    async def h_top(self, c, m):
        cat = m.get("cat")
        if cat not in CATEGORIES:
            return
        await c.send(self.top_payload(cat, c.uid))

    # ---------- друзья ----------
    async def h_ping(self, c, m):
        await c.send({"t": "pong"})

    async def h_name(self, c, m):
        name = clean_name(m.get("name"))
        self.store.set_name(c.uid, name)
        affected = set(self.store.friends(c.uid)) | {c.uid}
        sid = self.squad_of.get(c.uid)
        if sid:
            affected |= set(self.squads[sid]["members"])
        await self.push_many(affected)

    async def h_find(self, c, m):
        uid = str(m.get("uid") or "").strip()[:12]
        u = self.store.get(uid) if uid.isdigit() else None
        if not u or uid == c.uid:
            return await c.send({"t": "found", "uid": uid, "none": True})
        rel = None
        if self.store.are_friends(c.uid, uid):
            rel = "friend"
        elif self.store.has_req(c.uid, uid):
            rel = "sent"
        elif self.store.has_req(uid, c.uid):
            rel = "incoming"
        await c.send({"t": "found", "uid": uid, "name": u["name"], "online": uid in self.online, "rel": rel})

    async def h_freq(self, c, m):
        to = str(m.get("to") or "")
        me = c.uid
        if to == me or not self.store.get(to):
            return await c.send({"t": "err", "msg": "Игрок не найден"})
        if self.store.are_friends(me, to):
            return await c.send({"t": "err", "msg": "Вы уже друзья"})
        if self.store.has_req(to, me):          # встречная заявка — сразу дружим
            self.store.del_req(to, me)
            self.store.add_friends(me, to)
            await self.to(to, {"t": "note", "k": "facc", "uid": me, "name": self.name(me), "msg": self.name(me) + " теперь ваш друг"})
        else:
            self.store.add_req(me, to)
            await self.to(to, {"t": "note", "k": "freq", "uid": me, "name": self.name(me)})
        await self.push_many([me, to])

    async def h_facc(self, c, m):
        frm = str(m.get("uid") or "")
        me = c.uid
        if self.store.has_req(frm, me):
            self.store.del_req(frm, me)
            self.store.add_friends(me, frm)
            await self.to(frm, {"t": "note", "k": "facc", "uid": me, "name": self.name(me), "msg": self.name(me) + " принял(а) вашу заявку"})
        await self.push_many([me, frm])

    async def h_fdec(self, c, m):
        frm = str(m.get("uid") or "")
        self.store.del_req(frm, c.uid)
        await self.push_many([c.uid, frm])

    async def h_frem(self, c, m):
        other = str(m.get("uid") or "")
        self.store.remove_friends(c.uid, other)
        await self.push_many([c.uid, other])

    # ---------- взвод ----------
    def ensure_squad(self, uid):
        sid = self.squad_of.get(uid)
        if sid:
            return self.squads[sid]
        sid = secrets.token_hex(3)
        self.squads[sid] = {"sid": sid, "leader": uid, "members": [uid], "inv": set()}
        self.squad_of[uid] = sid
        return self.squads[sid]

    async def h_sq_inv(self, c, m):
        to = str(m.get("to") or "")
        me = c.uid
        if not self.store.are_friends(me, to):
            return await c.send({"t": "err", "msg": "Приглашать можно только друзей"})
        if to not in self.online:
            return await c.send({"t": "err", "msg": "Друг не в сети"})
        if to in self.match_of or me in self.match_of:
            return await c.send({"t": "err", "msg": "Игрок сейчас в матче"})
        sq = self.ensure_squad(me)
        if sq["leader"] != me:
            return await c.send({"t": "err", "msg": "Приглашать может только лидер взвода"})
        if to in sq["members"]:
            return await c.send({"t": "err", "msg": "Игрок уже во взводе"})
        if len(sq["members"]) >= SQUAD_MAX:
            return await c.send({"t": "err", "msg": "Взвод заполнен (до 6 игроков)"})
        sq["inv"].add(to)
        await self.to(to, {"t": "sq_invite", "sid": sq["sid"], "from": me, "name": self.name(me)})
        await c.send({"t": "note", "k": "info", "msg": "Приглашение отправлено: " + self.name(to)})
        await self.push(me)

    async def h_sq_join(self, c, m):
        sid = str(m.get("sid") or "")
        sq = self.squads.get(sid)
        me = c.uid
        if not sq or me not in sq["inv"]:
            return await c.send({"t": "err", "msg": "Приглашение больше не действует"})
        if len(sq["members"]) >= SQUAD_MAX:
            return await c.send({"t": "err", "msg": "Взвод заполнен"})
        if me in self.match_of:
            return await c.send({"t": "err", "msg": "Сначала закончите матч"})
        await self.unqueue_user(me)
        await self.leave_squad(me)
        sq["inv"].discard(me)
        sq["members"].append(me)
        self.squad_of[me] = sid
        await self.push_many(sq["members"])

    async def h_sq_decline(self, c, m):
        sq = self.squads.get(str(m.get("sid") or ""))
        if sq:
            sq["inv"].discard(c.uid)

    async def h_sq_leave(self, c, m):
        await self.unqueue_user(c.uid)
        await self.leave_squad(c.uid)

    async def leave_squad(self, uid):
        sid = self.squad_of.pop(uid, None)
        if not sid:
            return
        sq = self.squads.get(sid)
        if not sq:
            return
        if uid in sq["members"]:
            sq["members"].remove(uid)
        if not sq["members"]:
            del self.squads[sid]
        else:
            if sq["leader"] == uid:
                sq["leader"] = sq["members"][0]
            if len(sq["members"]) == 1 and not sq["inv"]:
                last = sq["members"][0]       # одиночный взвод без приглашений распускаем
                del self.squads[sid]
                self.squad_of.pop(last, None)
                await self.push(last)
            else:
                await self.push_many(sq["members"])
        await self.push(uid)

    async def h_sq_kick(self, c, m):
        sid = self.squad_of.get(c.uid)
        sq = self.squads.get(sid) if sid else None
        target = str(m.get("uid") or "")
        if not sq or sq["leader"] != c.uid or target == c.uid or target not in sq["members"]:
            return
        await self.unqueue_user(target)
        await self.leave_squad(target)
        await self.to(target, {"t": "note", "k": "info", "msg": "Вас исключили из взвода"})

    async def h_sq_start(self, c, m):
        mode = m.get("mode")
        sid = self.squad_of.get(c.uid)
        sq = self.squads.get(sid) if sid else None
        if mode not in MODES:
            return
        members = sq["members"] if sq else [c.uid]
        if sq and sq["leader"] != c.uid:
            return await c.send({"t": "err", "msg": "Матч запускает лидер взвода"})
        spec = MODES[mode]
        if len(members) < spec["min"]:
            return await c.send({"t": "err", "msg": "Для этого режима нужно игроков: " + str(spec["min"])})
        if len(members) > spec["max"]:
            return await c.send({"t": "err", "msg": "Для этого режима максимум игроков: " + str(spec["max"])})
        if any(u in self.match_of for u in members):
            return await c.send({"t": "err", "msg": "Кто-то из взвода уже в матче"})
        ordered = [sq["leader"]] + [u for u in members if u != sq["leader"]] if sq else members
        await self.start_match(mode, ordered)

    # ---------- очередь ----------
    async def h_queue(self, c, m):
        mode = m.get("mode")
        me = c.uid
        if mode not in MODES:
            return
        if me in self.match_of:
            return await c.send({"t": "err", "msg": "Вы уже в матче"})
        sid = self.squad_of.get(me)
        sq = self.squads.get(sid) if sid else None
        if sq and sq["leader"] != me and len(sq["members"]) > 1:
            return await c.send({"t": "err", "msg": "Поиск запускает лидер взвода"})
        party = list(sq["members"]) if sq else [me]
        if len(party) > MODES[mode]["max"]:
            return await c.send({"t": "err", "msg": "Взвод слишком большой для этого режима"})
        if any(u in self.match_of for u in party):
            return await c.send({"t": "err", "msg": "Кто-то из взвода уже в матче"})
        for u in party:
            await self.unqueue_user(u, push=False)
        self.queues[mode].append({"members": party, "ts": time.time()})
        await self.push_many(party)
        await self.try_match(mode)

    async def h_unqueue(self, c, m):
        await self.unqueue_user(c.uid)

    async def unqueue_user(self, uid, push=True):
        mode, e = self.queue_of(uid)
        if not e:
            return
        self.queues[mode].remove(e)
        if push:
            await self.push_many(e["members"])

    async def try_match(self, mode):
        q = self.queues[mode]
        if not q:
            return
        cap = MODES[mode]["max"]
        group, total = [], 0
        for e in q:
            n = len(e["members"])
            if total + n <= cap:
                group.append(e)
                total += n
        waited = time.time() - q[0]["ts"]
        ready = total >= cap or (mode != "duel" and total >= QUEUE_MIN[mode] and waited >= QUEUE_WAIT)
        if not ready:
            return
        for e in group:
            q.remove(e)
        members = [u for e in group for u in e["members"] if u in self.online]
        if len(members) >= QUEUE_MIN[mode]:
            await self.start_match(mode, members)
        else:
            await self.push_many([u for e in group for u in e["members"]])

    async def ticker(self):
        while True:
            await asyncio.sleep(1.0)
            for mode in MODES:
                try:
                    await self.try_match(mode)
                except Exception:
                    pass

    # ---------- кланы ----------
    def clan_payload(self, cid):
        c = self.store.clan(cid)
        if not c:
            return None
        mem = []
        for u, role in self.store.clan_members(cid):
            d = self.store.score(u)
            pf = dict(d.get("pf", {}))
            pf["tg"] = c["tag"]
            mem.append({"uid": u, "name": self.name(u), "role": role, "online": u in self.online, "pf": pf,
                        "seen": d.get("seen", 0)})
        return {"id": cid, "name": c["name"], "tag": c["tag"], "icon": c["icon"], "max": CLAN_MAX, "members": mem}

    async def push_clan(self, uid):
        if uid not in self.online:
            return
        cid = self.store.clan_of(uid)
        out = {"t": "clan", "ep": self.store.epoch, "clan": None, "role": "", "reqs": [], "inv": []}
        if cid:
            out["clan"] = self.clan_payload(cid)
            out["role"] = self.store.role_of(uid) or "member"
            if ROLE_RANK.get(out["role"], 0) >= 1:
                out["reqs"] = [{"uid": u, "name": self.name(u)} for u in self.store.creqs(cid)]
        else:
            for icid, frm in self.store.cinvs_for(uid):
                c = self.store.clan(icid)
                if c:
                    out["inv"].append({"cid": icid, "name": c["name"], "tag": c["tag"], "icon": c["icon"], "from": self.name(frm)})
        await self.to(uid, out)

    async def push_clan_all(self, cid):
        for u, _ in self.store.clan_members(cid):
            await self.push_clan(u)

    async def err(self, c, msg):
        await c.send({"t": "err", "msg": msg})

    def clan_ctx(self, uid):
        cid = self.store.clan_of(uid)
        if not cid:
            return None, 0
        return cid, ROLE_RANK.get(self.store.role_of(uid), 0)

    def check_clan_fields(self, m, skip=None):
        name = clean_clan_name(m.get("name"))
        tag = clean_clan_tag(m.get("tag"))
        icon = m.get("icon")
        icon = icon if type(icon) is int and 0 <= icon < CLAN_ICONS else 0
        if not name:
            return None, "Название клана: от 3 до 16 символов"
        if not tag:
            return None, "Определение (тег): 2–4 буквы или цифры"
        bad = self.store.clan_taken(name, tag, skip)
        if bad:
            return None, bad
        return (name, tag, icon), None

    async def h_cl_get(self, c, m):
        await self.push_clan(c.uid)

    async def h_cl_create(self, c, m):
        me = c.uid
        if self.store.clan_of(me):
            return await self.err(c, "Вы уже состоите в клане")
        vals, bad = self.check_clan_fields(m)
        if bad:
            return await self.err(c, bad)
        cid = self.store.create_clan(me, *vals)
        invited = []
        inv = m.get("inv")
        for u in (inv if isinstance(inv, list) else [])[: CLAN_MAX - 1]:
            u = str(u)
            if self.store.are_friends(me, u) and not self.store.clan_of(u):
                self.store.cinv_add(cid, u, me, "inv")
                invited.append(u)
        await self.push_clan(me)
        for u in invited:
            await self.push_clan(u)
        await c.send({"t": "note", "k": "info", "msg": "Клан «" + vals[0] + "» создан"})

    async def h_cl_edit(self, c, m):
        cid, rank = self.clan_ctx(c.uid)
        if not cid or rank < 2:
            return await self.err(c, "Менять клан может только глава")
        vals, bad = self.check_clan_fields(m, skip=cid)
        if bad:
            return await self.err(c, bad)
        self.store.edit_clan(cid, *vals)
        await self.push_clan_all(cid)
        await c.send({"t": "note", "k": "info", "msg": "Клан обновлён"})

    def row_of(self, cl, viewer):
        cid = cl["id"]
        lead = next((u for u, r in self.store.clan_members(cid) if r == "leader"), None)
        return {"id": cid, "name": cl["name"], "tag": cl["tag"], "icon": cl["icon"], "n": self.store.clan_count(cid),
                "max": CLAN_MAX, "leader": self.name(lead) if lead else "", "req": self.store.cinv_has(cid, viewer, "req")}

    async def h_cl_list(self, c, m):
        rows = [self.row_of(cl, c.uid) for cl in self.store.clans()]
        rows.sort(key=lambda r: (-r["n"], r["name"].lower()))
        await c.send({"t": "cl_list", "rows": rows[:100]})

    async def h_cl_view(self, c, m):
        try:
            cid = int(m.get("cid"))
        except (TypeError, ValueError):
            return
        pl = self.clan_payload(cid)
        await c.send({"t": "cl_view", "clan": pl, "req": self.store.cinv_has(cid, c.uid, "req") if pl else False})

    async def h_cl_inv(self, c, m):
        me, to = c.uid, str(m.get("to") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 1:
            return await self.err(c, "Приглашать могут глава и офицеры")
        if not self.store.are_friends(me, to):
            return await self.err(c, "Приглашать в клан можно только друзей")
        if self.store.clan_of(to):
            return await self.err(c, "Этот игрок уже в клане")
        if self.store.clan_count(cid) + self.store.cinv_count(cid) >= CLAN_MAX:
            return await self.err(c, "В клане нет свободных мест")
        self.store.cinv_add(cid, to, me, "inv")
        await self.push_clan(to)
        await c.send({"t": "note", "k": "info", "msg": "Приглашение отправлено: " + self.name(to)})

    async def h_cl_acc(self, c, m):
        me = c.uid
        try:
            cid = int(m.get("cid"))
        except (TypeError, ValueError):
            return
        if self.store.clan_of(me):
            return await self.err(c, "Вы уже состоите в клане")
        if not self.store.cinv_has(cid, me, "inv") or not self.store.clan(cid):
            await self.push_clan(me)
            return await self.err(c, "Приглашение больше не действует")
        if self.store.clan_count(cid) >= CLAN_MAX:
            return await self.err(c, "В клане нет свободных мест")
        self.store.add_member(me, cid)
        await self.push_clan_all(cid)

    async def h_cl_dec(self, c, m):
        try:
            cid = int(m.get("cid"))
        except (TypeError, ValueError):
            return
        self.store.cinv_del(cid, c.uid, "inv")
        await self.push_clan(c.uid)

    async def h_cl_join(self, c, m):
        me = c.uid
        try:
            cid = int(m.get("cid"))
        except (TypeError, ValueError):
            return
        if self.store.clan_of(me):
            return await self.err(c, "Вы уже состоите в клане")
        if not self.store.clan(cid):
            return await self.err(c, "Клан не найден")
        if self.store.clan_count(cid) >= CLAN_MAX:
            return await self.err(c, "В клане нет свободных мест")
        self.store.cinv_add(cid, me, me, "req")
        for u, r in self.store.clan_members(cid):
            if ROLE_RANK.get(r, 0) >= 1:
                await self.push_clan(u)
                await self.to(u, {"t": "note", "k": "info", "msg": self.name(me) + " просится в клан"})

    async def h_cl_racc(self, c, m):
        me, u = c.uid, str(m.get("uid") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 1 or not self.store.cinv_has(cid, u, "req"):
            return
        if self.store.clan_of(u):
            self.store.cinv_del(cid, u, "req")
            await self.push_clan_all(cid)
            return await self.err(c, "Игрок уже в другом клане")
        if self.store.clan_count(cid) >= CLAN_MAX:
            return await self.err(c, "В клане нет свободных мест")
        self.store.add_member(u, cid)
        await self.push_clan_all(cid)
        await self.to(u, {"t": "note", "k": "info", "msg": "Вас приняли в клан"})

    async def h_cl_rdec(self, c, m):
        me, u = c.uid, str(m.get("uid") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 1:
            return
        self.store.cinv_del(cid, u, "req")
        await self.push_clan_all(cid)
        await self.push_clan(u)

    async def h_cl_pro(self, c, m):
        me, u = c.uid, str(m.get("uid") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 2 or self.store.clan_of(u) != cid or self.store.role_of(u) != "member":
            return
        self.store.set_role(u, "officer")
        await self.push_clan_all(cid)
        await self.to(u, {"t": "note", "k": "info", "msg": "Вас повысили до офицера клана"})

    async def h_cl_dem(self, c, m):
        me, u = c.uid, str(m.get("uid") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 2 or self.store.clan_of(u) != cid or self.store.role_of(u) != "officer":
            return
        self.store.set_role(u, "member")
        await self.push_clan_all(cid)

    async def h_cl_xfer(self, c, m):
        me, u = c.uid, str(m.get("uid") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 2 or u == me or self.store.clan_of(u) != cid:
            return
        self.store.set_role(u, "leader")
        self.store.set_role(me, "officer")
        await self.push_clan_all(cid)
        await self.to(u, {"t": "note", "k": "info", "msg": "Теперь вы глава клана"})

    async def h_cl_kick(self, c, m):
        me, u = c.uid, str(m.get("uid") or "")
        cid, rank = self.clan_ctx(me)
        if not cid or rank < 1 or u == me or self.store.clan_of(u) != cid:
            return
        if ROLE_RANK.get(self.store.role_of(u), 0) >= rank:
            return await self.err(c, "Этого игрока исключить нельзя")
        self.store.remove_member(u)
        await self.push_clan_all(cid)
        await self.push_clan(u)
        await self.to(u, {"t": "note", "k": "info", "msg": "Вас исключили из клана"})

    async def h_cl_leave(self, c, m):
        me = c.uid
        cid, rank = self.clan_ctx(me)
        if not cid:
            return
        if rank == 2:
            others = [(u, r) for u, r in self.store.clan_members(cid) if u != me]
            if not others:
                self.store.delete_clan(cid)
                await self.push_clan(me)
                return await c.send({"t": "note", "k": "info", "msg": "Клан распущен"})
            heir = max(others, key=lambda x: ROLE_RANK.get(x[1], 0))[0]   # офицер, а если их нет — самый старый участник
            self.store.set_role(heir, "leader")
            await self.to(heir, {"t": "note", "k": "info", "msg": "Прежний глава вышел — теперь вы глава клана"})
        self.store.remove_member(me)
        await self.push_clan_all(cid)
        await self.push_clan(me)

    # ---------- матч ----------
    async def start_match(self, mode, uids):
        uids = [u for u in uids if u in self.online]
        if len(uids) < 1:
            return
        mid = secrets.token_hex(4)
        self.matches[mid] = {"mode": mode, "members": list(uids)}
        roster = []
        for i, u in enumerate(uids):
            self.match_of[u] = mid
            await self.unqueue_user(u, push=False)
            roster.append({"uid": u, "id": i, "name": self.name(u), "av": self.store.look(u)["av"]})
        for i, u in enumerate(uids):
            await self.to(u, {"t": "mstart", "mode": mode, "mid": mid, "roster": roster, "me": i})
        await self.push_many(uids)

    async def h_mleave(self, c, m):
        await self.leave_match(c.uid)

    async def leave_match(self, uid):
        mid = self.match_of.pop(uid, None)
        if not mid:
            return
        mt = self.matches.get(mid)
        if mt and uid in mt["members"]:
            mt["members"].remove(uid)
            for u in mt["members"]:
                await self.to(u, {"t": "gone", "uid": uid})
            if len(mt["members"]) <= 1:
                for u in mt["members"]:
                    self.match_of.pop(u, None)
                self.matches.pop(mid, None)
        await self.push(uid)

    async def h_rl(self, c, m):
        to = str(m.get("to") or "")
        mid = self.match_of.get(c.uid)
        if not mid or self.match_of.get(to) != mid:
            return
        await self.to(to, {"t": "rl", "from": c.uid, "m": m.get("m")})


# ======================================================================
#  FastAPI-обёртка
# ======================================================================
hub = Hub(Store(DB_PATH))

try:
    from contextlib import asynccontextmanager
    from fastapi import Body, FastAPI, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, JSONResponse

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(hub.ticker())
        yield
        task.cancel()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    HERE = os.path.dirname(os.path.abspath(__file__))

    @app.get("/")
    async def index():
        for p in (os.path.join(HERE, "arena.html"), os.path.join(HERE, "..", "arena.html")):
            if os.path.exists(p):
                return FileResponse(p, media_type="text/html", headers={"Cache-Control": "no-cache"})
        return JSONResponse({"ok": True, "game": "Asmena PRB", "online": len(hub.online)})

    # --- HTTP-запасной путь: рейтинг и профили работают и без WebSocket-соединения ---
    @app.get("/api/top")
    async def api_top(cat: str = "gold"):
        if cat not in CATEGORIES:
            return JSONResponse({"ok": False}, status_code=400)
        return hub.top_payload(cat)

    @app.get("/api/prof")
    async def api_prof(uid: str = ""):
        return hub.prof_payload(uid.strip()[:12])

    @app.post("/api/stats")
    async def api_stats(body: dict = Body(...)):
        uid = str(body.get("uid") or "")
        token = str(body.get("token") or "")
        u = hub.store.get(uid) if uid else None
        if not u or not secrets.compare_digest(u["token"], token):
            return JSONResponse({"ok": False}, status_code=403)
        return {"ok": hub.save_stats(uid, body)}

    @app.get("/api/av")
    async def api_av(h: str = ""):
        return {"d": hub.store.avatar(h[:6])}

    @app.post("/api/av")
    async def api_av_set(body: dict = Body(...)):
        uid = str(body.get("uid") or "")
        u = hub.store.get(uid) if uid else None
        if not u or not secrets.compare_digest(u["token"], str(body.get("token") or "")):
            return JSONResponse({"ok": False}, status_code=403)
        return {"ok": hub.store.set_avatar(uid, body.get("d"))}

    @app.get("/health")
    async def health():
        return {"ok": True, "online": len(hub.online), "matches": len(hub.matches)}

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        conn = Conn(ws.send_text)
        try:
            while True:
                raw = await ws.receive_text()
                if len(raw) > 65536:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    await hub.handle(conn, msg)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await hub.disconnect(conn)
except ImportError:      # FastAPI не установлен — доступен только класс Hub (для тестов)
    app = None
