"""港美股同行、股本及DCF输入；来源启用、缓存和失败隔离沿用现有框架。"""
import hashlib
import json
import math
import re
import time
from datetime import datetime

import requests

from tradingagents.dataflows.cache import get_cache
from tradingagents.utils.stock_utils import StockUtils


class EastmoneyFundamentalsProvider:
    def _query(self, symbol: str, report: str, filters: str, limit: int = 100, sort: str = None, quote_ids: list = None) -> list:
        """唯一网络入口；受市场配置约束，失败短缓存，避免逐同行查财报。"""
        cache = None
        key = hashlib.sha256(json.dumps([report, filters, limit, sort, quote_ids], sort_keys=True).encode()).hexdigest()
        source = 'eastmoney_fundamentals_' + key
        cache_symbol = 'US_INDUSTRY_' + key if filters.startswith('(BELONG_INDUSTRY=') else str(symbol)
        try:
            market = StockUtils.get_market_info(symbol)
            if market.get('is_hk'):
                from tradingagents.dataflows.interface import _get_enabled_hk_data_sources
                enabled = 'akshare' in _get_enabled_hk_data_sources()
            elif market.get('is_us'):
                from tradingagents.dataflows.data_source_manager import get_us_data_source_manager
                enabled = any(s.value == 'akshare' for s in get_us_data_source_manager()._get_data_source_priority_order(symbol))
            else:
                enabled = False
            if not enabled:
                return []
            cache = get_cache()
            cached_key = cache.find_cached_stock_data(symbol=cache_symbol, data_source=source, max_age_hours=.25 if quote_ids else 24)
            value = json.loads(cache.load_stock_data(cached_key)) if cached_key else None
            if isinstance(value, dict) and value.get('query_key') == key:
                if value.get('rows') or time.time() - value.get('timestamp', 0) < 60:
                    return value.get('rows', [])
        except Exception:
            # 配置读取失败不绕过启用条件；缓存失败允许直接查询已确认启用的源。
            if not locals().get('enabled'):
                return []
        rows = []
        try:
            if quote_ids:
                r = requests.get('https://push2.eastmoney.com/api/qt/ulist.np/get', params={
                    'secids': ','.join(quote_ids), 'fields': 'f12,f14,f115,f23,f124,f20', 'fltt': 2, 'invt': 2}, timeout=(5, 15))
                r.raise_for_status()
                rows = (r.json().get('data') or {}).get('diff') or []
                if isinstance(rows, dict): rows = list(rows.values())
            else:
                r = requests.get('https://datacenter.eastmoney.com/securities/api/data/v1/get', params={
                    'reportName': report, 'columns': ('SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,START_DATE,REPORT_DATE,FISCAL_YEAR,CURRENCY,ACCOUNT_STANDARD,REPORT_TYPE'
                        if report == 'RPT_CUSTOM_HKSK_APPFN_CASHFLOW_SUMMARY' else 'ALL'), 'filter': filters, 'pageNumber': 1,
                    'pageSize': limit, 'sortColumns': sort or '', 'sortTypes': '-1' if sort else '',
                    'source': 'SECURITIES', 'client': 'PC'}, timeout=(5, 15))
                r.raise_for_status()
                rows = (r.json().get('result') or {}).get('data') or []
            rows = [row for row in rows if isinstance(row, dict)]
        except Exception:
            rows = []
        if cache is not None:
            try:
                cache.save_stock_data(symbol=cache_symbol, data_source=source,
                    data=json.dumps({'query_key': key, 'timestamp': time.time(), 'rows': rows}, ensure_ascii=False))
            except Exception:
                pass
        return rows

    def get_company_profile(self, symbol: str) -> dict:
        native = str(symbol).strip().upper().removeprefix('US.').replace('-', '.')
        if not re.fullmatch(r'[A-Z][A-Z0-9.]{0,14}', native): return {}
        rows = self._query(native, 'RPT_USF10_INFO_ORGPROFILE', f'(SECURITY_CODE="{native}")', 10)
        return next((r for r in rows if r.get('SECURITY_CODE') == native and str(r.get('SECUCODE','')).endswith(('.O','.N','.A'))), {})

    def get_peers(self, symbol: str, limit: int = 20) -> dict:
        limit = max(1, min(int(limit), 20))
        hk = StockUtils.get_market_info(symbol).get('is_hk')
        native = str(symbol).strip().upper().removeprefix('HK.').removesuffix('.HK').zfill(5) if hk else str(symbol).strip().upper().removeprefix('US.').replace('-', '.')
        result = {'status': 'pending', 'symbol': native, 'industry': None, 'peers': [], 'target': {},
                  'data_source': 'eastmoney_industry', 'warnings': [], 'coverage': {'peer_count': 0, 'limit': limit}}
        from core.skill_runtime.data_access import _safe_float
        if hk:
            if not re.fullmatch(r'\d{5}', native): return result
            rows = self._query(native, 'RPT_PCF10_INDUSTRY_HKCVALUE', f'(SECUCODE="{native}.HK")', 500)
            rows = [r for r in rows if r.get('SECUCODE') == native+'.HK']
            target = next((r for r in rows if r.get('CORRE_SECUCODE') == native+'.HK'), {})
            industry = target.get('TYPE_NAME')
            type_id = target.get('TYPE_ID')
            candidates = [r for r in rows if industry and r.get('TYPE_ID') == type_id and r.get('TYPE_NAME') == industry]
        else:
            profile = self.get_company_profile(native)
            industry = profile.get('BELONG_INDUSTRY')
            if not industry or any(c in industry for c in ['"', '(', ')']): return result
            rows = self._query(native, 'RPT_USF10_INFO_ORGPROFILE', f'(BELONG_INDUSTRY="{industry}")', 500)
            candidates = [r for r in rows if r.get('BELONG_INDUSTRY') == industry and str(r.get('SECUCODE','')).endswith(('.O','.N','.A'))]
            target = profile
        result['industry'] = industry
        seen = set()
        ordered = sorted(candidates, key=lambda r: str(r.get('CORRE_SECURITY_CODE') if hk else r.get('SECURITY_CODE')))
        selected = []
        for row in ordered:
            code = str(row.get('CORRE_SECURITY_CODE') if hk else row.get('SECURITY_CODE') or '')
            secucode = row.get('CORRE_SECUCODE') if hk else row.get('SECUCODE')
            if code == native or code in seen: continue
            if hk and (not re.fullmatch(r'\d{5}',code) or secucode != code+'.HK'): continue
            if not hk and not re.fullmatch(r'[A-Z][A-Z0-9.]{0,14}',code): continue
            seen.add(code);selected.append(row)
        result['coverage'].update(directory_peer_count=len(selected), truncated=len(selected)>limit)
        selected = selected[:limit]
        quotes = {}
        if not hk:
            exchange = {'O':'105','N':'106','A':'107'}
            ids = [exchange[r['SECUCODE'].rsplit('.',1)[1]]+'.'+r['SECURITY_CODE'] for r in [target]+selected]
            quotes = {r.get('f12'):r for r in self._query(native, 'us_peer_quotes', '', quote_ids=ids)}
        for row in [target]+selected:
            code = row.get('CORRE_SECURITY_CODE') if hk else row.get('SECURITY_CODE')
            if not code: continue
            quote = row if hk else quotes.get(code,{})
            item = {'symbol': code, 'name': row.get('CORRE_SECURITY_NAME') if hk else row.get('SECURITY_NAME_ABBR'),
                    'industry': industry, 'data_source': 'eastmoney_industry' if hk else 'eastmoney_us_batch_quote',
                    'valuation_date': str(row.get('REPORT_DATE') or '')[:10] if hk else None,
                    'retrieved_at': datetime.now().isoformat(timespec='seconds'),
                    'quote_timestamp': quote.get('f124') if not hk else None}
            for output, field in [('pe_ttm','PE_TTM' if hk else 'f115'),('pb','PB_MQR' if hk else 'f23'),('ps_ttm','PS_TTM')]:
                value = _safe_float(quote.get(field))
                item[output] = value if value is not None and math.isfinite(value) and value > 0 else None
            if code == native: result['target'] = item
            else: result['peers'].append(item)
        result['coverage']['peer_count'] = len(result['peers'])
        result['status'] = 'success' if result['peers'] else 'pending'
        result['warnings'] = ['供应商行业分类仅为候选同行，不保证业务模式、规模及会计口径完全可比；按代码排序截取，非市值排名。',
                              '目录最多读取500条，可能未覆盖整个行业。']
        if not hk: result['warnings'].append('美股批量行情仅提供供应商更新时间戳，未证明交易日；不与其他日期/来源的目标估值混算。')
        return result

    def get_dcf_inputs(self, symbol: str) -> dict:
        from core.skill_runtime.data_access import get_stock_financial_periods, _safe_float
        hk = StockUtils.get_market_info(symbol).get('is_hk')
        native = str(symbol).strip().upper().removeprefix('HK.').removesuffix('.HK').zfill(5) if hk else str(symbol).strip().upper().removeprefix('US.').replace('-', '.')
        result = {'status':'pending','symbol':native,'source':'eastmoney_financial_statements',
                  'missing_inputs':[],'warnings':[], 'records':[]}
        if not re.fullmatch(r'\d{5}' if hk else r'[A-Z][A-Z0-9.]{0,14}',native):
            return {**result,'missing_inputs':['valid_symbol']}
        if hk:
            try:
                from tradingagents.dataflows.interface import _get_enabled_hk_data_sources
                if 'akshare' not in _get_enabled_hk_data_sources():
                    return {**result,'missing_inputs':['source_not_configured']}
                from tradingagents.dataflows.providers.hk.improved_hk import get_improved_hk_provider
                industry = get_improved_hk_provider().get_stock_info(native).get('industry')
                if not industry:
                    return {**result,'missing_inputs':['verified_nonfinancial_industry']}
                if re.search(r'银行|保险|金融|房地产投资信托|REIT', industry, re.I):
                    return {**result,'missing_inputs':['industrial_company_model_not_applicable']}
            except Exception:
                return {**result,'missing_inputs':['verified_nonfinancial_industry']}
        records = get_stock_financial_periods(native, limit=5)
        if not records: return {**result,'missing_inputs':['annual_statements']}
        latest = records[0]
        period = latest['report_period']
        raw = latest.get('raw_data',{})
        tables = {kind: rows for kind,rows in raw.items()}
        fields = {}
        for kind,rows in tables.items():
            for row in rows:
                value = _safe_float(row.get('金额'))
                if value is not None and math.isfinite(value):
                    key = (kind, str(row.get('项目代码')), row.get('项目名称'))
                    if key in fields and fields[key] != value:
                        return {**result,'missing_inputs':['conflicting_statement_items']}
                    fields[key] = value
        def pick(kind, code, name):
            return fields.get((kind,code,name))
        if hk:
            summary = self._query(native,'RPT_CUSTOM_HKSK_APPFN_CASHFLOW_SUMMARY',f'(SECUCODE="{native}.HK")', 1)
            meta = next((r for group in summary for r in group.get('REPORT_LIST',[])
                         if r.get('SECUCODE') == native+'.HK' and str(r.get('REPORT_DATE',''))[:10].replace('-','') == period),{})
            currency = meta.get('CURRENCY')
            tax = pick('利润表','004012001','税项');pretax=pick('利润表','004011999','除税前溢利')
            da=pick('现金流量表','001009','加:折旧及摊销')
            wc = [(code,name,v) for (kind,code,name),v in fields.items() if kind=='现金流量表' and code.startswith('002') and code!='002999']
            before=pick('现金流量表','001999','营运资金变动前经营溢利')
            after=pick('现金流量表','002999','经营产生现金')
            short=pick('资产负债表','004011010','短期贷款');long=pick('资产负债表','004020001','长期贷款')
            shares_rows=self._query(native,'RPT_HKF10_INFO_EQUITY',f'(SECUCODE="{native}.HK")',10,'CHANGE_DATE')
            share_field='TOTAL_SHARES'
            minority=pick('资产负债表','004027999','少数股东权益')
        else:
            from tradingagents.dataflows.providers.us.optimized import get_optimized_us_data_provider
            metadata=get_optimized_us_data_provider().get_financial_statements(native,'主要指标',8)
            meta=next((r for r in metadata.get('records',[]) if str(r.get('REPORT_DATE',''))[:10].replace('-','')==period),{})
            currency=meta.get('CURRENCY_ABBR') or meta.get('CURRENCY')
            if meta.get('ORGTYPE') not in (None,'一般企业'): return {**result,'missing_inputs':['industrial_company_model_not_applicable']}
            tax=pick('利润表','004013001','所得税');pretax=pick('利润表','004011999','持续经营税前利润')
            da=pick('现金流量表','001002','折旧及摊销')
            wc=[(code,name,v) for (kind,code,name),v in fields.items() if kind=='现金流量表' and code.startswith('003') and code!='003999']
            before=sum(v for (kind,code,name),v in fields.items() if kind=='现金流量表' and code.startswith('001') and not code.endswith('999'))
            after=latest.get('n_cashflow_act')
            short=pick('资产负债表','004007007','短期债务');long=pick('资产负债表','004009005','长期负债')
            shares_rows=self._query(native,'RPT_USPC10_INFO_EQUITY',f'(SECURITY_CODE="{native}")',10,'CHANGE_DATE')
            share_field='ISSUED_COMMON_SHARES'
            minority=None
        today=datetime.now().strftime('%Y-%m-%d')
        share=next((r for r in shares_rows if r.get('SECURITY_CODE') == native and
                    len(str(r.get('CHANGE_DATE',''))[:10]) == 10 and str(r.get('CHANGE_DATE',''))[:10] <= today and
                    str(r.get('NOTICE_DATE') or r.get('CHANGE_DATE') or '')[:10] <= today),{})
        shares=_safe_float(share.get(share_field))
        aliases={'人民币':'CNY','人民币元':'CNY','美元':'USD','港元':'HKD','港币':'HKD'}
        currency=aliases.get(currency,currency)
        ebit=latest.get('operate_profit');capex=latest.get('capex');cash=latest.get('money_cap')
        tax_rate=tax/pretax if tax is not None and pretax and pretax>0 else None
        for key,value in [('ebit',ebit),('depreciation_amortization',da),('capex',capex),('effective_tax_rate',tax_rate)]:
            if value is None: result['missing_inputs'].append(key)
        if tax_rate is not None and not 0<=tax_rate<=1:result['missing_inputs'].append('valid_effective_tax_rate')
        wc_sum=sum(v for code,name,v in wc)
        reconciles=bool(wc) and before is not None and after is not None and abs(before+wc_sum-after)<=max(1,abs(after)*1e-6)
        if not reconciles: result['missing_inputs'].append('reconciled_working_capital_cash_change')
        if currency not in ('USD','HKD','CNY'):result['missing_inputs'].append('reporting_currency')
        if latest.get('currency_conflict'):result['missing_inputs'].append('consistent_statement_currency')
        if str(meta.get('NOTICE_DATE') or '')[:10] > today:result['missing_inputs'].append('disclosed_statement')
        fcff=ebit*(1-tax_rate)+da-capex+wc_sum if not result['missing_inputs'] else None
        net_debt=short+long-cash if all(v is not None and v>=0 for v in [short,long,cash]) else None
        result.update(status='estimated' if fcff is not None else 'pending',fcff=fcff,net_debt=net_debt,
            total_shares=shares if shares and math.isfinite(shares) and shares>0 else None,
            minority_interest=minority,currency=currency,report_period=period,ann_date=meta.get('NOTICE_DATE'),
            shares_date=str(share.get('CHANGE_DATE') or '')[:10],amount_unit='currency_unit',shares_unit='shares',
            components={'ebit':ebit,'effective_tax_rate':tax_rate,'depreciation_amortization':da,'capex':capex,
                        'working_capital_cash_change':wc_sum,'working_capital_reconciled':reconciles,
                        'working_capital_items':wc,'short_borrowings':short,'long_borrowings':long,'cash':cash},
            field_sources=[{'statement':kind,'code':code,'name':name,'value':v} for (kind,code,name),v in fields.items()],
            records=[{'year':r.get('fiscal_year') or r['report_period'][:4],'report_period':r['report_period'],'revenue':r.get('revenue')} for r in records])
        if not meta.get('NOTICE_DATE'): result['warnings'].append('该期间元数据未返回公告日，不能用于历史时点可得性证明。')
        result['warnings'] += ['FCFF为营业利润/有效税率、折旧及营运资本变动推算的模型估计，未加回股权激励；非供应商披露FCFF。',
            '净债务仅为已识别短长期借款减现金；租赁及其他隐藏于其他负债的债务未核对，非经营资产/优先股调整未核对，估值以该口径为条件。',
            '财报与股本日期可能不同；股数非加权平均股数。']
        return result
