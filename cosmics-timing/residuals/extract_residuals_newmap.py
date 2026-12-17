#!/usr/bin/env python3
"""
extract_residuals_newmap.py  -  cosmics timing residuals in the labels of the corrected PMT
channel map (ChannelMapICARUS_20261216.db), from matched-track files made with the old map.

Same algorithm as extract_residuals.py at commit 9bbf901 (Feb 2025), which produced the
released cosmics tables (pmt_cosmics_timing_data v2r3), with these changes only:
  1. relabel: each hit's channel_id goes from the old map to the new map with the rule of the
     run's period (table exported by mapping/scripts/db_update/export_relabel.py), and
     pmt_x/y/z are taken again from the geometry for the new label (input/pmt_positions.csv).
     The script checks first that the file positions are the geometry of the old label.
  2. laser corrections from the relabelled (new-map) laser tables;
  3. channels with no data are added from the new-map voltage table in effect for the run
     (status 0 = off), instead of the hardcoded old-map list;
  4. output to residualsdb_newmap/<period>/ (never to residualsdb/).
Old matched-track files have a single "pmt_time" branch; newer ones "pmt_time_start" and
"pmt_time_rise" (--timing-field). The matched-track files must not contain laser or cosmics
corrections (checked for the v2r3 runs: their laser-only residuals equal the v2r3 tables).

Example (Run 1, as for v2r3):
  python extract_residuals_newmap.py -r 8461 -p Run_1 -t 300 \
      -f pmt_laser_timing_data_run08046_from8270-8304.csv
Run 5 (as the run 13660 table, made in Feb 2026 with a track-level residual cut):
  python extract_residuals_newmap.py -r 14025 -p Run_5 -t 300 \
      -f pmt_laser_timing_data_run13660_from13670.csv --residual-range 0.03
"""
import argparse
import glob
import os
import re

import numpy as np
import pandas as pd
import uproot
from scipy.optimize import curve_fit

NEWMAP = "/exp/icarus/app/users/mvicenzi/mapping/work/newmap_20261216"
PATH = "/exp/icarus/data/users/mvicenzi/pmt-calibration/track_matches/"
OUTBASE = "/exp/icarus/data/users/mvicenzi/pmt-calibration/residualsdb_newmap/"
GEOMETRY = "/exp/icarus/data/users/mvicenzi/pmt-calibration/input/pmt_positions.csv"


def loadSingleFile(tfile, treename):
    return pd.DataFrame(uproot.open(tfile)[treename].arrays(library="np"))


def getdiff(y, t):
    # max y is on top : cosmics are going towards decreasing y
    return t[np.argmin(y)] - t[np.argmax(y)]


def linear_model(x, intercept, slope):
    return intercept + slope * x


def fittime(y, t):
    if len(y) < 4 or len(t) < 4:
        print("Not enough data points for linear regression: y = %s, t = %s", y, t)
        return 0, 0, 0
    y_range = np.max(y) - np.min(y)
    slope0 = (np.max(t) - np.min(t)) / y_range if y_range != 0 else 0
    intercept0 = np.median(t) - slope0 * np.median(y)
    try:
        popt, _ = curve_fit(linear_model, y, t, p0=[intercept0, slope0])
        return popt[0], popt[1], 1
    except Exception as e:
        print(e)
        return 0, 0, 0


def residuals(tobs, y, a, b):
    return tobs - (a + b * y)


def readPlacements(file=GEOMETRY):
    geo = pd.read_csv(file, sep=",")
    geo.drop(columns=["entry", "subentry"], inplace=True)
    return geo


def relabel_table(run, file):
    """old channel -> new channel for the period of run"""
    rt = pd.read_csv(file, keep_default_na=False)
    last = pd.to_numeric(rt["last_run"].replace("", np.nan))
    sel = rt[(rt.first_run <= run) & (last.isna() | (last >= run))]
    assert len(sel) == 360 and sorted(sel.new_channel) == list(range(360)), run
    print("Relabelling with the period {} -> {} (from run {}): {} channels move".format(
        sel.old_map_table.iloc[0], sel.new_map_table.iloc[0], sel.first_run.iloc[0],
        int((sel.old_channel != sel.new_channel).sum())))
    return dict(zip(sel.old_channel, sel.new_channel))


def off_channels(run, voltage_dir):
    """status 0 (off) in the new-map voltage table in effect for run"""
    files = {int(re.search(r"_run(\d+)", f).group(1)): f for f in glob.glob(voltage_dir + "/*.csv")}
    vf = files[max(r for r in files if r <= run)]
    v = pd.read_csv(vf, sep=r"\s*,\s*", engine="python")
    off = sorted(v[v.status == 0].channel_id.astype(int))
    print("Off channels (status 0) from {}: {}".format(os.path.basename(vf), off))
    return off


