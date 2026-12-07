"""
08_block_bootstrap.py
=====================
Revisi camera-ready BTS-I2C 2026 (Reviewer 1 & 3):
  1. Bootstrap berblok per hari perdagangan dan per minggu (resampling tanggal, sehingga semua
     instrumen pada hari yang sama ikut bersama) untuk CI metrik RF dan uji selisih AUC berpasangan,
     sebagai pelengkap DeLong/McNemar yang mengasumsikan observasi independen.
  2. Pengukuran sumber daya: memori puncak JVM saat training RF, ukuran DataFrame ter-cache,
     jumlah partisi Spark, serta ukuran partisi Hive-style dan dokumen HBase-style.

Persiapan data dan model sama dengan 07_robustness.py (holdout kronologis 80:20).
Output: output/block_bootstrap.json, output/holdout_predictions.csv
"""

import os, sys, json, time, glob, threading
import numpy as np
import pandas as pd
import psutil
from sklearn.metrics import roc_auc_score, matthews_corrcoef, recall_score

from pyspark.sql import SparkSession
from pyspark.ml import Pipeline
from pyspark.ml.feature import VectorAssembler, StandardScaler
from pyspark.ml.classification import RandomForestClassifier, GBTClassifier, LogisticRegression
from pyspark.ml.functions import vector_to_array

sys.stdout.reconfigure(encoding="utf-8")
BASE = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
OUT = os.path.join(BASE, "output", "block_bootstrap.json")

FEATURES = [
    "open_price", "high_price", "low_price", "close_price",
    "price_range", "pct_change",
    "trade_hour", "month", "day_of_week",
    "avg_sentiment", "total_articles", "positive_count", "negative_count",
    "prev_close", "prev_sentiment", "ma_7h", "ma_24h", "volatility_7h"
]
TEMPORAL = ["trade_hour", "month", "day_of_week"]
B = 2000


def log(*a):
    print(*a, flush=True)


# ── Data (identik dengan 07_robustness.py) ─────────────────────────────────
df = pd.read_csv(os.path.join(BASE, "data", "processed", "merged_dataset.csv"))
df["dt"] = pd.to_datetime(df["trade_datetime"])
df = df.sort_values(["instrument_name", "dt"]).reset_index(drop=True)
g = df.groupby("instrument_name")
df["next_dt"] = g["dt"].shift(-1)
df["next_pct"] = g["pct_change"].shift(-1)
df["gap_h"] = (df["next_dt"] - df["dt"]).dt.total_seconds() / 3600
df["boundary"] = ~(df["gap_h"] == 1.0)
for th in (0.3, 0.5, 0.7):
    df[f"y_{th}"] = (df["next_pct"].abs() > th).astype(float)
    df.loc[df["next_pct"].isna(), f"y_{th}"] = np.nan
df["y"] = df["is_volatile_next"].astype(float)
df = df.sort_values(["trade_date", "trade_hour"], kind="stable").reset_index(drop=True)
df["row"] = np.arange(len(df))
cut = int(len(df) * 0.8)
df["is_test"] = df["row"] >= cut

spark = SparkSession.builder.master("local[*]") \
    .config("spark.ui.enabled", "false") \
    .config("spark.driver.memory", "4g") \
    .config("spark.sql.shuffle.partitions", "8") \
    .getOrCreate()
spark.sparkContext.setLogLevel("ERROR")

cols = FEATURES + ["row", "y", "y_0.3", "y_0.5", "y_0.7", "boundary", "is_test", "instrument_name"]
sdf_all = spark.createDataFrame(df[cols].rename(columns={"y_0.3": "y_03", "y_0.5": "y_05", "y_0.7": "y_07"}))
sdf_all = sdf_all.cache()
sdf_all.count()
R = {"spark": {"version": spark.version, "master": "local[*]", "driver_memory": "4g",
               "default_parallelism": spark.sparkContext.defaultParallelism,
               "dataframe_partitions": sdf_all.rdd.getNumPartitions()}}
info = spark.sparkContext._jsc.sc().getRDDStorageInfo()
R["spark"]["cached_dataframe_MB"] = round(sum(i.memSize() for i in info) / 2**20, 2)


def pipe(est, feats):
    return Pipeline(stages=[VectorAssembler(inputCols=feats, outputCol="raw"),
                            StandardScaler(inputCol="raw", outputCol="features", withMean=True),
                            est])


def rf():
    return RandomForestClassifier(labelCol="y", featuresCol="features", numTrees=100, maxDepth=8, seed=42)


def fit_score(est, feats, train, test):
    model = pipe(est, feats).fit(train)
    out = model.transform(test).select("row", "y", vector_to_array("probability")[1].alias("p1")) \
        .toPandas().sort_values("row")
    return out["y"].values.astype(int), out["p1"].values


def jvm_rss_mb():
    me = psutil.Process()
    procs = [p for p in me.children(recursive=True) if "java" in p.name().lower()]
    return sum(p.memory_info().rss for p in procs) / 2**20


