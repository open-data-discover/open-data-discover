"""Step 6: check joins against the rows they match.

A Join only says that two Columns share values. If they really hold the same thing, the rows they
match should also agree on some *other* column more often than chance: rows matched on a ward name
agree on the ward number, and a bike rack matched to its record by ID agrees on its address. Rows
matched on a coincidental overlap (two row counters, or ward numbers against neighbourhood numbers)
agree only at chance.

For a join of column ``a`` (in file A) with column ``b`` (in file B):

1. **Units** are shared values, with one row per value on each side (the first row holding it). At
   most ``max_units`` are used: the shared values with the smallest hashes. Every join picks by the
   same hash, so the samples of one column's joins mostly coincide, and each file is read once with
   only a small part of it kept.
2. Every other column ``x`` of A is compared with every other column ``y`` of B whose values overlap
   (over the units, at least ``min_overlap`` of either one's distinct values are in the other).
   Over the units where both are filled (the pair's *support*):

       p_o   = share of units where x = y
       p_e   = sum over values v of f_x(v) * f_y(v)     (agreement expected by chance)
       kappa = (p_o - p_e) / (1 - p_e)

   Columns that copy the join column are left out, since they agree by construction once rows
   are matched on it: equal to it, part of it or containing it on at least half of its rows (the
   year of a date, the name in ``Name (N)``; parts of at least 4 characters).
3. The join's evidence is its best-agreeing pair with support >= ``min_support``.

``verdict``:

* ``agrees``: kappa >= ``agree`` (0.8). The tables describe the same things through this join.
* ``chance``: kappa <= ``chance`` (0.2) for every comparable pair. Nothing agrees beyond chance,
  which is strong evidence against the join when the tables have related columns.
* ``weak``: in between.
* ``untested``: no comparable pair of columns with enough support. No evidence either way.

Joins with a containment below ``min_score`` are not checked (verdict null).

The check is deliberately simple, so it is blended with containment rather than trusted alone.
``containment`` keeps the containment score of ``joins.py``, and ``score`` becomes

    score = containment * (1 + agreement) / 2

with ``agreement`` the kappa clipped to [0, 1], or ``UNTESTED`` (0.5) when there is none. A join
whose rows agree keeps its containment; one whose rows agree only at chance keeps half of it.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy import sparse
from tqdm import tqdm

from columns import EXCLUDED_COLUMNS, read_csv

log = logging.getLogger(__name__)

AGREEMENT_FIELDS = ["containment", "support", "kappa", "evidence_a", "evidence_b", "verdict"]
COPY_SHARE = 0.5  # a column equal to, part of or containing the join column on this share of rows copies it
MIN_PART = 4  # ... where a part is at least this long (a ward "5" is not part of the ID "5050505")
COPY_TEXT = 200  # characters of each value used to look for parts (polygons can be huge)
UNTESTED = 0.5  # agreement assumed for joins without evidence
MAX_KAPPAS = 50  # kappas computed per join at most; pairs are tried best p_o first


def clean(values: pd.Series) -> pd.Series:
    """The normalization of ``columns.normalize``, keeping missing values in place."""
    return values.str.strip().str.lower()


def hashes(values) -> np.ndarray:
    """Stable 64-bit hash of each normalized value; 0 for a missing or empty one."""
    values = pd.Series(values, dtype=object)
    missing = (values.isna() | (values == "")).to_numpy()
    h = pd.util.hash_array(values.fillna("").to_numpy(dtype=object))
    h[missing] = 0
    return h


def value_keys(profile) -> np.ndarray:
    """Sorted hashes of a column's distinct values."""
    h = np.unique(hashes(profile.values))
    return h[h != 0]


def smallest_shared(a: np.ndarray, b: np.ndarray, k: int) -> np.ndarray:
    """The ``k`` smallest values in both sorted arrays, without intersecting them in full."""
    if len(a) > len(b):
        a, b = b, a
    if not len(a):
        return a
    found, start, step = [], 0, 4 * k
    while start < len(a) and sum(map(len, found)) < k:
        chunk = a[start:start + step]
        hit = chunk[b[np.minimum(np.searchsorted(b, chunk), len(b) - 1)] == chunk]
        found.append(hit)
        start, step = start + step, step * 2
    return np.concatenate(found)[:k]


