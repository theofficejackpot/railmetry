-- Point-in-time field-wise crossing snapshots (2014-12-31 for 2015-2021 train, 2021-12-31 for
-- 2022-2025 test) and churn-audit summary table. Populated by `railkit build-crossing-snapshots`
-- once both clean.fra_crossing_inventory and clean.fra_crossing_history are loaded.

CREATE TABLE IF NOT EXISTS mart.crossing_snapshots (
    as_of_date              date NOT NULL,
    crossing_id             text NOT NULL,
    is_open                 boolean NOT NULL,
    crossing_type           text,
    crossing_position       text,
    state                   text,
    railroad_code           text,
    latitude                double precision,
    longitude               double precision,
    trains_per_day          double precision,
    day_thru_trains         double precision,
    night_thru_trains       double precision,
    switching_trains        double precision,
    trains_per_year         int,
    aadt                    double precision,
    aadt_year               int,
    wd_code                 text,
    signs_or_signals        text,
    gate_configuration      text,
    install_date_active_wa  text,
    whistle_ban             text,
    illuminated             text,
    channel_median          text,
    max_timetable_speed     double precision,
    main_tracks             int,
    crossing_angle          text,
    traffic_lanes           int,
    highway_near            text,
    highway_speed_limit     double precision,
    development_type        text,
    highway_paved           text,
    asof_revision_date      date,
    only_sentinel           boolean NOT NULL,
    n_revisions             int NOT NULL,
    PRIMARY KEY (as_of_date, crossing_id)
);

CREATE INDEX IF NOT EXISTS crossing_snapshots_pop_idx
    ON mart.crossing_snapshots (as_of_date, is_open, crossing_type, crossing_position);

CREATE TABLE IF NOT EXISTS mart.crossing_churn_audit (
    field_name              text PRIMARY KEY,
    bucket                  text NOT NULL,
    n_revised_no_crash      int NOT NULL,
    n_changed_no_crash      int NOT NULL,
    churn_no_crash          double precision,
    n_revised_after_crash   int NOT NULL,
    n_changed_after_crash   int NOT NULL,
    churn_after_crash       double precision,
    churn_ratio             double precision,
    null_rate_pre2015       double precision,
    null_rate_post2015      double precision,
    computed_at             timestamptz NOT NULL DEFAULT now()
);
