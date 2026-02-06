import sqlite3
import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_PATH = os.getenv("DATABASE_PATH", "./trading.db")


def get_db() -> sqlite3.Connection:
    """Get a database connection with WAL mode and row factory."""
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Initialize database with schema and seed data."""
    conn = get_db()
    cursor = conn.cursor()

    # ── Market instruments ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS instruments (
            symbol TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT 'NSE',
            lot_size INTEGER NOT NULL DEFAULT 1,
            tick_size REAL NOT NULL DEFAULT 0.05,
            circuit_limit_pct REAL NOT NULL DEFAULT 5.0,
            adv REAL NOT NULL DEFAULT 0,
            sector TEXT,
            is_active INTEGER NOT NULL DEFAULT 1
        )
    """)

    # ── Clients / counterparties ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            client_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            credit_limit REAL NOT NULL DEFAULT 0,
            position_limit INTEGER NOT NULL DEFAULT 0,
            restricted_symbols TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            risk_aversion INTEGER NOT NULL DEFAULT 50,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── Client trading accounts ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            account_name TEXT NOT NULL,
            account_type TEXT NOT NULL DEFAULT 'CASH',
            is_default INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (client_id) REFERENCES clients(client_id)
        )
    """)

    # ── Orders (parent) ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            parent_order_id TEXT,
            client_id TEXT NOT NULL,
            account_id TEXT,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL CHECK(direction IN ('BUY', 'SELL')),
            order_type TEXT NOT NULL CHECK(order_type IN ('MARKET', 'LIMIT', 'STOP_LOSS')),
            quantity INTEGER NOT NULL CHECK(quantity > 0),
            filled_quantity INTEGER NOT NULL DEFAULT 0,
            limit_price REAL,
            stop_price REAL,
            algo_type TEXT CHECK(algo_type IN ('NONE', 'POV', 'VWAP', 'ICEBERG')),
            algo_params TEXT DEFAULT '{}',
            start_time TEXT,
            end_time TEXT,
            order_notes TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK(status IN ('PENDING','VALIDATED','WORKING','PARTIALLY_FILLED',
                                 'FILLED','CANCELLED','REJECTED','EXPIRED')),
            avg_fill_price REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (client_id) REFERENCES clients(client_id),
            FOREIGN KEY (symbol) REFERENCES instruments(symbol),
            FOREIGN KEY (parent_order_id) REFERENCES orders(order_id)
        )
    """)

    # ── Executions / fills ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS executions (
            execution_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            fill_price REAL NOT NULL,
            fill_quantity INTEGER NOT NULL CHECK(fill_quantity > 0),
            venue TEXT DEFAULT 'NSE',
            executed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(order_id)
        )
    """)

    # ── Live market data snapshots ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS market_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            bid REAL NOT NULL,
            ask REAL NOT NULL,
            ltp REAL NOT NULL,
            volume INTEGER NOT NULL DEFAULT 0,
            volatility REAL NOT NULL DEFAULT 0,
            avg_trade_size REAL NOT NULL DEFAULT 0,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (symbol) REFERENCES instruments(symbol)
        )
    """)

    # ── Order audit trail ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS order_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(order_id)
        )
    """)

    # ── Indexes ──
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_client ON orders(client_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_symbol ON orders(symbol)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_parent ON orders(parent_order_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_account ON orders(account_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_executions_order ON executions(order_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_market_data_symbol ON market_data(symbol)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_accounts_client ON accounts(client_id)")

    conn.commit()

    # ── Seed instruments ──
    instruments = [
        ("RELIANCE", "Reliance Industries", "NSE", 1, 0.05, 5.0, 5000000, "Energy"),
        ("TCS", "Tata Consultancy Services", "NSE", 1, 0.05, 5.0, 3000000, "IT"),
        ("INFY", "Infosys Limited", "NSE", 1, 0.05, 5.0, 4000000, "IT"),
        ("HDFCBANK", "HDFC Bank", "NSE", 1, 0.05, 5.0, 6000000, "Banking"),
        ("ICICIBANK", "ICICI Bank", "NSE", 1, 0.05, 5.0, 4500000, "Banking"),
        ("SBIN", "State Bank of India", "NSE", 1, 0.05, 5.0, 8000000, "Banking"),
        ("BHARTIARTL", "Bharti Airtel", "NSE", 1, 0.05, 5.0, 3500000, "Telecom"),
        ("ITC", "ITC Limited", "NSE", 1, 0.05, 5.0, 7000000, "FMCG"),
        ("TATAMOTORS", "Tata Motors", "NSE", 1, 0.05, 5.0, 5500000, "Auto"),
        ("WIPRO", "Wipro Limited", "NSE", 1, 0.05, 5.0, 2500000, "IT"),
    ]
    for inst in instruments:
        cursor.execute("""
            INSERT OR IGNORE INTO instruments (symbol, name, exchange, lot_size, tick_size, circuit_limit_pct, adv, sector)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, inst)

    # ── Seed clients ── (with risk_aversion: 0=aggressive, 100=conservative)
    clients = [
        ("CLIENT_XYZ", "XYZ Capital Partners", 50000000, 500000, "", "EOD compliance pattern. Regularly sends orders at market close.", 60),
        ("CLIENT_ABC", "ABC Asset Management", 30000000, 300000, "", "Prefers stealth execution. Minimize market impact.", 75),
        ("CLIENT_DEF", "DEF Hedge Fund", 100000000, 1000000, "", "Benchmarks against arrival price. Large block orders.", 40),
        ("CLIENT_GHI", "GHI Pension Fund", 80000000, 800000, "TATAMOTORS", "Conservative. Restricted from auto sector.", 85),
        ("CLIENT_JKL", "JKL Proprietary Trading", 20000000, 200000, "", "High frequency. Small to mid-size orders.", 15),
    ]
    for client in clients:
        cursor.execute("""
            INSERT OR IGNORE INTO clients (client_id, name, credit_limit, position_limit, restricted_symbols, notes, risk_aversion)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, client)

    # ── Seed trading accounts ──
    accounts = [
        ("ACC_XYZ_CASH", "CLIENT_XYZ", "XYZ Cash Equities", "CASH", 1),
        ("ACC_XYZ_MARGIN", "CLIENT_XYZ", "XYZ Margin Account", "MARGIN", 0),
        ("ACC_ABC_CASH", "CLIENT_ABC", "ABC Primary", "CASH", 1),
        ("ACC_ABC_DERIV", "CLIENT_ABC", "ABC Derivatives", "DERIVATIVES", 0),
        ("ACC_ABC_CUSTODY", "CLIENT_ABC", "ABC Custody", "CUSTODY", 0),
        ("ACC_DEF_PRIME", "CLIENT_DEF", "DEF Prime Brokerage", "PRIME", 1),
        ("ACC_DEF_MARGIN", "CLIENT_DEF", "DEF Margin", "MARGIN", 0),
        ("ACC_GHI_PENSION", "CLIENT_GHI", "GHI Pension Fund", "CASH", 1),
        ("ACC_GHI_ETF", "CLIENT_GHI", "GHI ETF Basket", "CASH", 0),
        ("ACC_JKL_PROP", "CLIENT_JKL", "JKL Prop Trading", "MARGIN", 1),
        ("ACC_JKL_MM", "CLIENT_JKL", "JKL Market Making", "MARGIN", 0),
    ]
    for acc in accounts:
        cursor.execute("""
            INSERT OR IGNORE INTO accounts (account_id, client_id, account_name, account_type, is_default)
            VALUES (?, ?, ?, ?, ?)
        """, acc)

    conn.commit()
    conn.close()
    print("Database initialized successfully.")


if __name__ == "__main__":
    init_db()