@dataclass
class Sample:
    """The rows kept for one column: one per sampled value, with every column of its file."""
    keys: np.ndarray  # sorted hashes of the column's sampled values
    rows: np.ndarray  # (len(keys), n_file_columns): hashes of each row's values
    names: list  # the file's columns
    copies: np.ndarray  # per file column: copies this column, so it is never compared


def text(values: pd.Series) -> np.ndarray:
    return values.fillna("").str.slice(0, COPY_TEXT).to_numpy(dtype=str)


def copies_of(block: pd.DataFrame, column) -> np.ndarray:
    """Which columns of ``block`` copy ``column``: equal to it, part of it or containing it."""
    key = text(block[column])

    def part_of(whole, part):
        return (np.char.str_len(part) >= MIN_PART) & (np.char.find(whole, part) >= 0)

    copies = []
    for name in block.columns:
        values = text(block[name])
        copies.append(((values == key) | part_of(key, values) | part_of(values, key)).mean() >= COPY_SHARE)
    return np.array(copies)


def sample_file(path, wanted: dict, *, max_rows=None) -> dict:
    """Read one CSV and keep, for each ``{profile id: (column, keys)}``, the first row holding each key."""
    table = read_csv(path, max_rows=max_rows)
    table = table[[c for c in table.columns if c not in EXCLUDED_COLUMNS]]
    by_name = {str(c): c for c in table.columns}
    names = [str(c) for c in table.columns]
    samples = {}
    for profile_id, (column, keys) in wanted.items():
        if column not in by_name:
            log.warning("%s: column %r not found", path, column)
            continue
        h = hashes(clean(table[by_name[column]]))
        hit = np.flatnonzero(np.isin(h, keys))
        found, first = np.unique(h[hit], return_index=True)  # sorted keys, each at its first row
        if not len(found):
            continue
        block = table.iloc[hit[first]].apply(clean)
        rows = np.column_stack([hashes(block[c]) for c in block.columns])
        samples[profile_id] = Sample(found, rows, names, copies_of(block, by_name[column]))
    return samples


def presence(codes: np.ndarray, n_values: int) -> sparse.csr_matrix:
    """0/1 matrix with one row per column of ``codes`` (units x columns) and one column per value code;
    negative codes (missing values) are left out."""
    n, p = codes.shape
    columns, values = np.tile(np.arange(p), n), codes.ravel()
    keep = values >= 0
    m = sparse.csr_matrix((np.ones(keep.sum()), (columns[keep], values[keep])), shape=(p, n_values))
    return (m > 0).astype(np.float64)


def kappa(x: np.ndarray, y: np.ndarray, p_o: float) -> float:
    """Cohen's kappa of two equally long arrays of value hashes, given their observed agreement."""
    _, codes = np.unique(np.concatenate([x, y]), return_inverse=True)
    n, n_values = len(x), codes.max() + 1
    p_e = np.bincount(codes[:n], minlength=n_values) @ np.bincount(codes[n:], minlength=n_values) / n**2
    return np.nan if p_e >= 1 else (p_o - p_e) / (1 - p_e)


