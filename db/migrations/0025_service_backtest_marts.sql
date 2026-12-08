-- Persisted incremental walk-forward service backtest tables (populated by
-- r/railmetry/scripts/run_service_backtest.R) so site/pages/_backtest.qmd loads in <1s
-- instead of recomputing 402 STL+ETS origins x 10 series (~94s) on every Quarto render.

CREATE TABLE IF NOT EXISTS mart.service_backtest_forecasts (
    railroad_mark text NOT NULL,
    measure       text NOT NULL,
    origin        date NOT NULL,
    horizon       int  NOT NULL,
    method        text NOT NULL,
    forecast      double precision,
    lo80          double precision,
    hi80          double precision,
    actual        double precision,
    PRIMARY KEY (railroad_mark, measure, origin, horizon, method)
);

CREATE TABLE IF NOT EXISTS mart.service_backtest_flags (
    railroad_mark text NOT NULL,
    measure       text NOT NULL,
    period_start  date NOT NULL,
    z             double precision,
    PRIMARY KEY (railroad_mark, measure, period_start)
);
