import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import (
    create_engine, event, Column, String, Integer, Float, BigInteger,
    Date, DateTime, Text, UniqueConstraint, Index, text
)
from sqlalchemy.orm import declarative_base, sessionmaker

_TZ = ZoneInfo('Asia/Taipei')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'data', 'stocks.db')
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

engine = create_engine(
    f'sqlite:///{DB_PATH}',
    connect_args={'check_same_thread': False},
    pool_size=2,
    max_overflow=2,
)


# Zeabur's container is memory-constrained (mmap/page cache blew past its
# limit before — see below), but the Windows dev box this also runs on has
# plenty of RAM to spare. Gate the aggressive cap to the actual deployment
# target (Linux container) instead of punishing local dev with the same
# tiny cache, which turns the market-summary query's ~8000 correlated
# subquery calls against the now multi-million-row daily_prices into a
# disk-thrashing, multi-minute request.
_IS_CLOUD = sys.platform != 'win32'


@event.listens_for(engine, 'connect')
def _set_sqlite_pragma(dbapi_conn, _):
    """Cap SQLite's per-connection memory use (mmap/page cache) so large
    queries against the multi-year DB don't blow past the container's
    memory limit."""
    cur = dbapi_conn.cursor()
    if _IS_CLOUD:
        cur.execute('PRAGMA mmap_size=0')
        cur.execute('PRAGMA cache_size=-2000')   # ~2MB page cache
        cur.execute('PRAGMA temp_store=FILE')
    else:
        cur.execute('PRAGMA cache_size=-131072')  # ~128MB page cache
        cur.execute('PRAGMA temp_store=MEMORY')
    # WAL: readers no longer block a writer's commit (the default rollback
    # journal does — a long-running read like compute_expert_scores() could
    # stall a concurrent backfill/crawler write past any busy_timeout).
    # journal_mode is stored in the db file itself, but PRAGMA is idempotent
    # so setting it on every connect is harmless and self-healing if the
    # file is ever replaced/restored without WAL.
    # BUT: WAL needs shared-memory (mmap) support from the filesystem the db
    # file lives on, and fails outright on some network-attached volumes
    # (exactly the kind a PaaS persistent volume often is) — wrapped so a
    # deployment whose volume doesn't support it still boots on the plain
    # rollback journal instead of crashing every worker at connect time,
    # before any log line can even be written.
    try:
        cur.execute('PRAGMA journal_mode=WAL')
    except Exception:
        pass
    # Belt-and-suspenders: wait instead of immediately raising "database is
    # locked" for the cases WAL doesn't fully cover (two simultaneous writers).
    cur.execute('PRAGMA busy_timeout=30000')
    cur.close()


SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


class Stock(Base):
    __tablename__ = 'stocks'
    code     = Column(String(10), primary_key=True)
    name     = Column(String(50), nullable=False)
    market   = Column(String(10), nullable=False)  # TWSE | TPEX
    industry = Column(String(50))
    updated_at = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class DailyPrice(Base):
    __tablename__ = 'daily_prices'
    __table_args__ = (
        UniqueConstraint('stock_code', 'date'),
        Index('ix_dp_code_date', 'stock_code', 'date'),
    )
    id         = Column(Integer, primary_key=True, autoincrement=True)
    stock_code = Column(String(10), nullable=False)
    date       = Column(Date, nullable=False)
    open       = Column(Float)
    high       = Column(Float)
    low        = Column(Float)
    close      = Column(Float)
    volume     = Column(BigInteger)
    change     = Column(Float)
    change_pct = Column(Float)
    per             = Column(Float)   # 本益比（FinMind TaiwanStockPER）
    pbr             = Column(Float)   # 股價淨值比
    dividend_yield  = Column(Float)   # 殖利率 %


class MonthlyRevenue(Base):
    __tablename__ = 'monthly_revenue'
    __table_args__ = (
        UniqueConstraint('stock_code', 'year', 'month'),
        Index('ix_mr_code', 'stock_code'),
    )
    id          = Column(Integer, primary_key=True, autoincrement=True)
    stock_code  = Column(String(10), nullable=False)
    year        = Column(Integer, nullable=False)
    month       = Column(Integer, nullable=False)
    revenue     = Column(BigInteger)   # 單位：千元
    revenue_yoy = Column(Float)        # 年增率 %
    revenue_mom = Column(Float)        # 月增率 %
    start_price = Column(Float)        # 首次寫入當天收盤價
    turnaround_signal = Column(Integer)  # 1=潛在虧轉盈候選（最新一季EPS<0 且本月營收年增>=20%）
    updated_at  = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class QuarterlyFinancial(Base):
    __tablename__ = 'quarterly_financials'
    __table_args__ = (
        UniqueConstraint('stock_code', 'year', 'quarter'),
        Index('ix_qf_code', 'stock_code'),
    )
    id               = Column(Integer, primary_key=True, autoincrement=True)
    stock_code       = Column(String(10), nullable=False)
    year             = Column(Integer, nullable=False)
    quarter          = Column(Integer, nullable=False)  # 1–4
    revenue          = Column(BigInteger)   # 千元
    operating_income = Column(BigInteger)   # 千元
    net_income       = Column(BigInteger)   # 千元
    eps              = Column(Float)        # 元/股
    updated_at       = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class InstitutionalTrade(Base):
    """三大法人買賣超（日資料），來源 FinMind TaiwanStockInstitutionalInvestorsBuySell。
    單位：股。dealer_buy/sell 已把 Dealer_self + Dealer_Hedging 加總。"""
    __tablename__ = 'institutional_trades'
    __table_args__ = (
        UniqueConstraint('stock_code', 'date'),
        Index('ix_it_code_date', 'stock_code', 'date'),
    )
    id          = Column(Integer, primary_key=True, autoincrement=True)
    stock_code  = Column(String(10), nullable=False)
    date        = Column(Date, nullable=False)
    foreign_buy  = Column(BigInteger)
    foreign_sell = Column(BigInteger)
    trust_buy    = Column(BigInteger)
    trust_sell   = Column(BigInteger)
    dealer_buy   = Column(BigInteger)
    dealer_sell  = Column(BigInteger)


class MarginTrade(Base):
    """融資融券餘額（日資料），來源 FinMind TaiwanStockMarginPurchaseShortSale
    （bulk 模式：一次呼叫回傳當天全市場）。單位：張。主力吸貨規則用「融資
    餘額 20 日變化」判斷籌碼是否從散戶（融資）手上流出。"""
    __tablename__ = 'margin_trades'
    __table_args__ = (
        UniqueConstraint('stock_code', 'date'),
        Index('ix_mt_code_date', 'stock_code', 'date'),
    )
    id              = Column(Integer, primary_key=True, autoincrement=True)
    stock_code      = Column(String(10), nullable=False)
    date            = Column(Date, nullable=False)
    margin_balance  = Column(Integer)   # MarginPurchaseTodayBalance
    margin_limit    = Column(Integer)   # MarginPurchaseLimit
    short_balance   = Column(Integer)   # ShortSaleTodayBalance


