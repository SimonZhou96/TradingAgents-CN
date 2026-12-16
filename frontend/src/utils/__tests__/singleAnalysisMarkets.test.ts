import { describe, expect, it } from 'vitest'
import { normalizeMarketForAnalysis, exchangeCodeToMarket, getMarketByStockCode } from '../market'
import { validateStockCode } from '../stockValidator'

describe('single analysis markets', () => {
  it.each([['600519', 'A股'], ['510050', 'ETF'], ['00700', '港股'], ['AAPL', '美股'], ['BRK.B', '美股']])('recognizes and validates %s', (code, market) => {
    expect(getMarketByStockCode(code)).toBe(market)
    const result = validateStockCode(code, market as 'A股' | 'ETF' | '港股' | '美股')
    expect(result.valid).toBe(true)
    expect(result.market).toBe(market)
  })
  it('normalizes foreign market aliases without falling back to A shares', () => {
    for (const alias of ['hk', 'HKEX', '港股']) expect(normalizeMarketForAnalysis(alias)).toBe('港股')
    for (const alias of ['us', 'NASDAQ', '美股']) expect(normalizeMarketForAnalysis(alias)).toBe('美股')
    expect(exchangeCodeToMarket('hk')).toBe('港股')
    expect(exchangeCodeToMarket('us')).toBe('美股')
    expect(validateStockCode('700', '港股').normalizedCode).toBe('00700')
  })
})
