"""How much the ladder is used, day by day: the figures on the administrator's page.

What was played is read from the matches. What leaves no trace there (visits, downloads, how long a slot waited for a
match) the service counts while it runs, in the table counts: day, what, who, n. who is a visitor, or the entry of an
agent, where it matters how many there were; else it is empty. A visitor is a keyed hash of the address that is
another one every day: a day's visitors can be counted, and nobody can be followed from one day to the next.
"""

from contextlib import closing
import datetime
import hashlib
import hmac
import sqlite3
import time

from . import rating

WINDOWS = (1, 7, 30)  # who was active in the last so many days
COUNTED = ("open", "play", "download", "fetch", "archive", "sdk")  # those without a who
ON_BOARD = "('lp', 'deckout', 'effect', 'surrender')"  # how a game ends that both have played


def visitor(secret, day, address):
    return hmac.new(secret.encode(), f"{day} {address}".encode(), hashlib.sha256).hexdigest()[:16]


def report(path, days, now=None):
    """The last so many days, or all since the ladder opened: the oldest first, today last. A match belongs to the day
    it began. This reads the database on a connection of its own, so that it can run beside the service."""
    today = rating.day(time.time() if now is None else now)
    on = lambda moment: f"CAST(({moment} + {rating.DAY_OFFSET}) / {rating.DAY} AS INTEGER)"
    begins = lambda day: day * rating.DAY - rating.DAY_OFFSET
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as db:
        one = lambda sql: db.execute(sql).fetchone()[0]
        counting = one("SELECT MIN(day) FROM counts")  # nothing is known of what was counted before
        opened = min(rating.day(one("SELECT MIN(created) FROM accounts") or begins(today)), counting or today)
        first = max(today - days + 1, min(opened, today))
        span = begins(first), begins(today + 1)
        rows = {day: {"day": (datetime.date(1970, 1, 1) + datetime.timedelta(day)).isoformat(), "rated": {}, "unrated": 0, "void": 0, "broken": 0, "most": 0,
                      "seconds": None, "new_players": 0, "new_versions": 0,
                      **dict.fromkeys(("visit", *COUNTED), None if counting is None or day < counting else 0)} for day in range(first, today + 1)}

        # the participants that asked for a match or played one: their account, agent (its name in small letters, as the ladder tells agents apart) and version
        people = {entry: names for entry, *names in db.execute(
            "SELECT e.id, g.account, LOWER(g.name), g.id, g.name FROM entries e JOIN agents g ON g.id=e.agent JOIN accounts c ON c.id=g.account WHERE NOT c.sparring")}
        since, seen = min(first, today - max(WINDOWS) + 1), {}
        done = "FROM matches WHERE status='done' AND created>=? AND created<?"
        for day, entry in db.execute(f"SELECT {on('created')}, a {done} UNION SELECT {on('created')}, b {done} "
                                     "UNION SELECT day, CAST(who AS INTEGER) FROM counts WHERE what='online' AND day>=? AND day<=?",
                                     (begins(since), span[1]) * 2 + (since, today)):
            if entry in people:
                seen.setdefault(day, set()).add(entry)
        different = lambda which, days: len({people[entry][which] for day in days for entry in seen.get(day, ())})
        for day, row in rows.items():
            row["players"], row["agents"] = different(0, [day]), different(1, [day])

        for day, ladder, rated, status, n in db.execute(
                f"SELECT {on('m.created')}, s.ladder, m.rated, m.status, COUNT(*) FROM matches m JOIN seasons s ON s.id=m.season "
                "WHERE m.status!='playing' AND m.created>=? AND m.created<? GROUP BY 1, 2, 3, 4", span):
            if status == "done" and rated:
                rows[day]["rated"][ladder] = n
            else:
                rows[day]["unrated" if status == "done" else "void"] += n
        for what, sql in {
                "broken": f"SELECT {on('m.created')}, COUNT(DISTINCT m.id) FROM matches m JOIN games g ON g.match=m.id WHERE m.status='done' "
                          f"AND g.reason NOT IN {ON_BOARD} AND m.created>=? AND m.created<? GROUP BY 1",
                "seconds": "SELECT day, AVG(seconds) FROM (SELECT day, seconds, ROW_NUMBER() OVER (PARTITION BY day ORDER BY seconds) AS place, "
                           f"COUNT(*) OVER (PARTITION BY day) AS n FROM (SELECT {on('created')} AS day, finished-created AS seconds {done})) "
                           "WHERE place IN ((n+1)/2, n/2+1) GROUP BY 1",  # the median
                "new_players": f"SELECT {on('created')}, COUNT(*) FROM accounts WHERE NOT sparring AND status!='pending' AND created>=? AND created<? GROUP BY 1",
                "new_versions": f"SELECT {on('g.created')}, COUNT(*) FROM agents g JOIN accounts c ON c.id=g.account "
                                "WHERE NOT c.sparring AND g.created>=? AND g.created<? GROUP BY 1"}.items():
            for day, n in db.execute(sql, span):
                rows[day][what] = round(n)
        for day, n in db.execute(  # the most at one time, those among them that began the day before; one that ends ran until then
                f"SELECT {on('moment')}, MAX(n - MIN(step, 0)) FROM (SELECT moment, step, SUM(step) OVER (ORDER BY moment, step ROWS UNBOUNDED PRECEDING) AS n FROM ("
                "SELECT created AS moment, 1 AS step FROM matches WHERE created>=? AND created<? UNION ALL "
                "SELECT finished, -1 FROM matches WHERE finished IS NOT NULL AND created>=? AND created<?)) GROUP BY 1", (begins(first - 1), span[1]) * 2):
            if day in rows:
                rows[day]["most"] = n
        for day, what, who, n in db.execute("SELECT day, what, COUNT(*), SUM(n) FROM counts WHERE day>=? AND day<=? GROUP BY 1, 2", (first, today)):
            if what in rows[day]:
                rows[day][what] = who if what == "visit" else n

        waits = [(day, people[entry][0], seconds, times) for day, entry, seconds, times in db.execute(
            "SELECT day, CAST(who AS INTEGER), SUM(CASE what WHEN 'waited' THEN n ELSE 0 END), SUM(CASE what WHEN 'waits' THEN n ELSE 0 END) FROM counts "
            "WHERE what IN ('waits', 'waited') AND day>=? AND day<=? GROUP BY 1, 2", (first, today)) if entry in people and times]
        mean = lambda some: round(sum(wait[2] for wait in some) / sum(wait[3] for wait in some)) if some else None
        for day, row in rows.items():
            row["waited"] = mean([wait for wait in waits if wait[0] == day])

        played = {account: values for account, *values in db.execute(
            "SELECT g.account, COUNT(DISTINCT m.id), MAX(m.created) FROM matches m JOIN entries e ON e.id IN (m.a, m.b) JOIN agents g ON g.id=e.agent "
            "WHERE m.status='done' AND m.created>=? AND m.created<? GROUP BY 1", span)}
        players = []
        for account, name in db.execute("SELECT id, name FROM accounts"):
            mine = {day: found for day in rows if (found := [entry for entry in seen.get(day, ()) if people[entry][0] == account])}
            if mine:
                (n, last), each = played.get(account, (0, None)), sorted(set().union(*mine.values()))
                players.append({"name": name, "days": len(mine), "matches": n, "last": last, "agents": sorted({people[entry][1]: people[entry][3] for entry in each}.values()),
                                "versions": len({people[entry][2] for entry in each}), "waited": mean([wait for wait in waits if wait[1] == account])})
        return {
            "days": list(rows.values()), "players": sorted(players, key=lambda player: -player["matches"]),
            "active": {who: [different(which, range(today - n + 1, today + 1)) for n in WINDOWS] for which, who in enumerate(("players", "agents"))},
            "total": {"players": one("SELECT COUNT(*) FROM accounts WHERE NOT sparring AND status!='pending'"), "agents": len({names[1] for names in people.values()}),
                      "matches": one("SELECT COUNT(*) FROM matches WHERE status='done'"),
                      **dict.fromkeys(COUNTED, 0), **{what: n for what, n in db.execute("SELECT what, SUM(n) FROM counts GROUP BY 1") if what in COUNTED}}}
