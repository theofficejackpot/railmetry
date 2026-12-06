CREATE TABLE IF NOT EXISTS mart.fars_fra_eval (
    threshold double precision PRIMARY KEY, labelled_crashes int, linked int, correct int,
    precision double precision, recall double precision, train_end int, n_true_pairs int, n_nonmatch_pairs int
);
