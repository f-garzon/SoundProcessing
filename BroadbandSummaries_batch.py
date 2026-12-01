"""
Batch Acoustic Summary Script for SoundTrap TOB LTSA outputs
============================================================

This script scans a top-level `INPUT_DIRECTORY` for deployment folders named
like `S07_R1_9479` (station, round, and SoundTrap serial), extracts all three
IDs from each folder name, loads the contained `.tab` files, and clips them to
the deployment window from the `Deployments` sheet in the S3 PAM metadata workbook.

Usage:
    python BroadbandSummaries_batch.py

Configuration:
    Set INPUT_DIRECTORY, OUTPUT_ROOT, and METADATA_FILE below.
"""

import os
import re
import glob
import warnings
import numpy as np
import pandas as pd
from datetime import timedelta

warnings.filterwarnings("ignore")

# ============================================================================
# CONFIGURATION  –  edit these before running
# ============================================================================

INPUT_DIRECTORY = r"E:\S3\Processed"
OUTPUT_ROOT     = r"C:\Users\fg363\OneDrive - University of Exeter\Projects\S3 Project - Documents\Data\Processed_Sensors\SoundTrap"

METADATA_FILE = (
    r"C:\Users\fg363\OneDrive - University of Exeter\Projects\S3 Project - Documents\Data\S3_PAM_Metadata.xlsx"
)
METADATA_SHEET = "Deployments"

COL_STATION = "Station_ID"
COL_ROUND = "Round"
COL_SOUNDTRAP = "SoundTrap"
COL_DEPLOY = "DateTime_deploy_UTC"
COL_RETRIEVE = "DateTime_retrieve_UTC"

# Buffer applied to deployment/retrieval times (hours)
DEPLOY_BUFFER_HOURS   = 1
RETRIEVE_BUFFER_HOURS = 1

# Summary window duration in hours.
WINDOW_HOURS = 12

# Percentiles written to spl_timeseries and quantile_spectral_density CSVs
PERCENTILES = [1, 5, 25, 50, 75, 95, 99]

# TOB bands (Hz) to include in the SPL time-series summary
SPL_BANDS_HZ = [63, 125, 200, 500]

# Output selection
CREATE_LTSA_CSV           = True
CREATE_SPL_TIMESERIES_CSV = True
CREATE_QSD_CSV            = True
CREATE_LOUD_CSV           = True

# Loud event detection settings
BROADBAND_FMIN_HZ = 100.0
BROADBAND_FMAX_HZ = 50000.0
BASELINE_WINDOW_HOURS = 1
BASELINE_PERCENTILE   = 10
DETECTION_THRESHOLD_DB = 10.0
EVENT_MIN_DURATION_S   = 3
EVENT_MERGE_GAP_S      = 30

# ============================================================================
# DEPLOYMENT CLIPPING
# ============================================================================

_METADATA_CACHE = {}


def _load_metadata():
    """Read the Deployments sheet once and cache it."""
    if METADATA_FILE not in _METADATA_CACHE:
        try:
            meta = pd.read_excel(METADATA_FILE, sheet_name=METADATA_SHEET)
        except Exception as exc:
            raise RuntimeError(
                f"Could not read sheet '{METADATA_SHEET}' from metadata file: {exc}"
            )

        meta.columns = meta.columns.astype(str).str.strip()
        required = [COL_STATION, COL_ROUND, COL_SOUNDTRAP, COL_DEPLOY, COL_RETRIEVE]
        missing = [column for column in required if column not in meta.columns]
        if missing:
            raise RuntimeError(
                f"Sheet '{METADATA_SHEET}' is missing expected column(s): {missing}. "
                f"Found: {list(meta.columns)}"
            )

        meta[COL_STATION] = meta[COL_STATION].astype(str).str.strip().str.upper()
        meta[COL_ROUND] = pd.to_numeric(meta[COL_ROUND], errors="coerce")
        meta[COL_SOUNDTRAP] = pd.to_numeric(meta[COL_SOUNDTRAP], errors="coerce")
        meta[COL_SOUNDTRAP] = meta[COL_SOUNDTRAP].astype("Int64").astype(str)
        meta[COL_DEPLOY] = pd.to_datetime(meta[COL_DEPLOY], errors="coerce")
        meta[COL_RETRIEVE] = pd.to_datetime(meta[COL_RETRIEVE], errors="coerce")
        _METADATA_CACHE[METADATA_FILE] = meta

    return _METADATA_CACHE[METADATA_FILE]


