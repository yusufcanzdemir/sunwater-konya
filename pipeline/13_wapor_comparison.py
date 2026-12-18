"""Step 13: compare NDVI-Kc ET with FAO WaPOR v3 actual ET (AETI) over the pilot area.

Usage: python -u 13_wapor_comparison.py [--config config.yaml]
WaPOR level 2 (100 m) does not cover Türkiye, so the comparison uses level 1 (~300 m, dekadal,
EPSG:4326 grid of 0.0029296875°). Field ET from step 08 is moved onto that grid by area share:
every L1 pixel gets the area-weighted ET of the fields inside it, and only pixels at least
`min_field_cover` covered by fields are compared. Season sums are taken over the dekads of the
main season. WaPOR reference ET (L1-RET, ~0.3°) is compared with the Open-Meteo ET0 of step 07.
Outputs (outputs/13_wapor/): wapor_<year>.npz (raw dekadal arrays), pixels_<year>.parquet,
dekads_<year>.parquet, wapor_report.{json,md}.
"""

import argparse
import json
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from rasterio import features
from rasterio.transform import Affine

from lib.config import load_config, step_output_dir
from lib.ee_download import Grid, fetch_grid
from lib.ee_utils import init_ee

L1_SCALE = 0.0029296875  # native WaPOR v3 L1 pixel (degrees)
AETI = "projects/UNFAO/wapor/v3/L1-AETI-D"
RET = "projects/UNFAO/wapor/v3/L1-RET-D"
SUPERSAMPLE = 10          # field rasterisation at 1/10 of an L1 pixel (~30 m)
MIN_FIELD_COVER = 0.8     # share of an L1 pixel that must be fields
MIN_CLASS_SHARE = 0.7     # share of the field area that must be one class for class statistics
NON_IRRIGATED = {"fallow", "rainfed_winter_cereal"}


def l1_grid(bbox: list[float]) -> Grid:
    """L1 grid covering the bbox, aligned to the WaPOR origin (-180, 90)."""
    w, s, e, n = bbox
    col0 = int(np.floor((w + 180) / L1_SCALE))
    row0 = int(np.floor((90 - n) / L1_SCALE))
    col1 = int(np.ceil((e + 180) / L1_SCALE))
    row1 = int(np.ceil((90 - s) / L1_SCALE))
    return Grid("EPSG:4326", -180 + col0 * L1_SCALE, 90 - row0 * L1_SCALE, L1_SCALE,
                col1 - col0, row1 - row0)


def dekad_of(dates: pd.Series) -> pd.Series:
    """Dekad code YYYY-MM-Dk (k = 1, 2, 3) of each date."""
    k = np.where(dates.dt.day <= 10, 1, np.where(dates.dt.day <= 20, 2, 3))
    return dates.dt.strftime("%Y-%m-D") + pd.Series(k, index=dates.index).astype(str)


def fetch_wapor(ee, year: int, start: str, end: str, aoi, grid: Grid, out: Path) -> dict:
    """Dekadal L1 AETI (mm/day) on the grid and pilot-mean RET (mm/day) for the season."""
    cache = out / f"wapor_{year}.npz"
    if cache.exists():
        z = np.load(cache, allow_pickle=True)
        return {k: z[k] for k in z.files}
    col = ee.ImageCollection(AETI).filterDate(start, end).sort("system:time_start")
    meta = col.aggregate_array("system:index").getInfo()
    days = col.aggregate_array("DEKAD_numberOfDays").getInfo()
    codes = [m.split("L1-AETI-D_")[1] for m in meta]
    print(f"  {year}: {len(codes)} dekads {codes[0]} .. {codes[-1]}", file=sys.stderr)
    raw = fetch_grid(ee, col.toBands(), grid, quiet=True).astype(float)
    aeti = np.where(raw < 0, np.nan, raw * 0.1)  # nodata -9999, scale 0.1 mm/day

    ret_col = ee.ImageCollection(RET).filterDate(start, end).sort("system:time_start")
    ret_codes = [m.split("L1-RET-D_")[1] for m in ret_col.aggregate_array("system:index").getInfo()]
    ret_vals = ret_col.map(lambda im: ee.Feature(None, im.reduceRegion(
        ee.Reducer.mean(), aoi, 27830).rename(im.bandNames(), ["v"]))).aggregate_array("v").getInfo()
    ret = dict(zip(ret_codes, [v * 0.1 if v is not None else np.nan for v in ret_vals]))
    res = {"aeti": aeti, "codes": np.array(codes), "days": np.array(days, dtype=float),
           "ret": np.array([ret.get(c, np.nan) for c in codes])}
    np.savez_compressed(cache, **res)
    return res