class BrokerTrade(Base):
    """券商分點單日買賣超，來源 FinMind TaiwanStockTradingDailyReport（回傳的
    是逐價位明細，同一券商同一天可能有多筆不同成交價的列）——爬蟲端依
    securities_trader_id 加總 buy/sell 股數後才存這裡，見 crawler.py
    crawl_broker_trades()。只對「目前有出現在任一使用者自選清單」的股票抓取
    （這個 dataset 一檔一天就近千筆原始資料，全市場排程不現實也沒必要），不是
    像 institutional_trades 那樣的全市場資料。"""
    __tablename__ = 'broker_trades'
    __table_args__ = (
        UniqueConstraint('stock_code', 'date', 'broker_id'),
        Index('ix_bt_code_date', 'stock_code', 'date'),
    )
    id          = Column(Integer, primary_key=True, autoincrement=True)
    stock_code  = Column(String(10), nullable=False)
    date        = Column(Date, nullable=False)
    broker_id   = Column(String(10), nullable=False)
    broker_name = Column(String(50))
    buy_volume  = Column(BigInteger)
    sell_volume = Column(BigInteger)
    buy_price   = Column(Float)   # 加權平均買進價
    sell_price  = Column(Float)   # 加權平均賣出價


class HoldingConcentration(Base):
    """股權分散表（週資料），來源 FinMind TaiwanStockHoldingSharesPer。
    pct_* 為該張數門檻(含)以上／以下各級距 percent 加總，門檻對應
    FinMind HoldingSharesLevel 的股數分界（400,001/600,001/800,001/1,000,001 股）。"""
    __tablename__ = 'holding_concentration'
    __table_args__ = (
        UniqueConstraint('stock_code', 'date'),
        Index('ix_hc_code_date', 'stock_code', 'date'),
    )
    id          = Column(Integer, primary_key=True, autoincrement=True)
    stock_code  = Column(String(10), nullable=False)
    date        = Column(Date, nullable=False)
    pct_1000up  = Column(Float)   # >=1,000,001股 (1000張以上)
    pct_800up   = Column(Float)   # >=800,001股
    pct_600up   = Column(Float)   # >=600,001股
    pct_400up   = Column(Float)   # >=400,001股
    pct_200down = Column(Float)   # <=200,000股 (200張以下)
    pct_100down = Column(Float)   # <=100,000股


class FinancialExtra(Base):
    """季資料，補足 quarterly_financials 沒有的資產負債表/現金流量表/毛利項目。
    來源 FinMind TaiwanStockBalanceSheet + TaiwanStockFinancialStatements +
    TaiwanStockCashFlowsStatement。獨立於 quarterly_financials（MOPS 來源），
    用 (stock_code, year, quarter) 對齊但不混用兩個資料來源。單位：千元。"""
    __tablename__ = 'financial_extra'
    __table_args__ = (
        UniqueConstraint('stock_code', 'year', 'quarter'),
        Index('ix_fe_code', 'stock_code'),
    )
    id                    = Column(Integer, primary_key=True, autoincrement=True)
    stock_code            = Column(String(10), nullable=False)
    year                  = Column(Integer, nullable=False)
    quarter               = Column(Integer, nullable=False)
    inventories           = Column(BigInteger)
    accounts_receivable   = Column(BigInteger)
    current_assets        = Column(BigInteger)
    current_liabilities   = Column(BigInteger)
    liabilities           = Column(BigInteger)
    equity                = Column(BigInteger)
    total_assets          = Column(BigInteger)
    long_term_borrowings  = Column(BigInteger)
    capital_stock         = Column(BigInteger)
    gross_profit          = Column(BigInteger)
    cost_of_goods_sold    = Column(BigInteger)
    pretax_income         = Column(BigInteger)
    operating_cash_flow   = Column(BigInteger)
    interest_expense      = Column(BigInteger)
    capex                 = Column(BigInteger)
    updated_at            = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class DividendPolicy(Base):
    """個別股利分派事件，來源 FinMind TaiwanStockDividend。單位：元/股。一家
    公司一年可能配息多次（如台積電改季配息後一年4次）——刻意存成逐筆事件而
    不在爬蟲階段就加總成年度總額：FinMind 這個 dataset 的 bulk 查詢只認「單一
    日期精準命中」，range 查詢會漏資料（已用真實 API 呼叫驗證過），爬蟲只能
    逐日呼叫、逐筆累積事件；若爬蟲階段就先加總，重跑/增量爬取的時間窗選擇會
    決定加總範圍，容易重複計算或漏算。年度加總改在 experts.py 用 SQL
    GROUP BY fiscal_year 即時算。fiscal_year 由 FinMind year 欄位（民國年
    字串，如「114年第1次」）反推的西元年。payout_ratio 不在此存（會隨當年度
    EPS 陸續公布而過時），改由 experts.py 對當年度 quarterly_financials EPS
    加總即時計算。"""
    __tablename__ = 'dividend_policy'
    __table_args__ = (UniqueConstraint('stock_code', 'event_date'),)
    id             = Column(Integer, primary_key=True, autoincrement=True)
    stock_code     = Column(String(10), nullable=False)
    event_date     = Column(Date, nullable=False)
    fiscal_year    = Column(Integer, nullable=False)
    cash_dividend  = Column(Float)
    stock_dividend = Column(Float)


class DividendFillEvent(Base):
    """除權息事件，來源 FinMind TaiwanStockDividendResult。before_price 是除權
    息前一交易日收盤價（填息比較基準）；filled 由爬蟲每次執行時用目前已有的
    daily_prices 資料重新判斷（除息日之後最高收盤價 >= before_price 即算填息），
    尚未填息的舊事件會隨新股價資料進來持續重新檢查，不是一次性判斷。"""
    __tablename__ = 'dividend_fill_events'
    __table_args__ = (UniqueConstraint('stock_code', 'ex_date'),)
    id           = Column(Integer, primary_key=True, autoincrement=True)
    stock_code   = Column(String(10), nullable=False)
    ex_date      = Column(Date, nullable=False)
    before_price = Column(Float)
    filled       = Column(Integer)   # 1 = 有填息, 0/NULL = 尚未（可能之後補上）