def load_deployment_window(station, round_no, hydrophone,
                           deploy_buffer_h, retrieve_buffer_h):
    meta = _load_metadata()

    mask = (
        (meta[COL_STATION] == station.upper())
        & (meta[COL_ROUND] == int(round_no))
        & (meta[COL_SOUNDTRAP] == str(hydrophone).strip())
    )
    matches = meta[mask]

    if matches.empty:
        raise ValueError(
            f"No metadata row found for Station='{station}', Round={round_no}, "
            f"SoundTrap='{hydrophone}' in sheet '{METADATA_SHEET}'."
        )

    if len(matches) > 1:
        warnings.warn(
            f"Multiple metadata rows found for Station='{station}', Round={round_no}, "
            f"SoundTrap='{hydrophone}'. Using the first row."
        )

    row = matches.iloc[0]
    deploy = row[COL_DEPLOY]
    retrieve = row[COL_RETRIEVE]

    if pd.isna(deploy):
        raise ValueError(
            f"No deployment time in metadata for {station} R{round_no} {hydrophone}."
        )
    if pd.isna(retrieve):
        raise ValueError(
            f"No retrieval time in metadata for {station} R{round_no} {hydrophone} "
            f"(Status: {row.get('Status', 'n/a')}) – cannot define a clip window."
        )

    clip_start = deploy + timedelta(hours=deploy_buffer_h)
    clip_end = retrieve - timedelta(hours=retrieve_buffer_h)

    if clip_start >= clip_end:
        raise ValueError(
            f"Clip window is empty or negative after applying buffers: {clip_start} → {clip_end}"
        )
    return clip_start, clip_end

# ============================================================================
# LOADING HELPERS
# ============================================================================

def find_tab_files(folder):
    files = sorted(glob.glob(
        os.path.join(folder, "**", "*_ltsa_TOB_JOMOPANS.tab"), recursive=True
    ))
    if not files:
        files = sorted(glob.glob(
            os.path.join(folder, "**", "*.tab"), recursive=True
        ))
    return files


def parse_folder_name(folder_name):
    """Parse folder names like 'S07_R1_9479' -> ('S07', 1, '9479')."""
    match = re.match(
        r"^(?P<station>S\d{2})_R(?P<round>\d+)_(?P<hydrophone>\d{4})$",
        folder_name, re.IGNORECASE,
    )
    if not match:
        return None, None, None
    return (
        match.group("station").upper(),
        int(match.group("round")),
        match.group("hydrophone"),
    )


def find_deployment_folders(root):
    folders = []
    for dirpath, dirnames, _ in os.walk(root):
        for dirname in sorted(dirnames):
            station, round_no, hydrophone = parse_folder_name(dirname)
            if station and round_no is not None and hydrophone:
                folders.append(os.path.join(dirpath, dirname))
    return folders


def load_tab_file(filepath):
    try:
        df = pd.read_csv(filepath, sep="\t", low_memory=False)
        dt_col = next((c for c in df.columns if "datetime" in c.lower()), None)
        if dt_col is None:
            warnings.warn(f"No datetime column in {filepath} – skipping.")
            return None

        df[dt_col] = pd.to_datetime(df[dt_col])
        df = df.set_index(dt_col).sort_index()

        freq_cols = [c for c in df.columns if c.endswith("Hz")]
        if not freq_cols:
            warnings.warn(f"No frequency columns in {filepath} – skipping.")
            return None

        return df[freq_cols].apply(pd.to_numeric, errors="coerce")
    except Exception as exc:
        warnings.warn(f"Could not load {filepath}: {exc}")
        return None


def extract_freq_hz(columns):
    return np.array([float(c.replace("Hz", "")) for c in columns])


def nearest_band_col(target_hz, freq_array):
    return int(np.argmin(np.abs(freq_array - target_hz)))