train_all = sdf_all.filter("NOT is_test")
test_all = sdf_all.filter("is_test")

# Memori puncak JVM selama training RF (sampling 0,2 s)
peak = {"mb": jvm_rss_mb()}
stop = threading.Event()


def sampler():
    while not stop.is_set():
        peak["mb"] = max(peak["mb"], jvm_rss_mb())
        time.sleep(0.2)


th = threading.Thread(target=sampler, daemon=True)
th.start()
t0 = time.time()
y, p_rf = fit_score(rf(), FEATURES, train_all, test_all)
R["spark"]["rf_fit_and_score_seconds"] = round(time.time() - t0, 1)
stop.set()
th.join()
R["spark"]["peak_jvm_rss_MB"] = round(peak["mb"], 0)
log("RF AUC", roc_auc_score(y, p_rf), R["spark"])

_, p_gbt = fit_score(GBTClassifier(labelCol="y", featuresCol="features", maxIter=100, maxDepth=5, seed=42),
                     FEATURES, train_all, test_all)
_, p_lr = fit_score(LogisticRegression(labelCol="y", featuresCol="features", maxIter=100),
                    FEATURES, train_all, test_all)
_, p_nt = fit_score(rf(), [f for f in FEATURES if f not in TEMPORAL], train_all, test_all)
spark.stop()

te = df[df["is_test"]].sort_values("row").reset_index(drop=True)
pred = pd.DataFrame({"row": te["row"], "trade_date": te["trade_date"], "instrument": te["instrument_name"],
                     "y": y, "p_rf": p_rf, "p_gbt": p_gbt, "p_lr": p_lr, "p_rf_no_temporal": p_nt,
                     "p_hist": te["volatility_7h"].values})
pred.to_csv(os.path.join(BASE, "output", "holdout_predictions.csv"), index=False)

# ── Bootstrap berblok ──────────────────────────────────────────────────────
pred["week"] = pd.to_datetime(pred["trade_date"]).dt.strftime("%G-%V")


def block_bootstrap(block_col):
    rng = np.random.default_rng(42)
    groups = {k: v.index.values for k, v in pred.groupby(block_col)}
    keys = np.array(list(groups))
    stats = {k: [] for k in ("AUC", "MCC", "Recall1", "dAUC_GBT", "dAUC_LR", "dAUC_Hist", "dAUC_noTemporal")}
    for _ in range(B):
        idx = np.concatenate([groups[k] for k in rng.choice(keys, size=len(keys), replace=True)])
        yy = pred["y"].values[idx]
        if yy.min() == yy.max():
            continue
        a = roc_auc_score(yy, pred["p_rf"].values[idx])
        stats["AUC"].append(a)
        pr = (pred["p_rf"].values[idx] > 0.5).astype(int)
        stats["MCC"].append(matthews_corrcoef(yy, pr))
        stats["Recall1"].append(recall_score(yy, pr))
        for name, col in (("GBT", "p_gbt"), ("LR", "p_lr"), ("Hist", "p_hist"), ("noTemporal", "p_rf_no_temporal")):
            stats[f"dAUC_{name}"].append(a - roc_auc_score(yy, pred[col].values[idx]))
    out = {"blocks": int(len(keys)), "replicates": len(stats["AUC"])}
    for k, v in stats.items():
        v = np.array(v)
        out[k] = {"mean": round(float(v.mean()), 4),
                  "ci95": [round(float(np.percentile(v, 2.5)), 4), round(float(np.percentile(v, 97.5)), 4)]}
        if k.startswith("dAUC"):
            out[k]["p_two_sided"] = round(float(min(1.0, 2 * min((v <= 0).mean(), (v >= 0).mean()))), 4)
    return out


R["day_block"] = block_bootstrap("trade_date")
R["week_block"] = block_bootstrap("week")
log(json.dumps(R["day_block"], indent=1))
log(json.dumps(R["week_block"], indent=1))

# ── Ukuran penyimpanan Hive-style / HBase-style ────────────────────────────
hive = glob.glob(os.path.join(BASE, "data", "processed", "hive_table_gold_price", "*", "*", "*.csv"))
rows = [sum(1 for _ in open(f, encoding="utf-8")) - 1 for f in hive]
sizes = [os.path.getsize(f) / 1024 for f in hive]
R["storage"] = {"hive_partitions": len(hive), "hive_rows_min_max": [min(rows), max(rows)],
                "hive_KB_min_max": [round(min(sizes), 1), round(max(sizes), 1)],
                "hive_total_MB": round(sum(sizes) / 1024, 2),
                "merged_dataset_MB": round(os.path.getsize(os.path.join(BASE, "data", "processed",
                                                                          "merged_dataset.csv")) / 2**20, 2),
                "news_raw_KB": round(os.path.getsize(os.path.join(BASE, "data", "raw", "news_raw.json")) / 1024, 1)}
with open(OUT, "w") as f:
    json.dump(R, f, indent=2)
log("[OK] saved", OUT, json.dumps(R["storage"]))