class ExpertScore(Base):
    """達人選股：每檔股票在每套規則下的最新一次計分結果（比照 stock_ai_analysis
    只存最新快照，每次 compute_expert_scores() 覆寫）。

    entered_at/transition 是唯一跨執行「延續」的欄位（其餘全部每次覆寫）：
    compute_expert_scores() 每次執行都會讀取覆寫前的舊列，passed 狀態沒變就
    延續舊的 entered_at/transition，狀態改變（含第一次寫入）才更新成今天。
    因為 expert_scores 從未保留歷史，這個機制上線當下對「已經上榜多久」的舊
    資料無法回溯，entered_at 只能從上線那天開始準確計算。
    transition 只有 gutai_bull/gutai_bear 這對規則會用到：多方/空方訊號是
    互斥的一組，进榜當天若「上一次快照」發現該股正好在對面那個訊號上榜，
    代表是直接翻轉過來的，記錄 '空轉多'/'多轉空'；其餘情況（含其他6套規則）
    一律是 None。"""
    __tablename__ = 'expert_scores'
    __table_args__ = (UniqueConstraint('stock_code', 'expert_key'),)
    id            = Column(Integer, primary_key=True, autoincrement=True)
    stock_code    = Column(String(10), nullable=False)
    expert_key    = Column(String(30), nullable=False)
    expert_label  = Column(String(50))
    passed        = Column(Integer)     # 1 = 通過選股標準
    score         = Column(Integer)
    max_score     = Column(Integer)
    breakdown_json = Column(Text)
    entered_at    = Column(Date)        # passed 目前這個狀態（延續）從哪天開始
    transition    = Column(String(10))  # 僅 gutai_bull/gutai_bear：'空轉多' / '多轉空' / None
    computed_at   = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class DirectorHolding(Base):
    """董監持股比例，來源 TWSE OpenAPI（opendata/t187ap11_L，上市）+ TPEX
    OpenAPI（mopsfin_t187ap11_O，上櫃）。兩個都是免金鑰的官方公開資料，每次
    呼叫回傳當下最新一期全市場快照（月更新），不能用日期查歷史。
    director_shares 只加總「職稱」為董事長/副董事長/常務董事/董事/獨立董事/
    監察人「本人」的列（排除法人代表列——股份已算在法人本身那筆、本人這裡是
    0，也排除總經理/副總經理/財會主管等經理人列、以及非董監的大股東本人列）。
    shares_outstanding 用 financial_extra.capital_stock 反推（股本÷面額10元，
    絕大多數台股適用，面額非10元的少數股票會不準）。"""
    __tablename__ = 'director_holdings'
    __table_args__ = (UniqueConstraint('stock_code', 'year_month'),)
    id                 = Column(Integer, primary_key=True, autoincrement=True)
    stock_code         = Column(String(10), nullable=False)
    year_month         = Column(String(6), nullable=False)   # 民國年月，如 "11505"，比照來源本身格式
    director_shares    = Column(BigInteger)
    shares_outstanding = Column(BigInteger)
    holding_pct        = Column(Float)
    updated_at         = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class EtfHolding(Base):
    """受益人數前N大ETF的成份股（2026-10-25 新增，etf_down_stroke_hold 規則用）。
    哪幾檔ETF由集保 OpenData 股權分散表（id=1-5，持股分級17＝合計人數）當週
    排名決定，成份股抓 MoneyDJ 持股明細（月底全持股，只有名稱沒有代號，用
    stocks.name 對回代號）。每次爬取整表覆蓋，只留最新一份，不存歷史。"""
    __tablename__ = 'etf_holdings'
    __table_args__ = (UniqueConstraint('etf_code', 'stock_code'),)
    id            = Column(Integer, primary_key=True, autoincrement=True)
    etf_code      = Column(String(10), nullable=False)
    etf_rank      = Column(Integer)          # 受益人數排名（1起算）
    etf_holders   = Column(Integer)          # 受益人數
    stock_code    = Column(String(10), nullable=False)
    weight        = Column(Float)            # 持股比例 %
    data_date     = Column(String(10))       # MoneyDJ 持股資料日期，如 "2026/09/30"
    updated_at    = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class User(Base):
    __tablename__ = 'users'
    id            = Column(Integer, primary_key=True, autoincrement=True)
    username      = Column(String(50), unique=True, nullable=False)
    password_hash = Column(String(256), nullable=False)
    created_at    = Column(DateTime, default=lambda: datetime.now(_TZ))


class Watchlist(Base):
    __tablename__ = 'watchlists'
    __table_args__ = (Index('ix_wl_user', 'user_id'),)
    id         = Column(Integer, primary_key=True, autoincrement=True)
    user_id    = Column(Integer, nullable=False)
    name       = Column(String(100), nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(_TZ))


class WatchlistStock(Base):
    __tablename__ = 'watchlist_stocks'
    __table_args__ = (
        UniqueConstraint('watchlist_id', 'stock_code'),
        Index('ix_wls_wl', 'watchlist_id'),
    )
    id           = Column(Integer, primary_key=True, autoincrement=True)
    watchlist_id = Column(Integer, nullable=False)
    stock_code   = Column(String(10), nullable=False)
    added_at     = Column(Date)   # 加入清單日期；2026-10-06 前加入的列為 NULL（自結eps<20 由公告回推，見 init_db）


class Message(Base):
    __tablename__ = 'messages'
    id         = Column(Integer, primary_key=True, autoincrement=True)
    user_id    = Column(Integer, nullable=False)
    username   = Column(String(50), nullable=False)
    content    = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(_TZ))


class VisitLog(Base):
    """One row per homepage load (see app.py's before_request hook) — lets
    the admin dashboard show who's been landing on the site (IP/time/
    referrer/UA/logged-in username if any) without needing an external
    analytics tool. Only "/" is logged, not every API/asset request."""
    __tablename__ = 'visit_logs'
    __table_args__ = (Index('ix_vl_created', 'created_at'),)
    id         = Column(Integer, primary_key=True, autoincrement=True)
    ip         = Column(String(64))
    path       = Column(String(255))
    referrer   = Column(String(500))
    user_agent = Column(String(255))
    username   = Column(String(50))   # nullable — only set if logged in at visit time
    created_at = Column(DateTime, default=lambda: datetime.now(_TZ))


class CrawlerLog(Base):
    __tablename__ = 'crawler_logs'
    id         = Column(Integer, primary_key=True, autoincrement=True)
    task       = Column(String(50), nullable=False)
    status     = Column(String(20), nullable=False)  # running | success | failed
    message    = Column(Text)
    created_at = Column(DateTime, default=lambda: datetime.now(_TZ))


class Announcement(Base):
    __tablename__ = 'announcements'
    __table_args__ = (UniqueConstraint('stock_code', 'seq_no'),)
    id            = Column(Integer, primary_key=True, autoincrement=True)
    stock_code    = Column(String(10), nullable=False)
    seq_no        = Column(String(20), nullable=False)   # MOPS SEQ_NO for dedup
    announce_date = Column(Date, nullable=False)
    announce_time = Column(String(10))
    subject       = Column(Text)
    content       = Column(Text)
    price_at_announce    = Column(Float)   # 公告日（或往前最近交易日）收盤價
    monthly_eps          = Column(Float)   # 單月EPS
    prior_year_eps       = Column(Float)   # 去年同月EPS
    eps_yoy              = Column(Float)   # 月EPS年增率 %
    turnaround           = Column(Integer) # 1 = 公告內容含「由虧轉盈/轉虧為盈」
    estimated_annual_eps = Column(Float)   # monthly_eps × 12
    estimated_pe         = Column(Float)   # price_at_announce / estimated_annual_eps，取小數點後1位
    ai_rating     = Column(String(30))   # 🔴🟠🟡🟢 + label
    ai_analysis   = Column(Text)
    created_at    = Column(DateTime, default=lambda: datetime.now(_TZ))