def main(args):
    RUN = int(args.run)
    PERIOD = args.period
    PECUT = float(args.pecut)
    OUTPATH = os.path.join(args.outbase, PERIOD) + "/"
    LASERCORR = os.path.join(args.newmap, "pmt-database/pmt_laser_timing_data", args.laserfile)
    FILENAME = PATH + "run{}_matched_light_tracks.root".format(RUN)
    suffix = "nocorr" if args.no_laser else ("lasercosmics" if args.cosmicsfile else "laseronly")
    assert not (args.no_laser and args.cosmicsfile), "cosmics without laser not supported"
    OUTFILE = OUTPATH + "run{}_residuals_{}.csv".format(RUN, suffix)
    os.makedirs(OUTPATH, exist_ok=True)
    if os.path.exists(OUTFILE) and not args.overwrite:
        raise SystemExit("{} exists (use --overwrite)".format(OUTFILE))
    print("Reading {}".format(FILENAME))

    ### Get optical data
    dfw = loadSingleFile(FILENAME, "trackLightMatchW")
    dfe = loadSingleFile(FILENAME, "trackLightMatchE")
    df = pd.concat([dfe, dfw])
    del dfw, dfe
    print("Considering {} track-flash matches".format(len(df)))

    T = args.timing_field or ("pmt_time" if "pmt_time" in df.columns else "pmt_time_start")
    print("Timing field: {}".format(T))
    df = df.explode([T, "pmt_x", "pmt_y", "pmt_pe", "pmt_z", "pmt_amplitude", "channel_id"])
    df = df.rename(columns={T: "pmt_time"})
    n0 = len(df)
    df = df.dropna(subset=["channel_id"])   # matches with no PMT hit (they never pass the PE cut)
    if len(df) < n0:
        print("Dropped {} matches with no PMT hits".format(n0 - len(df)))
    for c in ("pmt_time", "pmt_x", "pmt_y", "pmt_z", "pmt_pe"):
        df[c] = df[c].astype(float)
    df["channel_id"] = df["channel_id"].astype(int)

    ## Relabel to the new map (positions follow the new label)
    geo = readPlacements()
    G = geo[["pmt_x", "pmt_y", "pmt_z"]].to_numpy()
    xyz = df[["pmt_x", "pmt_y", "pmt_z"]].to_numpy()
    assert np.abs(xyz - G[df["channel_id"].to_numpy()]).max() < 0.01, \
        "file positions are not the geometry of the old channel_id"
    m = relabel_table(RUN, args.relabel)
    df["channel_id"] = df["channel_id"].map(m)
    G_new = G[df["channel_id"].to_numpy()]
    df["pmt_x"], df["pmt_y"], df["pmt_z"] = G_new[:, 0], G_new[:, 1], G_new[:, 2]

    if not args.no_laser:
        ## Laser correction (new-map table, ns)
        lasercorr = pd.read_csv(LASERCORR, sep=r'\s*,\s*', engine='python')
        lasercorr = lasercorr.rename(columns={'channel': 'channel_id'})
        lasercorr.set_index(["channel_id"], inplace=True)
        lasercorr["t_signal"] = lasercorr["t_signal"] / 1e3  # convert ns to us
        df = df.join(lasercorr[["t_signal"]], on=["channel_id"])
        print("Applying laser corrections from {}...".format(LASERCORR))
        df['pmt_time'] = df['pmt_time'] - df['t_signal']
        df = df.drop(columns=["t_signal"])
        ## Cosmics correction (new-map table, ns), for validation runs
        if args.cosmicsfile:
            COSMICSCORR = os.path.join(args.newmap, "pmt-database/pmt_cosmics_timing_data", args.cosmicsfile)
            cosmicscorr = pd.read_csv(COSMICSCORR, sep=r'\s*,\s*', engine='python')
            cosmicscorr = cosmicscorr.rename(columns={'channel': 'channel_id'})
            cosmicscorr.set_index(["channel_id"], inplace=True)
            df = df.join(cosmicscorr["mean_residual_ns"] / 1e3, on=["channel_id"])  # ns to us
            print("Applying cosmics corrections from {}...".format(COSMICSCORR))
            df['pmt_time'] = df['pmt_time'] - df['mean_residual_ns']
            df = df.drop(columns=["mean_residual_ns"])

    _sel = (df.pmt_pe > PECUT)
    meandf = df[_sel][["run", "event", "cryo", "flash_id", "pmt_time", "pmt_pe", "pmt_y"]].groupby(
        ["run", "event", "cryo", "flash_id", "pmt_y"]).apply(
        lambda x: pd.Series({
            "mean_time": np.mean(x.pmt_time),
            "weight_mean_time": np.average(x.pmt_time, weights=x.pmt_pe),
            "error_mean_time": np.std(x.pmt_time) / np.sqrt(len(x.pmt_time)),
        })).reset_index()
    meandf = meandf.groupby(["run", "event", "cryo", "flash_id"]).agg(list)
    print("PE cut leaves {} tracks".format(len(meandf)))

    N = 4  # minimum number of quotas available for a good fit
    meandf = meandf[meandf["pmt_y"].apply(lambda x: isinstance(x, (list, np.ndarray)) and len(x) >= N)]
    print("Minimum quotas cut leaves {} tracks".format(len(meandf)))

    meandf["diff_time"] = meandf.apply(lambda x: getdiff(x.pmt_y, x.mean_time), axis=1)
    meandf[["intercept", "slope", "status"]] = meandf.apply(lambda x: fittime(x.pmt_y, x.mean_time), axis=1,
                                                  result_type="expand")

    dfg = df.join(meandf[["intercept", "slope", "status"]], on=["run", "event", "cryo", "flash_id"], how='inner')
    dfg["residuals"] = residuals(dfg.pmt_time, dfg.pmt_y, dfg.intercept, dfg.slope)
    dfg = dfg[(dfg.pmt_pe > PECUT)]
    if args.residual_range:
        ## as the run 13660 table (Feb 2026, from run 14025): drop the whole track if its fit
        ## failed or any of its hits has |residual| >= range (us). Checked: 0.03 reproduces it.
        key = ["run", "event", "cryo", "flash_id"]
        bad = dfg[(dfg.status <= 0) | (dfg.residuals.abs() >= args.residual_range)].set_index(key).index.unique()
        dfg = dfg[~dfg.set_index(key).index.isin(bad)]
        print("Fit-status and max |residual| < {} us cuts drop {} tracks".format(args.residual_range, len(bad)))
    print("Flash-tracks used for the computation of residuals: {}".format(
        len(dfg.groupby(["run", "event", "cryo", "flash_id"]))))

    us_to_ns = 1e3
    thisdfg = dfg.groupby(["channel_id"]).apply(
        lambda x: pd.Series({
            'x': np.mean(x.pmt_x),
            'y': np.mean(x.pmt_y),
            'z': np.mean(x.pmt_z),
            'entries': len(x.residuals),
            'pecut': PECUT,
            'mean_residual_ns': np.mean(x.residuals) * us_to_ns,
            'std_residual_ns': np.std(x.residuals) * us_to_ns,
            'emean_ns': np.std(x.residuals) * us_to_ns / len(x.residuals)
        })).reset_index()

    offCHs = [c for c in off_channels(RUN, os.path.join(args.newmap, "pmt-database/pmt_voltage_data"))
              if c not in set(thisdfg.channel_id)]
    addf = pd.DataFrame({
        'channel_id': offCHs,
        'x': [geo["pmt_x"].iloc[a] for a in offCHs],
        'y': [geo["pmt_y"].iloc[a] for a in offCHs],
        'z': [geo["pmt_z"].iloc[a] for a in offCHs],
        'entries': [0 for a in offCHs],
        'pecut': [0. for a in offCHs],
        'mean_residual_ns': [0. for a in offCHs],
        'std_residual_ns': [0. for a in offCHs],
        'emean_ns': [0. for a in offCHs]})
    rdf = pd.concat([thisdfg, addf], ignore_index=True)
    rdf["channel_id"] = rdf["channel_id"].astype(int)
    rdf["entries"] = rdf["entries"].astype(int)
    rdf.sort_values(by="channel_id", inplace=True)
    print("Saving residuals to {} ({} channels)...".format(OUTFILE, len(rdf)))
    rdf.to_csv(OUTFILE, index=False, float_format='%.4f')


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("-r", "--run", required=True)
    ap.add_argument("-p", "--period", required=True, help="Run_1, Run_2, ... (output subfolder)")
    ap.add_argument("-t", "--pecut", required=True, help="300 for Run 1/2, 150 from Run 3 (as v2r3)")
    ap.add_argument("-f", "--laserfile", required=True, help="new-map laser table file name")
    ap.add_argument("--no-laser", action="store_true", help="no corrections (output *_nocorr.csv)")
    ap.add_argument("-g", "--cosmicsfile", default="",
                    help="also apply this new-map cosmics table (output *_lasercosmics.csv)")
    ap.add_argument("--timing-field", default="", help="default: pmt_time if present, else pmt_time_start")
    ap.add_argument("--newmap", default=NEWMAP, help="folder with the new-map tables")
    ap.add_argument("--relabel", default=NEWMAP + "/channel_relabel_oldmap_to_newmap.csv")
    ap.add_argument("--outbase", default=OUTBASE, help="output base folder")
    ap.add_argument("--residual-range", type=float, default=0.,
                    help="drop tracks with a failed fit or any hit with |residual| >= this (us); "
                         "0 = off (as v2r3); the run 13660 table used 0.03")
    ap.add_argument("--overwrite", action="store_true")
    main(ap.parse_args())
