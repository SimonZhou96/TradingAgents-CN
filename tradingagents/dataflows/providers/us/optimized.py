#!/usr/bin/env python3
"""
优化的美股数据获取工具
集成缓存策略，减少API调用，提高响应速度
"""

import os
import time
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from typing import Optional, Dict, Any
import yfinance as yf
import pandas as pd

# 导入缓存管理器（支持新旧路径）
try:
    from ...cache import StockDataCache
    def get_cache():
        return StockDataCache()
except ImportError:
    from ...cache_manager import get_cache

# 导入配置（支持新旧路径）
try:
    from ...config import get_config
except ImportError:
    def get_config():
        return {}

from tradingagents.config.runtime_settings import get_float, get_timezone_name
# 导入日志模块
from tradingagents.utils.logging_manager import get_logger
logger = get_logger('agents')


class OptimizedUSDataProvider:
    """优化的美股数据提供器 - 集成缓存和API限制处理"""

    def __init__(self):
        self.cache = get_cache()
        self.config = get_config()
        self.last_api_call = 0
        self.min_api_interval = get_float("TA_US_MIN_API_INTERVAL_SECONDS", "ta_us_min_api_interval_seconds", 1.0)

        # 🔥 初始化数据源管理器（从数据库读取配置）
        try:
            from tradingagents.dataflows.data_source_manager import USDataSourceManager
            self.us_manager = USDataSourceManager()
            logger.info(f"✅ 美股数据源管理器初始化成功")
        except Exception as e:
            logger.warning(f"⚠️ 美股数据源管理器初始化失败: {e}，将使用默认顺序")
            self.us_manager = None

        logger.info(f"📊 优化美股数据提供器初始化完成")

    def get_daily_data(self, symbol: str, start_date: str, end_date: str, source: Optional[str] = None) -> Optional[pd.DataFrame]:
        """
        获取美股日线数据 (返回 DataFrame)
        统一返回格式: columns=['date', 'open', 'high', 'low', 'close', 'volume']
        """
        symbol = symbol.strip().upper().removeprefix('US.').replace('-', '.')
        logger.info(f"📈 获取美股DataFrame数据: {symbol} ({start_date} 到 {end_date})")

        if source is None and self.us_manager:
            try:
                source_order = self.us_manager._get_data_source_priority_order(symbol)
                for candidate in source_order:
                    if candidate.value not in ('akshare', 'yfinance', 'alpha_vantage'):
                        continue
                    frame = self.get_daily_data(symbol, start_date, end_date, source=candidate.value)
                    if frame is not None and not frame.empty:
                        return frame
            except Exception as exc:
                logger.warning('美股DataFrame降级查询失败: %s', type(exc).__name__)
            return None
        if source == 'akshare':
            try:
                import akshare as ak
                import json
                try:
                    cache_key = self.cache.find_cached_stock_data(symbol=symbol, start_date=start_date,
                        end_date=end_date, data_source='akshare_sina', max_age_hours=24)
                    cached = self.cache.load_stock_data(cache_key) if cache_key else None
                    cached = json.loads(cached) if cached else None
                    if not isinstance(cached, dict) or cached.get('start_date') != start_date or cached.get('end_date') != end_date:
                        cached = None
                except Exception:
                    cached = None
                frame = pd.DataFrame(cached['records']) if cached else ak.stock_us_hist_sina(
                    symbol=symbol.upper().removeprefix('US.'), period='daily', adjust='qfq')
                frame.columns = [str(column).lower() for column in frame.columns]
                required = ['date', 'open', 'high', 'low', 'close', 'volume']
                if not all(column in frame.columns for column in required):
                    raise ValueError('新浪美股返回缺少OHLCV字段')
                frame = frame[required].copy()
                frame['date'] = pd.to_datetime(frame['date'], errors='coerce')
                for column in required[1:]:
                    frame[column] = pd.to_numeric(frame[column], errors='coerce')
                frame = frame.replace([float('inf'), float('-inf')], float('nan')).dropna().sort_values('date').drop_duplicates('date', keep='last')
                frame = frame[(frame['date'] >= pd.Timestamp(start_date)) & (frame['date'] <= pd.Timestamp(end_date))]
                frame = frame[(frame[['open','high','low','close']] > 0).all(axis=1) & (frame['volume'] >= 0)]
                frame = frame[(frame['high'] >= frame[['open','close','low']].max(axis=1)) &
                              (frame['low'] <= frame[['open','close','high']].min(axis=1))]
                if frame.empty:
                    raise ValueError('新浪美股请求区间无有效行情')
                frame['date'] = frame['date'].dt.strftime('%Y-%m-%d')
                try:
                    self.cache.save_stock_data(symbol=symbol, data=json.dumps({'start_date': start_date, 'end_date': end_date,
                        'records': json.loads(frame.to_json(orient='records'))}),
                        start_date=start_date, end_date=end_date, data_source='akshare_sina')
                except Exception:
                    logger.warning('新浪美股缓存写入失败，保留已取得行情')
                return frame
            except Exception as exc:
                logger.warning('新浪美股数据不可用 %s: %s', symbol, type(exc).__name__)
                if source == 'akshare':
                    return None

        if source != 'alpha_vantage':
            # 0. 尝试从缓存获取
            try:
                # 查找缓存 (Yahoo Finance)
                cache_key = self.cache.find_cached_stock_data(
                    symbol=symbol,
                    start_date=start_date,
                    end_date=end_date,
                    data_source="yfinance",
                    max_age_hours=24  # 美股数据缓存24小时
                )
            
                if cache_key:
                    df = self.cache.load_stock_data(cache_key)
                    if df is not None and not df.empty:
                        # 确保日期列格式正确
                        if 'date' not in df.columns and isinstance(df.index, pd.DatetimeIndex):
                            df = df.reset_index()
                            df.rename(columns={'index': 'date', 'Date': 'date'}, inplace=True)
                    
                        # 确保列名小写
                        df.columns = [c.lower() for c in df.columns]
                    
                        # 确保包含所需列
                        required_cols = ['date', 'open', 'high', 'low', 'close', 'volume']
                        if all(col in df.columns for col in required_cols):
                            # 格式化日期
                            if pd.api.types.is_datetime64_any_dtype(df['date']):
                                df['date'] = df['date'].dt.strftime('%Y-%m-%d')
                        
                            df = df[required_cols]
                            logger.info(f"✅ [缓存] 获取美股DataFrame成功: {symbol} ({len(df)}条)")
                            return df
            except Exception as e:
                logger.warning(f"⚠️ 读取缓存失败: {e}")

            # 1. 尝试使用 Yahoo Finance (最常用且返回 DataFrame)
            try:
                self._wait_for_rate_limit()
                ticker = yf.Ticker(symbol.upper().removeprefix('US.').replace('.', '-'))
                df = ticker.history(start=start_date, end=end_date, timeout=10)
            
                if not df.empty:
                    # 重置索引，将 Date 变为列
                    df = df.reset_index()
                
                    # 标准化列名
                    df.columns = [c.lower() for c in df.columns]
                
                    # 确保包含所需列
                    required_cols = ['date', 'open', 'high', 'low', 'close', 'volume']
                    if all(col in df.columns for col in required_cols):
                        # 格式化日期列为字符串
                        df['date'] = df['date'].dt.strftime('%Y-%m-%d')
                    
                        # 选择并排序列
                        df = df[required_cols]
                    
                        # 保存到缓存
                        try:
                            self.cache.save_stock_data(
                                symbol=symbol,
                                data=df,
                                start_date=start_date,
                                end_date=end_date,
                                data_source="yfinance"
                            )
                        except Exception as e:
                            logger.warning(f"⚠️ 保存缓存失败: {e}")
                    
                        logger.info(f"✅ [Yahoo Finance] 获取美股DataFrame成功: {symbol} ({len(df)}条)")
                        return df
            except Exception as e:
                logger.error(f"❌ [Yahoo Finance] 获取DataFrame失败: {e}")

        if source == 'yfinance':
            return None

        # 2. 如果 YFinance 失败，尝试 Alpha Vantage
        try:
            self._wait_for_rate_limit()
            from tradingagents.dataflows.providers.us.alpha_vantage_common import get_api_key
            import requests
            
            api_key = get_api_key()
            if api_key:
                url = "https://www.alphavantage.co/query"
                params = {
                    "function": "TIME_SERIES_DAILY",
                    "symbol": symbol.upper(),
                    "apikey": api_key,
                    "outputsize": "full"
                }
                response = requests.get(url, params=params, timeout=30)
                if response.status_code == 200:
                    data = response.json()
                    ts = data.get("Time Series (Daily)", {})
                    if ts:
                        df = pd.DataFrame.from_dict(ts, orient='index')
                        df.index = pd.to_datetime(df.index)
                        df = df.sort_index()
                        df = df[(df.index >= start_date) & (df.index <= end_date)]
                        
                        if not df.empty:
                            df = df.reset_index()
                            df.columns = ['date', 'open', 'high', 'low', 'close', 'volume']
                            df['date'] = df['date'].dt.strftime('%Y-%m-%d')
                            # 转换数值类型
                            for col in ['open', 'high', 'low', 'close', 'volume']:
                                df[col] = df[col].astype(float)
                                
                            logger.info(f"✅ [Alpha Vantage] 获取美股DataFrame成功: {symbol} ({len(df)}条)")
                            return df
        except Exception as e:
            logger.error(f"❌ [Alpha Vantage] 获取DataFrame失败: {e}")

        logger.warning(f"⚠️ 无法获取美股DataFrame数据: {symbol}")
        return None

    def get_financial_statements(self, symbol: str, statement_type: str, limit: int = 4, period: str = '年报') -> Dict[str, Any]:
        """查询美股三表或主要指标；按供应商财年/期间缓存，不推算缺失数据。"""
        import json
        symbol = symbol.strip().upper().removeprefix('US.').replace('-', '.')
        period = '年报' if period == '年度' else period
        statement_type = '综合损益表' if statement_type == '利润表' else statement_type
        if period not in ('年报', '单季报', '累计季报') or statement_type not in ('综合损益表', '资产负债表', '现金流量表', '主要指标'):
            return {}
        limit = max(1, min(int(limit), 8))
        try:
            if not self.us_manager or not any(source.value == 'akshare' for source in self.us_manager._get_data_source_priority_order(symbol)):
                return {}
        except Exception:
            return {}
        source = f'akshare_us_financial_{statement_type}_{period}'
        payload = None
        try:
            key = self.cache.find_cached_stock_data(symbol=symbol, data_source=source, max_age_hours=24)
            data = self.cache.load_stock_data(key) if key else None
            cached = json.loads(data) if data else None
            if isinstance(cached, dict) and cached.get('symbol') == symbol and cached.get('period') == period:
                if cached.get('status') == 'ok':
                    payload = cached
                elif time.time() - cached.get('timestamp', 0) < 60:
                    return {}
        except Exception:
            pass
        if payload is None:
            try:
                import akshare as ak
                self._wait_for_rate_limit()
                frame = (ak.stock_financial_us_analysis_indicator_em(symbol=symbol, indicator=period)
                         if statement_type == '主要指标' else
                         ak.stock_financial_us_report_em(symbol=symbol, indicator=statement_type, period=period))
                date_column = 'REPORT_DATE' if statement_type == '主要指标' else '报告期'
                if frame is None or frame.empty or date_column not in frame.columns:
                    raise ValueError('没有可用美股财报期间')
                frame = frame.copy()
                frame[date_column] = pd.to_datetime(frame[date_column], errors='coerce').dt.strftime('%Y-%m-%d')
                frame = frame[frame[date_column].notna() & (frame[date_column] <= datetime.now().strftime('%Y-%m-%d'))]
                dates = sorted(frame[date_column].unique(), reverse=True)[:8]
                frame = frame[frame[date_column].isin(dates)].sort_values(date_column, ascending=False)
                if statement_type != '主要指标':
                    frame = frame[[column for column in ('报告期', '报告类型', '报告期名称', '项目代码', '项目名称', '金额') if column in frame]]
                payload = {'status': 'ok', 'symbol': symbol, 'source': 'akshare_eastmoney_us',
                           'statement_type': statement_type, 'period': period, 'timestamp': time.time(),
                           'records': json.loads(frame.to_json(orient='records', date_format='iso', force_ascii=False)),
                           'note': '保留供应商原始金额；财年不等于日历年，报告期不等于公告日期；币种按对应期间指标元数据。'}
                if not payload['records']:
                    raise ValueError('没有已结束的美股财报期间')
            except Exception as exc:
                logger.warning('美股财报不可用 %s %s: %s', symbol, statement_type, type(exc).__name__)
                payload = {'status': 'unavailable', 'symbol': symbol, 'period': period,
                           'timestamp': time.time(), 'records': []}
            try:
                self.cache.save_stock_data(symbol=symbol, data=json.dumps(payload, ensure_ascii=False), data_source=source)
            except Exception:
                logger.warning('美股财报缓存写入失败，保留查询结果')
            if payload['status'] != 'ok':
                return {}
        date_column = 'REPORT_DATE' if statement_type == '主要指标' else '报告期'
        records = payload.get('records', [])
        dates = sorted({row[date_column] for row in records}, reverse=True)[:limit]
        result = {**payload, 'records': [row for row in records if row[date_column] in dates]}
        if statement_type != '主要指标':
            metadata = self.get_financial_statements(symbol, '主要指标', 8, period=period)
            result['period_metadata'] = {
                row['REPORT_DATE'].replace('-', ''): {
                    'currency': row.get('CURRENCY'), 'currency_abbr': row.get('CURRENCY_ABBR'),
                    'ann_date': str(row.get('NOTICE_DATE') or '')[:10].replace('-', '') or None,
                    'fiscal_year': str(row.get('REPORT_TYPE') or '')[:4],
                    'name': row.get('SECURITY_NAME_ABBR'), 'org_type': row.get('ORGTYPE'),
                    'indicators': {key: row.get(key) for key in ('ROE_AVG','ROA','GROSS_PROFIT_RATIO','NET_PROFIT_RATIO','CURRENT_RATIO','SPEED_RATIO','DEBT_ASSET_RATIO','TOTAL_ASSETS_TR')},
                } for row in metadata.get('records', [])
            }
            if not result['period_metadata']:
                result['warnings'] = ['未取得对应期间的币种及公告日期，不假定财报以美元编制。']
        return result

    def _wait_for_rate_limit(self):
        """等待API限制"""
        current_time = time.time()
        time_since_last_call = current_time - self.last_api_call

        if time_since_last_call < self.min_api_interval:
            wait_time = self.min_api_interval - time_since_last_call
            logger.info(f"⏳ API限制等待 {wait_time:.1f}s...")
            time.sleep(wait_time)

        self.last_api_call = time.time()

    def get_stock_data(self, symbol: str, start_date: str, end_date: str,
                      force_refresh: bool = False) -> str:
        """
        获取美股数据 - 优先使用缓存

        Args:
            symbol: 股票代码
            start_date: 开始日期 (YYYY-MM-DD)
            end_date: 结束日期 (YYYY-MM-DD)
            force_refresh: 是否强制刷新缓存

        Returns:
            格式化的股票数据字符串
        """
        symbol = symbol.strip().upper().removeprefix('US.').replace('-', '.')
        logger.info(f"📈 获取美股数据: {symbol} ({start_date} 到 {end_date})")

        # 检查缓存（除非强制刷新）
        if not force_refresh:
            # 🔥 按照数据源优先级顺序查找缓存
            from ...data_source_manager import get_us_data_source_manager, USDataSource
            us_manager = get_us_data_source_manager()

            # 获取数据源优先级顺序
            priority_order = us_manager._get_data_source_priority_order(symbol)

            # 数据源名称映射
            source_name_mapping = {
                USDataSource.ALPHA_VANTAGE: "alpha_vantage",
                USDataSource.YFINANCE: "yfinance",
                USDataSource.AKSHARE: "akshare",
                USDataSource.FINNHUB: "finnhub",
            }

            # 按优先级顺序查找缓存
            for source in priority_order:
                if source == USDataSource.MONGODB:
                    continue  # MongoDB 缓存单独处理

                source_name = source_name_mapping.get(source)
                if source_name:
                    cache_key = self.cache.find_cached_stock_data(
                        symbol=symbol,
                        start_date=start_date,
                        end_date=end_date,
                        data_source=source_name
                    )

                    if cache_key:
                        cached_data = self.cache.load_stock_data(cache_key)
                        if isinstance(cached_data, str) and f'数据期间: {start_date} 至 {end_date}' in cached_data and '[MARKET_DATA_UNAVAILABLE]' not in cached_data:
                            logger.info(f"⚡ [数据来源: 缓存-{source_name}] 从缓存加载美股数据: {symbol}")
                            return cached_data

        # 缓存未命中，从API获取 - 使用数据源管理器的优先级顺序
        formatted_data = None
        data_source = None

        # 🔥 从数据源管理器获取优先级顺序
        if self.us_manager:
            try:
                source_priority = self.us_manager._get_data_source_priority_order(symbol)
                logger.info(f"📊 [美股数据源优先级] 从数据库读取: {[s.value for s in source_priority]}")
            except Exception as e:
                logger.warning(f"⚠️ 获取数据源优先级失败: {e}，使用默认顺序")
                source_priority = None
        else:
            source_priority = None

        # 如果没有配置优先级，使用默认顺序
        if source_priority is None:
            # 默认顺序：yfinance > alpha_vantage > finnhub
            from tradingagents.dataflows.data_source_manager import USDataSource
            source_priority = [USDataSource.YFINANCE, USDataSource.ALPHA_VANTAGE, USDataSource.FINNHUB]
            logger.info(f"📊 [美股数据源优先级] 使用默认顺序: {[s.value for s in source_priority]}")

        # 按优先级尝试各个数据源
        for source in source_priority:
            try:
                source_name = source.value
                logger.info(f"🌐 [数据来源: API调用-{source_name.upper()}] 尝试从 {source_name.upper()} 获取数据: {symbol}")
                self._wait_for_rate_limit()

                # 根据数据源类型调用不同的方法
                if source_name == 'futu':
                    from ..futu import get_stock_data
                    formatted_data = get_stock_data(symbol, start_date, end_date)
                elif source_name == 'finnhub':
                    formatted_data = self._get_data_from_finnhub(symbol, start_date, end_date)
                elif source_name == 'alpha_vantage':
                    formatted_data = self._get_data_from_alpha_vantage(symbol, start_date, end_date)
                elif source_name == 'akshare':
                    formatted_data = self._get_data_from_akshare(symbol, start_date, end_date)
                elif source_name == 'yfinance':
                    formatted_data = self._get_data_from_yfinance(symbol, start_date, end_date)
                else:
                    logger.warning(f"⚠️ 未知的数据源类型: {source_name}")
                    continue

                if formatted_data and "❌" not in formatted_data and "[MARKET_DATA_UNAVAILABLE]" not in formatted_data:
                    data_source = source_name
                    logger.info(f"✅ [数据来源: API调用成功-{source_name.upper()}] {source_name.upper()} 数据获取成功: {symbol}")
                    break  # 成功获取数据，跳出循环
                else:
                    logger.warning(f"⚠️ [数据来源: API失败-{source_name.upper()}] {source_name.upper()} 数据获取失败，尝试下一个数据源")
                    formatted_data = None

            except Exception as e:
                logger.error(f"❌ [数据来源: API异常-{source.value.upper()}] {source.value.upper()} API调用失败: {e}")
                formatted_data = None
                continue  # 尝试下一个数据源

        # 如果所有API都失败，生成备用数据
        if not formatted_data:
            error_msg = "所有美股数据源都不可用"
            logger.error(f"❌ [数据来源: 所有API失败] {error_msg}")
            logger.warning(f"⚠️ [数据来源: 备用数据] 生成备用数据: {symbol}")
            return self._generate_fallback_data(symbol, start_date, end_date, error_msg)

        try:
            self.cache.save_stock_data(symbol=symbol, data=formatted_data, start_date=start_date,
                                       end_date=end_date, data_source=data_source)
        except Exception:
            logger.warning('美股分析缓存写入失败，保留已取得行情')
        return formatted_data

    def _format_stock_data(self, symbol: str, data: pd.DataFrame,
                          start_date: str, end_date: str, data_source: str = "Yahoo Finance API") -> str:
        """格式化股票数据为字符串"""

        # 移除时区信息
        if data.index.tz is not None:
            data.index = data.index.tz_localize(None)

        # 四舍五入数值
        numeric_columns = ["Open", "High", "Low", "Close", "Adj Close"]
        for col in numeric_columns:
            if col in data.columns:
                data[col] = data[col].round(2)

        from tradingagents.tools.analysis.indicators import add_all_indicators
        data = add_all_indicators(data, close_col='Close', high_col='High', low_col='Low')
        data = data.loc[(data.index >= pd.Timestamp(start_date)) & (data.index <= pd.Timestamp(end_date))].copy()
        if data.empty:
            return '[MARKET_DATA_UNAVAILABLE] 请求区间没有有效美股行情'

        # 获取最新价格和统计信息
        latest_price = data['Close'].iloc[-1]
        price_change = data['Close'].iloc[-1] - data['Close'].iloc[0]
        price_change_pct = (price_change / data['Close'].iloc[0]) * 100

        # 🔥 使用统一的技术指标计算函数
        # 注意：美股数据列名是大写的 Close, High, Low
        from tradingagents.tools.analysis.indicators import add_all_indicators


        # 获取最新技术指标
        latest = data.iloc[-1]

        # 格式化输出
        result = f"""# {symbol} 美股数据分析

## 📊 基本信息
- 股票代码: {symbol}
- 数据期间: {start_date} 至 {end_date}
- 数据条数: {len(data)}条
- 实际数据日期: {data.index[-1].strftime("%Y-%m-%d")}
- 最新价格: ${latest_price:.2f}
- 期间涨跌: ${price_change:+.2f} ({price_change_pct:+.2f}%)

## 📈 价格统计
- 期间最高: ${data['High'].max():.2f}
- 期间最低: ${data['Low'].min():.2f}
- 平均成交量: {data['Volume'].mean():,.0f}

## 🔍 技术指标（最新值）
**移动平均线**:
- MA5: ${latest['ma5']:.2f}
- MA10: ${latest['ma10']:.2f}
- MA20: ${latest['ma20']:.2f}
- MA60: ${latest['ma60']:.2f}

**MACD指标**:
- DIF: {latest['macd_dif']:.2f}
- DEA: {latest['macd_dea']:.2f}
- MACD: {latest['macd']:.2f}

**RSI指标**:
- RSI(14): {latest['rsi']:.2f}

**布林带**:
- 上轨: ${latest['boll_upper']:.2f}
- 中轨: ${latest['boll_mid']:.2f}
- 下轨: ${latest['boll_lower']:.2f}

## 📋 最近5日数据
{data[['Open', 'High', 'Low', 'Close', 'Volume']].tail().to_string()}

数据来源: {data_source}
更新时间: {datetime.now(ZoneInfo(get_timezone_name())).strftime('%Y-%m-%d %H:%M:%S')}
"""

        return result

    def _try_get_old_cache(self, symbol: str, start_date: str, end_date: str) -> Optional[str]:
        """尝试获取过期的缓存数据作为备用"""
        try:
            # 查找任何相关的缓存，不考虑TTL
            for metadata_file in self.cache.metadata_dir.glob(f"*_meta.json"):
                try:
                    import json
                    with open(metadata_file, 'r', encoding='utf-8') as f:
                        metadata = json.load(f)

                    if (metadata.get('symbol') == symbol and
                        metadata.get('data_type') == 'stock_data' and
                        metadata.get('market_type') == 'us'):

                        cache_key = metadata_file.stem.replace('_meta', '')
                        cached_data = self.cache.load_stock_data(cache_key)
                        if cached_data:
                            return cached_data + "\n\n⚠️ 注意: 使用的是过期缓存数据"
                except Exception:
                    continue
        except Exception:
            pass

        return None

    def _get_data_from_finnhub(self, symbol: str, start_date: str, end_date: str) -> str:
        """从FINNHUB API获取股票数据"""
        try:
            import finnhub
            import os
            from datetime import datetime, timedelta


            # 获取API密钥
            api_key = os.getenv('FINNHUB_API_KEY')
            if not api_key:
                return None

            client = finnhub.Client(api_key=api_key)

            # 获取实时报价
            quote = client.quote(symbol.upper())
            if not quote or 'c' not in quote:
                return None

            # 获取公司信息
            profile = client.company_profile2(symbol=symbol.upper())
            company_name = profile.get('name', symbol.upper()) if profile else symbol.upper()

            # 格式化数据
            current_price = quote.get('c', 0)
            change = quote.get('d', 0)
            change_percent = quote.get('dp', 0)

            formatted_data = f"""# {symbol.upper()} 美股数据分析

## 📊 实时行情
- 股票名称: {company_name}
- 当前价格: ${current_price:.2f}
- 涨跌额: ${change:+.2f}
- 涨跌幅: {change_percent:+.2f}%
- 开盘价: ${quote.get('o', 0):.2f}
- 最高价: ${quote.get('h', 0):.2f}
- 最低价: ${quote.get('l', 0):.2f}
- 前收盘: ${quote.get('pc', 0):.2f}
- 更新时间: {datetime.now(ZoneInfo(get_timezone_name())).strftime('%Y-%m-%d %H:%M:%S')}

## 📈 数据概览
- 数据期间: {start_date} 至 {end_date}
- 数据来源: FINNHUB API (实时数据)
- 当前价位相对位置: {((current_price - quote.get('l', current_price)) / max(quote.get('h', current_price) - quote.get('l', current_price), 0.01) * 100):.1f}%
- 日内振幅: {((quote.get('h', 0) - quote.get('l', 0)) / max(quote.get('pc', 1), 0.01) * 100):.2f}%

生成时间: {datetime.now(ZoneInfo(get_timezone_name())).strftime('%Y-%m-%d %H:%M:%S')}
"""

            return formatted_data

        except Exception as e:
            logger.error(f"❌ FINNHUB数据获取失败: {e}")
            return None

    def _get_data_from_akshare(self, symbol: str, start_date: str, end_date: str) -> Optional[str]:
        warmup_start = (pd.Timestamp(start_date) - pd.Timedelta(days=252)).strftime('%Y-%m-%d')
        frame = self.get_daily_data(symbol, warmup_start, end_date, source='akshare')
        if frame is None or frame.empty:
            return None
        frame = frame.copy()
        frame['date'] = pd.to_datetime(frame['date'])
        frame = frame.set_index('date').rename(columns=str.title)
        return self._format_stock_data(symbol, frame, start_date, end_date, data_source="AKShare/新浪（前复权日线）")

    def _get_data_from_yfinance(self, symbol: str, start_date: str, end_date: str) -> str:
        """从 Yahoo Finance API 获取股票数据"""
        try:
            # 获取数据
            ticker = yf.Ticker(symbol.upper().removeprefix('US.').replace('.', '-'))
            data = ticker.history(start=start_date, end=end_date, timeout=10)

            if data.empty:
                error_msg = f"未找到股票 '{symbol}' 在 {start_date} 到 {end_date} 期间的数据"
                logger.error(f"❌ Yahoo Finance数据为空: {error_msg}")
                return None

            # 格式化数据
            formatted_data = self._format_stock_data(symbol, data, start_date, end_date)
            return formatted_data

        except Exception as e:
            logger.error(f"❌ Yahoo Finance数据获取失败: {e}")
            return None

    def _get_data_from_alpha_vantage(self, symbol: str, start_date: str, end_date: str) -> str:
        """从 Alpha Vantage API 获取股票数据"""
        try:
            from tradingagents.dataflows.providers.us.alpha_vantage_common import get_api_key
            import requests
            from datetime import datetime

            # 获取 API Key
            api_key = get_api_key()
            if not api_key:
                logger.warning("⚠️ Alpha Vantage API Key 未配置")
                return None

            # 调用 Alpha Vantage API (TIME_SERIES_DAILY)
            url = f"https://www.alphavantage.co/query"
            params = {
                "function": "TIME_SERIES_DAILY",
                "symbol": symbol.upper(),
                "apikey": api_key,
                "outputsize": "full"  # 获取完整历史数据
            }

            response = requests.get(url, params=params, timeout=30)
            response.raise_for_status()
            data_json = response.json()

            # 检查错误
            if "Error Message" in data_json:
                logger.error(f"❌ Alpha Vantage API 错误: {data_json['Error Message']}")
                return None

            if "Note" in data_json:
                logger.warning(f"⚠️ Alpha Vantage API 限制: {data_json['Note']}")
                return None

            # 解析时间序列数据
            time_series = data_json.get("Time Series (Daily)", {})
            if not time_series:
                logger.error("❌ Alpha Vantage 返回数据为空")
                return None

            # 转换为 DataFrame
            df = pd.DataFrame.from_dict(time_series, orient='index')
            df.index = pd.to_datetime(df.index)
            df = df.sort_index()

            # 重命名列
            df.columns = ['Open', 'High', 'Low', 'Close', 'Volume']
            df = df.astype(float)

            # 过滤日期范围
            df = df[(df.index >= start_date) & (df.index <= end_date)]

            if df.empty:
                logger.error(f"❌ Alpha Vantage 数据在指定日期范围内为空")
                return None

            # 格式化数据
            formatted_data = self._format_stock_data(symbol, df, start_date, end_date)
            return formatted_data

        except Exception as e:
            logger.error(f"❌ Alpha Vantage数据获取失败: {e}")
            return None

    def _generate_fallback_data(self, symbol: str, start_date: str, end_date: str, error_msg: str) -> str:
        """所有源失败时明确返回不可用，不生成模拟行情。"""
        return f"[MARKET_DATA_UNAVAILABLE] {symbol} 美股行情不可用：{error_msg}。请求区间 {start_date} 至 {end_date}。"