class StockAiAnalysis(Base):
    """On-demand AI valuation analysis for a single stock, admin-triggered
    only (never run automatically/in bulk — each row is an OpenRouter call
    the admin explicitly paid for). One row per stock_code, overwritten on
    each re-analysis — no history kept, this is a "latest snapshot" cache
    so repeat page views don't re-trigger a paid AI call."""
    __tablename__ = 'stock_ai_analysis'
    stock_code       = Column(String(10), primary_key=True)
    ai_rating        = Column(String(30))   # 🔴🟠🟡🟢 + label
    target_cheap     = Column(Float)        # 便宜價
    target_fair      = Column(Float)        # 合理價
    target_expensive = Column(Float)        # 昂貴價
    ai_analysis      = Column(Text)
    updated_at       = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class StockNote(Base):
    """Free-form personal notes per stock（管理員自己貼上分析結果的地方，不管
    來源是 ChatGPT、Claude 還是自己寫的，純文字儲存，不觸發任何 AI 呼叫，
    跟上面 StockAiAnalysis 那個「自動付費分析快取」是兩個獨立概念）。One row
    per stock_code, overwritten on each save — no history kept。"""
    __tablename__ = 'stock_notes'
    stock_code = Column(String(10), primary_key=True)
    content    = Column(Text)
    updated_at = Column(DateTime, default=lambda: datetime.now(_TZ), onupdate=lambda: datetime.now(_TZ))


class TaifexFuturesDaily(Base):
    """台指期貨（TX）每日行情，來源 FinMind TaiwanFuturesDaily。只存日盤
    （trading_session='position'）——盤後盤 settlement_price/open_interest
    恆為0，資訊價值低。contract_date 為 YYYYMM（近月/次月/季月等），不含價差
    契約（原始資料裡 contract_date 含 '/' 的列，如 '202608/202609'，是跨月
    價差單，爬蟲端直接跳過不存）。"""
    __tablename__ = 'taifex_futures_daily'
    __table_args__ = (
        UniqueConstraint('contract_date', 'date'),
        Index('ix_tfd_date', 'date'),
    )
    id               = Column(Integer, primary_key=True, autoincrement=True)
    contract_date    = Column(String(10), nullable=False)   # YYYYMM
    date             = Column(Date, nullable=False)
    open             = Column(Float)
    high             = Column(Float)
    low              = Column(Float)
    close            = Column(Float)
    spread           = Column(Float)
    spread_per       = Column(Float)
    volume           = Column(BigInteger)
    settlement_price = Column(Float)
    open_interest    = Column(BigInteger)


class TaifexOptionDaily(Base):
    """台指選擇權（TXO）每日行情，逐履約價，來源 FinMind TaiwanOptionDaily。
    只存日盤（trading_session='position'）。contract_date 命名規則：純
    YYYYMM=月契約，YYYYMMWn=週三到期週契約，YYYYMMFn=週五到期週契約——
    taifex_analysis.py 的支撐/壓力分析依這個規則分類「週三/週五/月/下月」。
    call_put 正規化為 'call'/'put'（原始資料混用英文與中文，見
    crawler_taifex.py）。資料量大（每天約3000列），只保留必要欄位。"""
    __tablename__ = 'taifex_option_daily'
    __table_args__ = (
        UniqueConstraint('contract_date', 'date', 'strike_price', 'call_put'),
        Index('ix_tod_date', 'date'),
        Index('ix_tod_contract_date', 'contract_date', 'date'),
    )
    id               = Column(Integer, primary_key=True, autoincrement=True)
    contract_date    = Column(String(10), nullable=False)
    date             = Column(Date, nullable=False)
    strike_price     = Column(Float, nullable=False)
    call_put         = Column(String(4), nullable=False)   # call / put
    open             = Column(Float)
    high             = Column(Float)
    low              = Column(Float)
    close            = Column(Float)
    volume           = Column(BigInteger)
    settlement_price = Column(Float)
    open_interest    = Column(BigInteger)


class TaifexFuturesInstitutional(Base):
    """三大法人期貨買賣（台指期貨TX），來源 FinMind
    TaiwanFuturesInstitutionalInvestors。institutional_investors 為
    '自營商'/'投信'/'外資' 其中之一。*_volume 單位：口；*_amount 單位：元。"""
    __tablename__ = 'taifex_futures_institutional'
    __table_args__ = (
        UniqueConstraint('date', 'institutional_investors'),
        Index('ix_tfi_date', 'date'),
    )
    id                                   = Column(Integer, primary_key=True, autoincrement=True)
    date                                 = Column(Date, nullable=False)
    institutional_investors              = Column(String(10), nullable=False)
    long_deal_volume                     = Column(BigInteger)
    long_deal_amount                     = Column(BigInteger)
    short_deal_volume                    = Column(BigInteger)
    short_deal_amount                    = Column(BigInteger)
    long_open_interest_balance_volume    = Column(BigInteger)
    long_open_interest_balance_amount    = Column(BigInteger)
    short_open_interest_balance_volume   = Column(BigInteger)
    short_open_interest_balance_amount   = Column(BigInteger)


class TaifexOptionInstitutional(Base):
    """三大法人選擇權買賣（台指選擇權TXO，買權/賣權分開），來源 FinMind
    TaiwanOptionInstitutionalInvestors。call_put 正規化為 'call'/'put'。"""
    __tablename__ = 'taifex_option_institutional'
    __table_args__ = (
        UniqueConstraint('date', 'call_put', 'institutional_investors'),
        Index('ix_toi_date', 'date'),
    )
    id                                   = Column(Integer, primary_key=True, autoincrement=True)
    date                                 = Column(Date, nullable=False)
    call_put                             = Column(String(4), nullable=False)
    institutional_investors              = Column(String(10), nullable=False)
    long_deal_volume                     = Column(BigInteger)
    long_deal_amount                     = Column(BigInteger)
    short_deal_volume                    = Column(BigInteger)
    short_deal_amount                    = Column(BigInteger)
    long_open_interest_balance_volume    = Column(BigInteger)
    long_open_interest_balance_amount    = Column(BigInteger)
    short_open_interest_balance_volume   = Column(BigInteger)
    short_open_interest_balance_amount   = Column(BigInteger)


