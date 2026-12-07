-- Versioned model run registry and persisted crossing-model outputs.
-- Decouples Quarto page rendering from model fitting so pages load identical, audited numbers
-- with explicit data as-of dates and parameters.

CREATE TABLE IF NOT EXISTS mart.model_run (
    run_id          bigserial PRIMARY KEY,
    model_family    text NOT NULL,                  -- e.g. 'crossing_risk'
    variant         text NOT NULL,                  -- e.g. 'current_all', 'current_public_atgrade', 'asof_public_atgrade'
    data_as_of      date NOT NULL,
    train_start     int,
    train_end       int,
    test_start      int,
    test_end        int,
    params          jsonb NOT NULL DEFAULT '{}'::jsonb,
    metrics         jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS model_run_family_idx
    ON mart.model_run (model_family, variant, created_at DESC);

CREATE TABLE IF NOT EXISTS mart.crossing_model_eval (
    run_id           bigint NOT NULL REFERENCES mart.model_run (run_id) ON DELETE CASCADE,
    model            text NOT NULL,                 -- 'pois', 'nb', 'xgb', 'exposure_only'
    top_share        double precision,              -- 0.01, 0.05, 0.10 (NULL for deviance-only row)
    capture          double precision,
    poisson_deviance double precision,
    dispersion       double precision,
    nb_theta         double precision,
    n_crossings      int,
    n_incidents_test int
);

CREATE INDEX IF NOT EXISTS crossing_model_eval_run_idx
    ON mart.crossing_model_eval (run_id);

CREATE TABLE IF NOT EXISTS mart.crossing_model_scores (
    run_id            bigint NOT NULL REFERENCES mart.model_run (run_id) ON DELETE CASCADE,
    crossing_id       text NOT NULL,
    state             text,
    latitude          double precision,
    longitude         double precision,
    trains_per_day    double precision,
    aadt              double precision,
    y_train           int NOT NULL,
    y_test            int NOT NULL,
    pred_pois         double precision,
    pred_nb           double precision,
    pred_xgb          double precision,
    PRIMARY KEY (run_id, crossing_id)
);

CREATE INDEX IF NOT EXISTS crossing_model_scores_rank_idx
    ON mart.crossing_model_scores (run_id, pred_xgb DESC);
