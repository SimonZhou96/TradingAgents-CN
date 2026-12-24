"""Public disclosures, price history and incremental event data."""

import json
import re
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from .core import week_start


class Sources:
    def __init__(self, db, until):
        self.cache = db.weekly_screening_cache
        self.until = until
        self.guard = threading.Lock()
        self.next_request = {}
        self.requests = 0

    def get(self, url, params=None, ttl=21600):
        uri = requests.Request("GET", url, params=params).prepare().url
        now = time.time()
        cached = self.cache.find_one({"_id": uri})
        if self.until.weekday() == 6 and self.until.hour >= 14 and ttl <= 86400:
            ttl = 14400
        if cached and now - cached["ts"] < ttl:
            return cached["text"]
        domain = urlparse(url).hostname
        with self.guard:
            wait = max(0, self.next_request.get(domain, 0) - time.monotonic())
            self.next_request[domain] = time.monotonic() + wait + 1
            self.requests += 1
        time.sleep(wait)
        with requests.get(
            uri, timeout=(4, 10), headers={"User-Agent": "Mozilla/5.0"}, stream=True
        ) as res:
            res.raise_for_status()
            buf = bytearray()
            for b in res.iter_content(16384):
                buf.extend(b)
                if len(buf) > 3000000:
                    raise ValueError("源文件过大")
        result = buf.decode("utf-8", errors="replace")
        self.cache.replace_one(
            {"_id": uri},
            dict(
                ts=now, text=result, expires=datetime.utcnow() + timedelta(seconds=ttl)
            ),
            upsert=True,
        )
        return result

    def filings(self, m, t):
        start = week_start(self.until.date()) - timedelta(days=120)
        if m == "A":
            base = "https://np-anotice-stock.eastmoney.com/api/security/ann"
            rows = json.loads(
                self.get(
                    base,
                    dict(sr=-1, page_size=30, page_index=1, ann_type="A", stock_list=t),
                )
            )["data"]["list"]
            for r in rows:
                if t not in [x["stock_code"] for x in r["codes"]]:
                    continue
                yield (
                    r["notice_date"][:10],
                    r["title"],
                    "https://data.eastmoney.com/notices/detail/"
                    + t
                    + "/"
                    + r["art_code"]
                    + ".html",
                )
        elif m == "HK":
            prefix = "https://www1.hkexnews.hk/search/"
            raw = self.get(
                prefix + "prefix.do",
                dict(callback="cb", lang="EN", type="A", name=t, market="SEHK"),
                2592000,
            )
            ids = json.loads(raw[raw.index("{") : raw.rindex("}") + 1])["stockInfo"]
            sid = next(x["stockId"] for x in ids if x["code"] == t)
            query = dict(
                sortDir=0,
                sortByOptions="DateTime",
                category=0,
                market="SEHK",
                stockId=sid,
                documentType=-1,
                fromDate=start.strftime("%Y%m%d"),
                toDate=self.until.strftime("%Y%m%d"),
                title="",
                searchType=0,
                lang="EN",
            )
            for r in json.loads(
                json.loads(self.get(prefix + "titleSearchServlet.do", query))["result"]
            ):
                if t not in re.split("<br/?>", r["STOCK_CODE"]):
                    continue
                yield (
                    datetime.strptime(r["DATE_TIME"][:10], "%d/%m/%Y")
                    .date()
                    .isoformat(),
                    r["TITLE"] + " " + r["LONG_TEXT"],
                    "https://www1.hkexnews.hk" + r["FILE_LINK"],
                )
        else:
            base = "https://api.nasdaq.com/api/company/" + t + "/sec-filings"
            data = json.loads(self.get(base, {"limit": 40}))["data"]
            if data["symbol"].upper() != t:
                raise ValueError("代码冲突")
            for r in data["rows"]:
                if r["formType"] not in [
                    "8-K",
                    "6-K",
                    "10-Q",
                    "10-K",
                    "20-F",
                    "S-3",
                    "424B5",
                    "NT 10-Q",
                    "NT 10-K",
                ]:
                    continue
                yield (
                    datetime.strptime(r["filed"], "%m/%d/%Y").date().isoformat(),
                    r["companyName"] + " " + r["formType"] + " " + str(r["period"]),
                    r["view"]["htmlLink"],
                )

    def collect(self, row, deep=False):
        m = row["market"]
        t = row["symbol"].split(".", 1)[1]
        facts = []
        errors = []

        def add(day, body, url):
            if (
                not self.until.date() - timedelta(days=180)
                <= datetime.fromisoformat(day).date()
                <= self.until.date()
            ):
                return
            if urlparse(url).scheme != "https" or not urlparse(url).hostname:
                return
            clean = " ".join(BeautifulSoup(body, "html.parser").stripped_strings)[:1100]
            if clean and not any(f["text"] == clean for f in facts):
                facts.append(dict(date=day, text=clean, url=url))

        try:
            for day, body, url in self.filings(m, t):
                add(day, body, url)
                if len(facts) >= 5:
                    break
        except Exception as ex:
            errors.append("披露资料 " + type(ex).__name__)
        if m == "US":
            try:
                url = "https://api.nasdaq.com/api/company/" + t + "/earnings-surprise"
                rows = json.loads(self.get(url, ttl=21600))["data"][
                    "earningsSurpriseTable"
                ]["rows"]
                for r in rows[:4]:
                    add(
                        datetime.strptime(r["dateReported"], "%m/%d/%Y")
                        .date()
                        .isoformat(),
                        str(r),
                        url,
                    )
                    if facts and facts[-1]["url"] == url:
                        facts[-1]["detail"] = True
            except Exception as ex:
                errors.append("盈利预期 " + type(ex).__name__)
        try:
            params = {
                "uid": "",
                "keyword": t if m == "A" else row["name"],
                "type": ["cmsArticleWebOld"],
                "client": "web",
                "clientType": "web",
                "clientVersion": "curr",
                "param": {
                    "cmsArticleWebOld": {
                        "searchScope": "default",
                        "sort": "default",
                        "pageIndex": 1,
                        "pageSize": 10,
                        "preTag": "",
                        "postTag": "",
                    }
                },
            }
            url = "https://search-api-web.eastmoney.com/search/jsonp"
            raw = self.get(
                url, {"cb": "callback", "param": json.dumps(params, ensure_ascii=False)}
            )
            for n in json.loads(raw[raw.index("{") : raw.rindex("}") + 1])[
                "result"
            ].get("cmsArticleWebOld", []):
                body = n["title"] + " " + (n.get("content") or "")[:260]
                if (
                    len(row["name"]) >= 2
                    and row["name"].casefold() in body.casefold()
                    and re.fullmatch(r"[0-9]+", str(n["code"]))
                ):
                    add(
                        n["date"][:10],
                        body,
                        "https://finance.eastmoney.com/a/" + n["code"] + ".html",
                    )
        except Exception as ex:
            errors.append("新闻 " + type(ex).__name__)
        if m == "A":
            try:
                api = "https://datacenter-web.eastmoney.com/api/data/v1/get"
                params = dict(
                    reportName="RPT_LICO_FN_CPD",
                    columns="ALL",
                    filter=f'(SECURITY_CODE="{t}")',
                    sortColumns="REPORTDATE",
                    sortTypes=-1,
                    pageSize=4,
                )
                for r in json.loads(self.get(api, params, 86400))["result"]["data"]:
                    if r["SECURITY_CODE"] != t:
                        continue
                    row["industry"] = r.get("PUBLISHNAME") or "待核"
                    fields = [
                        "REPORTDATE",
                        "PUBLISHNAME",
                        "TOTAL_OPERATE_INCOME",
                        "PARENT_NETPROFIT",
                        "YSTZ",
                        "SJLTZ",
                        "WEIGHTAVG_ROE",
                        "MGJYXJJE",
                    ]
                    add(
                        r["NOTICE_DATE"][:10],
                        str({k: r.get(k) for k in fields}),
                        requests.Request("GET", api, params=params).prepare().url,
                    )
                    if facts and facts[-1]["url"].startswith(api):
                        facts[-1]["detail"] = True
            except Exception as ex:
                errors.append("财报 " + type(ex).__name__)
        if deep:
            for f in facts[:5]:
                if urlparse(f["url"]).hostname not in (
                    "app.quotemedia.com",
                    "data.eastmoney.com",
                    "finance.eastmoney.com",
                    "www1.hkexnews.hk",
                ):
                    continue
                try:
                    if f["url"].lower().endswith(".pdf"):
                        import io

                        from pypdf import PdfReader

                        response = requests.get(
                            f["url"], timeout=10, stream=True, allow_redirects=False
                        )
                        with response:
                            response.raise_for_status()
                            buf = io.BytesIO()
                            for chunk in response.iter_content(32768):
                                buf.write(chunk)
                                if buf.tell() > 3500000:
                                    raise ValueError("PDF过大")
                            body = PdfReader(buf).pages[0].extract_text()
                    else:
                        body = BeautifulSoup(
                            self.get(f["url"], ttl=86400), "html.parser"
                        ).get_text(" ", strip=True)
                    if len(body) > 120 and not re.search(
                        "Access Denied|Just a moment|验证码|Forbidden", body, re.I
                    ):
                        f["text"] += " 摘录 " + " ".join(body.split())[:900]
                        f["detail"] = True
                except Exception as ex:
                    errors.append("公告正文 " + type(ex).__name__)
        facts.sort(key=lambda f: f["date"], reverse=True)
        if not facts:
            errors.append("无可核实资料")
        if not any(x.get("detail") for x in facts):
            errors.append("暂无核实正文或财务明细")

        return {f"E{i}": f for i, f in enumerate(facts, 1)}, sorted(set(errors))

    def prices(self, symbol, m, mon):
        t = symbol.split(".", 1)[-1]
        start, end = mon, mon + timedelta(days=6)
        if m == "US":
            url = "https://stock.finance.sina.com.cn/usstock/api/json.php/US_MinKService.getDailyK"
            data = json.loads(self.get(url, dict(symbol=t.lower()), 86400))
            return {
                x["d"]: (x["o"], x["c"])
                for x in data
                if str(start) <= x["d"] <= str(end)
            }
        keys = {"CSI300": ["sh000300"], "HSI": ["hkHSI"], "SPY": ["usSPY.P"]}
        tickers = keys.get(
            symbol,
            {
                "US": ["us" + t + ".OQ", "us" + t + ".N"],
                "HK": ["hk" + t],
                "A": [symbol.lower().replace(".", "")],
            }[m],
        )
        for code in tickers:
            try:
                startdate, enddate = [d.strftime("%Y-%m-%d") for d in (start, end)]
                data = json.loads(
                    self.get(
                        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                        {"param": f"{code},day,{startdate},{enddate},10,qfq"},
                        86400,
                    )
                )["data"][code]
                bars = data.get("qfqday") or data["day"]
                return {r[0]: (r[1], r[2]) for r in bars}
            except Exception:
                continue
        return {}