# 全局实例
_us_data_provider = None

def get_optimized_us_data_provider() -> OptimizedUSDataProvider:
    """获取全局美股数据提供器实例"""
    global _us_data_provider
    if _us_data_provider is None:
        _us_data_provider = OptimizedUSDataProvider()
    return _us_data_provider


def get_us_stock_data_cached(symbol: str, start_date: str, end_date: str,
                           force_refresh: bool = False) -> str:
    """
    获取美股数据的便捷函数

    Args:
        symbol: 股票代码
        start_date: 开始日期 (YYYY-MM-DD)
        end_date: 结束日期 (YYYY-MM-DD)
        force_refresh: 是否强制刷新缓存

    Returns:
        格式化的股票数据字符串
    """
    # 🔧 智能日期范围处理：自动扩展到配置的回溯天数，处理周末/节假日
    from tradingagents.utils.dataflow_utils import get_trading_date_range
    from app.core.config import get_settings
    from datetime import datetime

    original_start_date = start_date
    original_end_date = end_date

    # 从配置获取市场分析回溯天数（默认60天）
    try:
        settings = get_settings()
        lookback_days = settings.MARKET_ANALYST_LOOKBACK_DAYS
        logger.info(f"📅 [美股配置验证] MARKET_ANALYST_LOOKBACK_DAYS: {lookback_days}天")
    except Exception as e:
        lookback_days = 60  # 默认60天
        logger.warning(f"⚠️ [美股配置验证] 无法获取配置，使用默认值: {lookback_days}天")
        logger.warning(f"⚠️ [美股配置验证] 错误详情: {e}")

    # 使用 end_date 作为目标日期，向前回溯指定天数
    start_date, end_date = get_trading_date_range(end_date, lookback_days=lookback_days)
    start_date = original_start_date or start_date
    end_date = original_end_date or end_date

    logger.info(f"📅 [美股智能日期] 原始输入: {original_start_date} 至 {original_end_date}")
    logger.info(f"📅 [美股智能日期] 回溯天数: {lookback_days}天")
    logger.info(f"📅 [美股智能日期] 计算结果: {start_date} 至 {end_date}")
    logger.info(f"📅 [美股智能日期] 实际天数: {(datetime.strptime(end_date, '%Y-%m-%d') - datetime.strptime(start_date, '%Y-%m-%d')).days}天")

    provider = get_optimized_us_data_provider()
    return provider.get_stock_data(symbol, start_date, end_date, force_refresh)
