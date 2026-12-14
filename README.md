# SWOTFlow v0.20.0

Build native 100 m water surface elevation and quality mosaics from NASA SWOT rasters, upload them to Earth Engine, and follow each source file through Statistics. **Home** offers Open project, New project and Import checkpoint. The launcher, project format and GitHub repository keep their Lite names for compatibility.

**Already running v0.19.2?** You can finish the run on that version. At a convenient pause, wait for the worker to finish its stage, then use **Check for updates…** and reopen the same project. Keep the saved scope and destination and choose **Start / Resume**. A software upgrade alone requires no new catalogue plan. Keep a transferred project active on only one computer.

**Statistics → Project integrity** shows expected groups, matching EE evidence, the recovery queue and pending Cloud cleanup. A stale inventory needs **Cloud → Sync EE / clean verified copies** to confirm current coverage. **Compare collections…** reads two EE inventories on request and compares their source digests. It never writes to either collection.

The new grid check uses saved local metadata and the two EE band grids. There is no pixel download or raster comparison. Adaptive NASA downloads, another recovery attempt and accounting for other bucket users all start disabled. [When these options can help and what they cost](docs/batch-overlap.md#optional-controls-in-v0200)

Use **Process → Authenticate NASA** to sign in directly in Lite. It can reconnect during a run with your session credentials. Select **Remember this NASA sign-in on this PC** to let future launches sign in automatically under your Windows account. The same dialog lets you forget the saved sign-in.

Automatic runs reuse the saved Google sign-in. If token refresh or Earth Engine startup loses its connection, Process shows when Lite will try again. It continues when Google is reachable. **Stop after current stage** also ends this wait. If Google explicitly rejects the saved authorization, open **Cloud → Sign in with Google** once.

To move an existing run, use **Project → Export for another computer**. On the receiving computer choose **Project → Import project checkpoint** and select an empty data folder. The ZIP carries the saved plan, NASA selections, Statistics, upload history and retained data. [Moving a Lite project](docs/project-transfer.md)

Use **Check for updates…** at the top right to install a published Lite release. Older ZIP installations can enable this once with the release's **Enable_Lite_Updates.pyz**.

In **Process**, **Extract and mosaic verified groups while NASA downloads continue** lets a complete date/pass group start as soon as its NASA inputs have been verified. In **Fully automatic**, enable **Prepare one batch ahead on disk during Cloud uploads** to send finished mosaics to Earth Engine during local processing. Lite checks for an earlier interrupted transfer at each later batch handoff. **Statistics → Tiles and dates → Processing batches** shows how many mosaics are ingesting and verified.

New Earth Engine mosaic names show the lowest and highest processing versions among their NASA inputs, for example `_MIN-PIC0-02_MAX-PGD0-01`. You can also filter the image properties `swot_processing_min` and `swot_processing_max`. The local mosaic manifest lists every contributing version.

New verified mosaics carry a suffix such as `_n3` when three source files each contain at least one usable elevation/quality pixel. The count includes valid observations covered by a better-quality source in an overlap. The Earth Engine properties `swot_valid_source_count` and `swot_source_count` give the measured count and the total input count, respectively. All selected files remain in the provenance record, including empty inputs. Historical mosaics without a measurement show a blank count in Statistics.

**Statistics → Runs and updates → Update summary** shows the added dates, newly selected sources, local processing and EE outcomes for each saved plan. Select **Update mosaics** or **Update NASA files** for the individual records.

**New installations start with a 3 GiB automatic Cloud staging cap.** You can change it in Cloud. Saved project settings and personal overrides take precedence.

The progress bar appears above the log on every tab. During catalogue planning it counts completed searches. During processing it shows the current stage, mosaics in completed batches, elapsed time and a rough remaining-time estimate when available. Tick the checkbox in Process before planning to continue directly into your selected local or automatic workflow. Leave it clear to review the plan first. Choose grouping in Project. Process shows compression, processing mode and the run controls for either grouping. Cloud holds your project ID, bucket, collection and transfer settings. See the [setup guide](docs/lite-setup.md), [batch and worker settings](docs/batch-overlap.md) and [lossless compression options](docs/mosaic-compression.md).

A separate desktop application for native 100 m SWOT processing and ordinary Earth Engine ingestion through Google Cloud Storage. GeeUp remains a separate application.

## Two routes

- **Prepare locally:** download, verify, extract and mosaic; keep prepared mosaics for manual browser upload. Export a batch plan, upload its TIFFs to the exact listed bucket folder, then use **Import / Resume bucket batch**.
- **Fully automatic:** prepare bounded batches, upload finished mosaics with editable concurrency, verify each EE ingestion and its provenance, then clean owned Cloud copies and optionally local mosaics.

NASA catalogue snapshots, preferred-version selection, downloaded filenames, source checksums, acquisition times, paired elevation/quality mosaicking, recovery and Statistics reuse the verified GeeUp v0.9.1 engine. See [engine provenance](ORIGIN.md).

## Start on Windows

1. Use approved **64-bit Python 3.11 or 3.12** (including 3.12.10) with Tkinter, and your separate GDAL/NetCDF environment. The app and GDAL Python versions do not need to match.
2. Run `Setup_SWOTFlow_Lite.ps1` from PowerShell. Respect your organisation's software/network policies.
3. Open `Start_SWOTFlow_Lite.cmd`.
4. Create a **new Lite project outside the application folder**, set UTM tiles, dates, GDAL Python and Cloud destination. Select tiles on the offline map, type their names, or combine continent presets.
5. Use **Authenticate NASA**, **Catalogue / plan**, then **Start / Resume**. Review the plan before a large run.

Setup preserves an existing supported `.venv`. For a fresh installation it tries Python 3.12, then 3.11 through the Windows launcher, then `python` on PATH. To choose explicitly, run `./Setup_SWOTFlow_Lite.ps1 -PythonPath 'C:\path\to\Python312\python.exe'`. Add `-CheckOnly` to check compatibility without installing anything. Do not copy another computer's `.venv`; create it on the destination computer.

Follow [the Lite setup/workflow guide](docs/lite-setup.md), including Google billing and sign-in setup. Open **Cloud → Sign in with Google** on the computer running Lite. Approve access in your browser and choose **Check Cloud access**. This applies to new and existing projects without installing the Google Cloud CLI or providing a JSON key. Automatic TIFF uploads use the official Python Storage client’s `Blob.upload_from_filename()`. No bucket, collection or paid run is created just by opening the app. Existing GeeUp projects are not silently migrated.

Choose an **empty EE collection for a new Lite project**. To add tiles/dates or switch between automatic and manual upload, reopen the same project with its retained history. Separate projects sharing a collection cannot establish each other's source lineage; unknown assets block collection completeness and safe local cleanup without discarding your own verified-upload counts.

## Upgrading an existing work project

1. If processing is active, choose **Stop after current stage** and wait for it to finish. With Lite v0.14.0 or later, choose **Check for updates… → Install → Restart Lite**. You can also restart later.
2. With an older ZIP installation, close Lite. Run **Enable_Lite_Updates.pyz** from the Lite release and select your existing **application** folder. If Windows asks which program to use, from that folder run `.\.venv\Scripts\python.exe "$env:USERPROFILE\Downloads\Enable_Lite_Updates.pyz"` in PowerShell. A Git checkout can use `git pull --ff-only origin main` for the one-time upgrade.
3. Launch **Start_SWOTFlow_Lite.cmd**, choose **Open project** and select the existing data folder’s `project.yaml`. To enable lookahead, select **Process → Fully automatic → Prepare one batch ahead on disk during Cloud uploads**. Save settings, authenticate NASA for the session and choose **Start / Resume**. A scheduling change uses the existing catalogue plan, stage checkpoints and EE receipts.

## Storage and cleanup

Defaults are targets of 50 complete mosaics and 2 GiB of original-source bytes per batch, 20 GiB retained prepared mosaics, and 10 GiB free disk reserve. Complete UTC acquisition days are kept together: a single oversized day is reported rather than split. NetCDF compression varies, so these are batching/backpressure measures, not a hard filesystem quota. The engine also checks free reserve between consuming stages.

- Clean originals only after verified extraction, and extracted TIFFs only after verified mosaicking.
- Clean local mosaics only after confirmed EE ingestion with matching source/byte provenance.
- Clean staging objects only after verified EE assets; generation conditions protect replaced files.
- Keep failed/pending work and durable histories. Storage pauses allow upload/cleanup recovery without demanding space for a second local processing pass.

Manual imports make a server-side copy into an app-owned revision path before ingestion. There is **no second local upload**, but briefly two bucket copies and an extra copy operation. The manual original is deleted only after EE verification and owned-copy cleanup. Browser uploads are outside the app's automatic storage cap. Keep batches small and import while uploads continue.

## Tile selection

In **Project**, check several continents and choose **Add checked continents** to combine them with the current tiles, or **Use only checked continents** to replace the list. Shared tiles appear once. **Select on map…** lets you fine-tune that same list by clicking tiles, zooming and panning, with country boundaries/names for reference. You can also add a whole UTM zone for either or both hemispheres. Apply commits the map selection; Cancel leaves it unchanged.

The offline map uses the existing bundled UTM grid and continent presets, plus public-domain Natural Earth country outlines. Blue means selected scope, not successful processing or NASA coverage. Presets include all intersecting grid tiles; **Catalogue / plan** checks available acquisitions. Reopen the same project and refresh its plan after adding tiles/dates; retained histories and completed work remain available. See [reference sources](spatial_presets/README.md).

## Processing scope

For zone grouping, choose adaptive, half-month, calendar month, calendar half-year or calendar year in **Process → Zone processing → Preparation window**. Choose **Fully automatic upload and Earth Engine ingestion** to send each ready batch through the bucket to Earth Engine. File-size and mosaic-count limits can end a batch earlier. Each zone/hemisphere goes through the requested dates before the next group. See [zone scheduling and Resume](docs/lite-setup.md#zone-processing-in-the-process-tab).

**Project → Mosaic grouping** defaults to **Tile by tile**. The optional **Original projection / group UTM latitude bands by hemisphere** combines the selected latitude-band tiles within each numbered UTM zone and hemisphere, separately for each UTC acquisition-start date, cycle and pass. Outputs use the full app's `UTM36N` / `UTM36S` convention (north/south); their original source bands remain recorded. No reprojection is performed: north uses EPSG:326xx and south EPSG:327xx, at 100 m. Lowest-quality-code selection keeps elevation and quality paired.

Select the mode before the first Catalogue / plan. To cover a whole zone, select its bands with **Select on map → Add zone**; grouping alone does not expand the chosen area. All contributing bands are collected before each mosaic, with whole-day batch boundaries and disk checks. Both automatic and manual Cloud routes use the grouped mosaics. Statistics shows expected asset reduction and attributes source coverage to the original tiles.

An existing plan's grouping cannot be silently changed. Adding new dates or unrelated groups is supported; adding bands or revised sources to an already-started date/pass group requires a reviewed replacement in a separate project/collection. The app blocks that change without replacing the old plan or assets. This release does not automatically rebuild existing grouped assets.

The simplified UI does not expose browser automation, reprojection or cross-zone EE consolidation. Compatibility modules remain internally to preserve tested science/history contracts; Lite never starts ChromeDriver.

Statistics restores the full engine's detailed information: **finished/pending tiles and years, status map and plots, download/extraction filenames, source-to-mosaic lineage, processing versions, mosaics, upload outcomes, NASA search/version history, update/run history, disk usage and cleanup**. The two menus choose a category and table. Search, both scrollbars, full-row details and CSV/JSON exports keep every row available, including histories larger than the old preview limits.

A tile is finished only when its **entire requested date range** has catalogue coverage and all preferred inputs have matching EE evidence in a current, conflict-free inventory. An empty catalogue window is distinguished from pending work. Cumulative processing history remains visible after local cleanup. Refresh Statistics reads local records in a background thread; it does not download, upload or delete files. **Cloud → Sync EE / clean verified copies** performs the existing remote verification/cleanup workflow. See [Statistics instructions](docs/lite-setup.md#statistics-and-recovery) for evidence freshness and NASA comparisons.

Only one controller may operate on a project at a time. Back up project databases and logs. New dates/tiles use a refreshed catalogue plan; completed scientific receipts are reused. Changes to scientific choices or the destination require a separate project. Newly published processing revisions may need explicit replacement review; existing assets are never silently overwritten.

## Validation

Application regression tests live in `tests`. One-off pilots, downloaded files, reports, credentials and personal settings do not belong in this repository. Release notes distinguish offline checks, live pilot evidence and remaining workplace proxy/throughput testing.

Python **3.12.10** clean installation, GUI/imports and the full regression suite were checked for v0.1.1: **813 passed, five skipped**. Read-only NASA, Cloud Storage and EE checks also passed. See [compatibility validation](docs/lite-validation.md).

See [v0.1.0 validation](docs/lite-validation.md): 809 passing regression tests, five skips (the GDAL source oracle passed separately), and two live mosaics with exact agreement in the sampled elevation/quality/masks. Both upload routes, cleanup and Resume were checked in one project. The manual browser transfer was emulated; workplace connectivity remains to be tested.