class TaifexFuturesLargeTraders(Base):
    """十大交易人期貨未沖銷部位（台指期貨TX），來源 FinMind
    TaiwanFuturesOpenInterestLargeTraders。contract_type：'week'（近週）/
    YYYYMM（近月）/'all'（所有契約月份合計）。同一列同時包含「前五大/十大
    交易人」（*_trader_*）與「其中特定法人」（*_specific_*）兩組欄位——FinMind
    這個 dataset 不像期交所官方 API 拆成兩種列，一列就有完整資訊。"""
    __tablename__ = 'taifex_futures_large_traders'
    __table_args__ = (
        UniqueConstraint('date', 'contract_type'),
        Index('ix_tflt_date', 'date'),
    )
    id                                    = Column(Integer, primary_key=True, autoincrement=True)
    date                                  = Column(Date, nullable=False)
    contract_type                         = Column(String(10), nullable=False)
    buy_top5_trader_open_interest         = Column(BigInteger)
    buy_top5_trader_open_interest_per     = Column(Float)
    buy_top10_trader_open_interest        = Column(BigInteger)
    buy_top10_trader_open_interest_per    = Column(Float)
    sell_top5_trader_open_interest        = Column(BigInteger)
    sell_top5_trader_open_interest_per    = Column(Float)
    sell_top10_trader_open_interest       = Column(BigInteger)
    sell_top10_trader_open_interest_per   = Column(Float)
    market_open_interest                  = Column(BigInteger)
    buy_top5_specific_open_interest       = Column(BigInteger)
    buy_top5_specific_open_interest_per   = Column(Float)
    buy_top10_specific_open_interest      = Column(BigInteger)
    buy_top10_specific_open_interest_per  = Column(Float)
    sell_top5_specific_open_interest      = Column(BigInteger)
    sell_top5_specific_open_interest_per  = Column(Float)
    sell_top10_specific_open_interest     = Column(BigInteger)
    sell_top10_specific_open_interest_per = Column(Float)


class TaifexOptionLargeTraders(Base):
    """十大交易人選擇權未沖銷部位（台指選擇權TXO，買權/賣權分開），來源
    FinMind TaiwanOptionOpenInterestLargeTraders。欄位定義同
    TaifexFuturesLargeTraders，多一個 call_put 維度。"""
    __tablename__ = 'taifex_option_large_traders'
    __table_args__ = (
        UniqueConstraint('date', 'call_put', 'contract_type'),
        Index('ix_tolt_date', 'date'),
    )
    id                                    = Column(Integer, primary_key=True, autoincrement=True)
    date                                  = Column(Date, nullable=False)
    call_put                              = Column(String(4), nullable=False)
    contract_type                         = Column(String(10), nullable=False)
    buy_top5_trader_open_interest         = Column(BigInteger)
    buy_top5_trader_open_interest_per     = Column(Float)
    buy_top10_trader_open_interest        = Column(BigInteger)
    buy_top10_trader_open_interest_per    = Column(Float)
    sell_top5_trader_open_interest        = Column(BigInteger)
    sell_top5_trader_open_interest_per    = Column(Float)
    sell_top10_trader_open_interest       = Column(BigInteger)
    sell_top10_trader_open_interest_per   = Column(Float)
    market_open_interest                  = Column(BigInteger)
    buy_top5_specific_open_interest       = Column(BigInteger)
    buy_top5_specific_open_interest_per   = Column(Float)
    buy_top10_specific_open_interest      = Column(BigInteger)
    buy_top10_specific_open_interest_per  = Column(Float)
    sell_top5_specific_open_interest      = Column(BigInteger)
    sell_top5_specific_open_interest_per  = Column(Float)
    sell_top10_specific_open_interest     = Column(BigInteger)
    sell_top10_specific_open_interest_per = Column(Float)


class TaifexFuturesInstitutionalMini(Base):
    """三大法人小台(MTX)/微台(TMF)期貨買賣，來源 FinMind
    TaiwanFuturesInstitutionalInvestors（data_id=MTX/TMF）。單獨開一張表而不
    塞進 TaifexFuturesInstitutional，因為那張表的 UniqueConstraint 只到
    (date, institutional_investors)，隱含只存大台(TX)；這裡多一個 futures_id
    區分小台/微台。用途：跟大台淨部位合併算「約當大台」——換算比例來自台指
    期貨規格（TX 200元/點、MTX 50元/點、TMF 10元/點），約當大台 = TX淨部位 +
    MTX淨部位/4 + TMF淨部位/20。**十大交易人沒有對應的小台/微台版本**——
    TAIFEX 官方的大額交易人未沖銷部位統計本來就只公布大台，FinMind
    TaiwanFuturesOpenInterestLargeTraders 對 MTX/TMF 回傳 0 筆（已實測確認），
    這是資料源本身的限制，不是本站沒接。"""
    __tablename__ = 'taifex_futures_institutional_mini'
    __table_args__ = (
        UniqueConstraint('date', 'futures_id', 'institutional_investors'),
        Index('ix_tfim_date', 'date'),
    )
    id                                   = Column(Integer, primary_key=True, autoincrement=True)
    date                                 = Column(Date, nullable=False)
    futures_id                           = Column(String(6), nullable=False)   # MTX / TMF
    institutional_investors              = Column(String(10), nullable=False)
    long_deal_volume                     = Column(BigInteger)
    long_deal_amount                     = Column(BigInteger)
    short_deal_volume                    = Column(BigInteger)
    short_deal_amount                    = Column(BigInteger)
    long_open_interest_balance_volume    = Column(BigInteger)
    long_open_interest_balance_amount    = Column(BigInteger)
    short_open_interest_balance_volume   = Column(BigInteger)
    short_open_interest_balance_amount   = Column(BigInteger)


class TaifexOptionVix(Base):
    """臺指選擇權波動率指數（TW VIX），來源 FinMind TaiwanOptionVix。原始資料
    是盤中逐筆報價（09:00~13:45，每天約1100+筆逐15秒一筆），只保留當天
    最後一筆（13:45 收盤值）存檔，不留逐筆——這裡的用途是「每天一個代表值」
    的量表+歷史趨勢，不需要盤中走勢細節。**FinMind 這個資料集只回溯到
    2026-03-02**（實測更早的 start_date 一律回傳空陣列），推測是即時類
    資料集的保留窗口限制，非本站爬蟲遺漏，backfill 從這天開始即可。"""
    __tablename__ = 'taifex_option_vix'
    __table_args__ = (
        UniqueConstraint('date'),
        Index('ix_tov_date', 'date'),
    )
    id         = Column(Integer, primary_key=True, autoincrement=True)
    date       = Column(Date, nullable=False)
    vix        = Column(Float)
    close_time = Column(String(8))