# ============================================================================
# WINDOW ASSIGNMENT
# ============================================================================

def assign_window(dt_index, window_hours):
    return dt_index.floor(f"{window_hours}h")

# ============================================================================
# SUMMARY COMPUTATIONS
# ============================================================================

def compute_ltsa(grouped, freq_cols):
    rows = []
    for window_start, grp in grouped:
        medians = np.nanmedian(grp[freq_cols].values.astype(float), axis=0)
        for col, spl in zip(freq_cols, medians):
            rows.append({
                "DateTime": window_start,
                "TOB":      float(col.replace("Hz", "")),
                "SPL":      round(float(spl), 3),
            })
    return pd.DataFrame(rows, columns=["DateTime", "TOB", "SPL"]) \
             .sort_values(["DateTime", "TOB"]).reset_index(drop=True)


def compute_spl_timeseries(grouped, freq_cols, freqs_hz,
                           target_bands_hz, percentiles):
    pct_labels = [f"p{p:02d}" for p in percentiles]
    rows = []

    for window_start, grp in grouped:
        data = grp[freq_cols].values.astype(float)
        for target in target_bands_hz:
            idx = nearest_band_col(target, freqs_hz)
            valid = data[:, idx]
            valid = valid[~np.isnan(valid)]
            if len(valid) == 0:
                continue
            pct_vals = np.nanpercentile(valid, percentiles)
            row = {
                "DateTime": window_start,
                "band_hz": freqs_hz[idx],
                "mean": np.nanmean(valid),
                "median": np.nanmedian(valid),
                "std": np.nanstd(valid),
                "min": np.nanmin(valid),
                "max": np.nanmax(valid),
                "n_samples": len(valid),
            }
            for label, val in zip(pct_labels, pct_vals):
                row[label] = val
            rows.append(row)

    col_order = ["DateTime", "band_hz", "mean", "median", "std", "min"] + pct_labels + ["max", "n_samples"]
    return pd.DataFrame(rows, columns=col_order) \
             .sort_values(["DateTime", "band_hz"]).reset_index(drop=True)


def compute_qsd(full_df, freq_cols, percentiles):
    data = full_df[freq_cols].values.astype(float)
    pct_matrix = np.nanpercentile(data, percentiles, axis=0)
    rows = []
    for i, pct in enumerate(percentiles):
        for j, col in enumerate(freq_cols):
            rows.append({
                "percentile": pct,
                "TOB": float(col.replace("Hz", "")),
                "SPL": round(float(pct_matrix[i, j]), 3),
            })
    return pd.DataFrame(rows, columns=["percentile", "TOB", "SPL"]) \
             .sort_values(["percentile", "TOB"]).reset_index(drop=True)

# ============================================================================
# LOUD EVENT DETECTION
# ============================================================================

def compute_broadband_spl(full_df, freq_cols, freqs_hz,
                          fmin_hz=None, fmax_hz=None):
    mask = np.ones(len(freqs_hz), dtype=bool)
    if fmin_hz is not None:
        mask &= freqs_hz >= fmin_hz
    if fmax_hz is not None:
        mask &= freqs_hz <= fmax_hz

    bb_cols = [c for c, m in zip(freq_cols, mask) if m]
    if not bb_cols:
        raise ValueError(
            f"No TOB bands remain after applying frequency limits [{fmin_hz}, {fmax_hz}] Hz."
        )

    data = full_df[bb_cols].values.astype(float)
    power = np.power(10.0, data / 10.0)
    broadband_linear = np.nansum(power, axis=1)
    broadband_db = 10.0 * np.log10(np.where(broadband_linear > 0, broadband_linear, np.nan))
    return pd.Series(broadband_db, index=full_df.index, name="broadband_spl"), bb_cols


def compute_rolling_baseline(broadband_spl, window_hours, percentile):
    window_s = int(window_hours * 3600)
    baseline = broadband_spl.rolling(window=window_s, center=True, min_periods=1).quantile(percentile / 100.0)
    return baseline.rename("baseline_spl")