def field_shares(fields: gpd.GeoDataFrame, grid: Grid) -> tuple[np.ndarray, np.ndarray]:
    """(n_fields, n_pixels) area shares of each field in each L1 pixel, and field cover per pixel."""
    fine = Affine(grid.scale / SUPERSAMPLE, 0, grid.x0, 0, -grid.scale / SUPERSAMPLE, grid.y0)
    shape = (grid.height * SUPERSAMPLE, grid.width * SUPERSAMPLE)
    idx = features.rasterize(((g, i + 1) for i, g in enumerate(fields.geometry)),
                             out_shape=shape, transform=fine, fill=0, dtype="int32")
    pix = (np.arange(shape[0])[:, None] // SUPERSAMPLE) * grid.width + \
          (np.arange(shape[1])[None, :] // SUPERSAMPLE)
    m = idx > 0
    n_pix = grid.height * grid.width
    counts = np.zeros((len(fields), n_pix))
    np.add.at(counts, (idx[m] - 1, pix[m]), 1.0)
    shares = counts / SUPERSAMPLE**2
    return shares, shares.sum(axis=0)


def stats(a: np.ndarray, b: np.ndarray) -> dict:
    """SunWater (a) against WaPOR (b)."""
    ok = np.isfinite(a) & np.isfinite(b)
    a, b = a[ok], b[ok]
    if len(a) < 3:
        return {"n": int(len(a))}
    return {
        "n": int(len(a)),
        "sunwater_mean": round(float(a.mean()), 1),
        "wapor_mean": round(float(b.mean()), 1),
        "ratio_wapor_to_sunwater": round(float(b.mean() / a.mean()), 3),
        "bias_mm": round(float((b - a).mean()), 1),
        "rmse_mm": round(float(np.sqrt(((b - a) ** 2).mean())), 1),
        "r": round(float(np.corrcoef(a, b)[0, 1]), 3),
    }


def run_year(ee, cfg, year: int, aoi, bbox, fields, out: Path) -> dict:
    s = cfg["seasons"]
    start, end_incl = f"{year}-{s['start_mmdd']}", f"{year}-{s['end_mmdd']}"
    end = (pd.Timestamp(end_incl) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    grid = l1_grid(bbox)
    w = fetch_wapor(ee, year, start, end, aoi, grid, out)
    codes, days, aeti = list(w["codes"]), w["days"], w["aeti"]
    n_pix = grid.height * grid.width

    fet = pd.read_parquet(step_output_dir(cfg, "08_et") / f"field_et_{year}.parquet")
    daily = pd.read_parquet(step_output_dir(cfg, "08_et") / f"daily_et_{year}.parquet",
                            columns=["field_id", "date", "et_mm"])
    daily["dekad"] = dekad_of(daily["date"])
    dek = daily.pivot_table(index="field_id", columns="dekad", values="et_mm", aggfunc="sum")
    dek = dek.reindex(index=fields["field_id"], columns=codes)

    shares, cover = field_shares(fields, grid)
    keep = cover >= MIN_FIELD_COVER
    wsum = shares.sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        sw_dek = (shares.T @ dek.fillna(0).to_numpy()) / wsum[:, None]          # (pix, dekad) mm
    wp_dek = aeti.reshape(len(codes), n_pix).T * days[None, :]                   # (pix, dekad) mm
    sw_season, wp_season = sw_dek.sum(axis=1), wp_dek.sum(axis=1)
    wp_season[np.isnan(wp_dek).any(axis=1)] = np.nan

    cls = fet.set_index("field_id").reindex(fields["field_id"])["class"].to_numpy()
    classes = sorted(set(cls))
    class_share = np.vstack([shares[cls == c].sum(axis=0) for c in classes]) / np.where(wsum > 0, wsum, 1)
    dom = np.array(classes)[class_share.argmax(axis=0)]
    dom_share = class_share.max(axis=0)

    pixels = pd.DataFrame({
        "pixel": np.arange(n_pix), "field_cover": cover, "kept": keep,
        "dominant_class": dom, "dominant_share": dom_share,
        "sunwater_mm": sw_season, "wapor_mm": wp_season,
    })
    pixels.to_parquet(out / f"pixels_{year}.parquet")

    k = keep & np.isfinite(wp_season)
    irrigated = k & ~np.isin(dom, list(NON_IRRIGATED)) & (dom_share >= MIN_CLASS_SHARE)
    by_class = {}
    for c in classes:
        sel = k & (dom == c) & (dom_share >= MIN_CLASS_SHARE)
        if sel.sum() >= 5:
            by_class[c] = stats(sw_season[sel], wp_season[sel])

    ts = pd.DataFrame({
        "dekad": codes,
        "sunwater_mm_day": np.nanmean(sw_dek[k], axis=0) / days,
        "wapor_mm_day": np.nanmean(wp_dek[k], axis=0) / days,
        "wapor_ret_mm_day": w["ret"],
    })
    ts.to_parquet(out / f"dekads_{year}.parquet")

    et0 = fet.drop_duplicates("cell_id")["et0_mm"].mean()
    ret_season = float(np.nansum(w["ret"] * days))
    return {
        "year": year, "dekads": len(codes), "grid": [grid.width, grid.height],
        "pixels_kept": int(k.sum()),
        "all_kept_pixels": stats(sw_season[k], wp_season[k]),
        "irrigated_pixels": stats(sw_season[irrigated], wp_season[irrigated]),
        "by_class": by_class,
        "dekadal_series_r": round(float(np.corrcoef(ts.sunwater_mm_day, ts.wapor_mm_day)[0, 1]), 3),
        "et0_openmeteo_mm": round(float(et0), 1),
        "ret_wapor_mm": round(ret_season, 1),
    }


def write_md(results: list[dict], names: dict, path: Path) -> None:
    lines = ["# NDVI-Kc ET vs FAO WaPOR v3 L1 AETI (season sums, L1 pixels ≥80% fields)", ""]
    for r in results:
        a, i = r["all_kept_pixels"], r["irrigated_pixels"]
        lines += [
            f"## {r['year']}: {r['pixels_kept']} pixels, {r['dekads']} dekads",
            "",
            f"- All kept pixels: SunWater {a['sunwater_mean']} mm, WaPOR {a['wapor_mean']} mm, "
            f"ratio {a['ratio_wapor_to_sunwater']}, r {a['r']}, RMSE {a['rmse_mm']} mm",
            f"- Irrigated-dominated pixels (n {i['n']}): SunWater {i['sunwater_mean']} mm, "
            f"WaPOR {i['wapor_mean']} mm, ratio {i['ratio_wapor_to_sunwater']}, r {i['r']}",
            f"- Dekadal pilot-mean series r = {r['dekadal_series_r']}",
            f"- Reference ET season: Open-Meteo ET0 {r['et0_openmeteo_mm']} mm, "
            f"WaPOR RET {r['ret_wapor_mm']} mm",
            "",
            "| Class | Pixels | SunWater mm | WaPOR mm | WaPOR / SunWater | r | RMSE mm |",
            "|---|---|---|---|---|---|---|",
        ]
        for c, s in sorted(r["by_class"].items(), key=lambda kv: -kv[1]["n"]):
            lines.append(f"| {names.get(c, c)} | {s['n']} | {s['sunwater_mean']} | {s['wapor_mean']} | "
                         f"{s['ratio_wapor_to_sunwater']} | {s['r']} | {s['rmse_mm']} |")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    args = ap.parse_args()
    cfg = load_config(args.config)
    ee = init_ee(cfg)
    out = step_output_dir(cfg, "13_wapor")
    out.mkdir(parents=True, exist_ok=True)

    aoi_gj = json.loads((step_output_dir(cfg, "01_aoi") / "aoi_pilot.geojson").read_text())
    geom = aoi_gj["features"][0]["geometry"]
    aoi = ee.Geometry(geom)
    bbox = list(gpd.GeoSeries.from_file(step_output_dir(cfg, "01_aoi") / "aoi_pilot.geojson").total_bounds)
    fields = gpd.read_file(step_output_dir(cfg, "03_segmentation") / "fields.geojson").to_crs("EPSG:4326")

    results = [run_year(ee, cfg, y, aoi, bbox, fields, out) for y in (2024, 2025)]
    (out / "wapor_report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    names = cfg["labels"]["classes"]
    write_md(results, names, out / "wapor_report.md")
    print((out / "wapor_report.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