class CnnFearGreedIndex(Base):
    """CNN Fear & Greed Index（美股恐懼貪婪指數）。來源不是 FinMind，是 CNN
    自家網頁前端打的非官方 JSON 端點
    `production.dataviz.cnn.io/index/fearandgreed/graphdata/<date>`——無公開
    文件，社群逆向工程確認可用（多個開源專案都用同一支），見
    crawler_fear_greed.py 的說明。這是本站唯一一個非台股資料源，放在期權
    籌碼分析底下只是使用情境相近（跟台指期貨收盤價一起畫圖當國際市場
    情緒參考），實際跟台指期交所無關。date 用時間戳記的 UTC 日期（約等於
    美股交易日），`rating` 是 CNN 自己的分類字串（'extreme fear'/'fear'/
    'neutral'/'greed'/'extreme greed'），前端對應中文標籤。"""
    __tablename__ = 'cnn_fear_greed_index'
    __table_args__ = (
        UniqueConstraint('date'),
        Index('ix_cfgi_date', 'date'),
    )
    id     = Column(Integer, primary_key=True, autoincrement=True)
    date   = Column(Date, nullable=False)
    score  = Column(Float)
    rating = Column(String(20))


class MarketIndex(Base):
    """TWSE 發行量加權股價指數（TAIEX）每日收盤，來源 TWSE
    `exchangeReport/FMTQIK`（每月市場成交資訊：收盤/漲跌點/成交量值）＋
    `indicesReport/MI_5MINS_HIST`（每月指數開高低收），兩支都一次回傳整月
    逐日資料、爬蟲按日期合併。股票總覽頁頂端的大盤 K 線＋纏論圖用。
    `change_pct` 是爬蟲用 change / (close - change) 推算的，TWSE 本身不提供。
    trade_value 單位元、volume 單位股（含零股/盤後/鉅額，見 TWSE 原始 notes）。"""
    __tablename__ = 'market_index'
    __table_args__ = (
        UniqueConstraint('date'),
        Index('ix_mi_date', 'date'),
    )
    id           = Column(Integer, primary_key=True, autoincrement=True)
    date         = Column(Date, nullable=False)
    open         = Column(Float)
    high         = Column(Float)
    low          = Column(Float)
    close        = Column(Float)
    change       = Column(Float)
    change_pct   = Column(Float)
    trade_value  = Column(BigInteger)
    volume       = Column(BigInteger)
    transactions = Column(BigInteger)


def _migrate_q4_to_individual(conn):
    """Convert Q4 annual cumulative data to individual Q4 by subtracting Q1+Q2+Q3."""
    for field in ('eps', 'revenue', 'operating_income', 'net_income'):
        conn.execute(text(f'''
            UPDATE quarterly_financials
            SET {field} = {field}
                - (SELECT q.{field} FROM quarterly_financials q
                   WHERE q.stock_code = quarterly_financials.stock_code
                     AND q.year = quarterly_financials.year AND q.quarter = 1)
                - (SELECT q.{field} FROM quarterly_financials q
                   WHERE q.stock_code = quarterly_financials.stock_code
                     AND q.year = quarterly_financials.year AND q.quarter = 2)
                - (SELECT q.{field} FROM quarterly_financials q
                   WHERE q.stock_code = quarterly_financials.stock_code
                     AND q.year = quarterly_financials.year AND q.quarter = 3)
            WHERE quarter = 4
              AND {field} IS NOT NULL
              AND (SELECT q.{field} FROM quarterly_financials q
                   WHERE q.stock_code = quarterly_financials.stock_code
                     AND q.year = quarterly_financials.year AND q.quarter = 1) IS NOT NULL
              AND (SELECT q.{field} FROM quarterly_financials q
                   WHERE q.stock_code = quarterly_financials.stock_code
                     AND q.year = quarterly_financials.year AND q.quarter = 2) IS NOT NULL
              AND (SELECT q.{field} FROM quarterly_financials q
                   WHERE q.stock_code = quarterly_financials.stock_code
                     AND q.year = quarterly_financials.year AND q.quarter = 3) IS NOT NULL
        '''))
    # Round eps to 2 decimal places after subtraction
    conn.execute(text('''
        UPDATE quarterly_financials SET eps = ROUND(eps, 2) WHERE quarter = 4 AND eps IS NOT NULL
    '''))


def _fix_finmind_decumulate(conn):
    """One-time repair for financial_extra rows written by an earlier,
    flawed version of crawl_finmind_financials() (crawler.py), which treated
    all six income-statement/cash-flow fields as "Q4 = annual cumulative"
    (mirroring quarterly_financials' own Q4 convention) and de-cumulated
    accordingly. Verified against real data this premise was wrong for both
    field groups, in opposite directions:

      - Income-statement fields (gross_profit/cost_of_goods_sold/
        pretax_income): FinMind already reports these as single-quarter
        values for every quarter — the old crawler wrongly subtracted
        Q1+Q2+Q3 from Q4 as if it were cumulative, corrupting ~86% of all Q4
        rows into large negative numbers (spot-checked: 2330/2317/2454/1301
        showed a negative Q4 gross margin in *every single year* on record).
        Fix: add Q1+Q2+Q3 back onto Q4.

      - Cash-flow-statement fields (operating_cash_flow/interest_expense/
        capex): FinMind reports these as year-to-date cumulative for every
        quarter (Taiwan's official cash-flow disclosure convention) — the
        old crawler never de-cumulated Q2/Q3 at all (left as raw cumulative)
        and de-cumulated Q4 by subtracting Q1+Q2+Q3 (each itself still
        cumulative), which is not the correct subtrahend. Fix, using each
        row's original pre-fix value: Q2 -= Q1, Q3 -= Q2, Q4 = Q4 + Q1 + Q2
        (derivable algebraically from the old buggy Q4 formula — no need to
        re-fetch from FinMind). Statements run Q4-then-Q3-then-Q2 so each
        still reads the not-yet-overwritten earlier quarter it needs.

    crawl_finmind_financials() itself is already fixed for future crawls;
    this only repairs historical rows already sitting in the database."""
    for field in ('gross_profit', 'cost_of_goods_sold', 'pretax_income'):
        conn.execute(text(f'''
            UPDATE financial_extra
            SET {field} = {field}
                + (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 1)
                + (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 2)
                + (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 3)
            WHERE quarter = 4
              AND {field} IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 1) IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 2) IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 3) IS NOT NULL
        '''))

    for field in ('operating_cash_flow', 'interest_expense', 'capex'):
        # Q4 = Q4 + Q1 + Q2 (original values) — must run before Q2 is
        # overwritten by the statement below.
        conn.execute(text(f'''
            UPDATE financial_extra
            SET {field} = {field}
                + (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 1)
                + (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 2)
            WHERE quarter = 4
              AND {field} IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 1) IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 2) IS NOT NULL
        '''))
        # Q3 = Q3 - Q2 (original value) — must run before Q2 is overwritten
        # by the statement below.
        conn.execute(text(f'''
            UPDATE financial_extra
            SET {field} = {field}
                - (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 2)
            WHERE quarter = 3
              AND {field} IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 2) IS NOT NULL
        '''))
        # Q2 = Q2 - Q1 — run last.
        conn.execute(text(f'''
            UPDATE financial_extra
            SET {field} = {field}
                - (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 1)
            WHERE quarter = 2
              AND {field} IS NOT NULL
              AND (SELECT q.{field} FROM financial_extra q
                   WHERE q.stock_code = financial_extra.stock_code
                     AND q.year = financial_extra.year AND q.quarter = 1) IS NOT NULL
        '''))


