# analyze

Find joinable columns across City of Toronto Open Data packages in the `download` folder.
Only complete packages are read; incomplete ones are skipped. Ported from `scratch/main.ipynb`.

```bash
uv run analyze.py owners                          # divisions + package counts
uv run analyze.py list --owner transit            # preview a selection
uv run analyze.py run --owner parks --limit 50    # writes results/
uv run analyze.py show "Neighbourhoods - 4326::AREA_NAME"
uv run analyze.py export                          # writes joins.csv
uv run analyze.py datasets -r ../web/public/data  # (re)writes datasets.parquet for existing results
```

The data folder defaults to `../download/data` (override with `-d PATH` or `$OPEN_TORONTO_DL_ROOT`).

## Selecting packages

Filters work with `owners`, `list` and `run`. Different filters combine with AND; repeating one combines with OR.

| Option | Selects |
| --- | --- |
| `-o, --owner TEXT` | owner division contains TEXT (case-insensitive) |
| `-p, --package NAME` | a package by name, id or portal URL |
| `-P, --packages-file FILE` | packages listed one per line (`#` comments) |
| `-n, --limit N` | the first N packages by name, after the other filters |

## Results

`run` writes to `results/` (`-r PATH` to change):

| File | Contents |
| --- | --- |
| `columns.parquet` | One row per profiled column: `id` (row number), `key` (`resource_id::column`), `package`, `resource_id`, `resource`, `file`, `column`, `n_values`, `n_distinct`, `avg_length`, `samples` |
| `joins.parquet` | One row per candidate pair of columns from different files, best first: `id_a`, `id_b` (column ids, a < b), `shared` (distinct values in common), `containment_a_in_b`, `containment_b_in_a`, `jaccard`, `containment`, `score`, and the matched-row check: `verdict`, `kappa`, `support`, `evidence_a`, `evidence_b` |
| `datasets.parquet` | One row per selected package, from its portal metadata, for exploring datasets: `name`, `id`, `title`, `publisher`, `excerpt`, `description` (Markdown), `topics`, `civic_issues`, `tags` (lists of strings; `civic_issues` is often empty), `category`, `refresh_rate`, `last_refreshed` (`YYYY-MM-DD`), `columns` (every CSV column from its header, as `resource_id`, `resource`, `name`; including columns too short to profile) |
| `manifest.json` | Selection, parameters, packages analyzed with each resource's `last_modified`, counts. Written last: no manifest means an incomplete run. |

Scores, for a pair sharing `shared` distinct values:

- `containment_a_in_b = shared / n_distinct(a)` (and the reverse)
- `jaccard = shared / (n_distinct(a) + n_distinct(b) - shared)`
- `containment = max(containment_a_in_b, containment_b_in_a)`
- `score = containment × (1 + agreement) / 2`, where `agreement` comes from the matched rows (below)

With `run --idf` (experimental), shared values are weighted by rarity across datasets,
`log((1 + N) / (1 + df)) + 1`, and the containments and Jaccard use those weights. It is off by default:
on Toronto's data it barely changed anything (median score change -0.02, same ranking), because
containment compares a column's values with each other and the weights mostly cancel out.

### Matched rows

Shared values can be a coincidence (two lists of row numbers overlap), so joins with
`containment ≥ --check-min-score` (0.3) are also checked against the rows they match. If the columns
hold the same thing, the matched rows should agree on some *other* column beyond chance: rows matched
on a neighbourhood name share its number; a bike rack matched to its record by ID shares its address.

For up to `--check-units` (500) shared values, the first row holding each value is taken from both
files. Every other pair of columns `(x, y)` with overlapping values is compared with Cohen's kappa,
`(p_o − p_e) / (1 − p_e)`: observed agreement corrected for the agreement their value frequencies
would give by chance. Columns that copy the join column (equal to it, part of it or containing it on
half its rows, like the year of a date) are left out. The best pair with at least 30 values is the
join's evidence (`evidence_a`, `evidence_b`, `kappa`, `support`), and `verdict` is `agrees`
(kappa ≥ 0.8), `weak`, `chance` (≤ 0.2), or `untested` (nothing comparable), null when not checked.

The check is kept simple and strict, and blended with containment rather than trusted alone:
`agreement` is the kappa clipped to [0, 1], or 0.5 without evidence. Rows that agree keep the full
containment, untested joins keep three quarters, and joins agreeing only at chance keep half.
`agreement.py` explains the details.

There is no score threshold: every candidate pair is kept, sorted by score. To find a column's joins,
take the rows where `id_a` or `id_b` is its `id`; they are already in order.

`datasets` writes `datasets.parquet` for the packages listed in an existing results folder's manifest, reading
their metadata from the download folder, so the site's data can get it without running the analysis again.

`export` writes the same joins as a readable CSV (`joins.csv`), with package, resource, file and column
names for both sides. `show COLUMN` lists the joins of one column. COLUMN is `[PACKAGE/]RESOURCE::COLUMN`,
just `COLUMN`, a key, or the label `show` prints.

The Parquet files use Snappy compression and 32-bit integers, so JavaScript readers such as
[hyparquet](https://github.com/hyparam/hyparquet) return plain numbers.

## Files

| File | Step |
| --- | --- |
| `packages.py` | 1. Find complete packages in the download folder; select by owner / name / limit |
| `columns.py` | 2. Read CSVs and profile each column: distinct values, stats, samples |
| `joins.py` | 3-5. Presence matrix, candidate pairs, exact shared counts, scores |
| `datasets.py` | Describe the selected packages: topics, civic issues, descriptions |
| `agreement.py` | 6. Check joins against their matched rows; blend the score |
| `results.py` | Write / read a results folder |
| `views.py` | Readable views: the join table, one column's joins, column lookup |
| `analyze.py` | The command line |

## Algorithm

1. Select complete packages (see above) and their CSV files.
2. Profile every CSV column whose average value length exceeds `--min-avg-length` (6), skipping `_id`:
   its distinct values after `strip().lower()`.
3. Build a columns × values presence matrix.
4. Candidate pairs are columns from different files, each with at least `--min-distinct` (8) distinct
   values, that share a value found in at least `--min-df` (2) and at most
   `max(--max-df-floor, --max-df-fraction × columns)` columns.
5. Count exact shared values for each candidate pair and score it.
6. Check the joins against the rows they match, and blend the score (see *Matched rows*).