def detect_loud_events(broadband_spl, baseline,
                       threshold_db,
                       min_duration_s,
                       merge_gap_s,
                       full_df,
                       freq_cols,
                       freqs_hz):
    flagged = (broadband_spl > (baseline + threshold_db)).fillna(False)
    flag_arr = flagged.values.astype(int)
    times = broadband_spl.index
    padded = np.concatenate([[0], flag_arr, [0]])
    diff = np.diff(padded.astype(int))
    starts = np.where(diff == 1)[0]
    ends   = np.where(diff == -1)[0]
    runs = list(zip(starts, ends))
    if not runs:
        return pd.DataFrame()
    runs = [(s, e) for s, e in runs if (e - s) >= min_duration_s]
    if not runs:
        return pd.DataFrame()
    merged = [runs[0]]
    for s, e in runs[1:]:
        prev_s, prev_e = merged[-1]
        if s - prev_e < merge_gap_s:
            merged[-1] = (prev_s, e)
        else:
            merged.append((s, e))

    rows = []
    tob_data = full_df[freq_cols].values.astype(float)
    for event_id, (s_idx, e_idx) in enumerate(merged, start=1):
        t_start = times[s_idx]
        t_end = times[e_idx - 1]
        bb_seg = broadband_spl.iloc[s_idx:e_idx].values
        base_seg = baseline.iloc[s_idx:e_idx].values
        tob_seg = tob_data[s_idx:e_idx, :]
        valid_bb = bb_seg[~np.isnan(bb_seg)]
        if len(valid_bb) == 0:
            continue
        peak_spl = float(np.nanmax(bb_seg))
        base_mean = float(np.nanmean(base_seg))
        delta_peak = round(peak_spl - base_mean, 3)
        leq = 10.0 * np.log10(np.nanmean(10.0 ** (bb_seg / 10.0)))
        impulsivity = round(peak_spl - leq, 3)
        band_means = np.nanmean(tob_seg, axis=0)
        band_linear = 10.0 ** (band_means / 10.0)
        total_power = np.nansum(band_linear)
        spectral_centroid = float(np.nansum(freqs_hz * band_linear) / total_power) if total_power > 0 else np.nan
        rows.append({
            "event_id": event_id,
            "start_time": t_start,
            "end_time": t_end,
            "duration_s": int(e_idx - s_idx),
            "peak_spl_dB": round(peak_spl, 3),
            "leq_dB": round(leq, 3),
            "delta_peak_dB": delta_peak,
            "baseline_spl_dB": round(base_mean, 3),
            "impulsivity_dB": impulsivity,
            "spectral_centroid_hz": round(spectral_centroid, 1),
        })
    col_order = [
        "event_id", "start_time", "end_time", "duration_s",
        "peak_spl_dB", "leq_dB", "delta_peak_dB", "baseline_spl_dB",
        "impulsivity_dB", "spectral_centroid_hz",
    ]
    return pd.DataFrame(rows, columns=col_order)

# ============================================================================
# PROCESSING
# ============================================================================