def _fix_garbled_broker_names(conn):
    """Repair broker_trades.broker_name rows where FinMind's own upstream
    data occasionally substitutes a literal '?' for a Chinese character —
    confirmed against a live call to TaiwanStockTradingDailyReport: the same
    broker_id (e.g. 6010/6012/601d, all "奔亞" branches) intermittently comes
    back as "?亞"/"?亞網路"/"?亞鑫豐" instead of the correct name on some
    dates and not others, for the exact same stock/date/id combination — this
    is corruption already present in FinMind's response, not a decode bug on
    our side (verified: forcing resp.encoding='utf-8' made no difference).
    Not migration-gated (runs every startup, cheap on this table's size) —
    broker_trades keeps growing daily and the same intermittent corruption
    could reappear for any broker_id in the future, not just the ones fixed
    once at the time this function was written."""
    bad_ids = conn.execute(text(
        "SELECT DISTINCT broker_id FROM broker_trades WHERE broker_name LIKE '?%'"
    )).scalars().all()
    for broker_id in bad_ids:
        clean = conn.execute(text('''
            SELECT broker_name FROM broker_trades
            WHERE broker_id = :bid AND broker_name NOT LIKE '?%'
            GROUP BY broker_name ORDER BY COUNT(*) DESC LIMIT 1
        '''), {'bid': broker_id}).scalar()
        if clean:
            conn.execute(text('''
                UPDATE broker_trades SET broker_name = :clean
                WHERE broker_id = :bid AND broker_name LIKE '?%'
            '''), {'clean': clean, 'bid': broker_id})