def compare(a: Sample, b: Sample, *, max_units, min_overlap, min_support):
    """``(support, kappa, column of A, column of B)`` of the best-agreeing pair, or ``None`` if untested."""
    shared = smallest_shared(a.keys, b.keys, max_units)
    if len(shared) < min_support:
        return None
    xs_all, ys_all = np.flatnonzero(~a.copies), np.flatnonzero(~b.copies)
    A = a.rows[np.searchsorted(a.keys, shared)][:, xs_all]
    B = b.rows[np.searchsorted(b.keys, shared)][:, ys_all]
    if not A.size or not B.size:
        return None

    # comparable pairs: columns whose values overlap
    values, codes = np.unique(np.concatenate([A.ravel(), B.ravel()]), return_inverse=True)
    codes = np.where(np.concatenate([A.ravel(), B.ravel()]) == 0, -1, codes)
    pa, pb = presence(codes[:A.size].reshape(A.shape), len(values)), presence(codes[A.size:].reshape(B.shape), len(values))
    overlap = (pa @ pb.T).toarray()
    da, db = np.asarray(pa.sum(axis=1)).ravel(), np.asarray(pb.sum(axis=1)).ravel()
    with np.errstate(divide="ignore", invalid="ignore"):
        share = np.maximum(overlap / da[:, None], overlap / db[None, :])
    comparable = (overlap >= 2) & (share >= min_overlap) & (da >= 2)[:, None] & (db >= 2)[None, :]
    xs, ys = np.nonzero(comparable)
    if not len(xs):
        return None

    X, Y = A[:, xs], B[:, ys]
    filled = (X != 0) & (Y != 0)
    support = filled.sum(axis=0)
    p_o = ((X == Y) & filled).sum(axis=0) / np.maximum(support, 1)
    best = None
    # kappa <= p_o, so once p_o falls to the best kappa found, no later pair can beat it
    for i in [i for i in np.argsort(-p_o, kind="stable") if support[i] >= min_support][:MAX_KAPPAS]:
        if best is not None and p_o[i] <= best[1]:
            break
        units = filled[:, i]
        k = kappa(X[units, i], Y[units, i], p_o[i])
        if not np.isnan(k) and (best is None or k > best[1]):
            best = (int(support[i]), float(k), a.names[xs_all[xs[i]]], b.names[ys_all[ys[i]]])
    return best


def check_joins(profiles, joins: pd.DataFrame, files, *, min_score=0.3, max_units=500, min_overlap=0.5,
                min_support=30, agree=0.8, chance=0.2, max_rows=None, progress=False) -> pd.DataFrame:
    """``joins`` with ``AGREEMENT_FIELDS`` added and the blended ``score``, best first (see the module docstring)."""
    checked = np.flatnonzero(joins["score"].to_numpy() >= min_score)
    ids_a, ids_b = joins["id_a"].to_numpy()[checked], joins["id_b"].to_numpy()[checked]

    # which values of each column to sample
    keys = {i: value_keys(profiles[i]) for i in np.unique(np.concatenate([ids_a, ids_b]))}
    wanted = defaultdict(list)
    for a, b in zip(ids_a, ids_b):
        shared = smallest_shared(keys[a], keys[b], max_units)
        wanted[a].append(shared)
        wanted[b].append(shared)
    del keys
    paths = {(f.package, f.path.name): f.path for f in files}
    by_file = defaultdict(dict)
    for i, parts in wanted.items():
        p = profiles[i]
        by_file[paths[(p.package, p.file)]][i] = (p.column, np.unique(np.concatenate(parts)))
    del wanted

    samples = {}
    for path, columns in tqdm(by_file.items(), desc="Sampling matched rows", unit="file", disable=not progress):
        try:
            samples.update(sample_file(path, columns, max_rows=max_rows))
        except Exception as e:  # a malformed file shouldn't stop the run
            log.warning("Skipping %s: %s", path, e)

    n = len(joins)
    support, kappas = np.zeros(n, dtype=np.int32), np.full(n, np.nan)
    evidence_a: list[str | None] = [None] * n
    evidence_b: list[str | None] = [None] * n
    verdict: list[str | None] = [None] * n
    for row, a, b in tqdm(zip(checked, ids_a, ids_b), total=len(checked), desc="Checking joins", unit="join",
                          disable=not progress):
        best = None
        if a in samples and b in samples:
            best = compare(samples[a], samples[b], max_units=max_units, min_overlap=min_overlap,
                           min_support=min_support)
        if best is None:
            verdict[row] = "untested"
            continue
        support[row], kappas[row], evidence_a[row], evidence_b[row] = best
        verdict[row] = "agrees" if best[1] >= agree else "chance" if best[1] <= chance else "weak"

    containment = joins["score"].to_numpy()
    agreement = np.where(np.isnan(kappas), UNTESTED, np.clip(kappas, 0, 1))
    joins = joins.assign(containment=containment, score=containment * (1 + agreement) / 2, support=support,
                         kappa=kappas, evidence_a=evidence_a, evidence_b=evidence_b, verdict=verdict)
    return joins.sort_values(["score", "id_a", "id_b"], ascending=[False, True, True], ignore_index=True)
