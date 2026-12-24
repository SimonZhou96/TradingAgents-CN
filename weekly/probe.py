"""Read-only preflight using live files and public data. No inference or delivery."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date

from .core import inputs, sessions, week_start
from .runner import INPUT, Sources, Stop, available, database, key, now


class Empty:
    def find_one(self, *args):
        return None

    def replace_one(self, *args, **kw):
        pass


class Stub:
    weekly_screening_cache = Empty()


def probe(day):
    data, issues = inputs(INPUT, day)
    print("replay", issues, {m: len(x[1]) for m, x in data.items()}, flush=True)
    assert sum(len(x[1]) for x in data.values()) == 1864
    print("calendar", [str(sessions(m, week_start(day))[0]) for m in data], flush=True)
    try:
        available(key(database()))
    except Stop as err:
        print(err, flush=True)
    else:
        print("API available", flush=True)
    src = Sources(Stub(), now())

    def check(sym):
        m = {"SH": "A", "HK": "HK", "US": "US"}[sym.split(".")[0]]
        try:
            facts, errors = src.collect(
                dict(
                    market=m,
                    symbol=sym,
                    name={"A": "贵州茅台", "HK": "小米集团", "US": "Sea Limited"}[m],
                ),
                True,
            )
            print(
                sym,
                len(facts),
                errors,
                sum(1 for f in facts.values() if f.get("detail")),
                len(src.prices(sym, m, week_start(day))),
                flush=True,
            )
        except Exception as ex:
            print(sym, type(ex).__name__)

    with ThreadPoolExecutor(3) as p:
        list(p.map(check, ["SH.600519", "HK.01810", "US.SE"]))


if __name__ == "__main__":
    probe(date(2026, 12, 19))