def init_db():
    Base.metadata.create_all(engine)

    # Schema migrations tracking table
    with engine.connect() as conn:
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name TEXT PRIMARY KEY,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        '''))
        conn.commit()

    # Migration: add start_price column if not present
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE monthly_revenue ADD COLUMN start_price REAL'))
            conn.commit()
        except Exception:
            pass  # Column already exists

    # Migration: add updated_at columns if not present
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE monthly_revenue ADD COLUMN updated_at DATETIME'))
            conn.commit()
        except Exception:
            pass  # Column already exists
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE quarterly_financials ADD COLUMN updated_at DATETIME'))
            conn.commit()
        except Exception:
            pass  # Column already exists

    # Migration: add turnaround_signal column if not present
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE monthly_revenue ADD COLUMN turnaround_signal INTEGER'))
            conn.commit()
        except Exception:
            pass  # Column already exists

    # Backfill: fill start_price for existing rows that have revenue but no start_price
    with engine.connect() as conn:
        conn.execute(text('''
            UPDATE monthly_revenue
            SET start_price = (
                SELECT dp.close FROM daily_prices dp
                WHERE dp.stock_code = monthly_revenue.stock_code
                ORDER BY dp.date DESC LIMIT 1
            )
            WHERE start_price IS NULL
              AND revenue IS NOT NULL
        '''))
        conn.commit()

    # Backfill: compute turnaround_signal for each stock's latest monthly_revenue
    # row using data already in the DB. Needed once after the column was added —
    # existing rows start out NULL and only get recomputed the next time
    # crawl_monthly_revenue() actually runs for that stock, which could be a
    # full day away. Only touches each stock's latest row since that's the only
    # one _SUMMARY_SQL ever reads; safe to rerun (no-op once NULL rows are gone).
    with engine.connect() as conn:
        conn.execute(text('''
            UPDATE monthly_revenue
            SET turnaround_signal = CASE
                WHEN revenue_yoy >= 20 AND (
                    SELECT q.eps FROM quarterly_financials q
                    WHERE q.stock_code = monthly_revenue.stock_code AND q.eps IS NOT NULL
                    ORDER BY q.year DESC, q.quarter DESC LIMIT 1
                ) < 0
                THEN 1 ELSE 0
            END
            WHERE turnaround_signal IS NULL
              AND (year * 100 + month) = (
                  SELECT MAX(year * 100 + month) FROM monthly_revenue mr2
                  WHERE mr2.stock_code = monthly_revenue.stock_code
              )
        '''))
        conn.commit()

    # Migration: fix Q4 annual EPS/revenue → individual Q4 (subtract Q1+Q2+Q3)
    with engine.connect() as conn:
        done = conn.execute(text(
            "SELECT COUNT(*) FROM schema_migrations WHERE name='q4_annual_to_individual'"
        )).scalar()
        if not done:
            _migrate_q4_to_individual(conn)
            conn.execute(text("INSERT INTO schema_migrations(name) VALUES('q4_annual_to_individual')"))
            conn.commit()

    # Migration: repair financial_extra rows corrupted by the old (wrong)
    # FinMind Q4/cumulative de-cumulation logic — see _fix_finmind_decumulate
    # docstring for the full story.
    with engine.connect() as conn:
        done = conn.execute(text(
            "SELECT COUNT(*) FROM schema_migrations WHERE name='fix_finmind_decumulate'"
        )).scalar()
        if not done:
            _fix_finmind_decumulate(conn)
            conn.execute(text("INSERT INTO schema_migrations(name) VALUES('fix_finmind_decumulate')"))
            conn.commit()

    # Migration: crawl_finmind_financials() used to de-cumulate cash-flow
    # fields by subtracting only the PREVIOUS quarter (Q3 - Q2) instead of all
    # prior quarters (Q3 - Q1 - Q2), so every Q3 row written after
    # fix_finmind_decumulate (only 2026Q3, crawled 2026-11-30) holds Q1+Q3.
    # True Q3 = stored - Q1. If Q1 or Q2 was missing at crawl time the stored
    # value is unrecoverable (raw YTD or unknown subtrahend) -> NULL. No Q4
    # row was written after that migration, so Q4 needs no repair. Can't
    # re-fetch instead: FinMind's bulk mode needs the lapsed paid plan.
    with engine.connect() as conn:
        done = conn.execute(text(
            "SELECT COUNT(*) FROM schema_migrations WHERE name='fix_cf_q3_subtrahend'"
        )).scalar()
        if not done:
            since = conn.execute(text(
                "SELECT applied_at FROM schema_migrations WHERE name='fix_finmind_decumulate'"
            )).scalar()
            if since:
                for f in ('operating_cash_flow', 'interest_expense', 'capex'):
                    conn.execute(text(f'''
                        UPDATE financial_extra SET {f} = (
                            SELECT CASE WHEN q1.{f} IS NOT NULL AND q2.{f} IS NOT NULL
                                        THEN financial_extra.{f} - q1.{f} END
                            FROM financial_extra q1, financial_extra q2
                            WHERE q1.stock_code = financial_extra.stock_code AND q1.year = financial_extra.year
                              AND q1.quarter = 1
                              AND q2.stock_code = financial_extra.stock_code AND q2.year = financial_extra.year
                              AND q2.quarter = 2)
                        WHERE quarter = 3 AND {f} IS NOT NULL AND updated_at > :since
                    '''), {'since': since})
            conn.execute(text("INSERT INTO schema_migrations(name) VALUES('fix_cf_q3_subtrahend')"))
            conn.commit()

    # Migration: add new announcements columns (redesigned, AI-free crawler)
    with engine.connect() as conn:
        for col, coltype in (('price_at_announce', 'REAL'), ('prior_year_eps', 'REAL'),
                              ('estimated_annual_eps', 'REAL')):
            try:
                conn.execute(text(f'ALTER TABLE announcements ADD COLUMN {col} {coltype}'))
                conn.commit()
            except Exception:
                pass  # Column already exists

    # Migration: add back ai_rating / ai_analysis (AI re-introduced,
    # this time enriching deterministically-parsed rows instead of
    # inventing the numbers itself)
    with engine.connect() as conn:
        for col, coltype in (('ai_rating', 'VARCHAR(30)'), ('ai_analysis', 'TEXT')):
            try:
                conn.execute(text(f'ALTER TABLE announcements ADD COLUMN {col} {coltype}'))
                conn.commit()
            except Exception:
                pass  # Column already exists

    # Migration: add OHLC to market_index (first shipped close-only, K-line
    # chart added a day later; the scheduler backfills the NULL history)
    with engine.connect() as conn:
        for col in ('open', 'high', 'low'):
            try:
                conn.execute(text(f'ALTER TABLE market_index ADD COLUMN {col} REAL'))
                conn.commit()
            except Exception:
                pass  # Column already exists

    # Migration: add per/pbr/dividend_yield columns to daily_prices (達人選股,
    # FinMind TaiwanStockPER)
    with engine.connect() as conn:
        for col in ('per', 'pbr', 'dividend_yield'):
            try:
                conn.execute(text(f'ALTER TABLE daily_prices ADD COLUMN {col} REAL'))
                conn.commit()
            except Exception:
                pass  # Column already exists

    # Migration: add entered_at/transition to expert_scores (股泰多方/空方
    # 訊號的入榜日期 + 翻轉標記)
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE expert_scores ADD COLUMN entered_at DATE'))
            conn.commit()
        except Exception:
            pass  # Column already exists
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE expert_scores ADD COLUMN transition VARCHAR(10)'))
            conn.commit()
        except Exception:
            pass  # Column already exists

    # Migration: backfill missing daily_prices.change/change_pct from each
    # stock's own previous trading day's close (same "recompute from data
    # already in the DB" pattern as start_price/turnaround_signal). A block
    # of rows (2026-06-15 to 2026-07-03) ended up with change/change_pct
    # left NULL despite close/OHLCV being populated — this backfills them
    # once. Rows with no previous day at all (first row ever for that stock)
    # legitimately stay NULL, same as before.
    with engine.connect() as conn:
        done = conn.execute(text(
            "SELECT COUNT(*) FROM schema_migrations WHERE name='backfill_price_change'"
        )).scalar()
        if not done:
            conn.execute(text('''
                WITH prev AS (
                    SELECT id, close,
                           LAG(close) OVER (PARTITION BY stock_code ORDER BY date) AS prev_close
                    FROM daily_prices
                )
                UPDATE daily_prices
                SET change = ROUND(daily_prices.close - prev.prev_close, 2),
                    change_pct = ROUND((daily_prices.close - prev.prev_close) / prev.prev_close * 100, 2)
                FROM prev
                WHERE daily_prices.id = prev.id
                  AND daily_prices.change_pct IS NULL
                  AND prev.prev_close IS NOT NULL
                  AND prev.prev_close != 0
            '''))
            conn.execute(text("INSERT INTO schema_migrations(name) VALUES('backfill_price_change')"))
            conn.commit()

    # Migration: one-time wipe of announcements rows written by the old
    # AI-rating design (different schema semantics, e.g. estimated_pe was
    # computed from today's price instead of the announce-date price).
    with engine.connect() as conn:
        done = conn.execute(text(
            "SELECT COUNT(*) FROM schema_migrations WHERE name='clear_old_announcements'"
        )).scalar()
        if not done:
            conn.execute(text('DELETE FROM announcements'))
            conn.execute(text("INSERT INTO schema_migrations(name) VALUES('clear_old_announcements')"))
            conn.commit()

    # watchlist_stocks.added_at（2026-10-06）：新欄位 + 一次性回推「自結eps<20」
    # 清單既有股票的入榜日期。這份清單由 /rate-announcements 依「自結公告預估
    # 本益比介於0~20」自動加入（規則 2026-09-07 開始），所以入榜日期＝該股
    # 2026-09-07 之後第一筆符合條件的公告日；若沒有（清單建立時就預先放入
    # 的股票），退而取最近一筆符合條件的公告日；都沒有則維持 NULL。
    with engine.connect() as conn:
        try:
            conn.execute(text('ALTER TABLE watchlist_stocks ADD COLUMN added_at DATE'))
            conn.commit()
        except Exception:
            pass
    with engine.connect() as conn:
        done = conn.execute(text(
            "SELECT COUNT(*) FROM schema_migrations WHERE name='backfill_wl_eps20_added_at'"
        )).scalar()
        if not done:
            conn.execute(text('''
                UPDATE watchlist_stocks
                SET added_at = COALESCE(
                    (SELECT MIN(a.announce_date) FROM announcements a
                     WHERE a.stock_code = watchlist_stocks.stock_code
                       AND a.estimated_pe > 0 AND a.estimated_pe < 20
                       AND a.announce_date >= '2026-09-07'),
                    (SELECT MAX(a.announce_date) FROM announcements a
                     WHERE a.stock_code = watchlist_stocks.stock_code
                       AND a.estimated_pe > 0 AND a.estimated_pe < 20))
                WHERE added_at IS NULL
                  AND watchlist_id IN (SELECT id FROM watchlists WHERE name = '自結eps<20')
            '''))
            conn.execute(text("INSERT INTO schema_migrations(name) VALUES('backfill_wl_eps20_added_at')"))
            conn.commit()

    # Repair broker_trades rows corrupted by FinMind's own intermittent
    # '?'-in-place-of-a-character bug — see _fix_garbled_broker_names docstring.
    with engine.connect() as conn:
        _fix_garbled_broker_names(conn)
        conn.commit()