def process_folder(input_path, output_path, station, round_no, hydrophone):
    os.makedirs(output_path, exist_ok=True)
    print("\n" + "=" * 70)
    print(f"Processing: {input_path}")
    print(f"  Station    : {station}")
    print(f"  Round      : {round_no}")
    print(f"  Hydrophone : {hydrophone}")
    print(f"  Output     : {output_path}")

    try:
        clip_start, clip_end = load_deployment_window(
            station, round_no, hydrophone,
            DEPLOY_BUFFER_HOURS, RETRIEVE_BUFFER_HOURS
        )
    except Exception as exc:
        print(f"\nERROR: {exc}")
        return

    print(f"  Clip window: {clip_start} → {clip_end}")

    tab_files = find_tab_files(input_path)
    if not tab_files:
        print(f"\nERROR: No .tab files found in {input_path}")
        return

    print(f"\nFound {len(tab_files)} .tab file(s). Loading …")
    frames = []
    for i, fp in enumerate(tab_files, 1):
        df = load_tab_file(fp)
        if df is not None:
            frames.append(df)
        if i % 100 == 0 or i == len(tab_files):
            print(f"  Loaded {i}/{len(tab_files)} …")

    if not frames:
        print("\nERROR: No data could be loaded. Check file format.")
        return

    full_df = pd.concat(frames).sort_index()
    full_df = full_df[~full_df.index.duplicated(keep="first")]

    full_df = full_df.loc[
        (full_df.index >= clip_start) & (full_df.index <= clip_end)
    ]
    if full_df.empty:
        print("\nERROR: No data remains after clipping to deployment window.")
        return

    freq_cols = list(full_df.columns)
    freqs_hz = extract_freq_hz(freq_cols)

    full_df["window_start"] = assign_window(full_df.index, WINDOW_HOURS)
    grouped = full_df.groupby("window_start")

    suffix = f"{WINDOW_HOURS}h"
    if CREATE_LTSA_CSV:
        print(f"\n[1/4] Writing LTSA …")
        compute_ltsa(grouped, freq_cols).to_csv(os.path.join(output_path, f"ltsa_{suffix}.csv"), index=False)

    if CREATE_SPL_TIMESERIES_CSV:
        print(f"\n[2/4] Writing SPL time series …")
        compute_spl_timeseries(grouped, freq_cols, freqs_hz, SPL_BANDS_HZ, PERCENTILES).round(3).to_csv(
            os.path.join(output_path, f"spl_timeseries_{suffix}.csv"), index=False)

    if CREATE_QSD_CSV:
        print(f"\n[3/4] Writing QSD …")
        compute_qsd(full_df, freq_cols, PERCENTILES).to_csv(
            os.path.join(output_path, f"quantile_spectral_density_{suffix}.csv"), index=False)

    if CREATE_LOUD_CSV:
        print(f"\n[4/4] Detecting loud events …")
        tob_df = full_df.drop(columns=["window_start"])
        broadband_spl, bb_cols = compute_broadband_spl(
            tob_df, freq_cols, freqs_hz,
            fmin_hz=BROADBAND_FMIN_HZ,
            fmax_hz=BROADBAND_FMAX_HZ,
        )
        baseline = compute_rolling_baseline(broadband_spl, BASELINE_WINDOW_HOURS, BASELINE_PERCENTILE)
        events_df = detect_loud_events(
            broadband_spl, baseline,
            threshold_db=DETECTION_THRESHOLD_DB,
            min_duration_s=EVENT_MIN_DURATION_S,
            merge_gap_s=EVENT_MERGE_GAP_S,
            full_df=tob_df,
            freq_cols=freq_cols,
            freqs_hz=freqs_hz,
        )
        loud_path = os.path.join(output_path, f"loud_events_{station}_R{round_no}_{hydrophone}.csv")
        if events_df.empty:
            pd.DataFrame(columns=[
                "event_id", "start_time", "end_time", "duration_s",
                "peak_spl_dB", "leq_dB", "delta_peak_dB", "baseline_spl_dB",
                "impulsivity_dB", "spectral_centroid_hz",
            ]).to_csv(loud_path, index=False)
        else:
            events_df.to_csv(loud_path, index=False)

    print(f"\nFinished: {station}_R{round_no}_{hydrophone}")


def main():
    print("=" * 70)
    print(f"Batch SoundTrap Acoustic Summary → {INPUT_DIRECTORY}")
    print("=" * 70)

    if not os.path.isdir(INPUT_DIRECTORY):
        print(f"\nERROR: INPUT_DIRECTORY not found:\n  {INPUT_DIRECTORY}")
        return

    os.makedirs(OUTPUT_ROOT, exist_ok=True)
    folders = find_deployment_folders(INPUT_DIRECTORY)
    if not folders:
        print(f"\nERROR: No matching folders found under {INPUT_DIRECTORY}")
        return

    print(f"\nFound {len(folders)} deployment folder(s). Processing each …")
    for folder in folders:
        folder_name = os.path.basename(folder)
        station, round_no, hydrophone = parse_folder_name(folder_name)
        if station is None or round_no is None or hydrophone is None:
            print(f"\nSkipping unexpected folder name: {folder_name}")
            continue
        output_path = os.path.join(OUTPUT_ROOT, station, folder_name)
        process_folder(folder, output_path, station, round_no, hydrophone)

    print("\nBatch processing complete.")


if __name__ == "__main__":
    main()
